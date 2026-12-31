from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from typing import Any, ClassVar

from ..types import (
    Capability,
    CommandResult,
    CredentialMode,
    ExecutionMode,
)
from ._agentsphere_client import AgentSphereClient
from ._agentsphere_common import (
    _DEFAULT_MAX_SANDBOXES,
    _DEFAULT_REFRESH_TIMEOUT,
    _DEFAULT_REQUEST_TIMEOUT,
    _DEFAULT_RUN_CMD_TIMEOUT_S,
    _DEFAULT_TIMEOUT,
    _HOME_PROBE_TIMEOUT_S,
    _PROGRAMMING_BOUNDARY_ERRORS,
    _PROVIDER_CONFIG_SCHEMA,
    _PTY_DEFAULT_COLS,
    _PTY_DEFAULT_ROWS,
    _TEMPLATE_CONFIG_SCHEMA,
    AgentSphereConfigError,
    AgentSphereError,
    AgentSphereRuntimeError,
    AgentSphereSdkUnavailable,
    AgentSphereTemplateError,
    _accepts_kwarg,
    _call_fn,
    _classify_error,
    _cmd_summary,
    coerce_bool,
    _exit_exception_result,
    _extract_sandbox_id,
    _flatten_config,
    _is_not_found,
    _load_e2b_sdk,
    _missing_required_fields,
    _normalize_templates,
    _obj_get,
    _op_scope,
    _reason_for_error,
    _redact_text,
    _reraise_programming_error,
    _resolve_pty_size_cls,
    _to_command_result,
    resolve_template_target,
    warn_http_gateway_secure,
)
from ._agentsphere_long_cmd import AgentSphereLongCmdRunner
from ._agentsphere_repo import AgentSphereRepoManager
from ._agentsphere_schema import FormField, FormGroup, FormSchema
from ._agentsphere_transport import AgentSphereTransport
from .api import (
    ParsedConfig,
    coerce_provider_id,
)
from .cloud_base import (
    HEALTH_FAILURE_CHECKER,
    CloudProviderBase,
    CloudSandboxBase,
    E2BAdapterBase,
    ExecSession,
)

log = logging.getLogger(__name__)


def _pty_chunk_bytes(item: Any) -> bytes:
    """Normalise one e2b command event into raw terminal bytes.

    e2b 2.42 ``CommandHandle.__iter__`` yields ``(stdout, stderr, pty)``
    triples (``PtyOutput`` is ``bytes``).  Plain strings/bytes are kept for
    lightweight fakes and older SDKs.
    """
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    if isinstance(item, str):
        return item.encode("utf-8", "replace")
    if isinstance(item, (tuple, list)):
        for part in reversed(item):
            chunk = _pty_chunk_bytes(part) if part is not None else b""
            if chunk:
                return chunk
    return b""


def _event_stdout_text(item: Any) -> str:
    """Extract the stdout text from one e2b command event."""
    if isinstance(item, str):
        return item
    if isinstance(item, (bytes, bytearray)):
        return bytes(item).decode("utf-8", "replace")
    if isinstance(item, (tuple, list)) and item:
        first = item[0]
        if isinstance(first, str):
            return first
        if isinstance(first, (bytes, bytearray)):
            return bytes(first).decode("utf-8", "replace")
    return ""

class _AgentSpherePtySession(ExecSession):

    def __init__(self, handle, pty_module=None, pid=None):
        self._h = handle
        self._pty = pty_module
        self._pid = pid if pid is not None else getattr(handle, "pid", -1)

    def send_stdin(self, data):
        raw = data if isinstance(data, (bytes, bytearray)) else str(data).encode()
        # The handle returned by pty.create() carries no stdin callback, so the
        # module-level API (pty.send_stdin(pid, data)) is the working path.
        send = getattr(self._pty, "send_stdin", None)
        if callable(send):
            try:
                result = _call_fn(send, self._pid, bytes(raw))
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
            if result is not None and result is False:
                raise AgentSphereRuntimeError(
                    f"runtime_error: pty send_stdin rejected pid={self._pid}")
            return
        handle_send = getattr(self._h, "send_stdin", None)
        if callable(handle_send):
            try:
                handle_send(data)
                return
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
        raise AgentSphereRuntimeError(
            "runtime_error: agentsphere pty exposes no stdin API")

    def resize(self, rows: int, cols: int) -> None:
        resize_fn = getattr(self._pty, "resize", None)
        if not callable(resize_fn):
            return
        try:
            resize_fn(self._pid, self._pty_size(int(rows), int(cols)))
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            log.warning(f"[agentsphere] pty resize failed: {exc}")

    @staticmethod
    def _pty_size(rows: int, cols: int):
        return _resolve_pty_size_cls()(rows=rows, cols=cols)

    def close_stdin(self):
        close = getattr(self._h, "close_stdin", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001
                _reraise_programming_error(exc)
                log.debug(f"[agentsphere] pty close_stdin failed: {exc}")

    def __iter__(self):
        try:
            for item in self._h:
                chunk = _pty_chunk_bytes(item)
                if chunk:
                    yield chunk
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc

    def wait(self, timeout=None):
        try:
            kwargs: dict[str, Any] = {"check": False}
            if timeout is not None:
                kwargs["timeout"] = timeout
            raw = _call_fn(self._h.wait, **kwargs)
            return int(getattr(raw, "exit_code", raw) or 0)
        except Exception as exc:
            _reraise_programming_error(exc)
            unwrapped = _exit_exception_result(exc)
            if unwrapped is not None:
                return unwrapped.exit_code
            import re as _re
            match = _re.search(r"exit (?:status|code) (\d+)", str(exc))
            if match:
                return int(match.group(1))
            raise _classify_error(exc) from exc

    def kill(self):
        killer = getattr(self._pty, "kill", None)
        if callable(killer):
            try:
                killer(self._pid)
                return
            except Exception as exc:  # noqa: BLE001
                _reraise_programming_error(exc)
                log.warning(f"[agentsphere] pty kill via module failed: {exc}")
        kill = getattr(self._h, "kill", None)
        if callable(kill):
            kill()

    @property
    def pid(self):
        return self._pid


class AgentSphereExecHandle:

    def __init__(self, *, result: CommandResult | None = None, handle: Any = None,
                 on_stdout=None, on_stderr=None):
        self._result = result
        self._handle = handle
        self._on_stdout = on_stdout
        self._on_stderr = on_stderr
        self._stdout_buffer: list[str] = []
        self._stderr_buffer: list[str] = []

    def wait(self, timeout: float | None = None) -> CommandResult:
        if self._result is not None:
            return self._result
        if self._handle is None:
            return CommandResult(exit_code=-1, stdout="", stderr="no handle")
        stdout_cb = self._on_stdout
        stderr_cb = self._on_stderr
        if stdout_cb is None:
            stdout_cb = self._stdout_buffer.append
        if stderr_cb is None:
            stderr_cb = self._stderr_buffer.append
        try:
            wait_kwargs: dict[str, Any] = {
                "on_stdout": stdout_cb, "on_stderr": stderr_cb, "check": False,
            }
            if timeout is not None:
                wait_kwargs["timeout"] = timeout
            raw = _call_fn(self._handle.wait, **wait_kwargs)
        except Exception as exc:
            _reraise_programming_error(exc)
            unwrapped = _exit_exception_result(exc)
            if unwrapped is not None:
                self._result = unwrapped
                return unwrapped
            raise _classify_error(exc) from exc
        result = _to_command_result(raw)
        if not result.stdout and self._stdout_buffer:
            result = CommandResult(
                exit_code=result.exit_code,
                stdout="".join(self._stdout_buffer),
                stderr=result.stderr or "".join(self._stderr_buffer),
            )
        elif not result.stderr and self._stderr_buffer:
            result = CommandResult(
                exit_code=result.exit_code,
                stdout=result.stdout,
                stderr="".join(self._stderr_buffer),
            )
        self._result = result
        return result

    def stream_stdout(self) -> Iterator[str]:
        """Yield stdout chunks while the command runs (真流式).

        e2b 2.42 ``CommandHandle`` exposes no ``stream_stdout``: the event
        stream is ``__iter__`` yielding ``(stdout, stderr, pty)`` tuples.
        Iterating it keeps the executor's last-output timestamp fresh instead
        of returning the whole buffer only after the command ends, which is
        what makes the silent-window watchdog fire on long quiet commands.
        """
        if self._result is not None:
            if self._result.stdout:
                yield self._result.stdout
            return
        handle = self._handle
        if handle is None:
            return
        stream = getattr(handle, "stream_stdout", None)
        if callable(stream):
            try:
                for chunk in stream():
                    if chunk:
                        yield chunk
                return
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
        try:
            for item in handle:
                out = _event_stdout_text(item)
                if out:
                    yield out
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc
        result = getattr(handle, "_result", None)
        if result is not None:
            self._result = _to_command_result(result)

    def send_stdin(self, data: str | bytes) -> None:
        if self._handle is None:
            raise RuntimeError("agentsphere exec handle has no live command channel for stdin")
        send = getattr(self._handle, "send_stdin", None)
        if not callable(send):
            raise RuntimeError("agentsphere exec handle does not support stdin")  # noqa: TRY004
        send(data)

    def close_stdin(self) -> None:
        if self._handle is None:
            return
        close = getattr(self._handle, "close_stdin", None)
        if callable(close):
            close()

    def kill(self) -> None:
        if self._handle is None:
            return
        kill = getattr(self._handle, "kill", None)
        if callable(kill):
            kill()

    @property
    def pid(self) -> int | None:
        if self._handle is not None:
            return getattr(self._handle, "pid", None)
        return None

    @property
    def exit_code(self) -> int | None:
        if self._result is not None:
            return self._result.exit_code
        if self._handle is not None:
            return getattr(self._handle, "exit_code", None)
        return None




class _AgentSphereRepoMixin:

    def configure_repo(self, *, repo_url: str, bot_token: str,
                       work_branch: str, username: str = "") -> None:
        # Same signature as CloudSandboxBase (LSP-safe); the one-shot git-proxy
        # credential arrives through the GitProxyRepoConfigurer hook below.
        super().configure_repo(
            repo_url=repo_url,
            bot_token=bot_token,
            work_branch=work_branch,
            username=username,
        )
        self._repo.configure_after_base()

    def configure_git_proxy(self, proxy_base: str, credential: str) -> None:
        self._proxy_base = str(proxy_base or "").strip()
        self._proxy_credential = str(credential or "").strip()


    @property
    def repo_dir(self) -> str:
        return self._repo.workspace.repo_dir


    @property
    def skill_dir(self) -> str:
        return self._repo.workspace.skill_dir


    def _is_repo_cloned(self) -> bool:
        return self._repo.workspace._is_repo_cloned()


    def repo_state(self) -> str:
        return self._repo.workspace.repo_state()


    def upload_skill(self, obs_url: str) -> None:
        self._repo.skills.upload_skill(obs_url)


    def check_environment(self) -> None:
        self._repo.environment.check_environment()


    def _git_proxy_base(self) -> str:
        return self._repo.credentials._git_proxy_base()


    def _resolve_clone_target(self) -> tuple[str, str, str, str]:
        return self._repo._resolve_clone_target()


class _AgentSphereLifecycleMixin:

    def _cleanup_unidentified_sandbox(self, sandbox: Any, template_id: str) -> bool:
        closer = getattr(sandbox, "kill", None)
        if not callable(closer):
            closer = getattr(sandbox, "close", None)
        if not callable(closer):
            log.warning(
                f"[agentsphere] create returned sandbox without id and no "
                f"kill/close handle; template_id={template_id}")
            return False
        try:
            _call_fn(closer)
            log.warning(
                f"[agentsphere] cleaned orphan sandbox created without id "
                f"template_id={template_id}")
            return True
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            log.warning(
                f"[agentsphere] orphan sandbox cleanup failed "
                f"template_id={template_id}: {_redact_text(exc, 120)}")
            return False


    def _do_create(self) -> str:
        target = resolve_template_target(self._config, self._template_id)
        tid = target.get("template_id") or self._template_id
        if not tid:
            raise AgentSphereTemplateError("template_unavailable: template_id 不能为空")
        metadata = {
            "grape_task_id": self._task_id or self.issue_id or "",
            "grape_purpose": self._purpose,
            "grape_template_id": tid,
        }
        self._template_id = tid
        self._template_engines = target.get("engines") or []
        self._gateway_url = target.get("gateway_url") or self._gateway_url
        self._sandbox_url = target.get("sandbox_url") or self._sandbox_url
        timeout = self._timeout
        try:
            timeout = int(timeout) if timeout else int(self._config.get("timeout") or _DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT
        _start = time.monotonic()
        with _op_scope("create", "", f"template_id={tid}"):
            try:
                sandbox = self._get_client().create_sandbox(
                    template_id=tid,
                    timeout=timeout,
                    envs=self._init_envs or None,
                    metadata=metadata,
                    gateway_url=self._gateway_url,
                    sandbox_url=self._sandbox_url,
                )
            except Exception as exc:
                _reraise_programming_error(exc)
                self._audit_call(
                    "create", "deny", int((time.monotonic() - _start) * 1000),
                    {"template_id": tid, "error": _redact_text(exc, 200)})
                raise
            self._sandbox = sandbox
            sid = _extract_sandbox_id(sandbox)
            if not sid:
                cleaned = self._cleanup_unidentified_sandbox(sandbox, tid)
                self._sandbox = None
                self._audit_call(
                    "create", "deny", int((time.monotonic() - _start) * 1000),
                    {"template_id": tid, "error": "sandbox id missing",
                     "orphan_cleaned": cleaned})
                raise AgentSphereRuntimeError(
                    "runtime_error: sandbox id missing in SDK response")
            self._audit_call(
                "create", "allow", int((time.monotonic() - _start) * 1000),
                {"template_id": tid, "sandbox_id": sid})
            self._sandbox_id = sid
            return sid


    def _do_connect(self, sandbox_id: str) -> None:
        with _op_scope("connect", sandbox_id,
                       f"template_id={self._template_id or '-'}"):
            self._sandbox = self._get_client().connect(
                sandbox_id, template_id=self._template_id)
        self._sandbox_id = sandbox_id
        self._repo_probe = False
        try:
            self._repo_ready = self._is_repo_cloned()
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            log.warning(f"[agentsphere] repo probe after connect failed: {exc}")


    def _do_kill(self) -> bool:
        _start = time.monotonic()
        if self._sandbox is not None:
            return self._kill_with_handle(_start)
        if self._sandbox_id:
            return self._kill_with_client(_start)
        return False

    def _kill_with_handle(self, _start: float) -> bool:
        try:
            with _op_scope("kill", self._sandbox_id or "",
                           f"template_id={self._template_id or '-'}"):
                result = _call_fn(self._sandbox.kill)
            if result is False:
                # e2b returns False when the sandbox no longer exists (404);
                # deletion is idempotent, so treat that as success like
                # AgentSphereClient.kill_sandbox does.
                self._audit_kill("allow", _start, "absent")
                return True
            ok = True if result is None else bool(result)
            self._audit_kill("allow", _start,
                             "killed" if ok else "not_killed")
            return ok
        except Exception as exc:  # noqa: BLE001
            return self._handle_kill_error(exc, _start)

    def _kill_with_client(self, _start: float) -> bool:
        try:
            with _op_scope("kill", self._sandbox_id,
                           f"template_id={self._template_id or '-'}"):
                result = self._get_client().kill_sandbox(
                    self._sandbox_id, template_id=self._template_id)
            if result is None:
                self._audit_kill("allow", _start, "absent")
                return True
            self._audit_kill("allow", _start, "killed")
            return True
        except Exception as exc:  # noqa: BLE001
            return self._handle_kill_error(exc, _start)

    def _audit_kill(self, outcome_kind: str, _start: float,
                    kill_outcome: str) -> None:
        self._audit_call(
            "kill", outcome_kind, int((time.monotonic() - _start) * 1000),
            {"sandbox_id": self._sandbox_id or "",
             "template_id": self._template_id or "",
             "outcome": kill_outcome})

    def _handle_kill_error(self, exc: Exception, _start: float) -> bool:
        _reraise_programming_error(exc)
        duration_ms = int((time.monotonic() - _start) * 1000)
        if _is_not_found(exc):
            self._audit_kill("allow", _start, "not_found")
            return True
        log.error(f"[agentsphere] kill failed for {self._sandbox_id}: "
                  f"{_redact_text(exc, 120)}")
        self._audit_call(
            "kill", "deny", duration_ms,
            {"sandbox_id": self._sandbox_id or "",
             "template_id": self._template_id or "",
             "outcome": "error", "error": _redact_text(exc, 200)})
        return False


class _AgentSphereStatusMixin:

    def _do_refresh(self, duration: int | None = None) -> None:
        if self._sandbox is None:
            return
        value = duration or self._timeout
        set_timeout = getattr(self._sandbox, "set_timeout", None)
        if callable(set_timeout):
            try:
                with _op_scope("refresh", self._sandbox_id or "",
                               f"duration={value}"):
                    _call_fn(set_timeout, value)
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
            return
        refresh = getattr(self._sandbox, "refresh", None)
        if callable(refresh):
            try:
                with _op_scope("refresh", self._sandbox_id or "",
                               f"duration={duration or _DEFAULT_REFRESH_TIMEOUT}"):
                    _call_fn(refresh, duration=duration or _DEFAULT_REFRESH_TIMEOUT)
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc


    def _do_is_running(self) -> bool:
        if self._sandbox is None:
            return False
        is_running = getattr(self._sandbox, "is_running", None)
        if callable(is_running):
            try:
                return bool(_call_fn(is_running))
            except Exception as exc:  # noqa: BLE001
                _reraise_programming_error(exc)
                log.warning(f"[agentsphere] is_running failed for {self._sandbox_id}: {exc}")
                return False
        get_info = getattr(self._sandbox, "get_info", None)
        if callable(get_info):
            try:
                info = _call_fn(get_info)
                state = _obj_get(info, ("state", "status"), "")
                if hasattr(state, "value"):
                    state = state.value
                if state:
                    return str(state).lower() in ("running", "active", "ready")
            except Exception as exc:  # noqa: BLE001
                _reraise_programming_error(exc)
                log.warning(f"[agentsphere] get_info failed for {self._sandbox_id}: {exc}")
                return False
        return True


    def _do_reconnect(self) -> None:
        if self._sandbox_id:
            self._do_connect(self._sandbox_id)


class _AgentSphereMetaMixin:

    def cleanup(self) -> None:
        if self._sandbox is not None:
            close = getattr(self._sandbox, "close", None)
            if callable(close):
                try:
                    _call_fn(close)
                except Exception as exc:  # noqa: BLE001
                    _reraise_programming_error(exc)
                    log.warning(f"[agentsphere] sandbox close failed: {exc}")
            self._sandbox = None


    @property
    def capabilities(self) -> set[Capability]:
        # AgentSphereExecHandle.stream_stdout() streams command output, so the
        # capability must be advertised for consumers to take that path.
        return {Capability.FILE_WRITE, Capability.FILE_READ,
                Capability.STREAMING_STDOUT, Capability.INTERACTIVE_STDIN}


    @property
    def credential_mode(self) -> CredentialMode:
        return CredentialMode.ENVS


    @property
    def supports_long_cmd(self) -> bool:
        return True


    def supports_pty(self) -> bool:
        return True


class _AgentSphereCommandMixin:

    def _commands(self) -> Any:
        if self._sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox not connected")
        commands = getattr(self._sandbox, "commands", None)
        if commands is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox has no command channel")
        return commands


    def send_stdin(self, data: str | bytes) -> None:
        # e2b's sandbox-level commands.send_stdin(pid, data) needs the pid of a
        # live command; stdin is owned by the exec handle / PTY session, which
        # provide their own send_stdin.  Fail explicitly instead of calling the
        # SDK with the wrong signature.
        raise AgentSphereRuntimeError(
            "runtime_error: sandbox-level stdin is unsupported; use the exec "
            "handle send_stdin() or the PTY session send_stdin()")


    def close_stdin(self) -> None:
        raise AgentSphereRuntimeError(
            "runtime_error: sandbox-level stdin is unsupported; close the exec "
            "handle or PTY session stdin instead")


    def run_cmd(self, cmd: str, timeout: int | None = None,
                envs: dict | None = None) -> tuple[int, str]:
        if timeout is None:
            timeout = _DEFAULT_RUN_CMD_TIMEOUT_S
        commands = self._commands()
        run = getattr(commands, "run", None)
        if not callable(run):
            raise AgentSphereRuntimeError("runtime_error: sandbox commands.run unavailable")
        kwargs: dict[str, Any] = {"timeout": timeout}
        if envs:
            kwargs["envs"] = envs
        # The SDK defaults to check=True and raises CommandExitException on any
        # non-zero exit; the backend contract is to return (exit_code, output),
        # so callers (probes, long-command polling) can branch on the code.
        try:
            if _accepts_kwarg(run, "check"):
                kwargs["check"] = False
        except (TypeError, ValueError) as exc:
            log.debug(f"[agentsphere] commands.run check kwarg probe failed: {exc}")
        with _op_scope("run_cmd", self._sandbox_id or "",
                       f"timeout={timeout} {_cmd_summary(cmd)}"):
            try:
                raw = _call_fn(run, cmd, **kwargs)
                wait = getattr(raw, "wait", None)
                has_sync_stdout = hasattr(raw, "stdout")
                if not isinstance(raw, dict) and callable(wait) and not has_sync_stdout:
                    raw = _call_fn(wait, check=False)
            except Exception as exc:
                _reraise_programming_error(exc)
                unwrapped = _exit_exception_result(exc)
                if unwrapped is not None:
                    return unwrapped.exit_code, unwrapped.stdout
                raise _classify_error(exc) from exc
        result = _to_command_result(raw)
        return result.exit_code, result.stdout


    def _do_run_command(self, cmd: str, **kwargs) -> AgentSphereExecHandle:
        commands = self._commands()
        run = getattr(commands, "run", None)
        if not callable(run):
            raise AgentSphereRuntimeError("runtime_error: sandbox commands.run unavailable")
        call_kwargs: dict[str, Any] = {
            "background": bool(kwargs.get("background", False)),
            "timeout": kwargs.get("timeout"),
            "envs": kwargs.get("envs") or {},
        }
        for key in ("cwd", "stdin", "on_stdout", "on_stderr"):
            if key in kwargs:
                call_kwargs[key] = kwargs[key]
        with _op_scope("run_command", self._sandbox_id or "",
                       f"timeout={kwargs.get('timeout')} "
                       f"background={bool(kwargs.get('background', False))} "
                       f"{_cmd_summary(cmd)}"):
            try:
                raw = _call_fn(run, cmd, **call_kwargs)
            except Exception as exc:
                _reraise_programming_error(exc)
                # e2b runs foreground commands through ``handle.wait(check=True)``
                # and raises CommandExitException on a non-zero exit.  The
                # backend contract is to return the CommandResult, so unwrap it
                # exactly like run_cmd / AgentSphereExecHandle.wait do.
                unwrapped = _exit_exception_result(exc)
                if unwrapped is not None and not call_kwargs["background"]:
                    return AgentSphereExecHandle(result=unwrapped)
                raise _classify_error(exc) from exc
        if call_kwargs["background"]:
            return AgentSphereExecHandle(
                handle=raw,
                on_stdout=kwargs.get("on_stdout"),
                on_stderr=kwargs.get("on_stderr"),
            )
        return AgentSphereExecHandle(result=_to_command_result(raw))


    def pty_create(self, rows: int | None = None, cols: int | None = None,
                   cwd=None, envs=None, timeout=None) -> _AgentSpherePtySession:
        """Open an interactive pseudo-terminal in the sandbox.

        Used by the takeover/console path; mirrors the cube implementation
        (``sandbox.pty.create`` + a thin :class:`ExecSession` wrapper).
        """
        if rows is None:
            rows = _PTY_DEFAULT_ROWS
        if cols is None:
            cols = _PTY_DEFAULT_COLS
        if self._sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox not connected")
        pty = getattr(self._sandbox, "pty", None)
        create = getattr(pty, "create", None) if pty is not None else None
        if not callable(create):
            raise AgentSphereRuntimeError(
                "runtime_error: agentsphere sandbox exposes no pty API")
        try:
            size = _resolve_pty_size_cls()(rows=int(rows), cols=int(cols))
            with _op_scope("pty_create", self._sandbox_id or "",
                           f"rows={int(rows)} cols={int(cols)} timeout={timeout}"):
                handle = _call_fn(create, size, cwd=cwd, envs=envs or {},
                                  timeout=timeout)
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc
        return _AgentSpherePtySession(handle, pty_module=pty,
                                      pid=getattr(handle, "pid", -1))


class _AgentSphereLongCmdMixin:

    def run_long_cmd(self, cmd: str, timeout: int, envs: dict | None = None) -> tuple[int, str]:
        if self._sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox not connected")
        with _op_scope("run_long_cmd", self._sandbox_id or "",
                       f"timeout={timeout} {_cmd_summary(cmd)}"):
            return self._long_cmd._run_long_cmd_impl(cmd, timeout, envs)


class _AgentSphereFileMixin:

    def write_file(self, path: str, content: str | bytes) -> None:
        if self._sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox not connected")
        files = getattr(self._sandbox, "files", None)
        write = getattr(files, "write", None) if files is not None else None
        if not callable(write):
            raise AgentSphereRuntimeError("runtime_error: sandbox files.write unavailable")
        try:
            with _op_scope("write_file", self._sandbox_id or "",
                           f"path={path} bytes={len(content)}"):
                _call_fn(write, path, content)
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc


    def get_home(self) -> str:
        try:
            _ec, out = self.run_cmd("echo $HOME", timeout=_HOME_PROBE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            log.debug(f"[agentsphere] get_home failed: {exc}")
            return "/root"
        return (out or "").strip() or "/root"


    def read_file(self, path: str) -> str:
        if self._sandbox is None:
            return ""
        files = getattr(self._sandbox, "files", None)
        read = getattr(files, "read", None) if files is not None else None
        if not callable(read):
            return ""
        try:
            with _op_scope("read_file", self._sandbox_id or "",
                           f"path={path}"):
                value = _call_fn(read, path)
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value if isinstance(value, str) else str(value or "")


    def read_file_bytes(self, path: str) -> bytes:
        if self._sandbox is None:
            return b""
        files = getattr(self._sandbox, "files", None)
        if files is None:
            return b""
        read = getattr(files, "read", None)
        text_value: str | None = None
        if callable(read):
            try:
                with _op_scope("read_file_bytes", self._sandbox_id or "",
                               f"path={path} format=bytes"):
                    value = _call_fn(read, path, format="bytes")
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
            if isinstance(value, str):
                text_value = value
        read_bytes = getattr(files, "read_bytes", None)
        if callable(read_bytes):
            try:
                with _op_scope("read_file_bytes", self._sandbox_id or "",
                               f"path={path} api=read_bytes"):
                    value = _call_fn(read_bytes, path)
            except Exception as exc:
                _reraise_programming_error(exc)
                raise _classify_error(exc) from exc
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
            if isinstance(value, str):
                return value.encode("utf-8")
        if text_value is not None:
            return text_value.encode("utf-8")
        return b""


    def file_exists(self, path: str) -> bool:
        if self._sandbox is None:
            return False
        files = getattr(self._sandbox, "files", None)
        exists = getattr(files, "exists", None) if files is not None else None
        if not callable(exists):
            return False
        try:
            with _op_scope("file_exists", self._sandbox_id or "",
                           f"path={path}"):
                return bool(_call_fn(exists, path))
        except Exception as exc:
            _reraise_programming_error(exc)
            if _is_not_found(exc):
                return False
            log.warning(
                f"[agentsphere] op=file_exists sandbox_id={self._sandbox_id or '-'} "
                f"outcome=error path={path} error={type(exc).__name__}: "
                f"{_redact_text(exc, 120)}")
            raise _classify_error(exc) from exc


    def list_files(self, path: str) -> list:
        if self._sandbox is None:
            return []
        files = getattr(self._sandbox, "files", None)
        list_fn = getattr(files, "list", None) if files is not None else None
        if not callable(list_fn):
            return []
        try:
            with _op_scope("list_files", self._sandbox_id or "",
                           f"path={path}"):
                value = _call_fn(list_fn, path)
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc
        if value is None:
            return []
        return list(value)


class AgentSphereSandbox(
    _AgentSphereRepoMixin,
    _AgentSphereLifecycleMixin,
    _AgentSphereStatusMixin,
    _AgentSphereMetaMixin,
    _AgentSphereCommandMixin,
    _AgentSphereLongCmdMixin,
    _AgentSphereFileMixin,
    CloudSandboxBase,
):
    execution_mode = ExecutionMode.CLOUD_SDK



    def __init__(
        self,
        *,
        issue_id: str,
        repo_key: str,
        user_id: int = 0,
        config: dict | None = None,
        client: AgentSphereClient | None = None,
        template_id: str = "",
        template_engines: list[str] | None = None,
        gateway_url: str = "",
        sandbox_url: str = "",
        timeout: float = _DEFAULT_TIMEOUT,
        envs: dict | None = None,
        engine_type: str = "",
        state_reporter=None,
        provider_id: int | str = 0,
        purpose: str = "task",
        task_id: str = "",
        audit=None,
        alert_engine=None,
    ):
        cfg = dict(config or {})
        super().__init__(
            issue_id=issue_id,
            repo_key=repo_key,
            provider_name=cfg.get("name") or "agentsphere",
            platform="agentsphere",
            user_id=user_id,
            engine_type=engine_type,
            state_reporter=state_reporter,
            provider_id=provider_id,
            task_id=task_id or "",
            audit=audit,
            alert_engine=alert_engine,
        )
        self._config = cfg
        self._client = client
        self._template_id = template_id
        self._template_engines = list(template_engines or [])
        self._gateway_url = gateway_url or str(cfg.get("gateway_url") or "")
        self._sandbox_url = sandbox_url
        self._timeout = timeout
        self._init_envs = dict(envs or {})
        self._purpose = purpose or "task"
        self._task_id = task_id or ""
        self._sandbox: Any = None
        self._sandbox_id: str | None = None
        self._repo_ready = False
        self._proxy_base = ""
        self._proxy_credential = ""
        self._repo_probe = False
        self._repo = AgentSphereRepoManager(self)
        self._long_cmd = AgentSphereLongCmdRunner(self)


    def _audit_call(self, op: str, outcome: str, duration_ms: int,
                    detail: dict) -> None:
        if self._audit:
            self._audit(op, self._task_id or self.issue_id or "", outcome,
                        duration_ms, detail)


    def _get_client(self) -> AgentSphereClient:
        if self._client is None:
            raise AgentSphereConfigError(
                "config_missing: agentsphere client is not configured")
        return self._client

    def supports_pty(self) -> bool:
        return super().supports_pty()

    def run_cmd(self, cmd, *args, **kwargs):
        return super().run_cmd(cmd, *args, **kwargs)

    def pty_create(self, *args, **kwargs):
        return super().pty_create(*args, **kwargs)

    def write_file(self, path, content, *args, **kwargs):
        return super().write_file(path, content, *args, **kwargs)

    def read_file(self, path, *args, **kwargs):
        return super().read_file(path, *args, **kwargs)

class AgentSphereProvider(CloudProviderBase):

    name = "agentsphere"
    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(
        self,
        *,
        audit=None,
        credential=None,
        alert_engine=None,
        config: dict | None = None,
        sdk: Any = None,
    ):
        super().__init__(audit=audit, credential=credential, alert_engine=alert_engine)
        self._config = _flatten_config(
            config) if config is not None else self._load_config()
        self.provider_name = self._config.get("name") or "agentsphere"
        self._sdk = sdk
        self._client: AgentSphereClient | None = None
        self._sdk_lock = threading.Lock()
        self._client_lock = threading.Lock()

    def _load_config(self) -> dict:
        config_dir = os.environ.get("GRAPE_CONFIG_DIR", "configs")
        path = os.path.join(config_dir, "agentsphere-config.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            log.warning(f"[agentsphere] config not found: {path}")
            return {}
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            log.error(f"[agentsphere] config load error: {exc}")
            return {}

    def is_configured(self) -> bool:
        return not _missing_required_fields(self._config)

    def _should_reraise(self, exc: BaseException) -> bool:
        return isinstance(exc, _PROGRAMMING_BOUNDARY_ERRORS)


    def _health_target(self) -> str:
        return str(self._config.get("gateway_url")
                   or self._config.get("api_url")
                   or self._config.get("endpoint") or "").strip()

    def _get_sdk(self) -> Any:
        if self._sdk is not None:
            return self._sdk
        with self._sdk_lock:
            if self._sdk is None:
                self._sdk = _load_e2b_sdk()
        return self._sdk

    def _get_client(self) -> AgentSphereClient:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    from . import _agentsphere_e2b_token

                    self._client = AgentSphereClient(
                        lambda: self._get_sdk(), self._config,
                        extension_factory=_agentsphere_e2b_token.extension)
        return self._client

    def _call_audited(self, op: str, fn, *, issue_id: str = "",
                      detail: dict | None = None):
        _start = time.monotonic()
        with _op_scope(op):
            try:
                result = fn()
            except Exception as exc:
                _reraise_programming_error(exc)
                duration = int((time.monotonic() - _start) * 1000)
                self._audit_external_call(
                    op, issue_id, "deny", duration,
                    {**(detail or {}), "error": _redact_text(exc, 200)})
                log.warning(
                    f"[agentsphere] {op} failed in {duration}ms: "
                    f"{_redact_text(exc, 120)}")
                raise
        duration = int((time.monotonic() - _start) * 1000)
        self._audit_external_call(
            op, issue_id, "allow", duration, detail or {})
        log.info(f"[agentsphere] {op} ok in {duration}ms")
        return result

    def _do_health_check(self):
        missing = _missing_required_fields(self._config)
        if missing:
            return (
                False,
                (f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                f"{', '.join(missing)} 未配置 (platform=agentsphere)"),
            )
        target = self._health_target()
        try:
            self._call_audited(
                "health", lambda: self._get_client().health_ping(),
                detail={"target": target})
        except Exception as exc:  # noqa: BLE001
            _reraise_programming_error(exc)
            reason = _reason_for_error(exc, target_url=target)
            log.warning(f"[agentsphere] health check failed: {reason}")
            return (False, reason)
        return (True, "")

    def create_sandbox(
        self,
        cwd: str = "",
        exec_backend: str = "",
        task_id: str = "",
        runtime_id: int | None = None,
        template_id: str = "",
        **kwargs,
    ) -> AgentSphereSandbox:
        issue_id = kwargs.get("issue_id", task_id)
        repo_key = kwargs.get("repo_key", "")
        user_id = kwargs.get("user_id", 0)
        envs = kwargs.get("envs")
        timeout = kwargs.get("timeout", self._config.get("timeout", _DEFAULT_TIMEOUT))
        tid = template_id or kwargs.get("template_id") or self._config.get("template_id") or ""
        target = resolve_template_target(self._config, tid)
        return AgentSphereSandbox(
            issue_id=issue_id,
            repo_key=repo_key,
            user_id=user_id,
            config=self._config,
            client=self._get_client(),
            template_id=target.get("template_id") or tid,
            template_engines=target.get("engines") or [],
            gateway_url=target.get("gateway_url") or "",
            sandbox_url=target.get("sandbox_url") or "",
            timeout=timeout,
            envs=envs,
            engine_type=kwargs.get("engine_type", ""),
            state_reporter=kwargs.get("state_reporter"),
            provider_id=coerce_provider_id(self._config.get("provider_id", 0)),
            purpose=kwargs.get("purpose", "task"),
            task_id=kwargs.get("task_id") or task_id,
            audit=self._audit_external_call,
            alert_engine=self._alert_engine,
        )

    def _new_connect_sandbox(self, client, *, sandbox_id: str, issue_id: str,
                             repo_key: str, target: dict, tid: str
                             ) -> AgentSphereSandbox:
        inst = AgentSphereSandbox(
            issue_id=issue_id,
            repo_key=repo_key,
            config=self._config,
            client=client,
            template_id=target.get("template_id") or tid,
            template_engines=target.get("engines") or [],
            gateway_url=target.get("gateway_url") or "",
            sandbox_url=target.get("sandbox_url") or "",
            timeout=self._config.get("timeout", _DEFAULT_TIMEOUT),
            provider_id=coerce_provider_id(self._config.get("provider_id", 0)),
            audit=self._audit_external_call,
            alert_engine=self._alert_engine,
        )
        inst._sandbox_id = sandbox_id
        return inst

    def _connect_template(self, inst: AgentSphereSandbox, sandbox_id: str,
                          tid: str, issue_id: str, _start: float
                          ) -> tuple[bool, Exception | None]:
        try:
            inst._do_connect(sandbox_id)
        except AgentSphereError as exc:
            if _is_not_found(exc) or _is_not_found(exc.__cause__ or exc):
                return False, exc
            self._audit_external_call(
                "connect_sandbox", issue_id, "deny",
                int((time.monotonic() - _start) * 1000),
                {"sandbox_id": sandbox_id, "error": str(exc)[:200]})
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            if _is_not_found(exc):
                return False, exc
            err = _classify_error(exc, template_id=tid)
            self._audit_external_call(
                "connect_sandbox", issue_id, "deny",
                int((time.monotonic() - _start) * 1000),
                {"sandbox_id": sandbox_id, "error": str(err)[:200]})
            raise err from exc
        return True, None

    def connect_sandbox(self, sandbox_id: str, issue_id: str = "",
                        repo_key: str = "") -> AgentSphereSandbox:
        _start = time.monotonic()
        client = self._get_client()
        first_error: AgentSphereError | None = None
        for tid in client.target_template_ids(""):
            target = resolve_template_target(self._config, tid)
            inst = self._new_connect_sandbox(
                client, sandbox_id=sandbox_id, issue_id=issue_id,
                repo_key=repo_key, target=target, tid=tid)
            ok, error = self._connect_template(
                inst, sandbox_id, tid, issue_id, _start)
            if not ok:
                first_error = error
                continue
            self._audit_external_call(
                "connect_sandbox", issue_id, "allow",
                int((time.monotonic() - _start) * 1000),
                {"sandbox_id": sandbox_id,
                 "template_id": target.get("template_id") or ""})
            return inst
        self._audit_external_call(
            "connect_sandbox", issue_id, "deny",
            int((time.monotonic() - _start) * 1000),
            {"sandbox_id": sandbox_id, "error": "not_found"})
        if first_error is not None:
            raise first_error
        raise AgentSphereRuntimeError(
            "runtime_error: sandbox connect returned no sandbox")

    def _do_kill_sandbox(self, sandbox_id: str) -> bool:
        _start = time.monotonic()
        try:
            result = self._get_client().kill_sandbox(sandbox_id)
            # None means the sandbox was already gone (404): idempotent success.
            absent = result is None
            ok = True if absent else bool(result)
        except Exception as exc:
            _reraise_programming_error(exc)
            self._audit_external_call(
                "kill_sandbox", sandbox_id, "deny",
                int((time.monotonic() - _start) * 1000),
                {"sandbox_id": sandbox_id, "error": str(exc)[:200]})
            raise
        self._audit_external_call(
            "kill_sandbox", sandbox_id, "allow" if ok else "deny",
            int((time.monotonic() - _start) * 1000),
            {"sandbox_id": sandbox_id, "absent": absent})
        return ok

    def cleanup(self) -> None:
        pass


class AgentSphereAdapter(E2BAdapterBase):
    platform = "agentsphere"
    display_name = "AgentSphere"
    priority = 150
    is_cloud = True
    materializes_repo = True

    MANIFEST: ClassVar[dict] = {
        "platform": "agentsphere",
        "display_name": "AgentSphere",
        "capabilities": [
            "create", "kill", "exec", "pty", "file_io",
            "list_templates", "health_check", "probe_engines",
        ],
        "config_schema": _PROVIDER_CONFIG_SCHEMA,
        "template_schema": _TEMPLATE_CONFIG_SCHEMA,
        "sdk": {
            "package": "e2b==2.42.0",
            "packages": [
                "e2b==2.42.0",
                "e2b-code-interpreter==2.9.1",
            ],
            "lazy": True,
        },
        "priority": 150,
        "min_worker_version": "",
        "materializes_repo": True,
    }

    _COMMON_FIELDS: ClassVar[set[str]] = {
        "api_url", "api_key", "max_sandboxes", "templates", "name", "platform",
        "provider_id", "grape_server_url", "grape_cli_token", "_comment", "_fields",
    }

    _PROVIDER_FIELDS: ClassVar[set[str]] = {
        "platform", "name", "api_url", "api_key", "gateway_url", "max_sandboxes",
        "timeout", "request_timeout", "secure", "provider_id", "templates", "template_id",
        "git_proxy_base",
        "grape_server_url", "grape_cli_token",
    }

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        return AgentSphereProvider(
            audit=audit, credential=credential,
            alert_engine=alert_engine, config=config)

    def parse_config_file(self, raw: dict):
        raw = raw or {}
        endpoint = str(raw.get("api_url") or raw.get("endpoint") or "")
        api_key = str(raw.get("api_key") or "")
        max_sandboxes = int(raw.get("max_sandboxes", _DEFAULT_MAX_SANDBOXES) or _DEFAULT_MAX_SANDBOXES)
        templates = _normalize_templates(raw.get("templates"), strict=False)
        extra: dict[str, Any] = {}
        for key, val in raw.items():
            if key in self._COMMON_FIELDS:
                continue
            if val is None:
                continue
            extra[key] = val
        extra.setdefault("secure", False)
        extra["secure"] = coerce_bool(extra.get("secure"))
        # Same rule as validate_extra_config: the gateway is HTTP-only, so a
        # config file must not smuggle ``secure=true`` past the form check.
        if extra.get("secure") is True:
            raise ValueError(
                "AgentSphere Gateway-ENVD 仅支持 HTTP，'安全连接' 必须关闭（secure=false）")
        return ParsedConfig(
            endpoint=endpoint,
            api_key=api_key,
            max_sandboxes=max_sandboxes,
            extra_config=extra,
            templates=templates,
        )

    def normalize_db_config(self, db_row: dict):
        row = db_row or {}
        schema = self.ui_schema()
        ui_fields = {f.name for g in schema.groups for f in g.fields}
        known = self._PROVIDER_FIELDS | ui_fields
        extra = row.get("extra_config", {})
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except (ValueError, TypeError):
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        cfg = {
            "platform": row.get("platform", "agentsphere"),
            "name": row.get("name", "agentsphere"),
            "api_url": row.get("endpoint", ""),
            "api_key": row.get("api_key", ""),
            "max_sandboxes": row.get("max_sandboxes", _DEFAULT_MAX_SANDBOXES),
            "provider_id": coerce_provider_id(
                row.get("provider_id", 0) or row.get("id", 0)),
        }
        filtered_extra: dict[str, Any] = {}
        for key, val in extra.items():
            if key not in known:
                log.warning(f"[agentsphere] unknown field '{key}' in db config, discarding")
                continue
            if key == "secure":
                val = coerce_bool(val)
                if val is True:
                    raise ValueError(
                        "AgentSphere Gateway-ENVD 仅支持 HTTP，'安全连接' 必须关闭（secure=false）")
            filtered_extra[key] = val
        cfg.update(filtered_extra)
        if "templates" in filtered_extra:
            cfg["templates"] = _normalize_templates(filtered_extra["templates"])
        cfg.setdefault("timeout", _DEFAULT_TIMEOUT)
        cfg.setdefault("request_timeout", _DEFAULT_REQUEST_TIMEOUT)
        cfg.setdefault("templates", [])
        # Spec: AgentSphere gateway-ENVD is HTTP-only; a missing field must mean
        # secure=false, not the client's historical True default.
        cfg.setdefault("secure", False)
        cfg["extra_config"] = dict(filtered_extra)
        return cfg

    def prepare_artifacts(self, config, workdir, provider_id) -> None:
        pass

    def validate_extra_config(self, raw: dict) -> dict:
        raw = raw or {}
        schema = self.ui_schema()
        ui_field_defs = {f.name: f for g in schema.groups for f in g.fields}
        # git_proxy_base is accepted from config/env but hidden from the form.
        known = (self._PROVIDER_FIELDS | set(ui_field_defs.keys())
                 | {"git_proxy_base"})
        result: dict[str, Any] = {}
        if raw.get("secure") is True:
            raise ValueError(
                "AgentSphere Gateway-ENVD 仅支持 HTTP，'安全连接' 必须关闭（secure=false）")
        for name, field in ui_field_defs.items():
            value = raw.get(name)
            if field.required and (value is None or value == ""):
                raise ValueError(f"字段 '{field.label or name}' 不能为空")
            if value is None or value == "":
                continue
            if field.type == "bool" and not isinstance(value, bool):
                raise ValueError(f"字段 '{field.label or name}' 必须是布尔值")
            if field.type == "number":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"字段 '{field.label or name}' 必须是数字")
                if float(value) <= 0:
                    raise ValueError(f"字段 '{field.label or name}' 必须大于 0")
            result[name] = value
        for key, value in raw.items():
            if key in known and key not in result and value is not None and value != "":
                result[key] = value
        if "templates" in result:
            result["templates"] = _normalize_templates(result["templates"], strict=True)
            if not result["templates"]:
                result.pop("templates", None)
        for key in raw:
            if key not in known:
                log.warning(f"[agentsphere] unknown extra_config field '{key}' discarded")
        warn_http_gateway_secure(result)
        return result

    def _provider_client(self, config: dict) -> AgentSphereProvider:
        return AgentSphereProvider(config=dict(config or {}))

    def health_check(self, config: dict) -> tuple:
        cfg = dict(config or {})
        target = str(cfg.get("gateway_url") or cfg.get("api_url")
                     or cfg.get("endpoint") or "").strip()
        missing = _missing_required_fields(cfg)
        if missing:
            return (
                False,
                (f"{HEALTH_FAILURE_CHECKER}: missing_config: "
                f"{', '.join(missing)} 未配置 (platform=agentsphere)"),
            )
        try:
            provider = self._provider_client(cfg)
            # Provider._do_health_check already writes the single audited span
            # and outcome for the external health probe; wrapping provider.health()
            # again here would duplicate audit events and turn failures into allow.
            result = provider.health()
            if hasattr(result, "healthy"):
                reason = str(getattr(result, "reason", "") or "")
                return (result.healthy is True, "" if result.healthy else reason)
            return (bool(result), "")
        except _PROGRAMMING_BOUNDARY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = _reason_for_error(exc, target_url=target)
            log.warning(f"[agentsphere] health_check failed: {reason}")
            return (False, reason)

    def list_templates(self, config: dict) -> list[dict] | None:
        provider = self._provider_client(config)
        try:
            client = provider._get_client()
            return provider._call_audited(
                "list_templates", client.list_templates,
                detail={"source": "adapter"})
        except AgentSphereSdkUnavailable:
            return None

    def list_sandboxes(self, config: dict) -> list[dict] | None:
        provider = self._provider_client(config)
        try:
            client = provider._get_client()
            return provider._call_audited(
                "list_sandboxes", client.list_sandboxes,
                detail={"source": "adapter"})
        except AgentSphereSdkUnavailable:
            return None

    def sandbox_metadata(self, config: dict, sandbox_id: str) -> dict | None:
        provider = self._provider_client(config)
        try:
            client = provider._get_client()
            return provider._call_audited(
                "sandbox_metadata", lambda: client.sandbox_metadata(sandbox_id),
                detail={"sandbox_id": sandbox_id, "source": "adapter"})
        except AgentSphereSdkUnavailable:
            return None
        except _PROGRAMMING_BOUNDARY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return None
            err = _classify_error(exc)
            log.warning(
                f"[agentsphere] sandbox_metadata {sandbox_id} failed "
                f"({err.code}): {err}")
            return None

    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool:
        provider = self._provider_client(config)
        try:
            # Provider._do_kill_sandbox is the single audit/telemetry boundary;
            # do not wrap the same external kill with a second _call_audited.
            result = provider.kill_sandbox(sandbox_id)
            # None means the sandbox was already absent: idempotent success.
            return True if result is None else bool(result)
        except _PROGRAMMING_BOUNDARY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[agentsphere] kill {sandbox_id} failed: {exc}")
            return False

    def ui_schema(self):
        schema_source = _PROVIDER_CONFIG_SCHEMA
        gateway = schema_source["gateway_url"]
        secure = schema_source["secure"]
        timeout = schema_source["timeout"]
        request_timeout = schema_source["request_timeout"]
        return FormSchema(groups=[
            FormGroup(title="连接", title_key="platform_group_connection", fields=[
                FormField(
                    name="gateway_url", type="text",
                    label=gateway["label"], label_key="platform_field_gateway_url",
                    default=gateway["default"], required=gateway["required"],
                    placeholder=gateway.get("placeholder", ""),
                    help="AgentSphere console > Public access > Public domain "
                         "(shared public entry).",
                    help_key="platform_field_gateway_url_help",
                ),
                FormField(
                    name="secure", type="bool",
                    label=secure["label"], label_key="platform_field_secure",
                    default=False, required=secure["required"],
                    help="AgentSphere Gateway-ENVD only speaks HTTP; keep this off.",
                    help_key="platform_field_secure_help",
                ),
            ]),
            FormGroup(title="运行时", title_key="platform_group_runtime", fields=[
                FormField(
                    name="timeout", type="number",
                    label=timeout["label"], label_key="platform_field_timeout",
                    default=timeout["default"], required=timeout["required"],
                    help="Sandbox lifetime cap in seconds, 3600 by default.",
                    help_key="platform_field_timeout_help",
                ),
                FormField(
                    name="request_timeout", type="number",
                    label=request_timeout["label"], label_key="platform_field_request_timeout",
                    default=request_timeout["default"],
                    required=request_timeout["required"],
                ),
            ]),
        ])

    def cleanup(self, provider_id: int | str, workdir: str) -> None:
        pass

    def build_transport(self, sandbox, hermes_bin: str, envs: dict):
        return AgentSphereTransport(sandbox, hermes_bin=hermes_bin, envs=envs)

    def probe_engines(self, config: dict, template_id: str = "") -> list | None:
        cfg = dict(config or {})
        target = resolve_template_target(cfg, template_id)
        tid = target.get("template_id") or ""
        if not tid:
            raise AgentSphereTemplateError("template_unavailable: template_id 不能为空")
        provider = AgentSphereProvider(config=cfg)
        inst = provider.create_sandbox(
            task_id=f"probe-{tid[:8]}", template_id=tid, purpose="probe")
        try:
            with inst:
                from src.domains.runtime.agents.sandbox.backends.cloud_base import (
                    probe_engines_or_raise)
                return probe_engines_or_raise(self, inst)
        finally:
            if not getattr(inst, "_killed", False):
                try:
                    inst.kill()
                except Exception as exc:  # noqa: BLE001
                    _reraise_programming_error(exc)
                    log.debug(f"[agentsphere] probe sandbox cleanup kill failed: {exc}")


PROVIDER = AgentSphereProvider
ADAPTER = AgentSphereAdapter()
