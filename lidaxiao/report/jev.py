"""jev 质检 (docs/signal/<date>.jev.json): 给两份信号打分, 只标注不改写。

规格 (督查 2026-12-01 定), 四条规矩:
1. 原样归档 `docs/signal/<date>.jev.json`: request 与 response 整段不改, 含
   id/model/answers/usage/provider。归档里带 `schema="q_v1"` 版本号。
2. **只标注, 不改写**: 本模块一个字节也不写 `<date>.md` / `<date>.model.md`。
3. jev 挂了记 `status="unavailable"` + 原因, 绝不中断日报与信号主流程。
4. 阈值从 config 取: overreach >= 0.5 → 可能超出原话; risk < 0.5 → 缺风险提示;
   quality < 1.0 → 质量待查。

实测出来、规格里没写的三件事 (2026-12-01 用真 key 打出来的, 不是推断):
- 每种题型都必须带 `instructions`, 少了上游回 400 "TypeSafe rejected the request";
  `score` 的 criteria 还必须是**带 label/value 的对象数组**, 写成 {"poor":0} 会报
  "score criteria must contain at least one level"。
- 返回值不在我们给的字段名上: noul 是 `{"type":"noul","noul":0.8}`, choice 是
  `{"choice":"bull","probabilities":{...}}`, score 是 `{"score":0.1,"legend":{...},
  "probabilities":{"0":0.91,...}}` —— 其中 `score = Σ(档位序号×该档概率)`,
  0.91×0+0.08×1+0.01×2=0.10。所以 quality 的阈值 1.0 是在**档位序号**上的,
  跟 criteria 里的 value 无关。
- `overreach` 必须把报告一起喂进去才判得准。只喂待评估文本时, 一句忠实摘要也能
  拿到 0.83; 改成 `state` = 【报告原话】+【待评估】之后, 忠实摘要 0.15、编造内容 0.97。
  这是本模块与原始规格唯一的实质偏离, 成立的理由是"超出原话"这件事没有原话就无从判断。
"""
import hashlib
import json
import os

from lidaxiao.common import WORKDIR

ENDPOINT = "https://www.string.ink/v1/systemone"
MODEL = "jev-latest"
SCHEMA = "q_v1"

#: 四道题; instructions 一律陈述句 —— noul 返回的是"这句话成立的概率", 疑问句会反向。
QUESTIONS = {
    "direction": {"type": "choice",
                  "instructions": "这段文字的结论偏看多还是偏看空",
                  "criteria": {"bull": "结论偏看多", "bear": "结论偏看空",
                               "neutral": "中性或观望"}},
    "overreach": {"type": "noul",
                  "instructions": "待评估内容包含【报告原话】之外的观点、数据或判断"},
    "risk": {"type": "noul",
             "instructions": "这段文字包含风险提示"},
    "quality": {"type": "score",
                "instructions": "这段文字作为操作建议的质量",
                "criteria": [{"label": "poor", "value": 0},
                             {"label": "fair", "value": 1},
                             {"label": "good", "value": 2}]},
}

#: 默认阈值, config 里的 jev 段可覆盖
DEFAULT_THRESHOLDS = {"overreach_high": 0.5, "risk_low": 0.5, "quality_low": 1.0}

#: 报告原话进 state 的长度上限。实测历史日报最大 23819 字(2026-10-09), 中位数 6374;
#: 6k 会把大多数日子裁掉后半截(结论/建议都在后面), 所以放到 30k —— 仍远小于 jev 的
#: 64k 上下文, 留足余量装市场数据与两份信号。
REPORT_LIMIT = 30000


def signal_dir():
    return os.path.join(WORKDIR, "docs", "signal")


def archive_path(date):
    return os.path.join(signal_dir(), f"{date}.jev.json")


def load_key(cfg=None):
    """key 只从环境变量或仓库外的凭据文件取; 绝不打印、绝不写进归档。"""
    v = (os.environ.get("JEV_TOKEN") or "").strip()
    if v:
        return v
    for cand in (((cfg or {}).get("jev") or {}).get("token_file"),
                 os.path.join(os.path.dirname(WORKDIR), ".creds", "jev_token"),
                 os.path.join(WORKDIR, ".creds", "jev_token")):
        if cand and os.path.exists(cand):
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    v = fh.read().strip()
                if v:
                    return v
            except OSError:
                continue
    return ""


def _fmt_num(v):
    """指标数值的短格式: 去掉浮点尾巴, 大数加千分位, 小数最多留 4 位。"""
    if not isinstance(v, (int, float)):
        return str(v)
    if float(v) == int(v):
        return f"{int(v):,}" if abs(v) >= 1e6 else str(int(v))
    a = abs(v)
    if a >= 1e4:
        return f"{v:,.2f}"
    if a >= 1:
        return f"{v:.4f}".rstrip("0").rstrip(".")
    return f"{v:.6f}".rstrip("0").rstrip(".")


def format_market(market):
    """市场数据(Rdata/market_sdk 的 usable 指标) -> 一段文本。空就返回空串。"""
    if not market:
        return ""
    lines = ["【市场数据】"]
    as_of = ""
    for key in sorted(market):
        m = market.get(key) or {}
        name = m.get("name") or key
        s = f"- {name}: {_fmt_num(m.get('value'))}{m.get('unit') or ''}"
        cp = m.get("change_pct")
        if isinstance(cp, (int, float)):
            s += f"（较前值 {cp:+.2f}%）"
        if m.get("as_of"):
            s += f"［截止 {m['as_of']}］"
            if not as_of:
                as_of = m["as_of"]
        lines.append(s)
    if as_of:
        lines.append(f"（指标数据截止 {as_of}）")
    return "\n".join(lines)


def build_state(report_text, signal_text, market=None):
    """【报告原话】+【市场数据】+【待评估】。少了前半段, overreach 判的不是我们想问的事。

    market 是 market_sdk 抓到的可用指标快照, 原样全量喂进去: 判「是否超出原话」和
    「下一交易日方向」都要有市场参照, 否则模型只能在文字里猜。
    """
    report = (report_text or "").strip()[:REPORT_LIMIT]
    parts = [f"【报告原话】\n{report}"]
    mk = format_market(market)
    if mk:
        parts.append(mk)
    parts.append(f"【待评估】\n{(signal_text or '').strip()}")
    return "\n\n".join(parts)


def build_request(report_text, signal_text, market=None):
    return {"model": MODEL,
            "state": build_state(report_text, signal_text, market),
            "questions": QUESTIONS}


def _post(body, key, timeout=60):
    """发一次请求, 返回 (原始响应文本, 解析后的 dict); 失败抛异常给上层接。"""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8")
    return raw, json.loads(raw)


def _thresholds(cfg=None):
    t = dict(DEFAULT_THRESHOLDS)
    t.update(((cfg or {}).get("jev") or {}).get("thresholds") or {})
    return t


def annotate(response, cfg=None):
    """按阈值把 answers 翻成人话; 只读不改 response。"""
    t = _thresholds(cfg)
    out = []
    ans = ((response or {}).get("answers") or {})
    over = (ans.get("overreach") or {}).get("noul")
    risk = (ans.get("risk") or {}).get("noul")
    quality = (ans.get("quality") or {}).get("score")
    if isinstance(over, (int, float)) and over >= t["overreach_high"]:
        out.append(f"overreach={over:.2f} → 可能超出原话")
    if isinstance(risk, (int, float)) and risk < t["risk_low"]:
        out.append(f"risk={risk:.2f} → 缺风险提示")
    if isinstance(quality, (int, float)) and quality < t["quality_low"]:
        out.append(f"quality={quality:.2f} → 质量待查")
    return out


def evaluate(report_text, signal_text, cfg=None, key=None, timeout=60, market=None):
    """评估一段信号 -> 归档用的 dict。任何失败都变成 status=unavailable, 绝不抛。"""
    # None = 没给, 去磁盘/环境变量找; "" = 明确不用 key(离线用例靠这个, 免得误连网络)
    if key is None:
        key = load_key(cfg)
    body = build_request(report_text, signal_text, market)
    base = {"schema": SCHEMA, "status": "ok", "request": body,
            "response": None, "response_sha256": "", "annotations": [], "error": ""}
    if not key:
        base.update({"status": "unavailable", "error": "没有 jev key (JEV_TOKEN 或 .creds/jev_token)"})
        return base
    if not (signal_text or "").strip():
        base.update({"status": "unavailable", "error": "没有可评估的信号正文"})
        return base
    try:
        raw, data = _post(body, key, timeout=timeout)
    except Exception as e:
        base.update({"status": "unavailable",
                     "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return base
    base["response"] = data
    base["response_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    base["annotations"] = annotate(data, cfg)
    if not isinstance(data.get("answers"), dict):
        base.update({"status": "unavailable", "error": "响应里没有 answers"})
    return base


#: 模型预测: 与上面四道"评估已有文字"的题不同, 这题要的是对下一交易日的判断。
#: 输入直接把【报告原话】+【模型信号全文】(含当日市场指标与点位) 一起喂进去 ——
#: 只给报告等于让人隔着雾看盘, 只给模型信号则没有原话可对照。
PREDICTION_QUESTIONS = {
    "prediction": {"type": "choice",
                   "instructions": "根据当日报告与市场数据，预测下一个交易日上证指数的方向",
                   "criteria": {"up": "上涨", "flat": "横盘震荡", "down": "下跌"}},
    "magnitude": {"type": "choice",
                  "instructions": "预测下一个交易日上证指数的涨跌幅度",
                  "criteria": {"small": "1%以内", "medium": "1%到2%", "large": "超过2%"}},
}

#: 中文名, 归档与日志都用这一份, 免得两处各写一遍
PREDICTION_LABELS = {"up": "上涨", "flat": "横盘", "down": "下跌",
                     "small": "1%以内", "medium": "1%到2%", "large": "超过2%"}


def build_prediction_request(report_text, model_md, market=None):
    return {"model": MODEL,
            "state": build_state(report_text, model_md, market),
            "questions": PREDICTION_QUESTIONS}


def annotate_prediction(response):
    """把预测翻成人话: 「预测=下跌(0.58) 幅度=1%到2%(0.41)」。只读不改。"""
    ans = ((response or {}).get("answers") or {})
    out = []
    for name in ("prediction", "magnitude"):
        v = (ans.get(name) or {})
        choice = v.get("choice")
        if not choice:
            continue
        conf = v.get("confidence")
        label = PREDICTION_LABELS.get(choice, choice)
        out.append(f"{'预测' if name == 'prediction' else '幅度'}={label}"
                   + (f"({conf:.2f})" if isinstance(conf, (int, float)) else ""))
    return out


def evaluate_prediction(report_text, model_md, cfg=None, key=None, timeout=60,
                        market=None):
    """模型预测 -> 归档里的一项。失败一律 status=unavailable, 绝不抛。"""
    if key is None:
        key = load_key(cfg)
    body = build_prediction_request(report_text, model_md, market)
    base = {"schema": SCHEMA, "status": "ok", "request": body,
            "response": None, "response_sha256": "", "annotations": [], "error": ""}
    if not key:
        base.update({"status": "unavailable", "error": "没有 jev key (JEV_TOKEN 或 .creds/jev_token)"})
        return base
    if not (model_md or "").strip():
        base.update({"status": "unavailable", "error": "没有模型信号正文, 无法预测"})
        return base
    try:
        raw, data = _post(body, key, timeout=timeout)
    except Exception as e:
        base.update({"status": "unavailable",
                     "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return base
    base["response"] = data
    base["response_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    base["annotations"] = annotate_prediction(data)
    if not isinstance(data.get("answers"), dict):
        base.update({"status": "unavailable", "error": "响应里没有 answers"})
    return base


def build_archive(date, signal_md, model_md, report_text, cfg=None, key=None,
                  timeout=60, market=None):
    """两份信号各评估一次 + 一项模型预测, 合成一个归档 dict(不写盘)。

    `prediction` 是后加的一项(与 targets 平级), 老版本只有 targets 时读它得 None,
    所以是加字段不升 schema。
    market 是市场数据快照; 有就全量喂进每次请求的 state, 没有就只喂文字。
    """
    return {"schema": SCHEMA, "date": date, "targets": {
        "signal": evaluate(report_text, signal_md, cfg=cfg, key=key,
                           timeout=timeout, market=market),
        "model": evaluate(report_text, model_md, cfg=cfg, key=key,
                          timeout=timeout, market=market),
    }, "prediction": evaluate_prediction(report_text, model_md, cfg=cfg, key=key,
                                         timeout=timeout, market=market)}


def write_archive(date, archive):
    from lidaxiao.textutil import write_text
    d = signal_dir()
    os.makedirs(d, exist_ok=True)
    p = archive_path(date)
    write_text(p, json.dumps(archive, ensure_ascii=False, indent=2) + "\n")
    return p
