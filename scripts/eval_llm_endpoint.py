"""用生产口径评测任意 OpenAI 兼容端点（Aoyuon-LLM / DeepSeek / 本地 llama-server）

评判标准不是 BLEU，而是**我们自己的 validate_report 能不能过**——这才是
"能不能顶掉云端 API"的量尺。

用法：
    # 对 Aoyuon-LLM（本机 llama-server）
    python tools/eval_llm_endpoint.py --base-url http://127.0.0.1:8090/v1 \
        --data /path/to/Aoyuon-LLM/data/sft/test.jsonl

    # 对云端 API 做同一把尺子的基线
    python tools/eval_llm_endpoint.py --base-url https://api.deepseek.com \
        --api-key $DEEPSEEK_API_KEY --model deepseek-flash --data ...
"""
import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lidaxiao.analyze.llm import validate_report      # noqa: E402
from lidaxiao.prompts import ANALYZE_SYSTEM           # noqa: E402


def chat(base_url, api_key, model, system, user, max_tokens, temperature=0.3, timeout=600):
    url = base_url.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
    })
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    dt = time.time() - t0
    choice = (d.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reason = msg.get("reasoning_content") or ""
    fin = choice.get("finish_reason", "?")
    # llama.cpp 会把 <think> 抽进 reasoning_content；若正文为空说明预算全被思考吃掉
    if not text.strip() and reason.strip():
        print(f"      (content 为空, reasoning={len(reason)} 字, finish={fin}, 改用 reasoning)")
        text = reason
    else:
        print(f"      (content={len(text)} 字, reasoning={len(reason)} 字, finish={fin})")
    return text, dt


def load_samples(path, limit=0):
    out = []
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            d = json.loads(ln)
            msgs = d.get("messages") or []
            sys_msg = next((m["content"] for m in msgs if m["role"] == "system"), ANALYZE_SYSTEM)
            user_msg = next((m["content"] for m in msgs if m["role"] == "user"), "")
            if user_msg:
                out.append({"id": d.get("id", ""), "system": sys_msg, "user": user_msg})
            if limit and len(out) >= limit:
                break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--api-key", default=os.environ.get("DEEPSEEK_API_KEY", ""))
    ap.add_argument("--model", default="aoyuon")
    ap.add_argument("--data", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-tokens", type=int, default=4500)
    a = ap.parse_args()

    samples = load_samples(a.data, a.limit)
    print(f"样本数={len(samples)} 端点={a.base_url} 模型={a.model}")

    ok, times, fails = 0, [], []
    for i, s in enumerate(samples, 1):
        try:
            text, dt = chat(a.base_url, a.api_key, a.model, s["system"], s["user"], a.max_tokens)
        except Exception as e:
            print(f"  [{i}] 请求失败: {type(e).__name__}: {e}")
            fails.append((s["id"], f"请求失败:{e}"))
            continue
        times.append(dt)
        ok_flag, miss = validate_report(text, reference=s["user"])
        if not ok_flag:
            reason = ", ".join(str(x) for x in miss) or "校验未通过"
            fails.append((s["id"], reason))
            print(f"  [{i}] ✗ {dt:.1f}s 缺: {reason}")
        else:
            ok += 1
            print(f"  [{i}] ✓ {dt:.1f}s {len(text)} 字")

    n = max(1, len(samples))
    print(f"\n通过 {ok}/{len(samples)} = {100*ok/n:.1f}%")
    if times:
        times.sort()
        print(f"耗时 p50={statistics.median(times):.1f}s p95={times[int(len(times)*0.95)-1]:.1f}s")
    if fails:
        from collections import Counter
        c = Counter(reason for _, reason in fails)
        print("失败原因 Top5:")
        for k, v in c.most_common(5):
            print(f"  {v:2d}× {k[:70]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
