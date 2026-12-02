# -*- coding: utf-8 -*-
"""模型预测节: 方向冲突标注、幂等覆盖、缺数据降级。纯函数, 不联网不推送。"""
import json
import os
import sys
import tempfile
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from local import local_daemon as LD  # noqa: E402

OK = 0
FAIL = 0


def chk(name, cond, extra=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}  {extra}")


DATE = "2026-12-01"
ORIG_WORKDIR = LD.WORKDIR


def write(p, s):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as fh:
        fh.write(s)


def env(advice="- 结论: **看多** / 持有（强度 1，长线）", pred="down",
        conf=0.44, status="ok"):
    d = tempfile.mkdtemp(prefix="mpred_")
    sd = os.path.join(d, "docs", "signal")
    body = advice + "\n\n以上为对李大霄本人在当日视频中原话的归纳,不构成投资建议\n"
    write(os.path.join(sd, f"{DATE}.md"), body)
    write(os.path.join(sd, "latest.md"), body)
    write(os.path.join(sd, f"{DATE}.model.md"),
          "- 结论: **警示** / 观望（强度 1，中线）\n"
          "- 数据截止: 2026-12-01 15:00\n"
          "- 上证 3880.00 点（+0.1%）\n"
          "- 沪深300 4500.00 点（-0.2%）\n")
    arch = {"schema": "q_v1", "date": DATE, "targets": {}, "prediction": {
        "status": status, "error": "" if status == "ok" else "上游 500",
        "response": ({"answers": {
            "prediction": {"choice": pred, "confidence": conf},
            "magnitude": {"choice": "small", "confidence": 0.50}}}
            if status == "ok" else None)}}
    write(os.path.join(sd, f"{DATE}.jev.json"), json.dumps(arch, ensure_ascii=False))
    # 建议快照的 JSON 版本(signal.write_signal 的真实形状), 预测要同步进这里
    write(os.path.join(sd, "latest.json"), json.dumps({
        "date": DATE, "as_of": "2026-12-01 15:00", "stance": "看多",
        "action": "持有", "strength": 1, "horizon": "长线", "assets": [],
        "levels": [], "key_points": [], "citations": [], "change": "",
        "coverage": {}, "status": "ok",
        "disclaimer": "以上为对李大霄本人在当日视频中原话的归纳,不构成投资建议",
    }, ensure_ascii=False, indent=2) + "\n")
    LD.WORKDIR = d
    return d


# ① 建议看多 / 预测下跌 -> 必须写明方向相反
env(pred="down")
_b = LD._model_prediction_block(DATE, open(os.path.join(
    LD.WORKDIR, "docs", "signal", f"{DATE}.md"), encoding="utf-8").read())
chk("方向相反时标注「方向相反」", "方向相反" in _b, _b)
chk("冲突行同时写出两边口径", "建议 看多" in _b and "预测 下跌" in _b, _b)
chk("冲突不改写建议本身", "看多 / 持有" not in _b)

# ② 建议看空 / 预测下跌 -> 一致
env(advice="- 结论: **看空** / 回避（强度 2）", pred="down")
_b = LD._model_prediction_block(DATE, open(os.path.join(
    LD.WORKDIR, "docs", "signal", f"{DATE}.md"), encoding="utf-8").read())
chk("同向时写「方向一致」", "方向一致" in _b and "方向相反" not in _b, _b)

# ③ 一方中性 -> 不构成冲突
env(advice="- 结论: **中性** / 观望（强度 1）", pred="down")
_b = LD._model_prediction_block(DATE, open(os.path.join(
    LD.WORKDIR, "docs", "signal", f"{DATE}.md"), encoding="utf-8").read())
chk("一方中性时不算冲突", "不构成冲突" in _b and "方向相反" not in _b, _b)

# ④ 建议里认不出方向 -> 不写比较行
env(advice="- 结论: 本日无明确判断")
_b = LD._model_prediction_block(DATE, "")
chk("认不出建议方向就不写比较行", "与上方操作建议" not in _b, _b)

# ⑤ 预测失败 -> 状态行, 不编方向
env(status="unavailable")
_b = LD._model_prediction_block(DATE, "- 结论: **看多** / 持有（强度 1）")
chk("预测不可用时给状态行", "- 状态: unavailable" in _b and "上游 500" in _b, _b)
chk("预测不可用时不写方向行", "- 方向:" not in _b, _b)

# ⑥ 幂等: 同一节反复写只能留一份
env(pred="down")
_p = os.path.join(LD.WORKDIR, "docs", "signal", f"{DATE}.md")
_blk = LD._model_prediction_block(DATE, "- 结论: **看多** / 持有（强度 1）")
_base = open(_p, encoding="utf-8").read()
_one = _base + "\n\n" + _blk + "\n"
_two = LD._strip_section(_one, LD.PREDICT_HEADING) + "\n\n" + _blk + "\n"
_three = LD._strip_section(_two, LD.PREDICT_HEADING) + "\n\n" + _blk + "\n"
chk("写一次有一个标题", _one.count(LD.PREDICT_HEADING) == 1)
chk("剥掉旧节后标题清零", LD._strip_section(_one, LD.PREDICT_HEADING).count(
    LD.PREDICT_HEADING) == 0)
chk("写三次仍然只有一个标题", _three.count(LD.PREDICT_HEADING) == 1,
    _three.count(LD.PREDICT_HEADING))
chk("剥节保留建议正文", "看多" in _three and "持有" in _three, _three[:60])

# ⑦ 落盘集成: 两份文件都带该节, 结尾口径不变
PUSHED = []


class _R:
    returncode = 1


LD.subprocess = types.SimpleNamespace(run=lambda *a, **k: _R())
LD._ensure_git_user = lambda: None
LD._push = lambda: (PUSHED.append(1), True)[1]
env(pred="up", advice="- 结论: **看空** / 回避（强度 3）")
LD._append_model_prediction([f"{DATE}.md"], tag="test")
_a = open(os.path.join(LD.WORKDIR, "docs", "signal", f"{DATE}.md"), encoding="utf-8").read()
_c = open(os.path.join(LD.WORKDIR, "docs", "signal", "latest.md"), encoding="utf-8").read()
chk("两份文件内容一致", _a == _c, (len(_a), len(_c)))
chk("都带模型预测节", LD.PREDICT_HEADING in _a and LD.PREDICT_HEADING in _c)
chk("节在文件末尾且收尾正确", _a.rstrip().endswith("不构成投资建议"), _a[-80:])
chk("推送了一次", len(PUSHED) == 1, PUSHED)
LD._append_model_prediction([f"{DATE}.md"], tag="test")
_a2 = open(os.path.join(LD.WORKDIR, "docs", "signal", f"{DATE}.md"), encoding="utf-8").read()
chk("再跑一次不叠第二份", _a2.count(LD.PREDICT_HEADING) == 1, _a2.count(LD.PREDICT_HEADING))

# ⑧ 没有日报 -> 什么都不做
env()
_n_before = len(PUSHED)
LD._append_model_prediction([], tag="test")
chk("没有日报时不写不推", len(PUSHED) == _n_before, PUSHED)

# ⑨ latest.json 同步: 同一份预测要进 JSON, 且不动建议本身的字段
env(pred="up", advice="- 结论: **看空** / 回避（强度 3）")
LD._append_model_prediction([f"{DATE}.md"], tag="test")
_jp = os.path.join(LD.WORKDIR, "docs", "signal", "latest.json")
_j = json.load(open(_jp, encoding="utf-8"))
_pd = _j.get("prediction") or {}
chk("latest.json 里出现 prediction", isinstance(_pd, dict) and bool(_pd), list(_j))
chk("prediction 方向与档案一致", (_pd.get("direction") or {}).get("choice") == "up", _pd)
chk("prediction 带幅度", (_pd.get("magnitude") or {}).get("choice") == "small", _pd)
chk("prediction 关系标注为方向相反", (_pd.get("relation") or {}).get("type") == "opposite",
    _pd.get("relation"))
chk("prediction 记来源与日期", _pd.get("source") == "jev" and _pd.get("date") == DATE, _pd)
chk("prediction 带口径声明", "不构成投资建议" in (_pd.get("disclaimer") or ""), _pd)
chk("建议本身字段没被破坏",
    _j.get("date") == DATE and _j.get("stance") == "看多" and _j.get("action") == "持有", _j)
_md = open(os.path.join(LD.WORKDIR, "docs", "signal", "latest.md"), encoding="utf-8").read()
chk("md 与 json 方向一致", "上涨" in _md and _pd["direction"]["label"] == "上涨", _md[-300:])

# ⑩ 幂等 + 缺文件: 再跑一次 prediction 不重复; latest.json 不存在也不许炸
LD._append_model_prediction([f"{DATE}.md"], tag="test")
_j2 = json.load(open(_jp, encoding="utf-8"))
chk("再跑一次 prediction 仍是一份",
    isinstance(_j2.get("prediction"), dict)
    and (_j2["prediction"].get("direction") or {}).get("choice") == "up", _j2.get("prediction"))
chk("再跑一次建议字段仍在", _j2.get("stance") == "看多", _j2)
env(pred="down")
LD._sync_prediction_json(os.path.join(LD.WORKDIR, "docs", "signal"), {})
os.remove(os.path.join(LD.WORKDIR, "docs", "signal", "latest.json"))
_n = len(PUSHED)
LD._append_model_prediction([f"{DATE}.md"], tag="test")
chk("latest.json 缺失时照常写 md 且不崩", len(PUSHED) == _n + 1
    and os.path.exists(os.path.join(LD.WORKDIR, "docs", "signal", "latest.md")), PUSHED)
chk("latest.json 缺失时不会凭空造一个",
    not os.path.exists(os.path.join(LD.WORKDIR, "docs", "signal", "latest.json")))

LD.WORKDIR = ORIG_WORKDIR
# ⑪ 归档层: relation 必须带 scope, 低置信度不做方向比较(issue #3 最后一条)
env(pred="down", conf=0.44, advice="- 结论: **看多** / 持有（强度 1）")
_b, _d = LD._prediction_payload(DATE, "- 结论: **看多** / 持有（强度 1）")
chk("relation 标了建议的 scope", (_d["relation"] or {}).get("advice_scope") == "long_term_stance", _d)
chk("relation 标了预测的 scope",
    (_d["relation"] or {}).get("prediction_scope") == "next_trading_day", _d)
chk("置信度够时仍判方向相反", (_d["relation"] or {}).get("type") == "opposite", _d["relation"])

env(pred="down", conf=0.05, advice="- 结论: **看多** / 持有（强度 1）")
_b, _d = LD._prediction_payload(DATE, "- 结论: **看多** / 持有（强度 1）")
chk("置信度不足时改判 weak", (_d["relation"] or {}).get("type") == "weak", _d["relation"])
chk("正文写明不作方向比较", "不作方向比较" in _b and "方向相反" not in _b, _b)
chk("正文写出置信度数值", "0.05" in _b, _b)
chk("口径行写了时间尺度不同", "下一交易日" in _b and "长线立场" in _b, _b)

print(f"\n{OK} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)
