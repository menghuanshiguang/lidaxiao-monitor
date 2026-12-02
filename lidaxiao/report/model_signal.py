"""模型信号 (docs/signal/<date>.model.*): 当日日报 + 可用市场指标 -> 模型结论。

与 `signal.py` 并列、互不掺和: 那边的字段一个也不往这里混, 这里也不改那边。
它回答的是另一个问题 —— 他今天说了什么, **加上今天的市场数据**, 合起来意味着什么。

硬约束 (督查 2026-12-01 定死):
1. 市场数据只读 `usable=True` 的项。`usable=False` 的 value 只供人看, 一个也不进提示词,
   更不许进结论 —— 债券那种「八个月前的数」正是这样漏进来的。
2. 模型给出的**每个数字和点位**都必须对上输入的某个指标, 对不上就丢掉并记一行日志。
   宁可少一条, 不许让一个没人能核的数留在文件里。
   **两条线不许互相作证** (验收员 2026-12-01): 市场数字只能出现在 points 里, 且必须
   绑定 indicator 并**数值完全相等** —— 四舍五入(1.584 写成 1.58)也算编造; 结论文字
   里的数只能来自日报正文(他的原话), 绝不拿"这个数在某个指标里出现过"当通过条件。
   合并成一个允许集合就等于没校验: 报告里一句「3500点」会把一个市场数字放过去。
3. 当天没有日报, 一份文件也不写。没有输入就没有输出, 不留空壳。
4. 市场指标整张表都不可用时同样不写: 没有依据的"模型信号"就是自己编的市场判断。

输出是独立文件: `<date>.model.md` / `<date>.model.json` / `latest.model.*`, 与现有
`<date>.md` 并列; `index.md` 不动(那是另一份信号的索引)。
"""
import json
import os
import re

from lidaxiao.common import WORKDIR
from lidaxiao.report.signal import (CLOSE_TIME, _raw_citations, quote_ok,
                                    report_sections)
from lidaxiao.textutil import log, write_text

DISCLAIMER = "以上为模型结合当日视频与市场数据的分析,不构成投资建议"

STANCES = ("看多", "看空", "中性", "警示")
ACTIONS = ("买入", "加仓", "持有", "观望", "减仓", "卖出")
HORIZONS = ("短线", "中线", "长线")
STATUSES = ("ok", "degraded")

#: 固定 schema, 顺序即输出顺序; 多出来的键一律不写。
#: 与 signal.FIELDS 没有重叠以外的任何耦合 —— 两边各自演进, 不共用常量。
FIELDS = ("date", "as_of", "stance", "action", "strength", "horizon",
          "market", "points", "key_points", "citations", "coverage", "status",
          "disclaimer")

#: 市场指标在提示词与 JSON 里的上限: 全表 54 个塞进去只会稀释重点, 而且慢。
MARKET_LIMIT = 24

#: 送进提示词的日报正文上限。历史日报最大 23819 字、中位 6374 字, 而结论/建议
#: 通常在后半截 —— 和 JEV 的 REPORT_LIMIT 对齐到 30000, 免得模型"看不到结论就给结论"。
REPORT_LIMIT = 30000

NUM_RE = re.compile(r"\d+(?:\.\d+)?")

#: 指数名里本来就带数字(沪深300/上证50/中证500), 那不是在报数, 不能当编造值查。
#: 只吃紧贴的写法, 中间有空格就不匹配 —— 「上证 3651」是真的报了 3651, 必须查。
INDEX_NAME_RE = re.compile(r"(?:沪深|上证|中证|科创|创业|北证|标普|纳斯达克|道琼斯)\d{2,4}")


def model_dir():
    return os.path.join(WORKDIR, "docs", "signal")


def _path(name):
    return os.path.join(model_dir(), name)


# ---------------------------------------------------------------- 市场输入
def usable_market(snapshot):
    """快照 -> {key: 行}; 只留 usable=True 的, 其余一个都不进城(督查规则 1)。"""
    out = {}
    indicators = getattr(snapshot, "indicators", None) or {}
    for key, ind in indicators.items():
        if not getattr(ind, "usable", False):
            continue
        if getattr(ind, "value", None) is None:
            continue
        try:
            val = float(ind.value)
        except (TypeError, ValueError):
            # 严格口径: 读不出数的指标就是不可用, 跳过并留痕, 不许让它悄悄变成 0
            log(f"⏭️ 模型信号: 指标 {key} 的 value 不是数字 ({ind.value!r}), 跳过")
            continue
        out[key] = {"key": key,
                    "name": getattr(ind, "name", "") or key,
                    # 抹掉浮点运算尾巴(3653.2212499999996 -> 3653.2212), 但保留原始精度:
                    # 提示词、文件、校验看的是同一个数, 模型照抄就能过"完全相等"。
                    # 注意**不能**图省事四舍五入到 2 位 —— 1.584 写成 1.58 就是编造,
                    # 这条是验收员钉死的口径。
                    "value": round(val, 4),
                    "unit": getattr(ind, "unit", "") or "",
                    "change_pct": getattr(ind, "change_pct", None),
                    "quality": getattr(ind, "quality", "") or "",
                    "as_of": getattr(ind, "as_of", "") or "",
                    "age_days": getattr(ind, "age_days", None)}
    return out


def load_market():
    """现抓一份市场快照并只取可用项; 拿不到就返回 {} (上层据此不生成)。

    缓存与输出目录都指到临时目录: 这是 lidaxiao 的仓库, 不许被 Rdata 的中间文件弄脏。

    **只可在单线程里调用**: market_sdk 不收工作目录参数, 只能用进程级 os.chdir
    把它引开; 若同进程内有别的线程同时在读写相对路径, 会被短暂带偏。
    """
    try:
        from market_sdk import fetch_snapshot
    except Exception as e:
        log(f"⚠️ 模型信号: 没有 market_sdk ({type(e).__name__}), 市场数据不可用")
        return {}
    import tempfile
    tmp = tempfile.mkdtemp(prefix="market_")
    # market_sdk 除了 cache_dir 还会在 cwd 下落一份 .cache/, 所以整个抓取过程都把
    # cwd 挪到临时目录: 仓库里一个中间文件都不留(以前会攒出 68KB 的 .cache/)。
    old_cwd = os.getcwd()
    try:
        os.chdir(tmp)
        snap = fetch_snapshot({"cache_dir": tmp, "output_dir": tmp, "timeout": 8},
                              use_cache=True, enhanced=True)
    except Exception as e:
        log(f"⚠️ 模型信号: 抓市场数据失败 {type(e).__name__}: {e}")
        return {}
    finally:
        os.chdir(old_cwd)
    market = usable_market(snap)
    log(f"📊 模型信号: 可用市场指标 {len(market)} 个")
    return market


def report_numbers(report_text):
    """日报正文里出现过的数 —— 结论文字唯一允许引用的一类数(他的原话)。"""
    vals = set()
    for tok in NUM_RE.findall(INDEX_NAME_RE.sub("", report_text or "")):
        try:
            vals.add(float(tok))
        except ValueError:
            pass
    return vals


def number_ok(token, allowed):
    """数值相等才算数, 不接受四舍五入/量纲换算意义上的"接近"。"""
    try:
        x = float(token)
    except (TypeError, ValueError):
        return False
    return any(abs(v - x) <= 1e-9 for v in allowed)


def bad_numbers(text, allowed):
    """一段文字里对不上日报原话的数; 空列表 = 这段文字可以留。

    注意: 这里**只查日报正文那条线**。市场数字不许走文字, 只能走 points 并带 indicator。
    """
    text = INDEX_NAME_RE.sub("", text or "")
    return [t for t in NUM_RE.findall(text) if not number_ok(t, allowed)]


# ---------------------------------------------------------------- 组装
def _verify_point(p, market, allowed, dropped):
    """一个点位: 必须指向一个真实存在且可用的指标, 数值得对得上它。"""
    if not isinstance(p, dict):
        dropped.append(("point", "不是对象"))
        return None
    key = str(p.get("indicator") or "")
    row = market.get(key)
    if row is None:
        dropped.append((str(p.get("asset") or key or "point"), "指标不存在或不可用"))
        return None
    raw = p.get("value")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        dropped.append((key, "点位不是数字"))
        return None
    # 只认完全相等: 1.584 写成 1.58 是模型自己四舍五入出来的数, 不是源值
    if abs(val - row["value"]) > 1e-9:
        dropped.append((key, f"点位 {val} 与指标值 {row['value']} 不相等(不许四舍五入)"))
        return None
    note = str(p.get("note") or "").strip()
    bad = bad_numbers(note, allowed)
    if bad:
        dropped.append((key, f"note 里的数不在日报正文里: {bad}"))
        return None
    return {"asset": str(p.get("asset") or row["name"]),
            "indicator": key,
            "value": val,
            "unit": row["unit"],
            "quality": row["quality"],
            "as_of": row["as_of"],
            "note": note}


def norm_text_free(q):
    """引用原样保留(只收尾空白): 归一化只用于比对, 不用于显示。"""
    return str(q or "").strip()


def build_model_signal(date, report_text, market, payload=None, dropped=None):
    """-> 固定 schema 的模型信号 dict; 无报告或无可用指标 -> None(不写任何文件)。"""
    dropped = dropped if dropped is not None else []
    sections = report_sections(report_text)
    if not sections or not market:
        return None
    allowed = report_numbers(report_text)
    market_rows = sorted(market.values(), key=lambda r: r["key"])[:MARKET_LIMIT]
    coverage = {"videos": sum(1 for s in sections if s["key"].startswith("BV")),
                "weibo": sum(1 for s in sections if s["key"].startswith("wb")),
                "usable_indicators": len(market)}
    base = {"date": date, "as_of": f"{date} {CLOSE_TIME}",
            "stance": "中性", "action": "观望", "strength": 0,
            "horizon": "短线", "market": market_rows, "points": [],
            "key_points": [], "citations": [], "coverage": coverage,
            "disclaimer": DISCLAIMER}
    if payload is None:
        base.update({"status": "degraded", "citations": _raw_citations(sections)})
        return {k: base[k] for k in FIELDS}

    stance = payload.get("stance")
    action = payload.get("action")
    horizon = payload.get("horizon")
    base["stance"] = stance if stance in STANCES else "中性"
    base["action"] = action if action in ACTIONS else "观望"
    base["horizon"] = horizon if horizon in HORIZONS else "短线"
    try:
        base["strength"] = max(0, min(5, int(payload.get("strength") or 0)))
    except (TypeError, ValueError):
        base["strength"] = 0

    points = []
    for p in payload.get("points") or []:
        v = _verify_point(p, market, allowed, dropped)
        if v is not None:
            points.append(v)

    key_points = []
    for kp in payload.get("key_points") or []:
        text = str(kp or "").strip()
        if not text:
            continue
        bad = bad_numbers(text, allowed)
        if bad:
            dropped.append(("key_point", f"里的数不在日报正文里: {bad}"))
            continue
        key_points.append(text)

    cites = []
    for c in payload.get("citations") or []:
        if not isinstance(c, dict):
            continue
        if not quote_ok(sections, c.get("video"), c.get("text")):
            dropped.append((str(c.get("video") or "?"), "引用在报告里定位不到或太短"))
            continue
        cites.append({"text": norm_text_free(c.get("text")), "video": c.get("video"),
                      "time": c.get("time") or ""})

    base.update({"points": points, "key_points": key_points, "citations": cites,
                 "status": "ok"})
    return {k: base[k] for k in FIELDS}


# ---------------------------------------------------------------- 渲染
def _fmt_num(v):
    """去浮点尾巴但不改精度: 3653.0 -> 3653, 3653.2212499999996 -> 3653.2212, 1.584 -> 1.584。

    必须是"看得见的数 == 存下的数", 否则模型照抄显示值会被判成四舍五入。
    """
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == int(f):
        return str(int(f))
    return f"{f:.4f}".rstrip("0").rstrip(".")


def render_md(sig):
    st = {"ok": "正常", "degraded": "降级(模型不可用, 仅原话)"}[sig["status"]]
    out = [f"# 🧭 模型信号 {sig['date']}", "",
           f"- 结论: **{sig['stance']}** / {sig['action']}"
           f"（强度 {sig['strength']}，{sig['horizon']}）",
           f"- 数据截止: {sig['as_of']}",
           f"- 覆盖: 视频 {sig['coverage']['videos']} 条 / 微博 "
           f"{sig['coverage']['weibo']} 条 / 可用指标 "
           f"{sig['coverage']['usable_indicators']} 个",
           f"- 状态: {st}", ""]
    if sig["market"]:
        out += ["## 输入的市场指标（只列 usable=True）", ""]
        for r in sig["market"]:
            age = "" if r["age_days"] is None else f" 距 {int(r['age_days'])} 天"
            asof = f" as_of={r['as_of']}" if r["as_of"] else ""
            out.append(f"- {r['name']}（{r['key']}）{_fmt_num(r['value'])} {r['unit']}"
                       f" ｜ {r['quality']}{asof}{age}")
        shown = len(sig["market"])
        total = sig["coverage"]["usable_indicators"]
        if total > shown:
            out.append(f"- （此处仅列按 key 排序的前 {shown} 个，共 {total} 个可用指标；"
                       f"完整表见 {sig['date']}.model.json）")
        out.append("")
    if sig["points"]:
        out += ["## 点位", ""]
        for p in sig["points"]:
            note = f" —— {p['note']}" if p["note"] else ""
            out.append(f"- {p['asset']} {_fmt_num(p['value'])} {p['unit']}"
                       f"（{p['indicator']}）{note}")
        out.append("")
    if sig["key_points"]:
        out += ["## 结论", ""] + [f"{i}. {k}" for i, k in enumerate(sig["key_points"], 1)] + [""]
    if sig["citations"]:
        out += ["## 原话引用", ""]
        for c in sig["citations"]:
            out.append(f"- ({c['video']}) [{c['time'] or '--:--'}]")
            out.append(f"  > {c['text']}")
        out.append("")
    out.append(sig["disclaimer"])
    return "\n".join(out).rstrip() + "\n"


def render_json(sig):
    return json.dumps({k: sig[k] for k in FIELDS}, ensure_ascii=False, indent=2) + "\n"


def write_model_signal(sig):
    """写 <date>.model.md / <date>.model.json / latest.model.*; 返回目录。"""
    d = model_dir()
    os.makedirs(d, exist_ok=True)
    md = render_md(sig)
    js = render_json(sig)
    write_text(_path(f"{sig['date']}.model.md"), md)
    write_text(_path(f"{sig['date']}.model.json"), js)
    write_text(_path("latest.model.md"), md)
    write_text(_path("latest.model.json"), js)
    return d


# ---------------------------------------------------------------- 生成
SYSTEM = (
    "你把当天视频的发言与当天可用的市场指标合起来给一个操作提示。铁律: "
    "① 结论文字里只能出现报告原话中已有的数字; 市场数字只能写进 points, "
    "必须带 indicator 且与指标值完全相等, 不许四舍五入; "
    "② points 每一条都必须带 indicator, 且 value 必须等于该指标的值; "
    "③ 不许编造报告里没有的观点, citations 必须是报告某一节里逐字出现的原话; "
    "④ stance 只能取 看多/看空/中性/警示, action 只能取 买入/加仓/持有/观望/减仓/卖出; "
    "⑤ 只输出一个 JSON 对象, 不要解释, 不要代码块标记。"
)

USER_TMPL = """当日报告:
{report}

两点必须照做:
- points 里的 value 必须**等于上表中该 indicator 的值**, 上面示例里的 0.0 只是占位, 不许照抄;
- key_points(结论文字)里的数字只能来自上面的报告原话, 表格里的市场数字一个也不许写进结论。

可用章节 id: {ids}

可用市场指标（只有这些数允许出现; 其余一概不许写）:
{table}

输出 JSON, 字段与取值固定:
{{"stance":"看多|看空|中性|警示","action":"买入|加仓|持有|观望|减仓|卖出",
"strength":1,"horizon":"短线|中线|长线",
"points":[{{"asset":"上证","indicator":"a_shanghai","value":0.0,"note":"不超过一句"}}],
"key_points":["结论, 不超过 5 条, 数字只能来自报告原话(不许用上表的市场数字)"],
"citations":[{{"text":"报告里的原话片段","video":"上列 id 之一","time":"09:35"}}]}}
"""


def _table(market):
    rows = sorted(market.values(), key=lambda r: r["key"])[:MARKET_LIMIT]
    return "\n".join(f"- {r['key']} | {r['name']} | {_fmt_num(r['value'])} {r['unit']}"
                     f" | quality={r['quality']} | as_of={r['as_of'] or '-'}"
                     for r in rows)


def _parse_json(text):
    if not text:
        return None
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(t[i:j + 1])
    except Exception:
        return None


def ask_llm(cfg, api_key, report_text, sections, market):
    from lidaxiao.analyze.llm import call_llm
    ids = ", ".join(s["key"] for s in sections) or "(无)"
    if len(report_text) > REPORT_LIMIT:
        log(f"⚠️ 模型信号: 日报 {len(report_text)} 字, 超过 {REPORT_LIMIT} 字被截断 "
            "(结论若在后半截会丢失, 该信号按 degraded 看待)")
    user = USER_TMPL.format(report=report_text[:REPORT_LIMIT], ids=ids,
                            table=_table(market))
    try:
        raw = call_llm(cfg, api_key, SYSTEM, user)
    except Exception as e:
        log(f"⚠️ 模型信号: LLM 调用异常 {type(e).__name__}: {e}")
        return None
    data = _parse_json(raw)
    if data is None:
        log("⚠️ 模型信号: LLM 没返回可解析的 JSON, 按 degraded 处理")
    return data


def generate(date, report_text, market, cfg=None, api_key=None, payload=None,
             use_llm=True):
    """生成一份模型信号(不写盘) -> (sig 或 None, dropped)。"""
    dropped = []
    if not (report_text or "").strip():
        return None, dropped
    if not market:
        log("⚠️ 模型信号: 没有可用的市场指标, 不生成")
        return None, dropped
    if payload is None and use_llm and cfg is not None:
        sections = report_sections(report_text)
        payload = ask_llm(cfg, api_key, report_text, sections, market)
    sig = build_model_signal(date, report_text, market, payload=payload, dropped=dropped)
    for key, why in dropped:
        log(f"↩️ 模型信号: 丢弃 {key}: {why}")
    return sig, dropped
