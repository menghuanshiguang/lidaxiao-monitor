# -*- coding: utf-8 -*-
"""掩码单测: 凭据不得进日志

覆盖三件事:
  1. mask_secrets 本身 (oauth2 口令 / 裸 GitHub token / 不误伤正常文本 / 幂等)
  2. 两个日志汇聚点 (lidaxiao.textutil.log, local.local_daemon.log) 真的会掩码
  3. 会被 raise 出 log 边界的字符串 (llm.call_llm 的 last_err) 在源头就掩码
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lidaxiao.textutil import mask_secrets
from lidaxiao import textutil

ok = fail = 0


def chk(name, cond, info=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}\n     {info}")


# 现场复刻: 克隆私有仓库用的 URL 带口令, git 失败时命令整条进异常
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
URL = f"https://oauth2:{TOKEN}@github.com/menghuanshiguang/lidaxiao-monitor.git"
LEAK_LINE = ("Command '['git', 'clone', '--depth', '1', '%s', '%s']' "
             "returned non-zero exit status 128.") % (URL, "_repo/deepseek-chat-cli")
MASKED = mask_secrets(LEAK_LINE)

# ---- 1. mask_secrets ----
chk("oauth2 口令被抹掉", TOKEN not in MASKED, MASKED)
chk("oauth2:***@ 结构保留", "oauth2:***@github.com" in MASKED, MASKED)
chk("域名与仓库路径保留",
    "github.com/menghuanshiguang/lidaxiao-monitor.git" in MASKED, MASKED)
chk("失败原因保留", "returned non-zero exit status 128" in MASKED, MASKED)
chk("星号不是把整行抹掉", len(MASKED) > 60 and MASKED.count("***") >= 1, MASKED)

chk("裸 ghp_ token 被抹掉", mask_secrets(f"token={TOKEN}") == "token=***")
for _pre in ("gho_", "ghu_", "ghs_", "ghr_"):
    _t = _pre + "B1c2D3e4F5g6H7i8J9k0L1m2N3o4P5q6R7s8"
    chk(f"裸 {_pre} token 被抹掉", _t not in mask_secrets(f"key {_t} end"))
_pat = "github_pat_" + "11ABCDEFG0abcdefghijklmnopqrstuvwxyz_0123456789ABCDEFGHIJKLMNOPQRSTUV"
chk("github_pat_ token 被抹掉", _pat not in mask_secrets(f"Authorization: {_pat}"))

chk("短 ghp_ 不误伤", mask_secrets("ghp_abc") == "ghp_abc")
_bare_url = "https://github.com/menghuanshiguang/lidaxiao-monitor.git"
chk("无口令 URL 原样", mask_secrets(_bare_url) == _bare_url)
_plain = "[2026-12-01 14:39:00] ✅ 抓到 12 条, 处理 8 条 (耗时 31.4s)"
chk("普通中文日志一字不改", mask_secrets(_plain) == _plain)
chk("幂等", mask_secrets(MASKED) == MASKED)
chk("None 安全", mask_secrets(None) == "None")
chk("空串安全", mask_secrets("") == "")

# 真异常对象直接塞进去 (调用点就是这么用的)
try:
    subprocess.run(["git", "clone", "--depth", "1", URL, "nope_never_exists"],
                   check=True, capture_output=True, cwd=tempfile.gettempdir())
    _exc = None                      # 没装 git 时可能抛别的; 下面兜底
except Exception as _e:              # noqa: BLE001
    _exc = _e
if _exc is None:
    chk("异常对象可直接传入 (跳过: 未复现)", True)
else:
    _m = mask_secrets(_exc)
    chk("异常对象里的 token 被抹掉", TOKEN not in _m, str(_m)[:200])

# ---- 2. 日志汇聚点 ----
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    textutil.log(f"⚠️ git clone 失败: {LEAK_LINE}")
_out = _buf.getvalue()
chk("textutil.log 出口掩码", TOKEN not in _out, _out[:300])
chk("textutil.log 保留时间戳与原因",
    "⚠️ git clone 失败" in _out and "exit status 128" in _out, _out[:300])

import local.local_daemon as LD            # noqa: E402

_tmpdir = tempfile.mkdtemp()
_old_log = LD.LOG_PATH
LD.LOG_PATH = os.path.join(_tmpdir, "daemon.log")
try:
    _buf = io.StringIO()
    with contextlib.redirect_stdout(_buf):
        LD.log(f"⚠️ 第 1/3 次推送异常: CalledProcessError: {LEAK_LINE}")
    _dout = _buf.getvalue()
    with open(LD.LOG_PATH, encoding="utf-8") as _f:
        _dfile = _f.read()
finally:
    LD.LOG_PATH = _old_log
chk("local_daemon.log 控制台掩码", TOKEN not in _dout, _dout[:300])
chk("local_daemon.log 落盘文件掩码", TOKEN not in _dfile, _dfile[:300])
chk("local_daemon._mask 与 mask_secrets 一致",
    LD._mask(LEAK_LINE) == mask_secrets(LEAK_LINE))

# ---- 3. 源头: 会被 raise 出去的字符串 ----
_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "lidaxiao", "analyze", "llm.py")
with open(_src, encoding="utf-8") as _f:
    _code = _f.read()
chk("llm.last_err 在源头已掩码",
    'last_err = f"{provider}: {mask_secrets(e)}"' in _code)
chk("textutil.log 调用了 mask_secrets",
    "mask_secrets(msg)" in open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "lidaxiao", "textutil.py"), encoding="utf-8").read())

# ---- 4. 落盘: 克隆体的 .git/config 不留口令 ----
# `git clone https://oauth2:<token>@...` 会把带 token 的 URL 写进 remote.origin.url,
# 这份配置跟着目录长期留在磁盘上, 之后任何 `git remote -v` / push 报错都会回显它。
# 网络 clone 无法在测试里跑 (也不该拿真 token 跑), 所以拆成两半:
#   (a) 用本地仓库克隆出一个真 clone, 手工把 origin 改回带口令的形态, 再让清理函数去修 —— 真文件、真 git
#   (b) 断言 _clone_dsc 的 token 分支确实调用了清理函数 —— 防的是"清理函数在、但没接上去"
from lidaxiao.analyze.llm import _scrub_clone_credentials

_gtmp = tempfile.mkdtemp(prefix="scrub_")


def _git(*args, cwd=None):
    return subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=120)


_src_repo = os.path.join(_gtmp, "src")
_clone = os.path.join(_gtmp, "dst")
_git("init", "-q", _src_repo)
with open(os.path.join(_src_repo, "README.md"), "w", encoding="utf-8") as _f:
    _f.write("x\n")
_git("-c", "user.name=t", "-c", "user.email=t@t", "add", "README.md", cwd=_src_repo)
_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=_src_repo)
_r = _git("clone", "-q", _src_repo, _clone)
chk("准备: 本地克隆成功", _r.returncode == 0, (_r.stderr or "")[:200])

_CLEAN = "https://github.com/menghuanshiguang/deepseek-chat-cli.git"
_POISON = _CLEAN.replace("https://", f"https://oauth2:{TOKEN}@")
_git("remote", "set-url", "origin", _POISON, cwd=_clone)
_cfg = os.path.join(_clone, ".git", "config")
with open(_cfg, encoding="utf-8") as _f:
    _before = _f.read()
chk("准备: 口令已写进 .git/config (复刻现场)", "oauth2:" in _before)

ret = _scrub_clone_credentials(_clone, _CLEAN)
with open(_cfg, encoding="utf-8") as _f:
    _after = _f.read()
chk("清理后 .git/config 不含 oauth2:", "oauth2:" not in _after, _after[:300])
chk("清理后 origin 是规范 URL", _CLEAN in _after, _after[:300])
chk("清理函数返回 True", ret is True)

chk("_clone_dsc 的 token 分支确实调用了清理",
    "_scrub_clone_credentials(dest, repo)" in _code,
    "llm.py 里没接上清理函数")
chk("清理函数定义在 clone 之前 (可调用)",
    _code.index("def _scrub_clone_credentials") < _code.index("def _clone_dsc"))

print(f"\n{ok} passed, {fail} failed")
raise SystemExit(1 if fail else 0)
