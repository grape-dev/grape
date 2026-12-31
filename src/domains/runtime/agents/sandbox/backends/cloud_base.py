from __future__ import annotations

import errno
import logging
import re
import time
from typing import Any, Callable, Iterator

from ..alert import SecurityCircuitBreaker, get_alert_stream_hub, wrap_streaming_audit
from ...common.audit import AuditEvent, AuditKind, now_iso



class ExecSession:

    def send_stdin(self, data) -> None:
        raise NotImplementedError

    def close_stdin(self) -> None:
        raise NotImplementedError

    def __iter__(self) -> Iterator[bytes]:
        raise NotImplementedError

    def wait(self, timeout=None) -> int:
        raise NotImplementedError

    def kill(self) -> None:
        raise NotImplementedError

    @property
    def pid(self) -> int:
        raise NotImplementedError


from ..types import (
    ExecutionMode, Capability, CredentialMode, CommandResult,
    ExecHandle, HealthStatus, UnsupportedCapability, SandboxState,
)
from .engine_strategies import SandboxContext, get_engine_plugin

log = logging.getLogger(__name__)

_HEALTH_TTL_HEALTHY = 30
_HEALTH_TTL_UNHEALTHY = 5

HEALTH_FAILURE_CHECKER = "checker_error"
HEALTH_FAILURE_UNREACHABLE = "unreachable"
HEALTH_FAILURE_PLATFORM = "platform_error"

_NETWORK_ERRNOS = frozenset({
    errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH,
    errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN,
})

_HTTP_STATUS_RE = re.compile(r"\bHTTP[ _-]?([45]\d{2})\b", re.IGNORECASE)


def _http_status_of(exc: BaseException) -> int:
    for attr in ("status_code", "http_status", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    val = getattr(resp, "status_code", None)
    if isinstance(val, int) and 100 <= val <= 599:
        return val
    m = _HTTP_STATUS_RE.search(str(exc) or "")
    return int(m.group(1)) if m else 0


def _is_network_failure(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    try:
        import socket
        if isinstance(exc, socket.gaierror):
            return True
    except ImportError as _ie:
        log.debug(f"network probe skipped socket import: {type(_ie).__name__}: {_ie}")
    if isinstance(exc, OSError) and exc.errno in _NETWORK_ERRNOS:
        return True
    try:
        import requests.exceptions as rex
        if isinstance(exc, (rex.ConnectTimeout, rex.ReadTimeout, rex.ConnectionError)):
            return True
        if isinstance(exc, rex.RequestException) and not isinstance(
                exc, (rex.SSLError, rex.InvalidURL, rex.HTTPError,
                      rex.MissingSchema, rex.InvalidSchema, rex.URLRequired)):
            return True
    except ImportError as _ie:
        log.debug(f"network probe skipped requests import: {type(_ie).__name__}: {_ie}")
    try:
        import httpx
        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError as _ie:
        log.debug(f"network probe skipped httpx import: {type(_ie).__name__}: {_ie}")
    return False


def _is_checker_failure(exc: BaseException) -> bool:
    if isinstance(exc, ImportError):
        return True
    if isinstance(exc, ValueError):
        return True
    try:
        import requests.exceptions as rex
        if isinstance(exc, (rex.SSLError, rex.InvalidURL)):
            return True
    except ImportError as _ie:
        log.debug(f"checker probe skipped requests import: {type(_ie).__name__}: {_ie}")
    return False


def health_failure_reason(exc: BaseException, *, target_url: str = "") -> str:
    _target = (target_url or "").strip()
    _exc_name = type(exc).__name__
    _detail = str(exc).strip() or _exc_name
    _at = f" @ {_target}" if _target else ""

    if isinstance(exc, ImportError):
        return (f"{HEALTH_FAILURE_CHECKER}: sdk_missing{_at}: "
                f"provider SDK unavailable ({_exc_name}: {_detail})")
    if _is_checker_failure(exc):
        return (f"{HEALTH_FAILURE_CHECKER}: {_exc_name}{_at}: {_detail}")
    if _is_network_failure(exc):
        return (f"{HEALTH_FAILURE_UNREACHABLE}: {_exc_name}{_at}: {_detail}")
    _status = _http_status_of(exc)
    if _status:
        return (f"{HEALTH_FAILURE_PLATFORM}: {_exc_name} HTTP {_status}{_at}: {_detail}")
    _module = type(exc).__module__ or ""
    if _module.split(".")[0] == "cubesandbox":
        return (f"{HEALTH_FAILURE_PLATFORM}: {_exc_name}{_at}: {_detail}")
    return (f"{HEALTH_FAILURE_CHECKER}: {_exc_name}{_at}: {_detail}")


def split_health_result(result) -> tuple[bool, str]:
    if isinstance(result, tuple):
        if not result:
            return False, ""
        healthy = bool(result[0])
        reason = str(result[1] or "").strip() if len(result) > 1 else ""
        return healthy, reason
    return bool(result), ""


_HEALTH_OK_STATUSES = frozenset({"ok", "healthy", "up", "running", "pass", "true", "success"})


def health_from_probe_result(result, *, target_url: str = "") -> tuple[bool, str]:
    _at = f" @ {target_url}" if target_url else ""
    if isinstance(result, dict):
        _status = result.get("status", result.get("state"))
        if _status is None:
            healthy = bool(result)
            return (healthy, "" if healthy else
                    f"{HEALTH_FAILURE_PLATFORM}: empty_response{_at}: "
                    f"health probe returned empty payload")
        _s = str(_status).strip().lower()
        if _s in _HEALTH_OK_STATUSES:
            return True, ""
        _code = result.get("code", result.get("status_code"))
        _code_part = f"HTTP {_code}" if isinstance(_code, int) and 100 <= _code <= 599 else ""
        return (False, f"{HEALTH_FAILURE_PLATFORM}: status={_s or '<empty>'}"
                       f"{' ' + _code_part if _code_part else ''}{_at}: "
                       f"platform health endpoint reported unhealthy")
    if isinstance(result, str):
        _s = result.strip().lower()
        if _s in _HEALTH_OK_STATUSES:
            return True, ""
        return (False, f"{HEALTH_FAILURE_PLATFORM}: status={_s or '<empty>'}{_at}: "
                       f"platform health endpoint reported unhealthy")
    healthy = bool(result)
    return (healthy, "" if healthy else
            f"{HEALTH_FAILURE_PLATFORM}: empty_response{_at}: health probe returned no payload")


class CloudSandboxBase:

    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(
        self,
        *,
        issue_id: str,
        repo_key: str,
        provider_name: str,
        platform: str = "",
        user_id: int = 0,
        engine_type: str = "",
        state_reporter: Callable | None = None,
        provider_id: "int | str" = 0,
        task_id: str = "",
        audit=None,
        alert_engine=None,
    ):
        self.issue_id = issue_id
        self.repo_key = repo_key
        self.provider_name = provider_name
        self.provider_id = provider_id
        self.platform = platform or provider_name
        self.user_id = user_id
        self._engine_type = engine_type
        self._task_id = task_id or ""
        self._audit = wrap_streaming_audit(audit)
        self._alert_engine = alert_engine
        self._security_breaker = None
        self._security_registered = False
        self._security_forced_trip = False
        if self._task_id and self._alert_engine is not None:
            self._security_breaker = SecurityCircuitBreaker(
                self._task_id, self._alert_engine,
                kill=self.kill, audit=self._audit)
        self._sandbox: Any = None
        self._sandbox_id: str | None = None
        self._credentials: dict[str, str] = {}
        self._init_envs: dict[str, str] = {}
        self._state_reporter = state_reporter
        self._llm_env: dict[str, str] = {}
        self._ctx: SandboxContext | None = None
        self._repo_url: str = ""
        self._bot_token: str = ""
        self._work_branch: str = ""
        self.state = SandboxState.ACTIVE
        self._killed = False


    def _report_state(self, *, state: str, last_refresh_at: str = "", agent_installed: int | None = None):
        if self._state_reporter is None:
            return None
        try:
            return self._state_reporter(
                state=state,
                sandbox_id=self._sandbox_id or "",
                issue_id=self.issue_id,
                repo_key=self.repo_key,
                provider=self.provider_name,
                provider_id=self.provider_id,
                last_refresh_at=last_refresh_at,
                agent_installed=agent_installed,
            )
        except Exception as e:
            log.warning(f"[{self.provider_name}] _report_state failed: {e}")
            return None

    def _post_create_hook(self) -> None:
        pass


    def __enter__(self) -> "CloudSandboxBase":
        log.info(f"[{self.provider_name}] creating new sandbox for issue {self.issue_id}")
        self._sandbox_id = self._do_create()
        self._report_state(state="creating")
        self._post_create_hook()
        try:
            self._init_sandbox()
        except Exception as e:
            log.error(f"[{self.provider_name}] _init_sandbox failed: {e}, killing sandbox")
            try:
                self._do_kill()
            except Exception:
                pass
            self._killed = True
            self._report_state(state="killed")
            raise
        self._report_state(state="running", agent_installed=1)
        self._register_security_breaker()
        return self

    def _register_security_breaker(self) -> None:
        if self._security_breaker is not None and self._task_id and not self._security_registered:
            get_alert_stream_hub().register(self._task_id, self._security_breaker)
            self._security_registered = True

    def _unregister_security_breaker(self) -> None:
        if self._security_breaker is not None and self._task_id and self._security_registered:
            get_alert_stream_hub().unregister(self._task_id, self._security_breaker)
            self._security_registered = False
            self._security_breaker.close()

    @property
    def security_tripped(self) -> bool:
        breaker = self._security_breaker
        if self._security_forced_trip:
            return True
        return bool(breaker is not None and breaker.tripped)

    def force_security_trip(self, reason: str = "") -> bool:
        self._security_forced_trip = True
        breaker = self._security_breaker
        if breaker is not None:
            try:
                breaker.trip_fail_closed(reason)
            except Exception as e:
                log.error(f"[{self.provider_name}] fail-closed trip failed: {e}")
        return self.security_tripped

    def ingest_security_event(self, event: dict) -> bool:
        if self._security_breaker is None:
            return False
        return self._security_breaker.process_event(event)

    def record_sandbox_event(self, kind: str, outcome: str = "allow", *,
                             host: str = "", method: str = "", path: str = "",
                             detail: dict | None = None) -> bool:
        event = {
            "ts": now_iso(),
            "task_id": self._task_id,
            "kind": kind,
            "outcome": outcome,
            "host": host,
            "method": method,
            "path": path,
            "detail": dict(detail or {}),
        }
        if self._audit is not None:
            try:
                try:
                    audit_kind = AuditKind(kind)
                except ValueError:
                    audit_kind = AuditKind.SANDBOX_ACCESS
                self._audit.log(AuditEvent(
                    ts=event["ts"], task_id=self._task_id,
                    kind=audit_kind,
                    outcome=outcome, host=host, method=method, path=path,
                    detail=event["detail"]))
            except Exception as e:
                log.warning(f"[{self.provider_name}] sandbox event audit failed: {e}")
        self.ingest_security_event(event)
        return self.security_tripped

    def apply_security_gate(self, kind: str, outcome: str = "allow", *,
                            host: str = "", method: str = "", path: str = "",
                            detail: dict | None = None) -> bool:
        self.record_sandbox_event(
            kind, outcome, host=host, method=method, path=path, detail=detail)
        return self.security_tripped

    def observe_stream_event(self, evt_type: str, data) -> bool:
        if evt_type != "tool_use" or not isinstance(data, dict):
            return False
        command = ""
        try:
            from src.domains.runtime.event_store import _extract_tool_command
            command = _extract_tool_command(data) or ""
        except Exception as e:
            log.debug(f"[{self.provider_name}] tool command extract failed: {e}")
        if command:
            try:
                from ..alert import command_security_event
                event = command_security_event(self._task_id, command)
            except Exception as e:
                log.warning(f"[{self.provider_name}] command security check failed: {e}")
                self.record_sandbox_event(
                    "policy_decision", "deny",
                    detail={"check": "command_guard",
                            "reason": f"command security check failed: {type(e).__name__}"})
                self.force_security_trip(
                    f"command_guard_unavailable:{type(e).__name__}")
                return True
            if event is not None:
                self.record_sandbox_event(
                    "policy_decision", "deny",
                    detail={"check": "command_guard", "reason": command})
                return self.security_tripped
        inp = data.get("input")
        if isinstance(inp, dict):
            path = inp.get("path") or inp.get("file_path") or inp.get("filePath") or ""
            if path:
                self.record_sandbox_event(
                    "sandbox_access", "allow", path=str(path),
                    detail={"op": "tool_use", "tool": data.get("tool") or ""})
        return self.security_tripped

    def __exit__(self, *exc) -> None:
        if self._sandbox_id and not self._killed:
            _killed = False
            try:
                _killed = bool(self.kill(on_exit=True))
            except Exception as _ke:
                log.warning(f"[{self.provider_name}] kill on exit failed for "
                            f"{self._sandbox_id}: {_ke}")
            if not _killed:
                self._report_state(state="kill_failed")
        try:
            self.cleanup()
        except Exception as _ce:
            log.warning(f"[{self.provider_name}] cleanup on exit failed: {_ce}")


    def bind_credential(self, name: str, *, value: str | None = None, vault_ref: str | None = None):
        if value is not None:
            self._credentials[name] = value
        elif vault_ref is not None:
            raise NotImplementedError(f"{self.provider_name} does not support vault_ref credential binding")

    def set_llm_env(self, env: dict[str, str]) -> None:
        self._llm_env = dict(env)


    @property
    def sandbox_id(self) -> str:
        if not self._sandbox_id:
            raise RuntimeError("sandbox not entered yet")
        return self._sandbox_id

    @property
    def capabilities(self) -> set[Capability]:
        return {Capability.STREAMING_STDOUT}

    @property
    def credential_mode(self) -> CredentialMode:
        return CredentialMode.ENVS

    def supports_pty(self) -> bool:
        return False


    def pty_create(self, rows: int = 50, cols: int = 200,
                   cwd=None, envs=None, timeout=None) -> "ExecSession":
        raise RuntimeError(f"{type(self).__name__} does not support PTY")


    def _do_create(self) -> str:
        raise NotImplementedError

    def _do_connect(self, sandbox_id: str) -> None:
        raise NotImplementedError

    def _do_kill(self) -> bool:
        raise NotImplementedError

    def _do_refresh(self, duration: int | None = None) -> None:
        raise NotImplementedError

    def _do_is_running(self) -> bool:
        raise NotImplementedError

    def _do_reconnect(self) -> None:
        raise NotImplementedError

    @property
    def engine_type(self) -> str:
        return self._engine_type


    @property
    def supports_long_cmd(self) -> bool:
        return False

    @property
    def needs_entry_point_wrapper(self) -> bool:
        return False


    def run_cmd(self, cmd: str, timeout: int = 60) -> tuple[int, str]:
        raise NotImplementedError

    def run_long_cmd(self, cmd: str, timeout: int) -> tuple[int, str]:
        return self.run_cmd(cmd, timeout=timeout)

    def write_file(self, path: str, content: str | bytes) -> None:
        raise NotImplementedError

    def get_home(self) -> str:
        raise NotImplementedError

    def check_environment(self) -> None:
        pass


    def _make_context(self) -> SandboxContext:
        return SandboxContext(
            name=self.provider_name,
            platform=self.platform,
            supports_long_cmd=self.supports_long_cmd,
            needs_entry_point_wrapper=self.needs_entry_point_wrapper,
            run_cmd=self.run_cmd,
            run_long_cmd=self.run_long_cmd,
            write_file=self.write_file,
            get_home=self.get_home,
            check_environment=self.check_environment,
            repo_url=self._repo_url,
            bot_token=self._bot_token,
            work_branch=self._work_branch,
        )

    @property
    def ctx(self) -> SandboxContext:
        if self._ctx is None:
            self._ctx = self._make_context()
        return self._ctx


    def _init_sandbox(self) -> None:
        if not self._sandbox:
            raise RuntimeError("sandbox not created")

        ctx = self.ctx

        ctx.check_environment()

        ctx.llm_cred = self._extract_llm_cred()

        plugin = get_engine_plugin(self._engine_type)
        if plugin:
            plugin.installer.install(ctx)
            log.info(f"[{self.provider_name}] engine '{self._engine_type}' installed for {self._sandbox_id}")
        else:
            log.warning(f"[{self.provider_name}] no installer for engine_type='{self._engine_type}', skipping install")

        if plugin:
            plugin.configurator.configure(ctx)
            log.info(f"[{self.provider_name}] engine config applied for {self._sandbox_id}")

        self._sync_env_vars()

    def _extract_llm_cred(self) -> dict | None:
        _llm = self._llm_env or {}
        if _llm.get("_LLM_API_KEY"):
            return {
                "provider": _llm.get("_LLM_PROVIDER", ""),
                "api_key": _llm.get("_LLM_API_KEY", ""),
                "base_url": _llm.get("_LLM_BASE_URL", ""),
                "model": _llm.get("_LLM_MODEL", ""),
            }
        return None

    def _sync_env_vars(self) -> None:
        for k, v in self.ctx.env_vars.items():
            self._credentials[k] = v
            self._init_envs[k] = v


    def is_running(self) -> bool:
        return self._do_is_running()

    def reconnect(self) -> None:
        self._do_reconnect()

    def refresh(self, duration: int = 300) -> None:
        self._do_refresh(duration)
        _res = self._report_state(state="running", agent_installed=1)
        if isinstance(_res, dict) and _res.get("skipped"):
            log.warning(f"[{self.provider_name}] renewal report abandoned for "
                        f"{self._sandbox_id or '-'}: ledger state={_res.get('state') or '-'}")

    def kill(self, *, on_exit: bool = False) -> bool:
        if self._killed:
            return True
        result = self._do_kill()
        if result:
            self._killed = True
            self._unregister_security_breaker()
            self._report_state(state="killed")
            _sid = self._sandbox_id or ""
            if _sid:
                try:
                    from ..ledger import get_ledger
                    _lg = get_ledger()
                    if _lg is not None:
                        _lg.set_state(_sid, "killed")
                except Exception as _le:
                    log.debug(f"[{self.provider_name}] ledger kill write failed: {_le}")
        else:
            if not on_exit:
                self._report_state(state="running")
        return result

    def send_stdin(self, data: str | bytes) -> None:
        raise NotImplementedError(f"{self.provider_name} send_stdin not implemented")

    def close_stdin(self) -> None:
        raise NotImplementedError(f"{self.provider_name} close_stdin not implemented")


    def read_file(self, path: str) -> str:
        raise NotImplementedError(f"{self.provider_name} read_file not implemented")

    def list_files(self, path: str) -> list:
        raise NotImplementedError(f"{self.provider_name} list_files not implemented")

    def run_command(self, cmd: str, merge_credentials: bool = True, **kwargs) -> ExecHandle:
        envs = dict(kwargs.pop("envs", None) or {})
        if merge_credentials:
            envs.update(self._credentials)
        kwargs["envs"] = envs
        return self._do_run_command(cmd, **kwargs)

    def _do_run_command(self, cmd: str, **kwargs) -> ExecHandle:
        raise NotImplementedError(f"{self.provider_name} _do_run_command not implemented")


    def configure_repo(self, *, repo_url: str, bot_token: str,
                       work_branch: str, username: str = "") -> None:
        self._repo_url = repo_url
        self._bot_token = bot_token
        self._work_branch = work_branch
        self._clone_username = username

    @property
    def repo_dir(self) -> str:
        return ""

    @property
    def skill_dir(self) -> str:
        return ""

    def cleanup(self) -> None:
        self._unregister_security_breaker()

    def is_active(self) -> bool:
        return self._sandbox_id is not None and self._do_is_running()


class CloudProviderBase:

    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(self, *, audit=None, credential=None, alert_engine=None):
        self._audit = audit
        self._credential = credential
        self._alert_engine = alert_engine
        self._health_cache: HealthStatus | None = None
        self._health_cache_time: float = 0.0

    def _audit_external_call(self, op: str, task_id: str, outcome: str,
                             duration_ms: int, detail: dict | None = None) -> None:
        if not self._audit:
            return
        from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind, now_iso
        try:
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=task_id or "",
                kind=AuditKind.SANDBOX_ACCESS, outcome=outcome,
                detail={"op": op, "duration_ms": duration_ms, **(detail or {})}))
        except Exception as e:
            log.warning(f"[cloud] external call audit write failed (op={op}): {e}")

    def is_available(self) -> bool:
        return self.is_configured() and self.health().healthy

    def health(self) -> HealthStatus:
        now = time.time()
        if self._health_cache:
            ttl = _HEALTH_TTL_HEALTHY if self._health_cache.healthy else _HEALTH_TTL_UNHEALTHY
            if (now - self._health_cache_time) < ttl:
                return self._health_cache

        try:
            healthy, reason = split_health_result(self._do_health_check())
            if healthy:
                reason = ""
            elif not reason:
                _target = self._health_target()
                reason = (f"{HEALTH_FAILURE_CHECKER}: no_detail"
                          f"{f' @ {_target}' if _target else ''}: "
                          f"provider '{self.provider_name}' reported unhealthy "
                          f"without exception detail")
            self._health_cache = HealthStatus(healthy=healthy, last_check=now, reason=reason)
        except Exception as e:
            if self._should_reraise(e):
                raise
            reason = health_failure_reason(e, target_url=self._health_target())
            log.warning(f"[{self.provider_name}] health check failed: {reason}")
            self._health_cache = HealthStatus(healthy=False, last_check=now, reason=reason)

        self._health_cache_time = now
        return self._health_cache

    def _should_reraise(self, exc: BaseException) -> bool:
        """Hook: subclasses may surface contract/programming errors.

        Default keeps the historical behavior (mask into unhealthy / False).
        """
        return False

    def _health_target(self) -> str:
        return ""

    def _do_health_check(self):
        raise NotImplementedError

    def is_configured(self) -> bool:
        raise NotImplementedError

    def isolation_level(self):
        from ..types import IsolationLevel
        return IsolationLevel.MICROVM

    def create_sandbox(self, cwd="", exec_backend="", task_id="", runtime_id=None, template_id="", **kwargs):
        raise NotImplementedError

    def connect_sandbox(self, sandbox_id: str, issue_id: str = "", repo_key: str = ""):
        raise NotImplementedError

    def kill_sandbox(self, sandbox_id: str) -> bool:
        if not hasattr(self, '_do_kill_sandbox'):
            return self._legacy_kill_sandbox(sandbox_id)
        try:
            result = self._do_kill_sandbox(sandbox_id)
            log.info(f"[{self.provider_name}] kill_sandbox: {sandbox_id} result={result}")
            return result
        except Exception as e:
            if self._should_reraise(e):
                raise
            err_str = str(e).lower()
            if "not found" in err_str or "404" in err_str or "does not exist" in err_str:
                log.info(f"[{self.provider_name}] kill_sandbox: {sandbox_id} already gone (not found), marking as killed")
                return True
            log.error(f"[{self.provider_name}] kill_sandbox {sandbox_id} failed: {e}")
            return False

    def _legacy_kill_sandbox(self, sandbox_id: str) -> bool:
        raise NotImplementedError(f"{self.provider_name} must implement _do_kill_sandbox or kill_sandbox")


_PROBE_VERSION_TIMEOUT = 30


class ProbeEngineTimeout(RuntimeError):
    pass


class ProbeEngineTransient(RuntimeError):
    def __init__(self, message: str = "", engines: list | None = None):
        super().__init__(message)
        self.engines = list(engines or [])


_PROBE_MISS_MARKS = ("command not found", "no such file", "is not recognized")


def _is_definitive_probe_miss(engine: str, output_lower: str) -> bool:
    if any(mark in output_lower for mark in _PROBE_MISS_MARKS):
        return True
    # Shell "not found" is only a definitive binary miss when it names the probed
    # engine (e.g. "hermes: not found"); transport errors such as
    # "sandbox was not found" must stay inconclusive.
    return f"{str(engine).lower()}: not found" in output_lower


def probe_engines_or_raise(adapter, inst) -> list:
    _meta: dict = {}
    engines = adapter._probe_engines_shell(inst, _meta) or []
    if _meta.get("inconclusive"):
        _errors = "; ".join(_meta.get("errors") or []) or "inconclusive"
        if engines:
            _names = ", ".join(
                str(e.get("engine") or "?") for e in engines if isinstance(e, dict))
            raise ProbeEngineTransient(
                f"engine probe inconclusive (partial engines: {_names or 'unknown'}): {_errors}",
                engines=engines)
        raise ProbeEngineTransient(f"engine probe inconclusive: {_errors}")
    return engines


class E2BAdapterBase:

    _PROBE_WHITELIST = tuple(
        __import__("src.domains.runtime.engine.descriptor", fromlist=["get_registry"])
        .get_registry().sandbox_probe_engines()
    )

    @staticmethod
    def _box_acp_deep_check(engine_name: str) -> bool:
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().sandbox_acp_deep_check(engine_name)

    def _probe_engines_shell(self, sandbox, meta: dict) -> list:
        if not isinstance(meta, dict):
            raise TypeError("probe metadata must be a dict")
        out = []
        # A dead CubeProxy/agent stream (incomplete chunked read, 502, "sandbox was not
        # found") or a cold-start ACP handshake must not be reported as "engine absent".
        # Same-sandbox retries are unreliable once the process stream is broken; callers
        # probe through probe_engines_or_raise(), which always supplies a fresh meta
        # dict and turns an inconclusive empty result into ProbeEngineTransient.
        _inconclusive = False
        _errors: list[str] = []
        for engine in self._PROBE_WHITELIST:
            try:
                ec, ver = sandbox.run_cmd(f"{engine} --version 2>&1 | head -1", timeout=_PROBE_VERSION_TIMEOUT)
                _v = (ver or "").strip().splitlines()[0][:64] if (ver or "").strip() else ""
                _vl = _v.lower()
                if _is_definitive_probe_miss(engine, _vl) or (ec == 127 and not _v):
                    # definitive miss: the engine binary is not installed
                    continue
                if not (ec == 0 and _v):
                    raise RuntimeError(f"{engine} --version returned rc={ec} output={_v[:120]!r}")
                if self._box_acp_deep_check(engine):
                    _acp_ok = False
                    try:
                        _b64 = "eyJqc29ucnBjIjogIjIuMCIsICJpZCI6IDEsICJtZXRob2QiOiAiaW5pdGlhbGl6ZSIsICJwYXJhbXMiOiB7InByb3RvY29sVmVyc2lvbiI6IDEsICJjbGllbnRJbmZvIjogeyJuYW1lIjogImdyYXBlLXByb2JlIiwgInZlcnNpb24iOiAiMS4wIn0sICJjYXBhYmlsaXRpZXMiOiB7fX19CnsianNvbnJwYyI6ICIyLjAiLCAiaWQiOiAyLCAibWV0aG9kIjogInNlc3Npb24vbmV3IiwgInBhcmFtcyI6IHt9fQo="
                        _handshake = ("(printf '%s' '" + _b64 + "' | base64 -d; sleep 40) | "
                                      "timeout 60 hermes acp 2>/dev/null | grep -c jsonrpc")
                        _aec, _aout = sandbox.run_cmd(_handshake, timeout=70)
                        _cnt = 0
                        try:
                            _cnt = int(((_aout or "").strip().splitlines() or ["0"])[-1])
                        except Exception:
                            _cnt = 0
                        _acp_ok = (_aec == 0 and _cnt >= 1)
                    except Exception:
                        _acp_ok = False
                    if not _acp_ok:
                        log.warning(f"[engine-probe] ACP deep check failed for {engine} "
                                    f"— not registering it this round")
                        _inconclusive = True
                        _errors.append(f"{engine}: ACP deep check failed")
                        continue
                out.append({"engine": engine, "version": _v, "source": "shell"})
            except Exception as _e:
                if self._is_probe_timeout(_e):
                    log.warning(f"[engine-probe] {engine} --version timeout after "
                                f"{_PROBE_VERSION_TIMEOUT}s — likely cold start, "
                                f"retry with a fresh sandbox: {_e}")
                    meta["inconclusive"] = True
                    meta["errors"] = [f"{engine}: version probe timeout: {_e}"]
                    raise ProbeEngineTimeout(f"{engine} version probe timed out") from _e
                log.warning(f"engine probe failed for one engine, keep batch: {_e}")
                _inconclusive = True
                _errors.append(f"{engine}: {_e}")
                continue
        meta["inconclusive"] = bool(_inconclusive)
        meta["errors"] = _errors
        return out

    @staticmethod
    def _is_probe_timeout(exc: BaseException) -> bool:
        seen: set = set()
        cur: BaseException | None = exc
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if isinstance(cur, (TimeoutError,)):
                return True
            if isinstance(cur, OSError) and getattr(cur, "errno", None) == errno.ETIMEDOUT:
                return True
            if "timeout" in type(cur).__name__.lower():
                return True
            cur = cur.__cause__ or cur.__context__
        return False

    def probe_engines(self, config: dict, template_id: str = "") -> list | None:
        return []


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
