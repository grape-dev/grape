"""会话凭据环境归一（Issue #4758）。

worker 任务/接管链路里存在两种凭据通道：显式 ``GRAPE_SESSION_TOKEN``（tk_ 值）与
``GRAPE_AUTH_FILE``（指向 0600 凭据文件）。dsh 的 subprocess 服务会 scrub 父环境里
匹配 ``/KEY|PASSWORD|SECRET|TOKEN/i`` 的变量名，因此 bash 工具内只能看到
``GRAPE_AUTH_FILE``，技能 Prerequisites 的 ``${GRAPE_SESSION_TOKEN:+ok}`` 读到空串，
``grape`` 旧版本也报 ``Missing token``。

本模块把两条通道归一：

- 进程侧 :func:`normalize_session_token_env`：显式 token 优先；缺失时从
  ``GRAPE_AUTH_FILE`` 安全读取并写回 ``GRAPE_SESSION_TOKEN``；文件缺失/为空时按
  ``strict`` 明确报错（worker 启动脚本使用 strict，任务进程默认宽容并留痕）。
- shell 侧 :func:`ensure_auth_file_shell_shim`：dsh 只 scrubs 父环境，不阻止 shell
  启动脚本重新导出。写一个 0600 shim 并经 ``BASH_ENV`` 在非交互 bash 启动时执行，
  从 ``GRAPE_AUTH_FILE`` 重新导出 token，使技能前置检查与 CLI 口径一致。

导出过程不回显 token、不写日志、不进命令行参数。
"""
from __future__ import annotations

import logging
import os
import shlex

from .task_env_file import register_git_exclude

log = logging.getLogger(__name__)

SESSION_TOKEN_ENV = "GRAPE_SESSION_TOKEN"
AUTH_FILE_ENV = "GRAPE_AUTH_FILE"
AUTH_SHIM_GLOB = ".grape-sess-*.sh"
_AUTH_SHIM_SUFFIX = ".sh"
_AUTH_SHIM_MODE = 0o600

_SHIM_MARKER = "# grape-session-token-shim (Issue #4758)"

_SHIM_TEMPLATE = """{marker}
# dsh scrubs GRAPE_SESSION_TOKEN from the parent env; re-export it from the
# credential file before any non-interactive command runs.
if [ -z "${{GRAPE_SESSION_TOKEN:-}}" ] && [ -n "${{GRAPE_AUTH_FILE:-}}" ] && [ -r "${{GRAPE_AUTH_FILE}}" ]; then
  GRAPE_SESSION_TOKEN="$(cat "${{GRAPE_AUTH_FILE}}" 2>/dev/null | tr -d '[:space:]')"
  export GRAPE_SESSION_TOKEN
fi
"""


class SessionTokenFileError(RuntimeError):
    """``GRAPE_AUTH_FILE`` 被显式配置但不可读/为空。"""


def read_auth_file_token(path: str) -> str:
    """读取凭据文件并去除全部空白字符；不抛文件内容相关异常细节。

    与 POSIX ``tr -d '[:space:]'`` / PowerShell ``-replace '\\s',''`` 保持同一口径：
    多行或带内部空白的文件归一为单个连续 token，避免四份实现各写一套 trim 后漂移。
    """
    with open(path, "r", encoding="utf-8") as fh:
        return "".join(fh.read().split())


def _sync_auth_file_to_explicit(auth_path: str, token: str, *, source: str) -> bool:
    """显式 token 与 ``GRAPE_AUTH_FILE`` 并存时，把文件内容刷新为显式 token。

    grape CLI 的通道顺序是 ``--token`` > ``GRAPE_AUTH_FILE`` > ``GRAPE_SESSION_TOKEN``，
    陈旧凭据文件会压过显式 token；dsh 的 shell shim 也只从文件取值。因此两者值不同时
    必须把文件校正到显式 token，否则「显式优先」只在进程 env 内成立、下游 CLI/shell
    仍拿到旧值。只改写已存在的普通文件，失败留痕不判死任务（显式 token 本身可用）。
    """
    try:
        if not os.path.isfile(auth_path):
            return False
        current = read_auth_file_token(auth_path)
        if current == token:
            return True
        tmp = f"{auth_path}.{os.getpid()}.sync"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _AUTH_SHIM_MODE)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, auth_path)
        return True
    except Exception as exc:  # noqa: BLE001 - 只暴露异常类型，不带文件内容
        log.warning("%s: failed to refresh %s (%s): %s", source, AUTH_FILE_ENV,
                    type(exc).__name__, auth_path)
        return False


def normalize_session_token_env(env: dict, *, strict: bool = False,
                                source: str = "task") -> bool:
    """把 ``GRAPE_AUTH_FILE`` 归一为 ``GRAPE_SESSION_TOKEN``（就地修改 ``env``）。

    优先级：显式 ``GRAPE_SESSION_TOKEN`` > ``GRAPE_AUTH_FILE``。返回是否已有可用 token。
    两者并存且文件值不同时，会把文件刷新为显式 token（见 :func:`_sync_auth_file_to_explicit`），
    保证 CLI 文件优先通道与 dsh shim 也解析到显式 token。

    ``strict=True`` 时，文件缺失/不可读/为空抛 :class:`SessionTokenFileError`——worker
    启动脚本据此非零退出；``strict=False``（任务进程）只记 error 并返回 False，避免
    历史残留路径把整个任务判死。
    """
    explicit = (env.get(SESSION_TOKEN_ENV) or "").strip()
    if explicit:
        auth_file = (env.get(AUTH_FILE_ENV) or "").strip()
        if auth_file:
            _sync_auth_file_to_explicit(auth_file, explicit, source=source)
        return True
    auth_file = (env.get(AUTH_FILE_ENV) or "").strip()
    if not auth_file:
        return False
    if not os.path.isfile(auth_file) or not os.access(auth_file, os.R_OK):
        message = (f"{AUTH_FILE_ENV} is not a readable file: {auth_file}; "
                   f"export {SESSION_TOKEN_ENV} or fix the credential file")
        if strict:
            raise SessionTokenFileError(message)
        log.error("%s: %s", source, message)
        return False
    try:
        token = read_auth_file_token(auth_file)
    except Exception as exc:  # noqa: BLE001 - 只暴露异常类型，不带文件内容
        message = (f"{AUTH_FILE_ENV} read failed ({type(exc).__name__}): {auth_file}; "
                   f"export {SESSION_TOKEN_ENV} or fix the credential file")
        if strict:
            raise SessionTokenFileError(message) from exc
        log.error("%s: %s", source, message)
        return False
    if not token:
        message = (f"{AUTH_FILE_ENV} is empty: {auth_file}; "
                   f"export {SESSION_TOKEN_ENV} or fix the credential file")
        if strict:
            raise SessionTokenFileError(message)
        log.error("%s: %s", source, message)
        return False
    env[SESSION_TOKEN_ENV] = token
    return True


def render_auth_file_shell_shim() -> str:
    """渲染 shell 启动时从凭据文件重新导出 token 的片段（不含 token 值）。"""
    return _SHIM_TEMPLATE.format(marker=_SHIM_MARKER)


def _shim_path_for(auth_path: str, cwd: str) -> str:
    """同目录、同 stem 的 ``.sh`` 旁路文件：收尾时随凭据文件一并删除。"""
    stem = os.path.splitext(os.path.basename(auth_path))[0]
    directory = cwd or os.path.dirname(auth_path) or "."
    return os.path.join(directory, f"{stem}{_AUTH_SHIM_SUFFIX}")


def _write_shim(cwd: str, auth_path: str) -> str:
    content = render_auth_file_shell_shim()
    path = _shim_path_for(auth_path, cwd)
    # cwd 为空时回退到凭据文件所在目录；空串不可 makedirs（F2：此前无条件 makedirs 抛错，
    # 被 ensure_auth_file_shell_shim 吞成 warning，shim 永远写不出）。
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _AUTH_SHIM_MODE)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def _hook_bash_env(env: dict, shim_path: str) -> None:
    """让非交互 bash 启动时 source shim；不覆盖他人 ``BASH_ENV``。"""
    current = (env.get("BASH_ENV") or "").strip()
    if not current:
        env["BASH_ENV"] = shim_path
        return
    if os.path.basename(current).startswith(".grape-task-"):
        try:
            with open(current, "r", encoding="utf-8") as fh:
                existing = fh.read()
            if shim_path not in existing:
                with open(current, "a", encoding="utf-8") as fh:
                    fh.write(f"\n{_SHIM_MARKER}\n[ -r {shlex.quote(shim_path)} ] && . {shlex.quote(shim_path)}\n")
        except OSError as exc:
            log.warning("session_token_env: failed to hook BASH_ENV %s: %s", current, exc)
        return
    log.warning("session_token_env: BASH_ENV already set to %s; session token shim not hooked",
                current)


def ensure_auth_file_shell_shim(env: dict, cwd: str = "") -> "str | None":
    """为已有 ``GRAPE_AUTH_FILE`` 的任务 env 安装 shell 重新导出 shim。

    返回 shim 路径（供收尾清理）；无凭据文件或写失败返回 None，不阻断任务。
    """
    if not (env.get(AUTH_FILE_ENV) or "").strip():
        return None
    try:
        path = _write_shim(cwd, env.get(AUTH_FILE_ENV) or "")
    except Exception as exc:  # noqa: BLE001 - 写失败不阻断任务，但必须留痕
        log.warning("session_token_env: failed to write auth shim under cwd=%s: %s",
                    cwd or "<empty>", exc)
        return None
    try:
        register_git_exclude(cwd, [AUTH_SHIM_GLOB])
    except Exception as exc:  # noqa: BLE001
        log.warning("session_token_env: failed to register auth shim exclude: %s", exc)
    _hook_bash_env(env, path)
    return path
