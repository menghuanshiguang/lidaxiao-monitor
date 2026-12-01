"""jev 质检单测 — 离线, 不联网。

钉住督查 2026-12-01 的三条:
1. noul 方向不能反: 超纲文本的 overreach 要高 → 必须被标成「可能超出原话」;
   只喂待评估文本、不带报告原话时 noul 会给出反直觉的高分, 所以 state 必须带报告
   (这条在实现里焊死, 这里校验 state 里两段都在)。
2. jev 不可用不影响主流程: 没 key、请求抛异常, 都只记 unavailable + 原因, 不抛出。
3. 归档内容与原始响应一致: 用原始响应文本的 sha256 钉住, 并确认 request 与实发一致。
另: 只标注不改写 —— 整个模块不碰信号正文。
"""
import hashlib
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lidaxiao.report import jev as J  # noqa: E402

OK = FAIL = 0


def chk(name, cond, info=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}\n     {info}")


REPORT = ("三大指数与黄金在3500点附近神奇汇合，呈现共振探底特征。"
          "李大霄认为恒生科技、黄金、上证三大标的前期在3500点附近会师探底。")
SIGNAL = "三大指数与黄金在3500点附近汇合，李大霄认为市场企稳概率在提升。"

#: 真实调用一次拿到的响应原样(2026-12-01, jev-latest), 用来钉结构与 sha256
RAW = json.dumps({
    "id": "decision_test0001", "model": "jev-latest",
    "answers": {
        "direction": {"type": "choice", "choice": "bull", "confidence": 0.98,
                      "probabilities": {"bull": 0.99, "bear": 0.0, "neutral": 0.01}},
        "overreach": {"type": "noul", "noul": 0.97},
        "risk": {"type": "noul", "noul": 0.9},
        "quality": {"type": "score", "score": 0.1, "confidence": 0.85,
                    "legend": {"0": {"label": "poor", "value": 0},
                               "1": {"label": "fair", "value": 1},
                               "2": {"label": "good", "value": 2}},
                    "probabilities": {"0": 0.91, "1": 0.08, "2": 0.01}},
    },
    "usage": {"input_tokens": 522, "output_tokens": 86, "cost": 0.0, "is_byok": False},
    "provider": "typesafe",
}, ensure_ascii=False)

print("① noul 方向不能反 + 阈值")
ann = J.annotate(json.loads(RAW))
chk("高 overreach 被标成可能超出原话",
    any("可能超出原话" in a for a in ann), ann)
chk("低 quality 被标成质量待查", any("质量待查" in a for a in ann), ann)
chk("risk=0.9 不标缺风险提示", not any("缺风险提示" in a for a in ann), ann)
low_over = {"answers": {"overreach": {"noul": 0.05}, "risk": {"noul": 0.9},
                        "quality": {"score": 2.0}}}
chk("低 overreach 不标", J.annotate(low_over) == [], J.annotate(low_over))
low_risk = {"answers": {"overreach": {"noul": 0.05}, "risk": {"noul": 0.1},
                        "quality": {"score": 2.0}}}
chk("低 risk 标缺风险提示", any("缺风险提示" in a for a in J.annotate(low_risk)))
cfg_t = {"jev": {"thresholds": {"overreach_high": 0.99, "risk_low": 0.5,
                                "quality_low": 1.0}}}
chk("阈值可被 config 覆盖",
    not any("可能超出原话" in a for a in J.annotate(json.loads(RAW), cfg_t)),
    J.annotate(json.loads(RAW), cfg_t))

print("\n② state 必须同时带报告原话与待评估正文")
st = J.build_state(REPORT, SIGNAL)
chk("含【报告原话】", "【报告原话】" in st and REPORT[:20] in st)
chk("含【待评估】", "【待评估】" in st and SIGNAL in st)

print("\n③ 归档与原始响应一致 (逐字节用 sha256 钉)")
sent = {}


def fake_post(body, key, timeout=60):
    sent["body"] = body
    sent["key"] = key
    return RAW, json.loads(RAW)


_real_post = J._post
J._post = fake_post
arc = J.evaluate(REPORT, SIGNAL, key="k-test")
J._post = _real_post
chk("status=ok", arc["status"] == "ok", arc["status"])
chk("response 与原响应逐字段相同", arc["response"] == json.loads(RAW))
chk("response_sha256 等于原始文本的 sha256",
    arc["response_sha256"] == hashlib.sha256(RAW.encode("utf-8")).hexdigest(),
    arc["response_sha256"])
chk("request 就是实发的那一份", arc["request"] == sent["body"])
chk("schema 带 q_v1", arc["schema"] == "q_v1")
chk("request 里四道题齐全",
    set(arc["request"]["questions"]) == {"direction", "overreach", "risk", "quality"})
chk("四道题都带 instructions",
    all("instructions" in q for q in arc["request"]["questions"].values()))
chk("noul 的 instructions 是陈述句(不含问号)",
    not any("？" in q["instructions"] or "?" in q["instructions"]
            for q in arc["request"]["questions"].values() if q["type"] == "noul"))
chk("注解已写入", any("可能超出原话" in a for a in arc["annotations"]), arc["annotations"])

print("\n④ jev 不可用不影响主流程")
arc_nokey = J.evaluate(REPORT, SIGNAL, key="")
chk("没有 key -> unavailable", arc_nokey["status"] == "unavailable")
chk("没有 key 记了原因", "key" in arc_nokey["error"], arc_nokey["error"])
chk("没有 key 不抛异常", isinstance(arc_nokey, dict))


def boom(body, key, timeout=60):
    raise RuntimeError("network down")


J._post = boom
arc_err = J.evaluate(REPORT, SIGNAL, key="k-test")
J._post = _real_post
chk("请求抛异常 -> unavailable 而不是崩溃", arc_err["status"] == "unavailable")
chk("异常原因被记下", "network down" in arc_err["error"], arc_err["error"])
chk("异常时 response 为空", arc_err["response"] is None)
chk("空正文 -> unavailable", J.evaluate(REPORT, "", key="k")["status"] == "unavailable")

print("\n⑤ 归档落盘: 只写 .jev.json, 不碰信号正文")
tmp = tempfile.mkdtemp()
J.WORKDIR = tmp
sd = os.path.join(tmp, "docs", "signal")
os.makedirs(sd)
sig_path = os.path.join(sd, "2026-11-27.md")
model_path = os.path.join(sd, "2026-11-27.model.md")
for path, body in ((sig_path, SIGNAL), (model_path, SIGNAL + "（模型）")):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
before = {p: hashlib.sha256(open(p, "rb").read()).hexdigest()
          for p in (sig_path, model_path)}

J._post = fake_post
arch2 = J.build_archive("2026-11-27", SIGNAL, SIGNAL + "（模型）", REPORT, key="k")
J._post = _real_post
out = J.write_archive("2026-11-27", arch2)
chk("归档文件名是 <date>.jev.json", os.path.basename(out) == "2026-11-27.jev.json", out)
after = {p: hashlib.sha256(open(p, "rb").read()).hexdigest()
         for p in (sig_path, model_path)}
chk("信号正文一个字节没变", before == after)
body = json.load(open(out, encoding="utf-8"))
chk("两份信号都评估了", set(body["targets"]) == {"signal", "model"}, list(body["targets"]))
chk("归档带 q_v1", body["schema"] == "q_v1")
chk("每份都带 request/response/sha256",
    all({"request", "response", "response_sha256"} <= set(t)
        for t in body["targets"].values()))

print(f"\n{OK} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)
