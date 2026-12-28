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

导入过程不回显 token、不写日志、不进命令行参数；凭据文件改写与 shim 创建/清理只写
结构化审计事件（source/task_id、路径、动作、结果），事件中不含任何 token 明文或密文。

边界口径（D14，五实现一致）：显式 ``GRAPE_SESSION_TOKEN`` 仅含 **ASCII 空白**
（space/tab/CR/LF/VT/FF，即 ``" \\t\\r\\n\\v\\f"``）视为未设，回退 ``GRAPE_AUTH_FILE``；
Unicode 空白（如 NBSP U+00A0）不视为空白，保留为显式 token 内容。凭据文件读值同样只去除
ASCII 空白，多行/内部 ASCII 空白归一为单个连续 token。Python / repo POSIX
``start-worker.sh`` / generated ``start-worker.sh``（``install-worker.sh``）/
PowerShell ``start-worker.ps1`` / shell shim 五份实现同此口径；显式 token 仅为 ASCII
空白且文件不可用（缺失/不可读/为空）时，非 strict 路径移除残留空白 ``GRAPE_SESSION_TOKEN``
（不留「已设但空白」的值），strict 路径保持明确报错/非零退出。由
``tests/runtime/test_issue_4758_session_token_env.py`` 中的跨实现边界用例锁定。
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import sys
import tempfile
import time

from .task_env_file import ENV_FILE_PREFIX, register_git_exclude

log = logging.getLogger(__name__)

SESSION_TOKEN_ENV = "GRAPE_SESSION_TOKEN"
AUTH_FILE_ENV = "GRAPE_AUTH_FILE"
AUTH_SHIM_GLOB = ".grape-sess-*.sh"
_TASK_AUTH_FILE_PREFIX = ".grape-sess-"
_TASK_AUTH_FILE_SUFFIX = ".tok"
_AUTH_SHIM_SUFFIX = ".sh"
_AUTH_SHIM_MODE = 0o600
# D14：空白边界统一为 ASCII 空白（space/tab/CR/LF/VT/FF）；Unicode 空白（如 NBSP U+00A0）
# 不视为空白，保留为 token 内容。与 POSIX `LC_ALL=C tr -d '[:space:]'`、PowerShell
# `-replace '[ \t\r\n\v\f]'`、shell shim 与启动脚本保持逐字同口径。
_ASCII_WHITESPACE = " \t\r\n\v\f"


def _strip_ascii_ws(value: str) -> str:
    return value.strip(_ASCII_WHITESPACE)


def _remove_ascii_ws(value: str) -> str:
    return "".join(ch for ch in value if ch not in _ASCII_WHITESPACE)


def audit_credential_file_event(action: str, *, source: str = "",
                                task_id: str = "", path: str = "",
                                result: str = "ok", detail: str = "") -> None:
    """凭据/env 文件生命周期结构化审计（C3）：永不包含 token 明文或密文。"""
    payload = {
        "event": "credential_file_audit",
        "ts": round(time.time(), 3),
        "source": str(source or ""),
        "task_id": str(task_id or ""),
        "path": str(path or ""),
        "action": str(action or ""),
        "result": str(result or ""),
        "detail": str(detail or ""),
    }
    try:
        log.info("credential_file_audit %s",
                 json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except Exception:  # noqa: BLE001 - 审计序列化失败不得影响主流程
        pass


def _is_task_owned_auth_file(auth_path: str, cwd: str = "") -> bool:
    """凭据文件归属判定（A9/F1）：只认任务 cwd 下的常规 ``.grape-sess-*.tok``。

    worker 启动环境继承来的共享 ``GRAPE_AUTH_FILE``（任意文件名/目录）不属于任务，
    绝不能由任务 token 覆写；cwd 为空时仅按任务凭据文件名口径判定，仍拒绝共享文件。
    """
    if not auth_path:
        return False
    try:
        if os.path.islink(auth_path):
            return False
    except OSError:
        return False
    base = os.path.basename(auth_path)
    if not (base.startswith(_TASK_AUTH_FILE_PREFIX)
            and base.endswith(_TASK_AUTH_FILE_SUFFIX)):
        return False
    if not cwd:
        return True
    try:
        parent = os.path.dirname(os.path.abspath(auth_path))
        return os.path.realpath(parent) == os.path.realpath(cwd)
    except OSError:
        return False

_SHIM_MARKER = "# grape-session-token-shim (Issue #4758)"

_SHIM_TEMPLATE = """{marker}
# dsh scrubs GRAPE_SESSION_TOKEN from the parent env; re-export it from the
# credential file before any non-interactive command runs.
# D14: whitespace boundary is ASCII-only (space/tab/CR/LF/VT/FF) via
# LC_ALL=C tr; Unicode whitespace such as NBSP is token content, not blank.
# A whitespace-only explicit token is unset so it never stays "set but blank".
_grape_explicit_ws="$(printf %s "${{GRAPE_SESSION_TOKEN:-}}" | LC_ALL=C tr -d '[:space:]')"
if [ -z "$_grape_explicit_ws" ]; then
  unset GRAPE_SESSION_TOKEN
  if [ -n "${{GRAPE_AUTH_FILE:-}}" ] && [ -r "${{GRAPE_AUTH_FILE}}" ]; then
    _grape_auth_tok="$(cat "${{GRAPE_AUTH_FILE}}" 2>/dev/null | LC_ALL=C tr -d '[:space:]')"
    if [ -n "$_grape_auth_tok" ]; then
      GRAPE_SESSION_TOKEN="$_grape_auth_tok"
      export GRAPE_SESSION_TOKEN
    fi
    unset _grape_auth_tok
  fi
fi
unset _grape_explicit_ws
"""


class SessionTokenFileError(RuntimeError):
    """``GRAPE_AUTH_FILE`` 被显式配置但不可读/为空。"""


def read_auth_file_token(path: str) -> str:
    """读取凭据文件并去除 ASCII 空白字符；不抛文件内容相关异常细节。

    与 POSIX ``LC_ALL=C tr -d '[:space:]'`` / PowerShell ASCII 字符类
    （space/tab/CR/LF/VT/FF）保持同一口径（D14）：只去除 ASCII 空白，Unicode 空白
    （如 NBSP U+00A0）保留为 token 内容；多行或带内部 ASCII 空白的文件归一为单个
    连续 token，避免五份实现各写一套 trim 后漂移。
    """
    with open(path, "r", encoding="utf-8") as fh:
        return _remove_ascii_ws(fh.read())


def _sync_auth_file_to_explicit(auth_path: str, token: str, *, source: str,
                                task_id: str = "") -> bool:
    """显式 token 与任务自建 ``GRAPE_AUTH_FILE`` 并存时，把文件刷新为显式 token。

    grape CLI 的通道顺序是 ``--token`` > ``GRAPE_AUTH_FILE`` > ``GRAPE_SESSION_TOKEN``，
    陈旧凭据文件会压过显式 token；dsh 的 shell shim 也只从文件取值。因此两者值不同时
    必须把文件校正到显式 token，否则「显式优先」只在进程 env 内成立、下游 CLI/shell
    仍拿到旧值。只改写调用方已确认属于任务的常规文件（见
    :func:`_is_task_owned_auth_file`），失败留痕不判死任务（显式 token 本身可用）。
    """
    tmp = ""
    try:
        if not os.path.isfile(auth_path) or os.path.islink(auth_path):
            return False
        current = read_auth_file_token(auth_path)
        if current == token:
            audit_credential_file_event("auth_file_refresh", source=source,
                                        task_id=task_id, path=auth_path,
                                        result="unchanged")
            return True
        # CS3-08：临时副本用 mkstemp（O_EXCL + 随机名 + 0600），避免可预测
        # `<auth>.<pid>.sync` 路径被预置 symlink 跟随写入非预期目标。
        fd, tmp = tempfile.mkstemp(
            dir=os.path.dirname(auth_path) or ".",
            prefix=f".{os.path.basename(auth_path)}.",
            suffix=".sync",
        )
        try:
            os.fchmod(fd, _AUTH_SHIM_MODE)
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, auth_path)
        tmp = ""
        audit_credential_file_event("auth_file_refresh", source=source,
                                    task_id=task_id, path=auth_path, result="ok")
        return True
    except Exception as exc:  # noqa: BLE001 - 只暴露异常类型，不带文件内容
        audit_credential_file_event("auth_file_refresh", source=source,
                                    task_id=task_id, path=auth_path,
                                    result="failed", detail=type(exc).__name__)
        log.warning("%s: failed to refresh %s (%s): %s", source, AUTH_FILE_ENV,
                    type(exc).__name__, auth_path)
        return False
    finally:
        # CS4-21：失败/中断路径清理 .sync 临时凭据副本，避免残留工作区被 git status 纳入。
        try:
            if tmp and os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def normalize_session_token_env(env: dict, *, strict: bool = False,
                                source: str = "task", cwd: str = "",
                                task_id: str = "") -> bool:
    """把 ``GRAPE_AUTH_FILE`` 归一为 ``GRAPE_SESSION_TOKEN``（就地修改 ``env``）。

    优先级：显式 ``GRAPE_SESSION_TOKEN`` > ``GRAPE_AUTH_FILE``。返回是否已有可用 token。
    两者并存且值不同时，仅当 ``GRAPE_AUTH_FILE`` 是任务自建（任务 cwd 下的
    ``.grape-sess-*.tok``）才刷新文件；继承来的共享 worker 凭据文件只告警并保留原内容，
    同时从该任务 env 移除 ``GRAPE_AUTH_FILE`` 让显式 token 生效（F1）。

    ``strict=True`` 时，文件缺失/不可读/为空抛 :class:`SessionTokenFileError`——worker
    启动脚本据此非零退出；``strict=False``（任务进程）只记 error 并返回 False，避免
    历史残留路径把整个任务判死。

    D14：显式 token 仅含 ASCII 空白（space/tab/CR/LF/VT/FF）视为未设，Unicode 空白
    （如 NBSP）保留为显式 token。空白显式 token 在回退前从 ``env`` 移除并写结构化审计，
    避免文件不可用时留下「已设但空白」的 ``GRAPE_SESSION_TOKEN``（``${TOKEN:+ok}`` 为假）。
    """
    if not task_id:
        task_id = str(env.get("GRAPE_TASK_ID") or "")
    raw_explicit = env.get(SESSION_TOKEN_ENV)
    explicit = _strip_ascii_ws(str(raw_explicit or ""))
    if not explicit and SESSION_TOKEN_ENV in env:
        env.pop(SESSION_TOKEN_ENV, None)
        audit_credential_file_event(
            "explicit_token_clear", source=source, task_id=task_id, path="",
            result="cleared_ascii_whitespace_only",
            detail="blank explicit token removed from env before file fallback")
        log.warning("%s: %s was ASCII whitespace only; cleared before file fallback",
                    source, SESSION_TOKEN_ENV)
    if explicit:
        auth_file = _strip_ascii_ws(str(env.get(AUTH_FILE_ENV) or ""))
        if auth_file:
            if _is_task_owned_auth_file(auth_file, cwd):
                if not _sync_auth_file_to_explicit(auth_file, explicit, source=source,
                                                    task_id=task_id):
                    # 刷新失败时陈旧文件仍指向旧 token；下游 CLI 的通道顺序是
                    # --token > GRAPE_AUTH_FILE > GRAPE_SESSION_TOKEN，保留它会
                    # 压过显式 token，并让二次 normalize 从旧文件复活旧值。
                    # 与 F1 共享文件同口径：只留显式 token，移除文件通道。
                    env.pop(AUTH_FILE_ENV, None)
                    audit_credential_file_event(
                        "auth_file_refresh", source=source, task_id=task_id,
                        path=auth_file, result="failed",
                        detail="refresh failed; AUTH_FILE_ENV removed so explicit token wins")
                    log.warning(
                        "%s: refresh failed for task-owned %s: %s "
                        "(removed from env; explicit %s used)",
                        source, AUTH_FILE_ENV, auth_file, SESSION_TOKEN_ENV)
            else:
                env.pop(AUTH_FILE_ENV, None)
                audit_credential_file_event(
                    "auth_file_refresh", source=source, task_id=task_id,
                    path=auth_file, result="skipped_non_task_owned",
                    detail="shared credential file left untouched; explicit token used")
                log.warning(
                    "%s: skip refresh of non-task-owned %s: %s "
                    "(left untouched; explicit %s used)",
                    source, AUTH_FILE_ENV, auth_file, SESSION_TOKEN_ENV)
        return True
    auth_file = _strip_ascii_ws(str(env.get(AUTH_FILE_ENV) or ""))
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


def boot_normalize_session_token_env(env=None) -> bool:
    """Worker 启动级严格归一：供 agent.main() 入口使用，与 start-worker 脚本同口径。

    ``strict=True``：``GRAPE_AUTH_FILE`` 缺失/不可读/为空时明确报错并非零退出
    （退出码 78 = CONFIG，与 agent 配置错误一致），错误信息不回显 token 内容。
    systemd 安装形态（ExecStart 直跑 ``python -m ...agent``，不执行 start-worker.sh）
    也因此在联网/干活之前完成启动级归一与严检。
    """
    target = os.environ if env is None else env  # type: ignore[assignment]
    if _strip_ascii_ws(str(target.get(SESSION_TOKEN_ENV) or "")):
        return True
    try:
        return normalize_session_token_env(target, strict=True, source="agent boot")
    except SessionTokenFileError as exc:
        log.error("agent boot: %s", exc)
        print(f"[agent] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(78) from exc
    except Exception as exc:  # noqa: BLE001 - 只暴露异常类型，不回显环境/凭据值
        log.error("agent boot: credential normalization failed (%s)", type(exc).__name__)
        print(f"[agent] ERROR: credential normalization failed ({type(exc).__name__})",
              file=sys.stderr)
        raise SystemExit(78) from exc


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
    current = _strip_ascii_ws(str(env.get("BASH_ENV") or ""))
    if not current:
        env["BASH_ENV"] = shim_path
        return
    if os.path.basename(current).startswith(ENV_FILE_PREFIX):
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


def ensure_auth_file_shell_shim(env: dict, cwd: str = "", *,
                                source: str = "task", task_id: str = "") -> "str | None":
    """为已有 ``GRAPE_AUTH_FILE`` 的任务 env 安装 shell 重新导出 shim。

    返回 shim 路径（供收尾清理）；无凭据文件或写失败返回 None，不阻断任务。
    创建成功/失败均写结构化审计（C3，仅路径与结果，不含 token）。
    """
    if not _strip_ascii_ws(str(env.get(AUTH_FILE_ENV) or "")):
        return None
    if not task_id:
        task_id = str(env.get("GRAPE_TASK_ID") or "")
    auth_path = env.get(AUTH_FILE_ENV) or ""
    try:
        path = _write_shim(cwd, auth_path)
    except Exception as exc:  # noqa: BLE001 - 写失败不阻断任务，但必须留痕
        audit_credential_file_event("shim_create", source=source, task_id=task_id,
                                    path=auth_path, result="failed",
                                    detail=type(exc).__name__)
        log.warning("session_token_env: failed to write auth shim under cwd=%s: %s",
                    cwd or "<empty>", exc)
        return None
    audit_credential_file_event("shim_create", source=source, task_id=task_id,
                                path=path, result="ok")
    try:
        register_git_exclude(cwd, [AUTH_SHIM_GLOB])
    except Exception as exc:  # noqa: BLE001
        log.warning("session_token_env: failed to register auth shim exclude: %s", exc)
    _hook_bash_env(env, path)
    return path
