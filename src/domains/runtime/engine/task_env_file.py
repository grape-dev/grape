from __future__ import annotations

import logging
import os
import re
import secrets
import shlex
import subprocess

log = logging.getLogger(__name__)

SENSITIVE_NAME_RE = re.compile(r"KEY|PASSWORD|SECRET|TOKEN", re.IGNORECASE)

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
    return bool(SENSITIVE_NAME_RE.search(str(name or "")))


def split_task_env(env: dict | None) -> tuple[dict, dict]:
    plain: dict = {}
    sensitive: dict = {}
    for key, value in (env or {}).items():
        if (is_sensitive_name(key) and str(key) not in _KEEP_IN_ENV
                and _POSIX_NAME_RE.match(str(key))):
            sensitive[str(key)] = "" if value is None else str(value)
        else:
            plain[key] = value
    return plain, sensitive


def render_env_lines(items: dict) -> str:
    lines: list[str] = []
    for key, value in (items or {}).items():
        if not _POSIX_NAME_RE.match(str(key)):
            log.warning("task_env_file: skip non-POSIX env name %r (cannot be sourced from shell)", key)
            continue
        lines.append("export %s=%s" % (key, shlex.quote("" if value is None else str(value))))
    return "\n".join(lines) + ("\n" if lines else "")


def parse_env_lines(text: str) -> dict:
    result: dict = {}
    pending_key = None
    pending_value = ""
    for raw in (text or "").splitlines():
        if pending_key is not None:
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


def write_task_env_file(cwd: str, items: dict, suffix: str = "",
                        prefix: str = "") -> "str | None":
    if not items and not suffix and not prefix:
        return None
    content = prefix + render_env_lines(items)
    if suffix:
        # Issue #6872：可执行尾段（会话临时目录每调用复校验）追加在 export 之后，
        # 这样尾段能看到声明值并在需要时覆盖为持久目录。
        content = content + ("\n" if content else "") + suffix
    if not content:
        return None
    try:
        if cwd:
            os.makedirs(cwd, exist_ok=True)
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
    items = dict(items or {})
    # 会话键（GRAPE_SESSION_TMP_KEY）命中敏感名正则，executor 的 split_task_env 会把它
    # 从 env 移到 items；事实源/复校验需要完整视图，故以 items 打底、env 覆盖（env 的
    # TASK_TMPDIR 等必填路径是权威值）。只用 env 会让 file-channel 形态下 key 缺失 →
    # 决策不落盘、guard 不生成。
    fact_src = dict(items)
    fact_src.update(env or {})
    # Issue #6872 A1：会话临时目录的决策（TASK_TMPDIR/SESSION_DIR/scope/fallback）并入
    # 任务环境文件，成为 shell 工具调用可读的跨调用单一事实源；不依赖调用方是否传入。
    suffix = ""
    try:
        from src.domains.runtime.engine.session_tmpdir import (
            render_session_tmpdir_guard, session_tmpdir_fact_items)
        for key, value in session_tmpdir_fact_items(fact_src).items():
            items.setdefault(key, value)
        suffix = render_session_tmpdir_guard(fact_src)
    except Exception as exc:  # noqa: BLE001 - 事实源/复校验失败不得阻断任务，但须留痕
        log.warning("task_env_file: session tmpdir fact source failed: %s", exc)
    if not items and not suffix:
        return None
    # Issue #7320：引擎自带 BASH_ENV 时串联而非覆盖——新文件先 source 原文件再落
    # 事实项与复校验尾段，原引擎初始化语义保持不变；链式文件不再嵌套。
    existing = str(env.get("BASH_ENV") or "").strip()
    prefix = ""
    if suffix and existing and not os.path.basename(existing).startswith(ENV_FILE_PREFIX):
        prefix = "if [ -r %s ]; then . %s 2>/dev/null || true; fi\n" % (
            shlex.quote(existing), shlex.quote(existing))
    path = write_task_env_file(cwd, items, suffix=suffix, prefix=prefix)
    if not path:
        env.update(items)
        return None
    env[ENV_FILE_VAR] = path
    if not existing or suffix:
        env["BASH_ENV"] = path
    return path
