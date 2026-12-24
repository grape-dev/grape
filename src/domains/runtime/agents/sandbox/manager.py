from __future__ import annotations

import os
import logging
import time
import threading
from datetime import datetime, timezone
from typing import Callable, Mapping

from .api import Sandbox, SandboxProvider
from .types import SandboxMode, ExecutionMode
from .errors import SandboxUnavailableError, SandboxProviderUnavailable
from .credential import CredentialStrategy, NullCredentialStrategy
from .isolation.seccomp import SeccompProgram, NullSeccompProgram
from .alert import AlertEngine, NullAlertEngine
from .sandbox_context import SandboxContext
from src.domains.runtime.agents.common.audit import AuditListener, NullAuditLogger, AuditEvent, AuditKind
from src.kernel.endpoint_guard import (EndpointGuardError,
                                       validate_provider_endpoint_url)

log = logging.getLogger("devops-bot")


class SandboxManager:

    def __init__(
        self, *,
        env: Mapping[str, str] | None = None,
        audit: AuditListener | None = None,
        credential: CredentialStrategy | None = None,
        seccomp: SeccompProgram = NullSeccompProgram(),
        alert_engine=None,
        registry: Mapping[str, Callable] | None = None,
        repo=None,
    ):
        self._env = dict(env) if env else dict(os.environ)
        self._audit = audit or NullAuditLogger()
        self._credential = credential or NullCredentialStrategy()
        self._seccomp = seccomp
        self._alert_engine = alert_engine
        self._registry = registry or self._default_registry()
        self._repo = repo
        self._provider: SandboxProvider | None = None
        self._template_id = ""
        self._provider_resolved = False
        self._provider_cache: dict[str, tuple] = {}
        self._provider_cache_lock = threading.Lock()
        self._provider_configs: dict = {}

    @property
    def provider(self) -> SandboxProvider | None:
        if not self._provider_resolved:
            from .detect import detect_capabilities
            caps = detect_capabilities(self._env)
            self._provider, self._template_id = self._select_provider(caps)
            self._provider_resolved = True
        return self._provider

    def reset_provider(self):
        self._provider = None
        self._provider_resolved = False

    def set_provider_configs(self, configs: dict) -> None:
        self._provider_configs = configs

    def invalidate_provider_cache(self) -> None:
        self._provider_cache.clear()

    def get_sandbox_mode(self, exec_backend: str, runtime_id: int | None = None) -> SandboxMode:
        if exec_backend in ("chat",):
            return SandboxMode.DISABLED

        from src.domains.runtime.agents.sandbox.config_sync import get_config_sync
        _cs = get_config_sync()
        _agent_sandbox = _cs.get("agent_sandbox").lower()
        if _agent_sandbox in ("off", "disabled", "false", "0", "no"):
            return SandboxMode.DISABLED

        import os as _os
        _worker_mode = _os.environ.get("WORKER_MODE", "").lower()
        if not _worker_mode:
            _rts = _os.environ.get("RUNTIME_SERVER_URL", "")
            _is_local = ("localhost" in _rts) or ("127.0.0.1" in _rts) or _rts.startswith("127.")
        else:
            _is_local = (_worker_mode == "local")

        if _is_local and runtime_id is not None:
            try:
                if self._repo is None:
                    from .repository import SandboxRepository
                    self._repo = SandboxRepository()
                mode_str, degrade_str = self._repo.query_sandbox_config(runtime_id, exec_backend)
                if mode_str:
                    if mode_str == "disabled":
                        return SandboxMode.DISABLED
                    if mode_str == "required":
                        return SandboxMode.REQUIRED
                    if degrade_str == "strict":
                        return SandboxMode.REQUIRED
                    return SandboxMode.PREFERRED
            except Exception as e:
                log.warning(f"get_sandbox_mode DB error (defaulting to REQUIRED): {e}")
            return SandboxMode.REQUIRED

        env_mode = _cs.get("sandbox_mode").lower()
        if env_mode in ("disabled", "off"):
            return SandboxMode.DISABLED
        if env_mode in ("preferred", "optional"):
            return SandboxMode.PREFERRED
        return SandboxMode.REQUIRED

    def prepare(
        self, exec_backend: str, cwd: str, ctx: SandboxContext,
        state_reporter: Callable | None = None,
        llm_env: dict[str, str] | None = None,
        server_env: dict[str, str] | None = None,
    ) -> Sandbox:
        if not ctx.task_id:
            log.warning("prepare: ctx.task_id is empty (local direct mode?), proceeding with caution")

        mode = self.get_sandbox_mode(exec_backend, ctx.runtime_id or None)
        if mode == SandboxMode.DISABLED:
            return self._create_null("sandbox_mode=disabled")

        from src.domains.runtime.agents.sandbox.config_sync import get_config_sync
        _cs = get_config_sync()
        _engine_sandbox = _cs.get_engine_sandbox(exec_backend).lower()
        if _engine_sandbox not in ("1", "true", "on", "yes"):
            log.warning(
                f"sandbox disabled by config (engine_sandbox={_engine_sandbox} "
                f"backend={exec_backend}, mode={mode.value})")
            self._audit.log(AuditEvent(
                ts=self._now(), task_id=ctx.task_id,
                kind=AuditKind.POLICY_DECISION, outcome="degrade",
                detail={"reason": f"engine_sandbox=off (engine={exec_backend})",
                        "backend": exec_backend, "mode": mode.value}))
            return self._create_null(f"engine_sandbox=off ({exec_backend})")

        provider, _template_id = self._select_provider_from_context(ctx, exec_backend)

        if provider is None or not provider.is_available():
            if mode == SandboxMode.REQUIRED:
                self._audit.log(AuditEvent(
                    ts=self._now(), task_id=ctx.task_id,
                    kind=AuditKind.POLICY_DECISION, outcome="deny",
                    detail={"reason": "provider unavailable, mode=required"}))
                raise SandboxUnavailableError(
                    f"沙箱不可用，sandbox_mode=required 拒绝执行")
            self._audit.log(AuditEvent(
                ts=self._now(), task_id=ctx.task_id,
                kind=AuditKind.POLICY_DECISION, outcome="degrade",
                detail={"reason": "bwrap unavailable, mode=preferred",
                        "backend": exec_backend}))
            log.warning(
                f"sandbox degraded: provider unavailable "
                f"(backend={exec_backend}, mode=preferred)")
            return self._create_null("provider unavailable")

        _engine_type = ctx.engine_type
        if not _engine_type and exec_backend:
            from src.domains.runtime.engine.agent import backend_for_engine
            _engine_type = backend_for_engine(exec_backend)
            if _engine_type:
                log.warning(f"prepare: ctx.engine_type empty, fallback to {_engine_type}")
            else:
                log.error(f"prepare: backend_for_engine returned empty for '{exec_backend}', engine_type unknown")

        log.info(f"prepare: ctx task_id={ctx.task_id} issue_id={ctx.issue_id} repo_key={ctx.repo_key} "
                 f"user_id={ctx.user_id} engine_type={_engine_type} provider={ctx.sandbox_provider or 'bwrap'}")

        _template_id = self._assert_provider_template(ctx, _engine_type, _template_id)

        sandbox = provider.create_sandbox(
            cwd=cwd, exec_backend=exec_backend, task_id=ctx.task_id,
            runtime_id=ctx.runtime_id or None,
            issue_id=ctx.issue_id, repo_key=ctx.repo_key, user_id=ctx.user_id,
            template_id=_template_id, engine_type=_engine_type,
            state_reporter=state_reporter,
            skill_name=ctx.skill_name, skill_id=ctx.skill_id,
        )
        if llm_env:
            _set_llm = getattr(sandbox, "set_llm_env", None)
            if callable(_set_llm):
                _set_llm(llm_env)
            else:
                log.debug("sandbox %s has no set_llm_env; skip", type(sandbox).__name__)
        if server_env:
            _init_envs = getattr(sandbox, "_init_envs", None)
            if isinstance(_init_envs, dict):
                _init_envs.update(server_env)
        return sandbox

    def _assert_provider_template(self, ctx: SandboxContext, engine_type: str,
                                  template_id: str) -> str:
        _pid = str(getattr(ctx, "provider_id", "") or "").strip()
        _tid = str(template_id or "").strip()
        if not _pid or not _tid:
            return _tid
        _engine = str(engine_type or getattr(ctx, "engine_type", "") or "").strip()
        try:
            from src.domains.contracts.sandbox_registry_contract import sandbox_template_ready
            _ok, _why = sandbox_template_ready(_pid, _engine, _tid)
        except Exception as e:
            log.warning(f"prepare: provider template readiness probe failed "
                        f"(provider_id={_pid} template={_tid}): {e}")
            return _tid
        if not _ok:
            _msg = (f"provider template unavailable: provider_id={_pid} "
                    f"engine_type={_engine or '-'} template={_tid} reason={_why}")
            log.error(f"prepare: {_msg}")
            from .errors import SandboxProviderConfigError
            raise SandboxProviderConfigError(
                _msg, provider_id=_pid, template_id=_tid, engine_type=_engine)
        return _tid

    def _select_provider_from_context(self, ctx: SandboxContext, exec_backend: str) -> tuple[SandboxProvider | None, str]:
        _provider_id = str(getattr(ctx, "provider_id", "") or "").strip()
        if _provider_id in ("0", "None", "none"):
            _provider_id = ""
        _sandbox_provider = str(getattr(ctx, "sandbox_provider", "") or "").strip()
        _ctx_platform = str(getattr(ctx, "platform", "") or "").strip()
        _local_marks = ("", "bwrap", "local", "none", "disabled")
        _has_task_provider = bool(_provider_id) or (
            _sandbox_provider.lower() not in _local_marks
        ) or (
            _ctx_platform.lower() not in _local_marks
        )

        if _has_task_provider:
            _endpoint_code = ""
            _reason = ""
            if _provider_id:
                _cfg_key = int(_provider_id) if _provider_id.isdigit() else _provider_id
                _cfg = (self._provider_configs.get(_cfg_key)
                        or self._provider_configs.get(_provider_id) or {})
                _platform = (_cfg.get("platform", "") or _ctx_platform
                             or self._get_default_cloud_platform() or "")
                _cache_key = f"pid:{_provider_id}"
            else:
                _cfg = self._provider_configs.get(_sandbox_provider, {}) or {}
                _platform = _sandbox_provider or _ctx_platform
                _cache_key = _sandbox_provider or f"plat:{_ctx_platform}"

            _endpoint_ok = True
            if _cfg:
                try:
                    validate_provider_endpoint_url(
                        str(_cfg.get("api_url") or _cfg.get("endpoint") or ""))
                except EndpointGuardError as _ee:
                    _endpoint_ok = False
                    _endpoint_code = _ee.code
                    log.error(f"[provider-endpoint] rejected "
                              f"provider={_provider_id or _sandbox_provider} "
                              f"platform={_platform} stage=sandbox-manager "
                              f"code={_ee.code} reason={_ee.message}")

            if _endpoint_ok:
                with self._provider_cache_lock:
                    _cached = self._provider_cache.get(_cache_key)
                    _now = time.time()
                    if _cached and (_now - _cached[1] < 60):
                        return (_cached[0], ctx.template_id)

                    factory = self._registry.get(_platform)
                    if not factory:
                        _reason = "not_in_registry"
                        log.error(
                            f"cloud provider '{_platform}' not in registry "
                            f"(registered={list(self._registry.keys())}), fail-closed "
                            f"(no local bwrap fallback)"
                        )
                    else:
                        provider = factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine, config=_cfg)
                        if hasattr(provider, 'is_configured') and hasattr(provider, 'health'):
                            if provider.is_configured():
                                if provider.health().healthy:
                                    self._provider_cache[_cache_key] = (provider, _now)
                                    return (provider, ctx.template_id)
                                _reason = "health_failed"
                            else:
                                _reason = "not_configured"
                        elif provider.is_available():
                            self._provider_cache[_cache_key] = (provider, _now)
                            return (provider, ctx.template_id)
                        else:
                            _reason = "unavailable"
                        if _reason:
                            log.warning(
                                f"cloud provider '{_platform}' (provider_id={_provider_id}) "
                                f"not available: reason={_reason}")
            else:
                _reason = f"endpoint_rejected:{_endpoint_code}"

            self._raise_provider_unavailable(
                ctx, provider_id=_provider_id, platform=_platform,
                reason=_reason, endpoint_code=_endpoint_code)

        from .detect import detect_capabilities
        caps = detect_capabilities(self._env)
        if caps.get("bwrap_available"):
            factory = self._registry["bwrap"]
            return (factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine), "")

        return (None, "")

    def _raise_provider_unavailable(self, ctx: SandboxContext, *, provider_id: str,
                                    platform: str, reason: str,
                                    endpoint_code: str = "") -> None:
        _pid = str(provider_id or "")
        _pf = str(platform or "")
        _msg = (f"cloud sandbox provider unavailable (fail-closed): "
                f"provider_id={_pid or '-'} platform={_pf or '-'} reason={reason}")
        log.error(f"[provider-unavailable] {_msg} task_id={ctx.task_id or '-'}")
        try:
            self._audit.log(AuditEvent(
                ts=self._now(), task_id=ctx.task_id,
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail={"reason": "provider_unavailable", "provider_id": _pid,
                        "platform": _pf, "detail": reason}))
        except Exception as e:
            log.warning(f"[provider-unavailable] audit log failed: {e}")
        raise SandboxProviderUnavailable(
            _msg, provider_id=_pid, platform=_pf, reason=reason,
            endpoint_code=endpoint_code)

    def _select_provider(self, caps: dict, exec_backend: str = "", runtime_id: int | None = None) -> tuple[SandboxProvider | None, str]:
        cloud_provider, template_id = self._select_cloud_provider(caps, exec_backend=exec_backend, runtime_id=runtime_id)
        if cloud_provider is not None:
            return (cloud_provider, template_id)

        if caps.get("bwrap_available"):
            factory = self._registry["bwrap"]
            return (factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine), "")

        if caps.get("allow_unsandboxed"):
            factory = self._registry.get("null")
            if factory:
                return (factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine), "")

        return (None, "")

    def _select_cloud_provider(self, caps: dict, exec_backend: str = "", runtime_id: int | None = None) -> tuple[SandboxProvider | None, str]:
        cache_key = f"{runtime_id or 0}:{exec_backend}"
        if not hasattr(self, '_cloud_provider_cache'):
            self._cloud_provider_cache = {}
            self._cloud_provider_cache_time = {}

        import time as _time
        now = _time.time()
        cached = self._cloud_provider_cache.get(cache_key)
        cached_time = self._cloud_provider_cache_time.get(cache_key, 0.0)
        if cached and (now - cached_time) < 60:
            return cached

        template_id = ""
        provider_name = ""
        try:
            if self._repo is None:
                from .repository import SandboxRepository
                self._repo = SandboxRepository()
            _scope_pid = ""
            try:
                if runtime_id is not None:
                    _ri = self._repo.query_runtime_info(runtime_id) or {}
                    _scope_pid = str(_ri.get("provider_id") or "")
            except Exception as _re:
                log.warning(f"_select_cloud_provider: runtime_info probe failed "
                            f"(runtime_id={runtime_id}): {_re}")
            template_id, provider_name = self._repo.query_sandbox_template(
                exec_backend, runtime_id, provider_id=_scope_pid)
        except Exception:
            pass

        if not provider_name:
            self._cloud_provider_cache[cache_key] = (None, "")
            self._cloud_provider_cache_time[cache_key] = now
            return (None, "")

        factory = self._registry.get(provider_name)
        if not factory:
            log.error(f"cloud provider '{provider_name}' not in registry (registered={list(self._registry.keys())})")
            self._cloud_provider_cache[cache_key] = (None, "")
            self._cloud_provider_cache_time[cache_key] = now
            return (None, "")

        provider = factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine)

        if hasattr(provider, 'is_configured') and hasattr(provider, 'health'):
            if provider.is_configured() and provider.health().healthy:
                result = (provider, template_id)
                self._cloud_provider_cache[cache_key] = result
                self._cloud_provider_cache_time[cache_key] = now
                return result
            else:
                log.warning(f"cloud provider '{provider_name}' not available")
        else:
            if provider.is_available():
                result = (provider, template_id)
                self._cloud_provider_cache[cache_key] = result
                self._cloud_provider_cache_time[cache_key] = now
                return result

        self._cloud_provider_cache[cache_key] = (None, "")
        self._cloud_provider_cache_time[cache_key] = now
        return (None, "")

    def _create_null(self, reason: str):
        from .backends.null import NullSandbox
        return NullSandbox(reason=reason)

    @staticmethod
    def _default_registry():
        from .backends import default_registry
        return default_registry()

    @staticmethod
    def _get_default_cloud_platform():
        from .backends import get_default_cloud_platform
        return get_default_cloud_platform()

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()
