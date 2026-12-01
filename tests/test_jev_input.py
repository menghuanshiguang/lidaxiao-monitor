"""jev 的输入单测 — 离线, 不联网。

钉住用户 2026-12-01 的两条要求:
1. jev 侧输入必须包含当日的 docs/reports/latest.md, 而且那个文件更新后, 下一次评估
   立刻用更新后的内容(所以每次评估都现读, 且优先滚动版 latest.md)。
2. 市场数据(Rdata / market_sdk 的 usable 指标)要全量喂进去, 不再是只喂文字。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lidaxiao.report import jev as J  # noqa: E402
from local import local_daemon as LD  # noqa: E402

OK = FAIL = 0


def chk(name, cond, info=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}\n     {info}")


REPORT = "# 📺 日报 2026-12-01\n\n- 结论: 三大指数在3500点附近会师探底。"
SIGNAL = "李大霄认为市场企稳概率在提升。"
MARKET = {
    "sh000001": {"key": "sh000001", "name": "上证指数", "value": 3333.5,
                 "unit": "点", "change_pct": 0.62, "as_of": "2026-12-01",
                 "quality": "ok", "age_days": 0},
    "gold": {"key": "gold", "name": "伦敦金", "value": 2680.25,
             "unit": "美元/盎司", "change_pct": -0.41, "as_of": "2026-12-01",
             "quality": "ok", "age_days": 0},
}

print("① 市场数据全量进 state")
st = J.build_state(REPORT, SIGNAL, MARKET)
chk("含【市场数据】节", "【市场数据】" in st)
chk("两个指标都在(全量, 不是挑几个)", "上证指数" in st and "伦敦金" in st, st[:200])
chk("数值带单位", "3333.5点" in st and "2680.25美元/盎司" in st)
chk("涨跌幅带正负号", "+0.62%" in st and "-0.41%" in st)
chk("标明数据截止", "截止 2026-12-01" in st)
chk("报告原话仍在最前", st.startswith("【报告原话】"))
chk("待评估在最后", st.rstrip().endswith("【待评估】\n" + SIGNAL))
chk("无市场数据时不写空章节", "【市场数据】" not in J.build_state(REPORT, SIGNAL))
chk("空 dict 也不写空章节", "【市场数据】" not in J.build_state(REPORT, SIGNAL, {}))
chk("format_market 空输入返回空串", J.format_market({}) == "")
chk("format_market 按 key 排序稳定",
    J.format_market(MARKET).splitlines()[1:3] ==
    ["- 伦敦金: 2680.25美元/盎司（较前值 -0.41%）［截止 2026-12-01］",
     "- 上证指数: 3333.5点（较前值 +0.62%）［截止 2026-12-01］"],
    J.format_market(MARKET))

print("\n② 请求体带市场数据 (evaluate / 预测 / 归档三处都传)")
sent = {}


def fake_post(body, key, timeout=60):
    sent.setdefault("bodies", []).append(body)
    return "{}", {"answers": {}}


_real = J._post
J._post = fake_post
J.evaluate(REPORT, SIGNAL, key="k", market=MARKET)
J.evaluate_prediction(REPORT, SIGNAL, key="k", market=MARKET)
J.build_archive("2026-12-01", SIGNAL, SIGNAL, REPORT, key="k", market=MARKET)
J._post = _real
chk("三次实发都带【市场数据】",
    len(sent["bodies"]) == 5 and all("【市场数据】" in b["state"] for b in sent["bodies"]),
    [len(b["state"]) for b in sent["bodies"]])
chk("归档里 request 可复现市场段",
    "上证指数" in J.build_archive("d", "s", "s", REPORT, key="", market=MARKET)
    ["targets"]["signal"]["request"]["state"])

print("\n③ 报告取当日滚动版 latest.md, 更新后立刻生效")
tmp = tempfile.mkdtemp(prefix="jev_input_")
_real_wd = LD.WORKDIR
LD.WORKDIR = tmp
try:
    rep = os.path.join(tmp, "docs", "reports")
    os.makedirs(rep)
    with open(os.path.join(rep, "2026-12-01.md"), "w", encoding="utf-8") as f:
        f.write("# 日报 2026-12-01\n\n- 结论: 按日期的旧版\n")
    with open(os.path.join(rep, "latest.md"), "w", encoding="utf-8") as f:
        f.write("# 📺 李大霄视频日报 2026-12-01\n\n- 结论: 滚动版第一版\n")
    got = LD._report_for_jev("2026-12-01")
    chk("有 latest.md 就用 latest.md", "滚动版第一版" in got and "按日期的旧版" not in got, got)
    with open(os.path.join(rep, "latest.md"), "w", encoding="utf-8") as f:
        f.write("# 📺 李大霄视频日报 2026-12-01\n\n- 结论: 滚动版第二版(更新过)\n")
    got2 = LD._report_for_jev("2026-12-01")
    chk("latest.md 更新后用更新后的内容", "滚动版第二版" in got2, got2)
    with open(os.path.join(rep, "latest.md"), "w", encoding="utf-8") as f:
        f.write("# 📺 李大霄视频日报 2026-11-30\n\n- 结论: 隔夜的旧版\n")
    got3 = LD._report_for_jev("2026-12-01")
    chk("latest.md 隔夜(日期对不上)就退回按日期的文件",
        "按日期的旧版" in got3 and "隔夜的旧版" not in got3, got3)
    os.remove(os.path.join(rep, "latest.md"))
    chk("latest.md 不存在也退回按日期的文件", "按日期的旧版" in LD._report_for_jev("2026-12-01"))
    chk("两者都没有时给空串", LD._report_for_jev("2026-12-09") == "")
finally:
    LD.WORKDIR = _real_wd

print("\n④ 市场数据只抓一次 (模型信号抓到的给 jev 复用)")
LD._MARKET_CACHE = None
calls = {"n": 0}


class _FakeMG:
    @staticmethod
    def load_market():
        calls["n"] += 1
        return {"x": {"key": "x", "name": "X", "value": 1.0}}


_real_import = None
try:
    import lidaxiao.report.model_signal as _ms
    _real_load = _ms.load_market
    _ms.load_market = _FakeMG.load_market
    a = LD._market_for_jev()
    b = LD._market_for_jev()
    chk("第一次抓, 第二次用缓存", calls["n"] == 1, calls)
    chk("返回同一份数据", a is b and a.get("x", {}).get("value") == 1.0, a)
finally:
    try:
        _ms.load_market = _real_load
    except Exception:
        pass
    LD._MARKET_CACHE = None


print("\n⑤ 报告不再被 6k 截断 (结论/建议都在后半截)")
long_rep = "# 日报 2026-12-01\n\n" + ("- 视频《占位》一节正文。\n" * 1800) + "- 结论: 这是全篇最后一行, 必须进 state。"
st5 = J.build_state(long_rep, SIGNAL, MARKET)
chk("超长报告的字数(接近历史最大日报)", len(long_rep) > 23819, len(long_rep))
chk("长报告尾部没被裁掉", "这是全篇最后一行" in st5, len(st5))
chk("上限至少放得下历史最大日报(23819 字)", J.REPORT_LIMIT >= 30000, J.REPORT_LIMIT)
chk("报告段长度等于原报告(未超限时)", long_rep.strip()[:J.REPORT_LIMIT] in st5)

print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
