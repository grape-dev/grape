"""任务级 env 文件通道（`GRAPE_TASK_ENV_FILE`）— dsh 父环境清洗的通用旁路（Issue #3424）。

背景（实证见 Issue #3424 §2/§6）：跑在 aishell-dsh 引擎上的任务，其 bash 工具由 dsh 框架
`@deepseek-ai/dsh-subprocess` 的 ``scrubbedParentEnv()`` 拉起——该函数删除父进程 env 中
名字匹配 ``/KEY|PASSWORD|SECRET|TOKEN/i``（以及所有 ``DSH_*``）的变量，再合并 spawn spec
的 explicit env。平台把任务级变量放进 agent 进程自身的父环境（``executor.py`` 的
``env.update(env_extra)``），对 dsh 而言属 ambient 层 → 名字命中即被抹成"不存在"：
``VOD_API_TOKEN`` 读空 → 技能整步跳过 → 流水线末节点自动结单
（#3347/#3385/#3386/#3387/#3390/#3394 被误结单）。

dsh 的清洗是刻意设置的安全边界（agent 可执行任意命令，父进程里带模型凭据时一句 ``env``
就能读走），**本模块不改它**（Issue §7 方向 A / 验收第 4 条）。解法是泛化既有的
``GRAPE_AUTH_FILE`` 会话凭据旁路（commit 0161d8289 / 9465a70fa / ab56495b6）：

- 下发侧：:func:`split_task_env` 把命中正则的键从 env 中分离，:func:`write_task_env_file`
  把它们写成 0600 文件，路径经 ``GRAPE_TASK_ENV_FILE``（不命中正则）下发；
- 读取侧：文件是 POSIX 可 source 的 ``export KEY='value'`` 行——技能 bash 侧
  ``. "$GRAPE_TASK_ENV_FILE"`` 即可合并；:func:`parse_env_lines` 提供与 shell 语义一致的
  Python/CLI 解析入口（grape CLI 的 ``config.py`` 属独立仓库，按同一协议落地）；
- 落盘位置：工位 cwd。bwrap 沙箱把 ``/tmp`` 挂成私有 tmpfs（``--tmpfs /tmp``），沙箱外写的
  ``/tmp`` 文件沙箱内不可见（9465a70fa 实证），cwd 被沙箱 rw-bind 必可见；
- 防污染：写 ``.git/info/exclude`` 通配忽略 ``.grape-task-*.env``，不动工作区跟踪文件；
- 生命周期：任务结束由 executor 的 ``_cleanup_session_auth_file`` 收口（本任务文件按
  显式路径删、崩溃残留按陈旧阈值兜底清扫）；
- 失败不阻断：任何一步异常只告警，值退回 env（dsh 仍会洗，但不改变既有降级语义）。

``GRAPE_SESSION_TOKEN`` 不进入本通道：它有专属的 ``GRAPE_AUTH_FILE`` 旁路（grape CLI
已优先读该文件），并入通用文件会让既有链路读空——验收第 3 条要求零回归。
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shlex
import subprocess

log = logging.getLogger(__name__)

# dsh 框架 @deepseek-ai/dsh-subprocess 的 SENSITIVE_ENV_PATTERN 原样复制。
# 刻意不"改良"这条正则：下发侧的判定必须与清洗侧逐字一致，否则出现
# "以为没命中 → 留在 env → 被洗掉"的静默丢值。
SENSITIVE_NAME_RE = re.compile(r"KEY|PASSWORD|SECRET|TOKEN", re.IGNORECASE)

# 下发路径的环境变量名（不命中上面的正则）
ENV_FILE_VAR = "GRAPE_TASK_ENV_FILE"

# 工位 cwd 下的文件名/通配：0600、任务结束清理、git 忽略三处共用同一口径
ENV_FILE_PREFIX = ".grape-task-"
ENV_FILE_SUFFIX = ".env"
ENV_FILE_GLOB = ENV_FILE_PREFIX + "*" + ENV_FILE_SUFFIX

# 文件权限：仅属主可读写（与既有 `.grape-sess-*.tok` 凭据文件同口径，不由本单新定）
_ENV_FILE_MODE = 0o600

# 随机后缀字节数（32bit 熵）：与既有 `*.tok` 的 `token_hex(4)` 同口径——同 cwd 下
# 并发任务撞名概率可忽略，另有 `O_EXCL` 兜底（撞名即重来，不会覆盖他人文件）。
_ENV_FILE_SUFFIX_BYTES = 4

# `git rev-parse --git-path info/exclude` 子进程超时（秒）：与 aishell_acp.prepare_env
# 既有的同一条调用口径一致；本地命令正常毫秒级返回，5s 只为卡死时不放大任务启动阻塞。
_GIT_PATH_TIMEOUT_SECONDS = 5

# 会命中 SENSITIVE_NAME_RE 但保有专属通道、必须留在 env 的变量名：
# GRAPE_SESSION_TOKEN → GRAPE_AUTH_FILE（aishell_acp.prepare_env 写 *.tok，CLI 优先读文件）
_KEEP_IN_ENV = frozenset({"GRAPE_SESSION_TOKEN"})

# POSIX 环境变量名（shell 里 `export` 不 SyntaxError 的前提）；
# 非法的键写进文件会让整行失效 → 连合法键一起读不出来，故直接不入文件。
_POSIX_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def is_sensitive_name(name: str) -> bool:
    """该变量名是否会被 dsh 的 ``scrubbedParentEnv()`` 删除。"""
    return bool(SENSITIVE_NAME_RE.search(str(name or "")))


def split_task_env(env: dict | None) -> tuple[dict, dict]:
    """把任务级 env 分成 ``(留在 env 的键值, 走文件通道的键值)``，不改入参。

    - 命中 :data:`SENSITIVE_NAME_RE` 且不在 :data:`_KEEP_IN_ENV` 的键 → 文件通道；
    - 其余（含空值）原样留在 env，保证非敏感任务变量的既有语义完全不变。
    """
    plain: dict = {}
    sensitive: dict = {}
    for key, value in (env or {}).items():
        # CS6-02：非 POSIX 名（含 `-` 等）的敏感键不进文件通道——render_env_lines 会
        # skip（无法 source），值既不进文件又已从 env 分离 = 静默丢失。留在 env
        # （dsh 仍可能清洗，但那是显式失败路径，非静默丢值）。
        if (is_sensitive_name(key) and str(key) not in _KEEP_IN_ENV
                and _POSIX_NAME_RE.match(str(key))):
            sensitive[str(key)] = "" if value is None else str(value)
        else:
            plain[key] = value
    return plain, sensitive


def render_env_lines(items: dict) -> str:
    """渲染成 POSIX 可 source 的 ``export KEY='value'`` 行（值经 ``shlex.quote``）。

    非法变量名（非 POSIX 标识符）不入文件——它们无法从 shell 读回，且会让相邻合法行
    一并解析失败；丢一个键比丢整份文件可控，故只告警。
    """
    lines: list[str] = []
    for key, value in (items or {}).items():
        if not _POSIX_NAME_RE.match(str(key)):
            log.warning("task_env_file: skip non-POSIX env name %r (cannot be sourced from shell)", key)
            continue
        lines.append("export %s=%s" % (key, shlex.quote("" if value is None else str(value))))
    return "\n".join(lines) + ("\n" if lines else "")


def parse_env_lines(text: str) -> dict:
    """解析 :func:`render_env_lines` 产出的文件内容（与 shell source 语义一致）。

    兼容 ``KEY='value'`` 与 ``export KEY='value'`` 两种写法；无法解析的行跳过不抛
    （文件可能被人工编辑/截断，读侧不允许因一行坏掉而整体失效）。

    Issue #3424 复审 CS1-14：``render_env_lines`` 用 ``shlex.quote`` 渲染，含换行/
    引号的值会写成跨多行的单引号串；读侧若逐行 ``splitlines`` 会把首行判成
    「No closing quotation」并整键丢弃（而 shell ``source`` 读得对）——即两侧协议
    不对称。这里按「引号未闭合则继续吞下一行」累积，闭合后再交给 ``shlex.split``，
    与 render 逐字节对得上。
    """
    result: dict = {}
    pending_key = None
    pending_value = ""
    for raw in (text or "").splitlines():
        if pending_key is not None:
            # 跨行引号串的续行：整行原样并入值（不当注释、不再拆 export）。
            pending_value += "\n" + raw
            try:
                parts = shlex.split(pending_value)
            except ValueError as exc:  # noqa: BLE001 - 未闭合就继续吞
                if "quotation" in str(exc).lower():
                    continue
                log.warning("task_env_file: unparsable line for key %s: %s", pending_key, exc)
                pending_key, pending_value = None, ""
                continue
            result[pending_key] = " ".join(parts)
            pending_key, pending_value = None, ""
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not _POSIX_NAME_RE.match(key):
            continue
        try:
            parts = shlex.split(value)
        except ValueError as exc:  # noqa: BLE001 - 单行坏掉不该让整份文件不可读
            if "quotation" in str(exc).lower():
                # 跨行引号串：本行未闭合，吞到闭合为止（render 侧的多行值形态）。
                pending_key, pending_value = key, value
                continue
            log.warning("task_env_file: unparsable line for key %s: %s", key, exc)
            continue
        result[key] = " ".join(parts)
    if pending_key is not None:
        # 文件被截断在引号内：该键无法确定，丢弃并留痕（不抛）。
        log.warning("task_env_file: unparsable trailing block for key %s (unclosed quote), dropped",
                    pending_key)
    return result


def _resolve_exclude_path(cwd: str) -> str:
    """取该 worktree 的 ``info/exclude`` 路径（linked worktree 也指向自己的 git-path）。

    用 ``git rev-parse --git-path info/exclude`` 而不是 ``--git-dir``：后者在 linked
    worktree 里返回主仓的 ``.git/worktrees/<wt>``，主仓 ``info/exclude`` 不作用于该
    worktree 的 status（QA 架构守护 C-2 实证）。失败返回空串，由调用方留痕。
    """
    try:
        proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-path", "info/exclude"],
                              capture_output=True, text=True, timeout=_GIT_PATH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - 无 git 的工位（纯目录任务）不是错误路径
        log.warning("task_env_file: git rev-parse failed for cwd=%s: %s", cwd, exc)
        return ""
    path = (proc.stdout or "").strip()
    if not path:
        log.warning("task_env_file: git-path info/exclude empty for cwd=%s (proc rc=%s)",
                    cwd, proc.returncode)
        return ""
    if not os.path.isabs(path):
        path = os.path.join(cwd, path)
    return path


def register_git_exclude(cwd: str, patterns) -> bool:
    """在 ``.git/info/exclude`` 追加缺失的通配模式（幂等：已存在不重复写）。

    任一步失败只告警返回 False——忽略模式没写上只会让文件出现在 ``git status``
    未跟踪列表里，由任务结束的清理兜底，不应阻断任务。
    """
    if not cwd:
        return False
    excl_path = _resolve_exclude_path(cwd)
    if not excl_path:
        return False
    try:
        os.makedirs(os.path.dirname(excl_path), exist_ok=True)
        existing: list[str] = []
        if os.path.isfile(excl_path):
            with open(excl_path, encoding="utf-8") as fh:
                existing = fh.read().splitlines()
        missing = [p for p in patterns if p and p not in existing]
        if not missing:
            return True
        with open(excl_path, "a", encoding="utf-8") as fh:
            fh.write("".join("\n%s\n" % p for p in missing))
        return True
    except Exception as exc:  # noqa: BLE001 - 忽略登记失败不得阻断任务，但必须留痕
        log.warning("task_env_file: failed to register .git/info/exclude for cwd=%s: %s",
                    cwd, exc)
        return False


def write_task_env_file(cwd: str, items: dict) -> "str | None":
    """把任务级敏感变量写成 0600 文件，返回路径；失败返回 None（调用方退 env 兜底）。

    - 落工位 cwd：bwrap 沙箱内可见（``/tmp`` 为私有 tmpfs）；
    - ``O_EXCL`` + 随机后缀：并发任务不会互相覆盖；
    - 0600：同目录其它用户不可读（与 ``*.tok`` 同口径）；
    - cwd 不可用时退 ``tempfile.mkstemp``：与既有 ``GRAPE_AUTH_FILE`` 降级路径一致
      （沙箱内可能不可见，但非沙箱场景仍可用）。
    """
    if not items:
        return None
    content = render_env_lines(items)
    if not content:
        return None
    try:
        if cwd:
            os.makedirs(cwd, exist_ok=True)   # acp 服务可能稍后建目录，先行建出
            path = os.path.join(cwd, "%s%s%s" % (ENV_FILE_PREFIX, secrets.token_hex(_ENV_FILE_SUFFIX_BYTES), ENV_FILE_SUFFIX))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _ENV_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            register_git_exclude(cwd, [ENV_FILE_GLOB])
            return path
        import tempfile
        # 回退目录与主路径同前缀（ENV_FILE_PREFIX）：清理侧只认 basename 前缀
        # （executor 按 ENV_FILE_PREFIX 判定、清扫按 ENV_FILE_GLOB glob），前缀分叉
        # 会让 /tmp 凭据文件永久残留（CS4-21）。tempfile 前缀须含目录安全字符，
        # ENV_FILE_PREFIX 以 "." 开头在 POSIX/Windows tempfile 下均合法。
        fd, path = tempfile.mkstemp(prefix=ENV_FILE_PREFIX, suffix=ENV_FILE_SUFFIX)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            # CS4-21：write 抛错也必须关 fd（否则回退路径每次写失败泄漏一个 fd）
            os.close(fd)
        os.chmod(path, _ENV_FILE_MODE)
        return path
    except Exception as exc:  # noqa: BLE001 - 写文件失败不阻断执行（退回 env 变量）
        log.warning("task_env_file: write failed (fallback to env): %s", exc)
        return None


def apply_task_env_channel(env: dict, cwd: str, items: dict) -> "str | None":
    """把 ``items`` 落盘并经 ``GRAPE_TASK_ENV_FILE``/``BASH_ENV`` 下发；返回文件路径。

    - ``GRAPE_TASK_ENV_FILE``：读取入口（不命中清洗正则），技能/CLI 显式合并用；
    - ``BASH_ENV``：bash 非交互启动时自动 source，技能无需改动即可读值；
      **仅在其未被占用时设置**——不覆盖引擎/用户的既有配置；
    - 写失败：值退回 env（dsh 会洗掉，但非 dsh 场景与既有 fallback 语义不变）。
    """
    if not items:
        return None
    path = write_task_env_file(cwd, items)
    if not path:
        env.update(items)
        return None
    env[ENV_FILE_VAR] = path
    if not (env.get("BASH_ENV") or "").strip():
        env["BASH_ENV"] = path
    return path