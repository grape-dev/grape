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
  GRAPE_SESSION_TOKEN="$(cat "${{GRAPE_AUTH_FILE}}" 2>/dev/null | tr -d '\\r\\n')"
  export GRAPE_SESSION_TOKEN
fi
"""


class SessionTokenFileError(RuntimeError):
    """``GRAPE_AUTH_FILE`` 被显式配置但不可读/为空。"""


def read_auth_file_token(path: str) -> str:
    """读取凭据文件内容并去掉行尾空白；不抛文件内容相关异常细节。"""
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def normalize_session_token_env(env: dict, *, strict: bool = False,
                                source: str = "task") -> bool:
    """把 ``GRAPE_AUTH_FILE`` 归一为 ``GRAPE_SESSION_TOKEN``（就地修改 ``env``）。

    优先级：显式 ``GRAPE_SESSION_TOKEN`` > ``GRAPE_AUTH_FILE``。返回是否已有可用 token。

    ``strict=True`` 时，文件缺失/不可读/为空抛 :class:`SessionTokenFileError`——worker
    启动脚本据此非零退出；``strict=False``（任务进程）只记 error 并返回 False，避免
    历史残留路径把整个任务判死。
    """
    if (env.get(SESSION_TOKEN_ENV) or "").strip():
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
    os.makedirs(cwd, exist_ok=True)
    path = _shim_path_for(auth_path, cwd)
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
