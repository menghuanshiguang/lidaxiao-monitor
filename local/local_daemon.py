#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地常驻定时: 程序内循环, 按计划运行 monitor.py (本地模式 Ollama qwen2.5:7b)

优先级: 本地 > 云端 Actions
- 本地在云端计划时间前 1 分钟运行 (默认 14:39 / 19:59)
- 本地真正开始运行时, 先写带时间戳的认领标志 LOCAL_DAEMON_CLAIMED_AT
- 云端看到该标志新鲜(<=30分钟) -> 跳过, 由本地处理
- 本地运行完会清掉认领标志; 若本地崩溃, 标志会在 30 分钟后自动过期, 云端照常接管
- 本地也检查云端今日报告/正在运行, 避免重复

黑框操作:
  R = 立即运行一次
  Q = 退出
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import requests

# 本文件在 local/ 下, 仓库根是父目录 (原为 dirname(abspath(__file__)), 直接搬会指到 local/)
WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
UTC = datetime.timezone.utc
REPO = "menghuanshiguang/lidaxiao-monitor"
WORKFLOW_PATH = ".github/workflows/monitor.yml"
DEFAULT_TIMES = ["14:39", "19:59"]   # 比云端 14:40 / 20:00 早 1 分钟
SLOT_GRACE_MINUTES = 60              # 错过 slot 后 60 分钟内仍补跑, 避免醒来晚几秒漏触发
LOG_PATH = os.path.join(WORKDIR, "data", "local_daemon.log")

try:
    import msvcrt
    HAS_MSVCRT = True
except ImportError:
    HAS_MSVCRT = False

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import ctypes
except ImportError:
    ctypes = None


def _disable_quickedit():
    """关闭控制台 QuickEdit, 防止鼠标点击选中文本后输出冻结(需按回车才恢复)"""
    if ctypes is None:
        return
    try:
        kernel32 = ctypes.windll.kernel32
        STD_INPUT_HANDLE = -10
        ENABLE_EXTENDED_FLAGS = 0x0080
        ENABLE_QUICK_EDIT_MODE = 0x0040
        handle = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
            kernel32.SetConsoleMode(handle, new_mode)
    except Exception:
        pass


def check_key():
    """读取控制台按键(小写); 无按键返回 None"""
    if not HAS_MSVCRT:
        return None
    try:
        if msvcrt.kbhit():
            return msvcrt.getwch().lower()
    except Exception:
        pass
    return None


def _mask(msg):
    """日志脱敏: 复用 lidaxiao.textutil.mask_secrets。
    `python local/local_daemon.py` 直跑时 sys.path[0] 是 local/, 仓库根不一定在里面,
    故惰性导入; 导入失败就用同一份正则兜底 —— 脱敏不能把守护进程搞崩。"""
    try:
        from lidaxiao.textutil import mask_secrets
        return mask_secrets(msg)
    except Exception:
        s = msg if isinstance(msg, str) else str(msg)
        s = re.sub(r"(oauth2:)[^@\s'\"`]+(@)", r"\1***\2", s)
        return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b",
                      "***", s)


def log(msg):
    line = f"[{datetime.datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')}] {_mask(msg)}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def parse_hhmm(s):
    h, m = s.split(":")
    return int(h), int(m)


def slot_times(now, times):
    return sorted(now.replace(hour=parse_hhmm(t)[0], minute=parse_hhmm(t)[1],
                              second=0, microsecond=0) for t in times)


def next_future_slot(now, times):
    """严格未来下一次运行时间(用于日志)"""
    for t in slot_times(now, times):
        if now < t:
            return t
    h, m = parse_hhmm(times[0])
    tomorrow = now + datetime.timedelta(days=1)
    return tomorrow.replace(hour=h, minute=m, second=0, microsecond=0)


def find_due_slot(now, times, last_run_slot):
    """找当前应触发的 slot: 时间已到且在宽限期内, 且不是已经跑过的 slot"""
    for t in slot_times(now, times):
        if last_run_slot and t <= last_run_slot:
            continue
        if t <= now <= t + datetime.timedelta(minutes=SLOT_GRACE_MINUTES):
            return t
    return None


def today_str():
    return datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d")


def set_local_claimed():
    """本地开始运行时写认领标志(带时间戳), 云端据此跳过; 重试3次, 失败返回 False"""
    ts = datetime.datetime.now(UTC).isoformat(timespec="seconds")
    cmd = ["gh", "variable", "set", "LOCAL_DAEMON_CLAIMED_AT", "--repo", REPO, "--body", ts]
    for attempt in range(1, 4):
        log(f"命令(第{attempt}次): {' '.join(cmd)}")
        try:
            r = subprocess.run(cmd, check=False, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
            log(f"返回码={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
            if r.returncode == 0:
                log(f"已认领本地运行: claimed_at={ts}")
                return True
            log(f"⚠️ 写入认领标志失败(第{attempt}次)")
        except Exception as e:
            log(f"⚠️ 写入认领标志异常(第{attempt}次): {e}")
        if attempt < 3:
            time.sleep(2)
    return False


def clear_local_claimed():
    """本地运行完/退出时删除认领标志 (变量删除比空值更稳)"""
    cmd = ["gh", "variable", "delete", "LOCAL_DAEMON_CLAIMED_AT", "--repo", REPO]
    log(f"命令: {' '.join(cmd)}")
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        log(f"返回码={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
        if r.returncode != 0:
            log("⚠️ 删除认领标志失败(可能不存在, 可忽略)")
        else:
            log("已清除本地认领标志")
    except Exception as e:
        log(f"⚠️ 删除认领标志异常: {e}")


def claim_is_fresh(max_age_minutes=30):
    """查询 GitHub 认领标志是否新鲜(本地是否在跑), 供云端判断"""
    cmd = ["gh", "variable", "get", "LOCAL_DAEMON_CLAIMED_AT", "--repo", REPO]
    log(f"命令: {' '.join(cmd)}")
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            log("查询认领标志: 不存在")
            return False
        val = r.stdout.strip()
        log(f"查询认领标志: {val!r}")
        if not val:
            return False
        t = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
        age = (datetime.datetime.now(UTC) - t).total_seconds() / 60
        log(f"认领标志年龄: {age:.1f} 分钟")
        return age <= max_age_minutes
    except Exception as e:
        log(f"⚠️ 查询认领标志异常: {e}")
        return False


def cloud_report_exists(today):
    url = f"https://raw.githubusercontent.com/{REPO}/main/docs/reports/{today}.md"
    log(f"检查云端报告: GET {url}")
    try:
        r = requests.get(url, timeout=15)
        log(f"  -> HTTP {r.status_code}, bytes={len(r.content)}")
        return r.status_code == 200
    except Exception as e:
        log(f"  -> 异常: {e}")
        return False


def cloud_run_in_progress(hours=3):
    api_url = f"https://api.github.com/repos/{REPO}/actions/runs"
    log(f"检查云端运行: GET {api_url}?per_page=20")
    try:
        r = requests.get(api_url, params={"per_page": 20}, timeout=15)
        log(f"  -> HTTP {r.status_code}")
        r.raise_for_status()
        data = r.json().get("workflow_runs", [])
        log(f"  -> 返回 workflow_runs 数量={len(data)}")
        cutoff = datetime.datetime.now(UTC) - datetime.timedelta(hours=hours)
        for run in data:
            log(f"  run id={run.get('id')} path={run.get('path')} status={run.get('status')} "
                f"conclusion={run.get('conclusion')} created={run.get('created_at')}")
        for run in data:
            if run.get("path") != WORKFLOW_PATH:
                continue
            status = run.get("status")
            created = run.get("created_at")
            if created and status in ("queued", "in_progress"):
                try:
                    created_dt = datetime.datetime.fromisoformat(created.replace("Z", "+00:00"))
                except Exception:
                    created_dt = None
                if created_dt and created_dt >= cutoff:
                    log("  -> 判定: 云端有进行中的匹配 run")
                    return True
        log("  -> 判定: 云端无进行中的匹配 run")
    except Exception as e:
        log(f"  -> 异常: {e}")
    return False


def run_monitor(args, local=True):
    cmd = [sys.executable, os.path.join(WORKDIR, "monitor.py")]
    if args.config:
        cmd += ["--config", args.config]
    if getattr(args, "force", False):
        cmd += ["--force"]
    env = dict(os.environ)
    if local:
        env["LIDAXIAO_LOCAL"] = "1"
        env.setdefault("OLLAMA_N_CPU_MOE", "40")
    env["PYTHONIOENCODING"] = "utf-8"
    log("执行: " + " ".join(cmd))
    try:
        r = subprocess.run(cmd, cwd=WORKDIR, env=env, check=False)
        log(f"  -> monitor 退出码={r.returncode}")
        # 必须把退出码交回去: 只 log 不返回的话, 云端入口拿不到失败,
        # monitor 崩了 job 照样是绿的(2026-11-26 run 45764668848 就是这样)。
        return r.returncode
    except Exception as e:
        log(f"❌ 本地 monitor 运行异常: {e}")
        return 1


def _ensure_git_user():
    subprocess.run(["git", "config", "user.name", "lidaxiao-monitor[bot]"],
                   cwd=WORKDIR, capture_output=True, timeout=15)
    subprocess.run(["git", "config", "user.email", "actions@users.noreply.github.com"],
                   cwd=WORKDIR, capture_output=True, timeout=15)


def _push_url():
    token = subprocess.run(["gh", "auth", "token"], capture_output=True,
                           text=True, timeout=30).stdout.strip()
    return f"https://oauth2:{token}@github.com/{REPO}.git" if token else f"https://github.com/{REPO}.git"


#: 章节/清单括号里的 id: B 站 `BV...`, 微博 `wb<id>` (与 lidaxiao.report.render.CHAPTER_ID 一致)。
#: 不认 wb 的话, 微博章节会被当成"非视频顶层节"搬到文末, 重跑还会因编号变化叠出第二份。
ITEM_ID = r"(?:BV|wb)\w+"
_SEC_RE = re.compile(r"^## 视频\d+:《(.+?)》\s*\(?(" + ITEM_ID + r")\)?\s*$", re.M)


def _digest_maps(text):
    """抽 今日摘要/视频清单: 标题->摘要行, bvid->清单行"""
    sums, lists = {}, {}
    in_sum = in_list = False
    for ln in text.splitlines():
        if ln.startswith("## 今日摘要"):
            in_sum, in_list = True, False
            continue
        if ln.startswith("## 视频清单"):
            in_sum, in_list = False, True
            continue
        if _SEC_RE.match(ln):
            in_sum = in_list = False
            continue
        if in_sum and ln.startswith("- 视频《"):
            m = re.match(r"^- 视频《(.+?)》", ln)
            if m:
                sums[m.group(1).strip()] = ln
        elif in_list and ln.startswith("- "):
            m = re.search(r"\((" + ITEM_ID + r")\)", ln)
            if m:
                lists[m.group(1)] = ln
    return sums, lists


def _sec_time(sec_text, *list_maps):
    """从章节头取 BV, 再从清单行里找 [HH:MM] 作为排序键"""
    m = _SEC_RE.search(sec_text)
    if not m:
        return "99:99"
    bvid = m.group(2)
    for lm in list_maps:
        ln = lm.get(bvid, "")
        mt = re.match(r"^-\s*\[(\d{2}:\d{2})\]", ln)
        if mt:
            return mt.group(1)
    return "99:99"


def _split_top(lines):
    """按顶层 `## ` 切块 -> (首个块之前的行, [[标题行, ...正文]...])"""
    head, blocks, cur = [], [], None
    for ln in lines:
        if ln.startswith("## "):
            if cur is not None:
                blocks.append(cur)
            cur = [ln]
        elif cur is None:
            head.append(ln)
        else:
            cur.append(ln)
    if cur is not None:
        blocks.append(cur)
    return head, blocks


def _join_top(blocks):
    """接回 _split_top 的块：已有尾部空行只补行终止符，否则补一个空行分隔。"""
    parts = []
    for block in blocks:
        if parts:
            last_line = parts[-1].rsplit("\n", 1)[-1]
            parts.append("\n\n" if last_line.strip() else "\n")
        parts.append(block)
    return "".join(parts)


_VIDEO_HEAD_RE = re.compile(r"^##\s*视频\d*[:：]")


def _merge_report(new_text, old_text):
    """合并两份日报。

    - 视频章节: 按 BV 取并集, 新报告的同 BV 章节覆盖旧的(旧报告里没重跑的也保留)
    - **非视频顶层节**(如 `## 李大霄动态` 及其收尾声明): 旧报告里有、新报告里没有的
      必须原样保住。早先只按 `## 视频N:` 保章节, 同一天重跑且动态 0 新增时, 已发布的
      动态节连同声明会被静默吃掉, 而 state 里这些 id 仍是「已见」, 当天补不回来。
    - 摘要 / 清单按合并后的章节顺序重建
    """
    if new_text == old_text:
        return old_text  # 没有增量，不重新渲染历史报告的排版
    # 真实日报的标题是 `## 视频1:《…》 (BV…)`(冒号后无空格), 这里两种写法都容忍
    sec_re = re.compile(r"^##\s*视频\d+\s*[:：]\s*《(.+?)》\s*\(?(" + ITEM_ID + r")\)?\s*$")
    _h, old_blocks = _split_top(old_text.splitlines())
    _h2, new_blocks = _split_top(new_text.splitlines())

    def key_of(block):
        m = sec_re.match(block[0])
        return m.group(2) if m else None

    old_video = {key_of(b): b for b in old_blocks if key_of(b)}
    new_video = {key_of(b): b for b in new_blocks if key_of(b)}
    if not old_video and not new_video:
        return new_text

    merged_map = dict(old_video)
    merged_map.update(new_video)          # 新报告的同 BV 章节覆盖旧的

    _olists = _digest_maps(old_text)[1]
    _nlists = _digest_maps(new_text)[1]
    merged_secs = sorted(("\n".join(b) for b in merged_map.values()),
                         key=lambda t: _sec_time(t, _nlists, _olists))

    # 非视频顶层节: 新报告的先放(它们已是最新), 旧报告里新报告没有的原样补回
    def other_blocks(blocks):
        out = {}
        for b in blocks:
            if _VIDEO_HEAD_RE.match(b[0]) or sec_re.match(b[0]):
                continue
            if b[0].startswith("## 今日摘要") or b[0].startswith("## 视频清单"):
                continue          # 这两节由下面按合并结果重建, 不能当普通节搬过去
            out.setdefault(b[0].strip(), b)
        return out

    new_other = other_blocks(new_blocks)
    old_other = other_blocks(old_blocks)
    # 动态节的同标题块不许「新覆盖旧」: 新报告只带本轮新抓的几条, 覆盖就把已发布
    # 的整段删了(2026-11-26 线上 13 条只剩 1 条, state 已记录, 当天补不回来)。
    # 按 `<!-- dynamic:id -->` 合并, 旧块字节不动 + 时间倒序。
    from lidaxiao.report.render import DYNAMIC_SECTION, merge_dynamic_sections
    others = []
    for k in new_other:
        b = new_other[k]
        if k == DYNAMIC_SECTION and k in old_other:
            merged = merge_dynamic_sections("\n".join(b[1:]),
                                            "\n".join(old_other[k][1:]))
            others.append(merged.splitlines())
        else:
            others.append(b)
    for k, b in old_other.items():
        if k not in new_other:
            others.append(b)
    if not others:
        # 新报告可能把非视频节放在了最后一个视频块里? 不会: _split_top 按 `## ` 切
        pass

    # 重建: 新报告的 header + 摘要/清单 + 合并后的章节 + 非视频顶层节
    new_lines = new_text.splitlines()
    sec_start = len(new_lines)
    for i, ln in enumerate(new_lines):
        if sec_re.match(ln):
            sec_start = i
            break
    title_part = []
    for ln in new_lines:
        if ln.startswith("## 今日摘要") or _SEC_RE.match(ln):
            break
        title_part.append(ln)

    body = _join_top(merged_secs)
    # 重新编号章节 (合并后序号可能重复)
    n_gen = (i for i in range(1, 100))
    body = re.sub(r"^## 视频\d+:", lambda m: f"## 视频{next(n_gen)}:", body, flags=re.M)

    old_sums, old_lists = _digest_maps(old_text)
    new_sums, new_lists = _digest_maps(new_text)
    sums = {**old_sums, **new_sums}
    lists = {**old_lists, **new_lists}
    order = _SEC_RE.findall(body)
    sum_lines = [sums[t.strip()] for t, _b in order if t.strip() in sums]
    list_lines = [lists[b] for _t, b in order if b in lists]
    header = "\n".join(title_part).rstrip()
    header += "\n\n## 今日摘要\n" + "\n".join(sum_lines)
    header += "\n\n## 视频清单\n" + "\n".join(list_lines)
    blocks = [header, body] + ["\n".join(blk) for blk in others]
    return _join_top(blocks).rstrip("\n") + "\n"


def _pull_rebase(push_url):
    """push 前合并远端; 冲突时用 -X ours 让本地版本优先 (本地优先)"""
    r = subprocess.run(
        ["git", "pull", "--no-rebase", "--no-edit", "-X", "ours", push_url, "main"],
        cwd=WORKDIR, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60)
    log(f"push 前合并: 返回码={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
    if r.returncode != 0:
        log("⚠️ 合并失败, 执行 merge --abort 恢复")
        subprocess.run(["git", "merge", "--abort"], cwd=WORKDIR,
                       capture_output=True, timeout=30)
        return False
    return True


PROTECTED_PATHS = ("docs/reports", "state")


def _snapshot_protected():
    """推送前备份本地生成的报告/状态文件, 合并后强制恢复成本地版本"""
    tmp = tempfile.mkdtemp(prefix="dsh_push_")
    for rel in PROTECTED_PATHS:
        src = os.path.join(WORKDIR, rel)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(tmp, rel))
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(os.path.join(tmp, rel)), exist_ok=True)
            shutil.copy2(src, os.path.join(tmp, rel))
    return tmp


def _restore_protected(tmp):
    """把 docs/reports 与 state 强制覆盖成本地版本, 并 git add"""
    for rel in PROTECTED_PATHS:
        src_root = os.path.join(tmp, rel)
        dst_root = os.path.join(WORKDIR, rel)
        if not os.path.exists(src_root):
            continue
        if os.path.isdir(src_root):
            for root, _, files in os.walk(src_root):
                rel_dir = os.path.relpath(root, src_root)
                dst_dir = os.path.join(dst_root, rel_dir) if rel_dir != "." else dst_root
                os.makedirs(dst_dir, exist_ok=True)
                for f in files:
                    shutil.copy2(os.path.join(root, f), os.path.join(dst_dir, f))
        elif os.path.isfile(src_root):
            os.makedirs(os.path.dirname(dst_root), exist_ok=True)
            shutil.copy2(src_root, dst_root)
        subprocess.run(["git", "add", "--", rel], cwd=WORKDIR,
                       capture_output=True, timeout=30)


PUSH_MAX_ATTEMPTS = 3      # 推送尝试次数上限(含首次), 云端正被别的 run 抢占时用得上
PUSH_BACKOFF_SECONDS = 2   # 退避基数: 2s / 4s / 8s


def _push_attempt(push_url, attempt):
    """一次完整的 合并远端 + 推送 尝试。成功返回 True, 失败返回 False 并写明原因。

    合并用 merge(-X ours) 而不是 rebase: 本机 git 是 libgit2 实现, 不支持 rebase,
    同一份代码在云端与本机都要能跑, 所以统一走合并; 报告/state 冲突仍由
    _restore_protected 强制回本地版本, 语义与 rebase 时取本地版本一致。
    """
    backup = _snapshot_protected()
    try:
        if not _pull_rebase(push_url):
            log(f"⚠️ 第 {attempt}/{PUSH_MAX_ATTEMPTS} 次推送准备失败: 合并远端失败")
            return False
        _restore_protected(backup)
        # 合并可能把报告/state 改坏(重复/丢章节), 强制恢复本地版本
        diff = subprocess.run(["git", "diff", "--cached", "--quiet", "--",
                               "docs/reports", "state"],
                              cwd=WORKDIR, capture_output=True, timeout=30)
        if diff.returncode != 0:
            unmerged = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"],
                                      cwd=WORKDIR, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=30)
            if unmerged.stdout.strip():
                log(f"⚠️ 仍有非报告/state 冲突未解决: {unmerged.stdout.strip()}, 中止推送")
                subprocess.run(["git", "merge", "--abort"], cwd=WORKDIR,
                               capture_output=True, timeout=30)
                return False
            in_merge = os.path.exists(os.path.join(WORKDIR, ".git", "MERGE_HEAD"))
            if in_merge:
                subprocess.run(["git", "commit", "--no-edit"], cwd=WORKDIR,
                               check=True, capture_output=True, timeout=30)
            else:
                subprocess.run(["git", "commit", "--amend", "--no-edit"], cwd=WORKDIR,
                               check=True, capture_output=True, timeout=30)
            log("✅ 已强制恢复本地报告/state 版本")
        r = subprocess.run(["git", "push", push_url, "main"],
                           cwd=WORKDIR, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        if r.returncode == 0:
            return True
        log(f"⚠️ 第 {attempt}/{PUSH_MAX_ATTEMPTS} 次 push 被拒: "
            f"rc={r.returncode} stderr={r.stderr.strip()[:300]!r}")
        return False
    except Exception as exc:                       # 不把异常抛给上层, 交给重试
        log(f"⚠️ 第 {attempt}/{PUSH_MAX_ATTEMPTS} 次推送异常: {type(exc).__name__}: {exc}")
        return False
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def _push():
    """提交后执行 merge+push; 报告/state 始终以本地版本为准。有界重试, 成功返回 True

    云端并发被拒(non-fast-forward)是正常现象: 另一个 run 抢先推了报告。
    这里重试时每次都会先合并远端, 所以第二次通常就能推上去; 上限 3 次, 不无限重试。
    """
    push_url = _push_url()
    for attempt in range(1, PUSH_MAX_ATTEMPTS + 1):
        if _push_attempt(push_url, attempt):
            if attempt > 1:
                log(f"✅ 推送成功 (第 {attempt} 次尝试)")
            return True
        if attempt < PUSH_MAX_ATTEMPTS:
            wait = PUSH_BACKOFF_SECONDS * (2 ** (attempt - 1))
            log(f"⚠️ 推送失败, {wait}s 后重试 ({attempt}/{PUSH_MAX_ATTEMPTS})")
            time.sleep(wait)
    log(f"❌ 推送连续 {PUSH_MAX_ATTEMPTS} 次失败，本地提交保留，未推送到远端")
    return False


def commit_state(args, tag="local"):
    """没有日报时也把 state 改动提交推送, 避免本地脏状态挡住下次 pull"""
    try:
        subprocess.run(["git", "add", "state"], cwd=WORKDIR, check=True,
                       capture_output=True, timeout=30)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("state 无变化, 跳过提交")
            return
        _ensure_git_user()
        subprocess.run(["git", "commit", "-m", f"chore: update state [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if _push():
            log("✅ state 已提交并推送")
    except Exception as e:
        log(f"⚠️ state 提交失败: {e}")


def publish_reports(args, tag="local") -> bool:
    """发布成功或无需发布返回 True；报告提交或推送失败返回 False，保留磁盘文件。

    跨源替换的删节落在这里, 因为这是报告唯一的写盘点: 线上真正发布的是
    `docs/reports/<date>.md`(合并的 old 侧), 只改本地 `reports/` 那份永远不生效;
    而删 old 侧又会被 `_merge_report`「旧有新无的节原样补回」搬回来。所以删除只在
    `merged` 上、写盘之前做一次(run 45939046960 证明前两处都不行)。
    """
    from lidaxiao.report import crossreplace
    from lidaxiao.textutil import read_text, sweep_temp_files, write_text

    reports_dir = os.path.join(WORKDIR, "reports")
    docs_dir = os.path.join(WORKDIR, "docs", "reports")
    handoff = crossreplace.load_handoff()      # 读即消费: 一份决定只用一次
    drops = handoff["drops"]
    if not os.path.isdir(reports_dir) and not drops:
        log("没有 reports/ 目录, 跳过发布")
        return True
    baseline = datetime.datetime.now(CN_TZ).date() - datetime.timedelta(days=2)
    # force 处理旧视频时报告按视频发布日命名(早于 baseline), 但本 run 刚写过 -> 也要发布
    mtime_cut = time.time() - 6 * 3600

    def is_recent(name):
        try:
            d = datetime.datetime.strptime(name[:10], "%Y-%m-%d").date()
        except ValueError:
            return False
        if d >= baseline:
            return True
        try:
            return os.path.getmtime(os.path.join(reports_dir, name)) >= mtime_cut
        except OSError:
            return False

    daily = sorted(f for f in os.listdir(reports_dir)
                   if f.endswith(".md") and re.match(r"^\d{4}-\d{2}-\d{2}\.md$", f) and is_recent(f)) \
        if os.path.isdir(reports_dir) else []
    # 待处理日期 = 本 run 新写的日报 ∪ 待删微博节所在的已发布报告。后者必不可少:
    # 云端 checkout 后 reports/ 是空的, 微博节只在 docs/reports 那份里。
    dates = {f[:-3] for f in daily}
    for pair in drops:
        d = pair.get("weibo_date") or ""
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d) and os.path.exists(
                os.path.join(docs_dir, d + ".md")):
            dates.add(d)
    if not dates:
        log("没有最近(昨天以来)日报文件, 跳过发布")
        return True

    os.makedirs(docs_dir, exist_ok=True)
    removed_total = 0
    for date in sorted(dates):
        f = date + ".md"
        src = os.path.join(reports_dir, f)
        dst = os.path.join(docs_dir, f)
        has_src, has_dst = os.path.exists(src), os.path.exists(dst)
        try:
            new_text = read_text(src) if has_src else ""
            old_text = read_text(dst) if has_dst else ""
            if has_src and has_dst:
                merged = _merge_report(new_text, old_text)
                log(f"报告已合并: {f}")
            elif has_dst:
                merged = old_text              # 本 run 没写这份, 只可能有待删的微博节
            else:
                merged = new_text
        except Exception as e:
            log(f"⚠️ 合并报告失败({f}), 回退为覆盖: {e}")
            if has_src:
                shutil.copy2(src, dst)
            continue
        if not merged.strip():
            continue
        out, removed = crossreplace.drop_from_text(merged, drops)
        removed_total += removed
        if out != old_text:
            write_text(dst, out)               # 无变化时连换行编码也不重写
    # 重建 latest.md / index.md: 必须在本轮删节之后, 否则 latest 还是删节前那份
    sweep_temp_files(docs_dir, min_age_seconds=0)   # 发布被序列化, 这里的 tmp 都是死进程留的
    index_daily = sorted(f for f in os.listdir(docs_dir)
                         if re.match(r"^\d{4}-\d{2}-\d{2}\.md$", f))
    if index_daily:
        shutil.copy2(os.path.join(docs_dir, index_daily[-1]),
                     os.path.join(docs_dir, "latest.md"))
    links = "\n".join(f"- [{f[:-3]}](./{f})" for f in index_daily)
    with open(os.path.join(docs_dir, "index.md"), "w", encoding="utf-8") as f:
        f.write("# 📺 李大霄视频日报索引\n\n" + links + "\n")

    log(f"跨源替换(微博节已删)={removed_total}")
    log(f"报告节: 追加={handoff['added']} 删除={removed_total} "
        f"净增={handoff['added'] - removed_total}")
    log("复制报告到 docs/reports 完成, 准备 git 提交推送")
    try:
        subprocess.run(["git", "add", "docs/reports", "state"], cwd=WORKDIR,
                       check=True, capture_output=True, timeout=30)
        # 云端 Actions 没有全局 git user, 统一设置(本地也无害)
        _ensure_git_user()
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("报告无变化, 跳过提交")
            return True
        subprocess.run(["git", "commit", "-m", f"docs: update reports [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if not _push():
            return False
    except Exception as e:
        log(f"⚠️ 报告发布失败: {e}")
        return False
    log("✅ 报告已提交并推送")
    # 建议单独提交；它自己的失败不改变已发布日报的结果。
    _publish_signal(args, daily, tag)
    # 模型信号再单独一份: 日报 + 可用市场指标 -> docs/signal/<date>.model.*
    _publish_model_signal(args, daily, tag)
    # 最后给两份信号各打一次分 (只标注, 不改写)
    _publish_jev(args, daily, tag)
    # 把模型预测并进 docs/signal/<date>.md 与 latest.md (人看的入口就这两个文件)
    _append_model_prediction(daily, tag)
    return True


#: 模型预测节的标题。重跑要能覆盖, 不能叠第二份。
REL_MIN_CONF = 0.30  # 预测置信度低于此值就不做方向比较

PREDICT_HEADING = "## 模型预测"


def _strip_section(text, heading):
    """删掉已有的一节(heading 起, 到下一个 `## ` 或文末), 重跑幂等靠它。"""
    lines = (text or "").splitlines()
    out, skipping = [], False
    for ln in lines:
        if ln.strip() == heading:
            skipping = True
            continue
        if skipping and ln.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def _advice_direction(text):
    """把建议的「结论: **看多** / 持有」归成 多/空/中。认不出返回空串。"""
    for ln in (text or "").splitlines():
        if not ln.startswith("- 结论:"):
            continue
        body = ln.split(":", 1)[1]
        if any(k in body for k in ("看空", "回避", "减仓", "清仓", "卖出", "偏空")):
            return "空"
        if any(k in body for k in ("看多", "持有", "加仓", "买入", "偏多")):
            return "多"
        if any(k in body for k in ("中性", "观望")):
            return "中"
    return ""


def _fmt_point(s):
    """点位行格式化: 大额元折算成亿, 长小数压到 2 位(市场数据是 float, 会带 3653.2212499999996 这种尾巴)。"""
    s = re.sub(r"(\d+(?:\.\d+)?)e\+?(\d+)",
               lambda mm: f"{float(mm.group(1)) * 10 ** int(mm.group(2)):.0f}", s)
    m = re.search(r"(\d+(?:\.\d+)?)\s*元", s)
    if m:
        try:
            v = float(m.group(1))
        except ValueError:
            v = 0.0
        if v >= 1e8:
            s = s.replace(m.group(0), f"{v / 1e8:.0f} 亿元")
        elif v >= 1e4:
            s = s.replace(m.group(0), f"{v / 1e4:.0f} 万元")
    return re.sub(r"(\d+\.\d{3,})", lambda mm: f"{float(mm.group(1)):.2f}", s)


def _prediction_payload(date, advice_text=""):
    """模型预测的正文 + 结构化数据。两边同源, 保证 md 与 latest.json 说的是同一件事。

    返回 (block_text, data)。data 会写进 docs/signal/latest.json 的 prediction 键。
    """
    import json as _json

    from lidaxiao.report.jev import PREDICTION_LABELS
    from lidaxiao.textutil import read_text

    sd = os.path.join(WORKDIR, "docs", "signal")
    model_md = read_text(os.path.join(sd, f"{date}.model.md"), "")
    try:
        arch = _json.loads(read_text(os.path.join(sd, f"{date}.jev.json"), "") or "{}")
    except Exception:
        arch = {}
    pred = arch.get("prediction") or {}
    ans = (pred.get("response") or {}).get("answers") or {}

    lines = [PREDICT_HEADING, ""]
    got = False
    pred_dir = ""
    labels = {}
    for key, label in (("prediction", "方向"), ("magnitude", "幅度")):
        v = ans.get(key) or {}
        choice = v.get("choice")
        if not choice:
            continue
        conf = v.get("confidence")
        s = f"- {label}: **{PREDICTION_LABELS.get(choice, choice)}**"
        if isinstance(conf, (int, float)):
            s += f"（置信度 {conf:.2f}）"
        lines.append(s)
        got = True
        labels[key] = {"choice": choice,
                       "label": PREDICTION_LABELS.get(choice, choice),
                       "confidence": conf if isinstance(conf, (int, float)) else None}
        if key == "prediction":
            pred_dir = {"up": "多", "down": "空", "flat": "中"}.get(choice, "")
    if not got:
        lines.append(f"- 状态: {pred.get('status') or 'unavailable'}"
                     f" —— {pred.get('error') or '本次没有拿到预测'}")

    concl = ""
    points = []
    in_points = False
    for ln in model_md.splitlines():
        if ln.startswith("## "):
            in_points = ln.strip().startswith("## 点位")
            continue
        if not ln.startswith("- "):
            continue
        body = ln[2:].strip()
        if in_points:
            points.append(_fmt_point(body.split("（")[0].strip()))
        elif body.startswith("结论:") and not concl:
            concl = body.split(":", 1)[1].strip()
    if concl:
        lines.append(f"- 模型信号结论: {concl}")
    if points:
        lines.append("- 关键点位: " + " ｜ ".join(points[:3]))

    adv = _advice_direction(advice_text)
    _ADV_LABEL = {"多": "看多", "空": "看空", "中": "中性"}
    # 两条线的口径本来就不同: 建议=对本人原话的归纳(长线立场, 可多日有效);
    # 预测=模型对**下一交易日**上证方向的判断。归档里把这层 scope 写清楚,
    # 免得读的人把"相反"当成真冲突。
    SCOPE = {"advice": "long_term_stance", "prediction": "next_trading_day"}
    conf = (labels.get("prediction") or {}).get("confidence")
    relation = {"advice_scope": SCOPE["advice"],
                "prediction_scope": SCOPE["prediction"],
                "confidence": conf}
    if adv and pred_dir:
        pred_label = {"多": "上涨", "空": "下跌", "中": "横盘"}[pred_dir]
        if isinstance(conf, (int, float)) and conf < REL_MIN_CONF:
            rel, rel_label = "weak", "置信度不足"
            lines.append(f"- 与上方操作建议: 预测置信度 {conf:.2f} 低于 {REL_MIN_CONF:.2f}, "
                         f"不作方向比较（建议 {_ADV_LABEL[adv]} / 预测 {pred_label}）")
        elif adv == pred_dir:
            rel, rel_label = "consistent", "方向一致"
            lines.append(f"- 与上方操作建议: 方向一致（建议 {_ADV_LABEL[adv]} / 预测 {pred_label}）")
        elif "中" in (adv, pred_dir):
            rel, rel_label = "neutral", "不构成冲突"
            lines.append(f"- 与上方操作建议: 不构成冲突（建议 {_ADV_LABEL[adv]} / 预测 {pred_label}，"
                         f"一方为中性）")
        else:
            rel, rel_label = "opposite", "方向相反"
            lines.append(f"- ⚠️ 与上方操作建议: **方向相反**（建议 {_ADV_LABEL[adv]} / "
                         f"预测 {pred_label}）—— 口径不同(建议=长线立场, 预测=下一交易日), "
                         f"并列展示, 不互相改写")
        relation.update({"type": rel, "label": rel_label,
                         "advice": _ADV_LABEL[adv], "prediction": pred_label})

    lines.append("- 口径: 操作建议=对本人当日原话的归纳(长线立场, 可多日有效); "
                 "模型预测=模型独立判断**下一交易日**上证方向; 两者时间尺度不同, 可以不一致")
    lines.append("")
    DISCLAIMER = "以上为模型对下一交易日的判断, 与操作建议并列展示, 不构成投资建议"
    lines.append(DISCLAIMER)

    status = pred.get("status") or ("ok" if got else "unavailable")
    data = {
        "date": date,
        "generated_at": datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M"),
        "source": "jev",
        "status": status,
        "error": pred.get("error") or "",
        "direction": labels.get("prediction"),
        "magnitude": labels.get("magnitude"),
        "model_signal_summary": concl,
        "points": points[:3],
        "advice_direction": _ADV_LABEL.get(adv, ""),
        "relation": relation,
        "disclaimer": DISCLAIMER,
    }
    return "\n".join(lines), data


def _model_prediction_block(date, advice_text=""):
    """只要正文的旧接口(用例与日志在用)。"""
    return _prediction_payload(date, advice_text)[0]


def _sync_prediction_json(sd, data):
    """把同一份预测写进 latest.json, 让 JSON 与 md 同步。幂等覆盖, 没有 json 就不造。"""
    from lidaxiao.textutil import read_text, write_text

    p = os.path.join(sd, "latest.json")
    raw = read_text(p, "")
    if not raw.strip():
        return False
    try:
        j = json.loads(raw)
    except Exception as e:
        log(f"⚠️ 模型预测: latest.json 解析失败 ({type(e).__name__}), 不改它")
        return False
    if not isinstance(j, dict):
        return False
    j["prediction"] = data
    write_text(p, json.dumps(j, ensure_ascii=False, indent=2) + "\n")
    return True


def _append_model_prediction(daily, tag="cloud"):
    """把模型预测写进 <date>.md 与 latest.md。异常一律吞掉, 不许弄红 run。"""
    try:
        from lidaxiao.textutil import read_text, write_text

        dates = sorted({f[:-3] for f in daily or []})
        if not dates:
            log("模型预测: 本 run 没有发布日报, 跳过")
            return
        date = dates[-1]
        sd = os.path.join(WORKDIR, "docs", "signal")
        advice = read_text(os.path.join(sd, f"{date}.md"), "")
        block, data = _prediction_payload(date, advice)
        touched = []
        for name in (f"{date}.md", "latest.md"):
            p = os.path.join(sd, name)
            text = read_text(p, "")
            if not text.strip():
                continue
            write_text(p, _strip_section(text, PREDICT_HEADING) + "\n\n" + block + "\n")
            touched.append(name)
        if not touched:
            log("模型预测: 两份信号文件都不存在, 跳过")
            return
        for ln in block.splitlines():
            if ln.startswith("- 方向:") or ln.startswith("- 幅度:") or ln.startswith("- 状态:"):
                log(f"🎯 模型预测{ln[1:]}")
        if _sync_prediction_json(sd, data):
            touched.append("latest.json")
            log("🎯 模型预测已同步 latest.json")
        subprocess.run(["git", "add", "docs/signal"], cwd=WORKDIR, check=True,
                       capture_output=True, timeout=30)
        _ensure_git_user()
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("模型预测无变化, 跳过提交")
            return
        subprocess.run(["git", "commit", "-m",
                        f"docs: update model prediction [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if _push():
            log(f"✅ 模型预测已并入 {', '.join(touched)} 并推送")
    except Exception as e:
        log(f"⚠️ 模型预测写入失败 (已忽略): {type(e).__name__}: {e}")


def _publish_signal(args, daily, tag="cloud"):
    """生成/发布当日操作建议 (docs/signal/)。异常一律吞掉: 不许影响日报, 也不许弄红 run。"""
    try:
        from lidaxiao.config import load_config, load_llm_key
        from lidaxiao.report import signal as sg
        from lidaxiao.textutil import read_text

        dates = sorted({f[:-3] for f in daily or []})
        if not dates:
            log("建议: 本 run 没有发布日报, 不生成")
            return
        date = dates[-1]
        text = read_text(os.path.join(WORKDIR, "docs", "reports", f"{date}.md"), "")
        if not text.strip():
            log(f"⚠️ 建议: 找不到已发布的 {date} 日报, 跳过生成")
            return
        sig, sections, dropped = sg.generate(
            date, text, cfg=load_config(getattr(args, "config", None)),
            api_key=load_llm_key(), prev=sg.load_prev())
        out = sg.write_signal(sig, sections)
        log(f"📌 建议: {date} {sig['stance']}/{sig['action']} 强度={sig['strength']} "
            f"状态={sig['status']} 引用={len(sig['citations'])} 丢弃={len(dropped)} -> {out}")
        subprocess.run(["git", "add", "docs/signal"], cwd=WORKDIR, check=True,
                       capture_output=True, timeout=30)
        _ensure_git_user()
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("建议无变化, 跳过提交")
            return
        subprocess.run(["git", "commit", "-m", f"docs: update signal [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if _push():
            log("✅ 建议已提交并推送")
    except Exception as e:
        log(f"⚠️ 建议生成/发布失败 (已忽略): {type(e).__name__}: {e}")


#: 本次 run 抓到的市场快照 (Rdata/market_sdk 的 usable 指标)。模型信号先跑并填,
#: jev 直接复用 —— 同一 run 里没必要抓两遍, 也保证两边看到的是同一份数。
_MARKET_CACHE = None


def _market_for_jev():
    """jev 要的市场快照: 优先用模型信号抓到的; 没有就自己抓一次(抓不到给空)。"""
    global _MARKET_CACHE
    if _MARKET_CACHE is not None:
        return _MARKET_CACHE
    try:
        from lidaxiao.report import model_signal as mg
        _MARKET_CACHE = mg.load_market() or {}
    except Exception as e:
        log(f"⚠️ jev: 市场数据不可用 ({type(e).__name__}: {e}), 只喂报告与信号")
        _MARKET_CACHE = {}
    return _MARKET_CACHE


def _publish_model_signal(args, daily, tag="cloud"):
    """生成/发布当日模型信号 (docs/signal/<date>.model.*)。异常一律吞掉。

    与 _publish_signal 并列、互不影响: 它挂了不改变日报与操作建议的结果。
    市场指标只取 usable=True 的; 一个可用的都没有就不生成 —— 没有依据的"模型信号"
    等于自己编市场判断。
    """
    try:
        from lidaxiao.config import load_config, load_llm_key
        from lidaxiao.report import model_signal as mg
        from lidaxiao.textutil import read_text

        dates = sorted({f[:-3] for f in daily or []})
        if not dates:
            log("模型信号: 本 run 没有发布日报, 不生成")
            return
        date = dates[-1]
        text = read_text(os.path.join(WORKDIR, "docs", "reports", f"{date}.md"), "")
        if not text.strip():
            log(f"⚠️ 模型信号: 找不到已发布的 {date} 日报, 跳过生成")
            return
        market = mg.load_market()
        if not market:
            log("模型信号: 没有可用的市场指标, 跳过生成")
            return
        global _MARKET_CACHE
        _MARKET_CACHE = market
        sig, dropped = mg.generate(
            date, text, market, cfg=load_config(getattr(args, "config", None)),
            api_key=load_llm_key())
        if sig is None:
            log("模型信号: 没有可生成的内容, 跳过")
            return
        out = mg.write_model_signal(sig)
        log(f"🧭 模型信号: {date} {sig['stance']}/{sig['action']} 强度={sig['strength']} "
            f"状态={sig['status']} 点位={len(sig['points'])} "
            f"指标={sig['coverage']['usable_indicators']} 丢弃={len(dropped)} -> {out}")
        subprocess.run(["git", "add", "docs/signal"], cwd=WORKDIR, check=True,
                       capture_output=True, timeout=30)
        _ensure_git_user()
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("模型信号无变化, 跳过提交")
            return
        subprocess.run(["git", "commit", "-m", f"docs: update model signal [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if _push():
            log("✅ 模型信号已提交并推送")
    except Exception as e:
        log(f"⚠️ 模型信号生成/发布失败 (已忽略): {type(e).__name__}: {e}")


def _report_for_jev(date):
    """当日报告正文: 优先滚动版 docs/reports/latest.md。

    报告一更新它立刻跟着变, 所以每次评估读到的都是最新那份; 但它也可能是隔夜的,
    头部日期对不上就退回按日期命名的文件, 免得把昨天的报告当成今天的喂给 jev。
    """
    from lidaxiao.textutil import read_text
    latest = read_text(os.path.join(WORKDIR, "docs", "reports", "latest.md"), "")
    if latest.strip() and date in latest[:400]:
        return latest
    return read_text(os.path.join(WORKDIR, "docs", "reports", f"{date}.md"), "")


def _publish_jev(args, daily, tag="cloud"):
    """对当天两份信号各评估一次 -> docs/signal/<date>.jev.json。异常一律吞掉。

    只标注不改写: 本函数不读写字号正文, 只写 .jev.json 一份归档。
    jev 不可用时照样写归档(status=unavailable + 原因), 因为"这次没评成"本身要留证。
    """
    try:
        from lidaxiao.config import load_config
        from lidaxiao.report import jev as J
        from lidaxiao.textutil import read_text

        # jev 模块的 WORKDIR 是导入时固定的: 不跟着 daemon 走就会读写真实仓库
        # (单测把 daemon 指向临时目录时, 它照样会去真仓库找 key 并往真目录写归档)。
        J.WORKDIR = WORKDIR
        cfg = load_config(getattr(args, "config", None))
        if not ((cfg.get("jev") or {}).get("enabled", True)):
            log("jev: config 里已关闭, 跳过")
            return
        # 没配 key 是部署状态, 不是质检结果: 每跑一次堆一份 unavailable 归档没有意义。
        # 有 key 但调用失败才归档 —— 那才是"这次没评成", 要留证。
        if not J.load_key(cfg):
            log("jev: 没有 key (JEV_TOKEN 或 .creds/jev_token), 跳过")
            return
        dates = sorted({f[:-3] for f in daily or []})
        if not dates:
            log("jev: 本 run 没有发布日报, 不评估")
            return
        date = dates[-1]
        # 喂当日最新一份报告: docs/reports/latest.md 是滚动版, 报告一更新它就跟着变。
        report = _report_for_jev(date)
        sig = read_text(os.path.join(WORKDIR, "docs", "signal", f"{date}.md"), "")
        model = read_text(os.path.join(WORKDIR, "docs", "signal", f"{date}.model.md"), "")
        if not report.strip() or not (sig.strip() or model.strip()):
            log("jev: 缺报告或信号正文, 跳过")
            return
        market = _market_for_jev()
        arch = J.build_archive(date, sig, model, report, cfg=cfg, market=market)
        path = J.write_archive(date, arch)
        log(f"🧪 jev 输入: 报告 {len(report)} 字 / 市场指标 {len(market)} 个 / "
            f"信号 {len(sig)}+{len(model)} 字")
        for name, t in arch["targets"].items():
            log(f"🧪 jev[{name}]: status={t['status']} 标注={t['annotations'] or '无'} "
                f"{('错误=' + t['error']) if t['error'] else ''}")
        subprocess.run(["git", "add", "docs/signal"], cwd=WORKDIR, check=True,
                       capture_output=True, timeout=30)
        _ensure_git_user()
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR,
                              capture_output=True, timeout=30)
        if diff.returncode == 0:
            log("jev 归档无变化, 跳过提交")
            return
        subprocess.run(["git", "commit", "-m", f"docs: update jev [{tag}] [skip ci]"],
                       cwd=WORKDIR, check=True, capture_output=True, timeout=30)
        if _push():
            log(f"✅ jev 归档已提交并推送 -> {path}")
    except Exception as e:
        log(f"⚠️ jev 评估/归档失败 (已忽略): {type(e).__name__}: {e}")


def sync_state_from_remote():
    """运行前同步远端状态(state/processed.txt, last_bvid.txt), 保证本地和云端一份"""
    try:
        # 丢弃上次残留的本地 state 改动(每次运行前本来就会 reset, 不需要保留)
        subprocess.run(["git", "checkout", "--", "state"], cwd=WORKDIR,
                       capture_output=True, timeout=30)
        r = subprocess.run(["git", "pull", "--ff-only"], cwd=WORKDIR, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=60)
        log(f"同步远端状态: 返回码={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
    except Exception as e:
        log(f"⚠️ 同步远端状态失败: {e}")


def reset_local_state():
    """运行前把 last_bvid 置为哨兵, 让 monitor 按'昨天以来+未处理'重新扫描, 避免被旧 last_bvid 卡住"""
    try:
        state_dir = os.path.join(WORKDIR, "state")
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "last_bvid.txt"), "w", encoding="utf-8") as f:
            f.write("BV0reset")
        log("已重置 last_bvid=BV0reset (重新扫描昨天以来未处理视频)")
    except Exception as e:
        log(f"⚠️ 重置 last_bvid 失败: {e}")


def get_ollama_model():
    try:
        with open(os.path.join(WORKDIR, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg.get("llm_ollama", {}).get("model", "batiai/qwen3.6-35b:iq3")
    except Exception:
        return "batiai/qwen3.6-35b:iq3"


def stop_ollama_model(model):
    """提交报告后停止 Ollama 模型, 释放显存/内存"""
    log(f"命令: ollama stop {model}")
    try:
        r = subprocess.run(["ollama", "stop", model], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        log(f"返回码={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
        if r.returncode != 0:
            log("⚠️ 停止 Ollama 模型失败")
        else:
            log("✅ 已停止 Ollama 模型, 释放内存")
    except Exception as e:
        log(f"⚠️ 停止 Ollama 模型异常: {e}")


def run_slot(args):
    today = today_str()
    now_date = datetime.datetime.now(CN_TZ).date()
    dates = [(now_date - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)]  # 前天,昨天,今天
    log(f"[slot] 开始检查 (baseline={dates[0]}, dates={dates})")
    exists = {d: cloud_report_exists(d) for d in dates}
    if all(exists.values()):
        log("✅ 云端已有前天/昨天/今天的报告, 本地跳过")
        return
    for d in dates:
        log(f"ℹ️ 云端{'已有' if exists[d] else '没有'} {d} 报告")
    if cloud_run_in_progress():
        log("☁️ 云端任务进行中, 本地跳过")
        return
    model = get_ollama_model()
    log(f"🚀 云端未处理, 本地开始运行 (Ollama {model})")
    if not set_local_claimed():
        log("❌ 告警: 认领标志重试3次(间隔2秒)仍全部失败, 放弃本次运行 (守护进程继续等待下个时段)")
        return False
    try:
        sync_state_from_remote()   # 先同步云端 state, 本地受制于云端
        reset_local_state()
        run_monitor(args)
        return publish_reports(args)
    finally:
        commit_state(args, "local")   # 没日报/异常时也提交 state, 避免脏状态挡下次 pull
        stop_ollama_model(model)   # 提交报告后停止大模型, 释放内存
        clear_local_claimed()


def main():
    ap = argparse.ArgumentParser(description="本地常驻定时 (程序内循环, 本地优先)")
    ap.add_argument("--once", action="store_true", help="立即执行一次后退出")
    ap.add_argument("--times", default=",".join(DEFAULT_TIMES),
                    help="运行时间(北京时间, 逗号分隔), 默认 14:39,19:59 (比云端早1分钟)")
    ap.add_argument("--grace-minutes", type=int, default=0,
                    help="兼容参数(已不再等待, 保留无效果)")
    ap.add_argument("--config", default=None, help="传给 monitor.py 的配置文件")
    args = ap.parse_args()

    _disable_quickedit()   # 防止控制台 QuickEdit 导致输出冻结

    times = [t.strip() for t in args.times.split(",") if t.strip()]
    log(f"本地常驻启动: 计划 {times} (北京时间), 云端仓库 {REPO} (黑框内按 R 立即运行 / Q 退出)")

    if args.once:
        run_slot(args)
        return 0

    last_logged_next = None
    last_run_slot = None
    try:
        while True:
            try:
                now = datetime.datetime.now(CN_TZ)
                due = find_due_slot(now, times, last_run_slot)
                if due is not None:
                    log(f"⏰ 到点触发: {due.strftime('%Y-%m-%d %H:%M:%S')}")
                    run_slot(args)
                    last_run_slot = due
                    last_logged_next = None
                    continue
                nxt = next_future_slot(now, times)
                if nxt != last_logged_next:
                    wait_min = (nxt - now).total_seconds() / 60.0
                    log(f"下一次运行: {nxt.strftime('%Y-%m-%d %H:%M:%S')} (等待 {wait_min:.1f} 分钟, 按 R 立即运行 / Q 退出)")
                    last_logged_next = nxt
                # 等待 30 秒, 期间可按键: R=立即运行, Q=退出
                for _ in range(30):
                    time.sleep(1)
                    key = check_key()
                    if key == "r":
                        log("🔄 手动触发立即运行")
                        run_slot(args)
                        # 手动运行覆盖了当前宽限期内的 slot, 记录避免随后自动重复跑
                        now_after = datetime.datetime.now(CN_TZ)
                        due_after = find_due_slot(now_after, times, last_run_slot)
                        if due_after is not None:
                            last_run_slot = due_after
                        last_logged_next = None
                        break
                    if key == "q":
                        log("🛑 手动退出")
                        raise KeyboardInterrupt
            except KeyboardInterrupt:
                raise
            except Exception as e:
                # 常驻化: 任何异常只记日志, 继续等待下一次触发, 不让进程退出
                log(f"❌ 守护循环异常(已忽略, 继续运行): {e}")
                time.sleep(30)
    except KeyboardInterrupt:
        log("收到退出信号")
    finally:
        clear_local_claimed()


if __name__ == "__main__":
    sys.exit(main())
