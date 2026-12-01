"""模型信号 (docs/signal/<date>.model.*) 单测 — 离线, 不联网, 不调模型。

钉住督查 2026-12-01 定的三条:
1. 市场数据只读 usable=True 的项; usable=False 的值一个都不许进结论, 也不许进提示词。
2. 模型给出的每个数字/点位必须对上输入的某个指标; 对不上的丢掉并留日志 ——
   重点验证「模型编了一个看起来很像的市场数字」这件事会被拦下, 而不是被静默写进文件。
3. 当天没有日报(或市场数据整张不可用) -> 一个文件都不写。

另加: 同一份输入跑两次输出逐字节相同; 写盘只碰 docs/signal, docs/reports 一个字节也不动。
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lidaxiao.report import model_signal as M  # noqa: E402

OK = FAIL = 0


def chk(name, cond, info=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}\n     {info}")


FIX = os.path.join(ROOT, "tests", "fixtures", "report", "dup_2026-11-27.md")
with open(FIX, encoding="utf-8") as _fh:
    REPORT = _fh.read()
DATE = "2026-11-27"
BV, WB = "BV1hv1pz2EbP", "wb5369798433178131"


class Ind:
    """market_sdk.models.Indicator 的最小替身(只用模型信号真正读的那几个字段)。"""

    def __init__(self, key, name, value, usable, **kw):
        self.key = key
        self.name = name
        self.value = value
        self.unit = kw.get("unit", "")
        self.change_pct = kw.get("change_pct")
        self.quality = kw.get("quality", "medium")
        self.as_of = kw.get("as_of", "")
        self.age_days = kw.get("age_days", 0.0)
        self.usable = usable


class Snap:
    def __init__(self, indicators):
        self.indicators = indicators


def snapshot():
    return Snap({
        "a_shanghai": Ind("a_shanghai", "上证指数", 3651.21, True, unit="点"),
        "a_hs300": Ind("a_hs300", "沪深300", 4077.44, True, unit="点"),
        "cn10y": Ind("cn10y", "中国10年期国债收益率", 1.584, True,
                     unit="%", quality="medium", as_of="2026-11-30", age_days=1.0),
        # 以下三个在线上都是 usable=False —— 必须被挡在门外
        "vix": Ind("vix", "VIX恐慌指数", 21.815, False, quality="conflict"),
        "north_money": Ind("north_money", "北向资金", 3.797483e10, False,
                           quality="stale", unit="元", as_of="2026-04-08", age_days=237.0),
        "buffett": Ind("buffett", "巴菲特指标", None, False, quality="unavailable"),
    })


def env():
    """临时 WORKDIR: docs/reports 里有当天日报。"""
    tmp = tempfile.mkdtemp()
    M.WORKDIR = tmp
    rdir = os.path.join(tmp, "docs", "reports")
    os.makedirs(rdir)
    path = os.path.join(rdir, f"{DATE}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(REPORT)
    return tmp, path


def digest(path):
    with open(path, "rb") as fh:
        return __import__("hashlib").sha256(fh.read()).hexdigest()


print("① 只读 usable=True")
market = M.usable_market(snapshot())
chk("可用指标进表", set(market) == {"a_shanghai", "a_hs300", "cn10y"}, sorted(market))
chk("conflict 的 vix 被挡在门外", "vix" not in market)
chk("stale 的北向被挡在门外", "north_money" not in market)
chk("没有值的 buffett 被挡在门外", "buffett" not in market)
table = M._table(market)
chk("提示词里不含被挡掉的数值", "21.815" not in table and "37974830000" not in table, table)
chk("提示词里带 quality 与 as_of", "quality=medium" in table and "as_of=2026-11-30" in table)

print("\n② 编造的数字必须被丢掉, 且留日志")
payload = {
    "stance": "看多", "action": "持有", "strength": 3, "horizon": "短线",
    "points": [
        {"asset": "上证", "indicator": "a_shanghai", "value": 3651.21, "note": "站上三千六"},
        {"asset": "上证", "indicator": "a_shanghai", "value": 3999.0, "note": "编的点位"},
        {"asset": "创业板", "indicator": "a_chinext", "value": 2484.04},
    ],
    "key_points": [
        "沪深300 报 4077.44 点, 处于可核区间",
        "上证将上攻 4500 点, 建议加满仓位",
        "市场情绪转暖",
    ],
    "citations": [{"text": "会师", "video": BV, "time": "09:35"}],
}
sig, dropped = M.generate(DATE, REPORT, market, payload=payload, use_llm=False)
pts = {p["indicator"]: p for p in sig["points"]} if sig else {}
chk("对得上的点位保留", "a_shanghai" in pts and pts["a_shanghai"]["value"] == 3651.21)
chk("数值编错的点位被丢掉", len(sig["points"]) == 1, sig and sig["points"])
chk("指向不可用指标的点位被丢掉", "a_chinext" not in pts)
chk("编了 4500 点的那条结论被丢掉",
    all("4500" not in k for k in sig["key_points"]), sig["key_points"])
chk("能对上指标的那条结论保留", any("4077.44" in k for k in sig["key_points"]))
chk("不含数字的结论保留", any("情绪转暖" in k for k in sig["key_points"]))
chk("短引用被丢掉", sig["citations"] == [], sig["citations"])
chk("每次丢弃都记了原因", len(dropped) >= 3, dropped)
chk("丢弃原因里点名了编造的数", any("4500" in str(d) for d in dropped), dropped)

print("\n③ 没有输入就不写文件")
tmp, _ = env()
sig_no_report, _ = M.generate(DATE, "", market, payload=payload, use_llm=False)
chk("没有日报 -> 不生成", sig_no_report is None)
M.write_model_signal  # 不调用: 生成器返回 None 时上层不许写
chk("没有日报 -> 目录里没有 model 文件",
    not [f for f in os.listdir(os.path.join(tmp, "docs", "reports")) if "model" in f])
sig_no_market, _ = M.generate(DATE, REPORT, {}, payload=payload, use_llm=False)
chk("没有可用指标 -> 不生成", sig_no_market is None)

print("\n④ 输出确定性与 schema")
s1, _ = M.generate(DATE, REPORT, market,
                   payload={"stance": "看多", "action": "持有", "strength": 3,
                            "horizon": "短线", "points": [], "key_points": [],
                            "citations": []}, use_llm=False)
s2, _ = M.generate(DATE, REPORT, market,
                   payload={"stance": "看多", "action": "持有", "strength": 3,
                            "horizon": "短线", "points": [], "key_points": [],
                            "citations": []}, use_llm=False)
chk("两次跑逐字节相同", M.render_json(s1) == M.render_json(s2))
chk("as_of 不含挂钟时间", s1["as_of"] == f"{DATE} 15:00", s1["as_of"])
chk("字段顺序固定", list(s1) == list(M.FIELDS), list(s1))
chk("没有混进另一份信号的字段", "change" not in s1 and "levels" not in s1)
chk("market 每项都带 quality 与 as_of",
    all("quality" in r and "as_of" in r for r in s1["market"]))

print("\n⑤ 写盘范围")
tmp, report_path = env()
before = digest(report_path)
out = M.write_model_signal(s1)
names = sorted(os.listdir(out))
chk("写了四份", names == sorted([f"{DATE}.model.md", f"{DATE}.model.json",
                              "latest.model.md", "latest.model.json"]), names)
chk("docs/reports 一个字节没变", digest(report_path) == before)
chk("没有覆盖另一份信号的 latest.md", "latest.md" not in names)
with open(os.path.join(out, f"{DATE}.model.json"), encoding="utf-8") as fh:
    body = json.load(fh)
chk("json 可解析且字段齐全", list(body) == list(M.FIELDS))

print("\n⑥ 降级(模型不可用)")
sig_d, dropped_d = M.generate(DATE, REPORT, market, payload=None, use_llm=False)
chk("status=degraded", sig_d["status"] == "degraded", sig_d["status"])
chk("降级不放结论", sig_d["key_points"] == [] and sig_d["points"] == [])
chk("降级仍保留市场输入", len(sig_d["market"]) == 3)
chk("降级引用仍受最短语约束",
    all(len(__import__("lidaxiao.textutil", fromlist=["norm_text"]).norm_text(c["text"]))
        >= M.MIN_QUOTE for c in sig_d["citations"]), sig_d["citations"])

print(f"\n{OK} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)
