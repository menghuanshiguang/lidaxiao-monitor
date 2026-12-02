"""模型信号 (docs/signal/<date>.model.*) 单测 — 离线, 不联网, 不调模型。

钉住督查 2026-12-01 的三条 + 验收员 2026-12-01 补的两条口径:
1. 市场数据只读 usable=True; usable=False 的值不进结论, 也不进提示词。
2. 市场数字只走 points 且必须绑 indicator + **数值完全相等**(四舍五入也算编造);
   结论文字里的数只能来自日报正文。两条线不许互相充当对方的验证依据。
3. 当天没有日报(或市场指标整张不可用) -> 一个文件都不写。
另: 同一份输入跑两次逐字节相同; 写盘只碰 docs/signal。

用例按验收员列的六条逐一钉死, 另加若干结构性检查。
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
QUOTE = "三大指数与黄金在3500点附近神奇汇合"      # 视频2 正文里真实存在的一句


class Ind:
    """market_sdk.models.Indicator 的最小替身。"""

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


def market():
    return M.usable_market(Snap({
        "a_shanghai": Ind("a_shanghai", "上证指数", 3651.21, True, unit="点"),
        "cn10y": Ind("cn10y", "中国10年期国债收益率", 1.584, True,
                     unit="%", as_of="2026-11-30", age_days=1.0),
        "vix": Ind("vix", "VIX恐慌指数", 21.815, False, quality="conflict"),
        "north_money": Ind("north_money", "北向资金", 3.797483e10, False,
                           quality="stale", unit="元", as_of="2026-04-08", age_days=237.0),
    }))


def env():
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


MKT = market()

print("① 四舍五入必须丢: 1.584 写成 1.58")
p1 = {"stance": "中性", "action": "观望", "strength": 1, "horizon": "短线",
      "points": [{"asset": "国债", "indicator": "cn10y", "value": 1.58}],
      "key_points": [], "citations": []}
sig1, drop1 = M.generate(DATE, REPORT, MKT, payload=p1, use_llm=False)
chk("1.58 被丢掉", sig1["points"] == [], sig1["points"])
chk("丢弃日志点名了不相等", any("不相等" in str(d) for d in drop1), drop1)

p1b = dict(p1, points=[{"asset": "国债", "indicator": "cn10y", "value": 1.584}])
sig1b, _ = M.generate(DATE, REPORT, MKT, payload=p1b, use_llm=False)
chk("1.584 原值保留", len(sig1b["points"]) == 1, sig1b["points"])

print("\n② 日报里的数不许给市场数字背书：写 3.5000(报告里是 3500)")
p2 = {"stance": "中性", "action": "观望", "strength": 1, "horizon": "短线", "points": [],
      "key_points": ["十年期国债在 3.5000 附近", "上证站上 3500 点"], "citations": []}
sig2, drop2 = M.generate(DATE, REPORT, MKT, payload=p2, use_llm=False)
chk("3.5000 那条被丢掉",
    not any("3.5000" in k for k in sig2["key_points"]), sig2["key_points"])
chk("3500(报告原话)那条保留",
    any("3500" in k for k in sig2["key_points"]), sig2["key_points"])
chk("丢弃日志在", any("3.5000" in str(d) for d in drop2), drop2)

print("\n③ usable=False 的指标必须丢")
p3 = {"stance": "中性", "action": "观望", "strength": 1, "horizon": "短线",
      "points": [{"asset": "北向", "indicator": "north_money", "value": 3.797483e10},
                 {"asset": "VIX", "indicator": "vix", "value": 21.815}],
      "key_points": [], "citations": []}
sig3, drop3 = M.generate(DATE, REPORT, MKT, payload=p3, use_llm=False)
chk("stale 北向被挡", sig3["points"] == [], sig3["points"])
chk("conflict vix 被挡", any("VIX" in str(d) for d in drop3), drop3)
chk("两条都记了原因", len(drop3) >= 2, drop3)

print("\n④ 编造的指标名必须丢")
p4 = {"stance": "中性", "action": "观望", "strength": 1, "horizon": "短线",
      "points": [{"asset": "国债", "indicator": "cn5y", "value": 1.9}],
      "key_points": [], "citations": []}
sig4, drop4 = M.generate(DATE, REPORT, MKT, payload=p4, use_llm=False)
chk("cn5y 被丢", sig4["points"] == [])
chk("原因是指标不存在或不可用", any("不存在" in str(d) for d in drop4), drop4)

print("\n⑤ 全部合法 -> 成功, 每个数都能指回指标名 + as_of/quality")
p5 = {"stance": "看多", "action": "持有", "strength": 3, "horizon": "短线",
      "points": [{"asset": "上证", "indicator": "a_shanghai", "value": 3651.21,
                  "note": "站上三千六"}],
      "key_points": ["三大指数在 3500 点附近汇合"],
      "citations": [{"text": QUOTE, "video": BV, "time": "09:35"}]}
sig5, drop5 = M.generate(DATE, REPORT, MKT, payload=p5, use_llm=False)
pt = sig5["points"][0] if sig5["points"] else {}
chk("status=ok", sig5["status"] == "ok", sig5["status"])
chk("点位保留且带 indicator", pt.get("indicator") == "a_shanghai", pt)
chk("点位带 quality", pt.get("quality") == "medium", pt)
chk("点位带 as_of", "as_of" in pt, pt)
chk("数值与指标一致", pt.get("value") == 3651.21, pt)
chk("结论保留", len(sig5["key_points"]) == 1, sig5["key_points"])
chk("引用保留", len(sig5["citations"]) == 1, sig5["citations"])
chk("合法输入不产生丢弃", drop5 == [], drop5)

print("\n⑥ 当天没有日报 -> 不写文件")
tmp6, _ = env()
sig6, _ = M.generate(DATE, "", MKT, payload=p5, use_llm=False)
chk("不生成", sig6 is None)
chk("目录里没有 model 文件", not os.path.isdir(os.path.join(tmp6, "docs", "signal")))
ung, _ = M.generate(DATE, REPORT, {}, payload=p5, use_llm=False)
chk("没有可用指标也不生成", ung is None)

print("\n⑦ 只读 usable=True / 提示词不外泄被挡的数值")
chk("可用表只有两项", set(MKT) == {"a_shanghai", "cn10y"}, sorted(MKT))
table = M._table(MKT)
chk("提示词不含 21.815", "21.815" not in table, table)
chk("提示词不含北向值", "37974830000" not in table and "3.797483" not in table, table)
chk("提示词带 quality/as_of", "quality=medium" in table and "as_of=2026-11-30" in table)

print("\n⑧ 确定性与 schema")
s_a, _ = M.generate(DATE, REPORT, MKT, payload=p5, use_llm=False)
s_b, _ = M.generate(DATE, REPORT, MKT, payload=p5, use_llm=False)
chk("两次跑逐字节相同", M.render_json(s_a) == M.render_json(s_b))
chk("as_of 不含挂钟时间", s_a["as_of"] == f"{DATE} 15:00", s_a["as_of"])
chk("字段顺序固定", list(s_a) == list(M.FIELDS), list(s_a))
chk("没混进另一份信号的字段", "change" not in s_a and "levels" not in s_a)
chk("market 每项带 quality 与 as_of",
    all("quality" in r and "as_of" in r for r in s_a["market"]))

print("\n⑨ 写盘范围")
tmp9, report_path = env()
before = digest(report_path)
out = M.write_model_signal(s_a)
names = sorted(os.listdir(out))
chk("写了四份", names == sorted([f"{DATE}.model.md", f"{DATE}.model.json",
                              "latest.model.md", "latest.model.json"]), names)
chk("docs/reports 一个字节没变", digest(report_path) == before)
chk("没有覆盖另一份信号的 latest.md", "latest.md" not in names)
with open(os.path.join(out, f"{DATE}.model.json"), encoding="utf-8") as fh:
    body = json.load(fh)
chk("json 可解析且字段齐全", list(body) == list(M.FIELDS))

print("\n⑩ 降级(模型不可用)")
sig_d, _ = M.generate(DATE, REPORT, MKT, payload=None, use_llm=False)
chk("status=degraded", sig_d["status"] == "degraded", sig_d["status"])
chk("降级不放结论", sig_d["key_points"] == [] and sig_d["points"] == [])
chk("降级仍保留市场输入", len(sig_d["market"]) == 2)


print("\n⑪ issue #3 的修复项")
chk("USER_TMPL 的 key_points 只认报告原话", "数字只能来自报告原话" in M.USER_TMPL)
chk("USER_TMPL 不再把市场表当结论数字来源", "数字只能来自上表" not in M.USER_TMPL)
chk("points 示例换成占位 0.0", '"value":0.0' in M.USER_TMPL and "3651.21" not in M.USER_TMPL)
chk("示例占位有明说'不许照抄'", "不许照抄" in M.USER_TMPL)
chk("REPORT_LIMIT 与 JEV 对齐到 30000", M.REPORT_LIMIT == 30000, M.REPORT_LIMIT)

# 超长日报: 送进提示词的必须被截断, 且要留一条告警
import lidaxiao.analyze.llm as LLM  # noqa: E402

captured, logs = {}, []
_orig_call, _orig_log = LLM.call_llm, M.log


def _fake_call(cfg, key, system, user):
    captured["user"] = user
    return ('{"stance":"中性","action":"观望","strength":1,"horizon":"短线",'
            '"points":[],"key_points":[],"citations":[]}')


LLM.call_llm = _fake_call
M.log = lambda m: logs.append(str(m))
LONG = REPORT + ("补充说明" * 9000) + "尾巴标记XYZ"
M.ask_llm({"provider": "x"}, "k", LONG, M.report_sections(LONG), MKT)
M.log = _orig_log
LLM.call_llm = _orig_call
chk("超长日报推进提示词前被截断", "尾巴标记XYZ" not in captured.get("user", ""),
    len(captured.get("user", "")))
chk("截断时留了告警", any("超过 30000" in x for x in logs), logs[:3])

# 市场指标多于展示上限 -> md 必须说明只列了一部分
many = {f"k{i:02d}": Ind(f"k{i:02d}", f"指标{i}", 100.0 + i, True, unit="点")
        for i in range(30)}
sig_many, _ = M.generate(DATE, REPORT, M.usable_market(Snap(many)), payload={
    "stance": "中性", "action": "观望", "strength": 1, "horizon": "短线",
    "points": [], "key_points": [], "citations": []}, use_llm=False)
md_many = M.render_md(sig_many)
chk("md 标注了只列前 N 个", "仅列" in md_many and "共 30 个" in md_many, md_many[:400])
chk("md 指向完整表", "model.json" in md_many)

# 非数字指标不许让整批抓取炸掉
bad = M.usable_market(Snap({"a_shanghai": Ind("a_shanghai", "上证", 3651.21, True),
                            "weird": Ind("weird", "怪指标", "n/a", True)}))
chk("非数字 value 被跳过而不是抛异常", "weird" not in bad and "a_shanghai" in bad, list(bad))

# 数字格式: 看得见的数 == 存下的数
chk("整数不带 .0", M._fmt_num(1429.0) == "1429", M._fmt_num(1429.0))
chk("浮点噪声被抹掉", M._fmt_num(3653.2212499999996) == "3653.2212",
    M._fmt_num(3653.2212499999996))
chk("真实三位小数原样保留", M._fmt_num(1.584) == "1.584", M._fmt_num(1.584))
chk("quote_ok 在模块顶部导入", callable(getattr(M, "quote_ok", None)))

print(f"\n{OK} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)
