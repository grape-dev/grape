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
            # 关闭写审计——事后可追溯"哪段时间跑在无沙箱模式"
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
            # PREFERRED 降级——写审计，事后可追溯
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

        # 根因修复：模板解析必须按任务 provider 作用域。ctx.template_id 来自
        # 引擎 runtime_info，跨 provider 复用时可能指向该 provider 平台已删除的模板；
        # 建箱前先按 (provider, engine_type, template) 校验注册表与绑定，未就绪即
        # 抛 provider 配置错误（任务可换引擎重试），不再建一个注定失败的第二副本。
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
            # Sandbox Protocol（api.Sandbox）不声明 set_llm_env——只有云沙箱实现它
            # （CloudSandbox / backends.cloud_base.CloudSandboxBase）。本地 bwrap 回落
            # 没有该方法，无条件调用会把「provider 不可用 -> 回落本地」变成
            # AttributeError 建箱失败。鸭子判定：callable 才调用，否则 debug 跳过。
            _set_llm = getattr(sandbox, "set_llm_env", None)
            if callable(_set_llm):
                _set_llm(llm_env)
            else:
                log.debug("sandbox %s has no set_llm_env; skip", type(sandbox).__name__)
        # [egress 首通修复 2026-11-16] 有效 server URL 写入建箱 env——_build_egress_network
        # 第 1 优先级从 _init_envs.GRAPE_SERVER_URL 推断 allow_out（内网 IP 形态必须显式
        # 放行；公网域名走平台 SNI 代理不需要）。_init_envs 是 CubeSandbox 专属属性
        # （Sandbox Protocol 不声明）——getattr 鸭子判定，bwrap/NullSandbox 安全跳过。
        if server_env:
            _init_envs = getattr(sandbox, "_init_envs", None)
            if isinstance(_init_envs, dict):
                _init_envs.update(server_env)
        return sandbox

    def _assert_provider_template(self, ctx: SandboxContext, engine_type: str,
                                  template_id: str) -> str:
        """按 provider 作用域校验模板；未就绪抛 SandboxProviderConfigError。

        返回权威模板 id（当前实现保持入参，校验失败才拒绝）。模板为空表示该 provider
        走配置默认模板（历史行为），不做校验。注册表读失败 fail-open——不能因为
        mgmt 读抖动把全部任务挡在沙箱外；真正的平台侧缺模板由建箱失败兜底收敛。
        """
        _pid = str(getattr(ctx, "provider_id", "") or "").strip()
        _tid = str(template_id or "").strip()
        if not _pid or not _tid:
            return _tid
        _engine = str(engine_type or getattr(ctx, "engine_type", "") or "").strip()
        try:
            from src.domains.contracts.sandbox_registry_contract import sandbox_template_ready
            _ok, _why = sandbox_template_ready(_pid, _engine, _tid)
        except Exception as e:  # noqa: BLE001 - 读失败不阻断建箱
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
        # 任务 provider 锚：provider_id（新）/ 平台名 / sandbox_provider（旧字段）。
        # 本机引擎 runtime_info 为空（见 schema_ddl：本机引擎为空 → bwrap），三者全空
        # 才是「本地任务」；历史数据里 platform=bwrap/local 也按本地处理。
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
                # provider_id 可能来自 JSON（字符串），_provider_configs 以 int 索引；
                # 两种键都查，避免裸 get 落空导致平台名解析不到。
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

            # Provider 配置来自控制面下发，Worker 在建箱前再校验一次 scheme/私网：
            # 非法 endpoint 仍按独立的 fail-closed 语义拒绝（EndpointGuardError.code），
            # 绝不再借此回落本地 bwrap。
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
                # 遗漏-2 修复：60s 缓存 Provider 实例 + health 结果，避免高并发 health check 风暴
                # 加锁防止并发 miss 创建多余 Provider 实例（DevBox health check 连接泄漏）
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

            # 安全核心：任务带 provider 锚 = 本该在云沙箱隔离执行。云 provider
            # 不可用（未注册/未配置/health 失败/endpoint 被拒）必须 fail-closed，
            # 静默回落 worker 本机 bwrap 会让隔离、egress 策略与配额全部失效。
            self._raise_provider_unavailable(
                ctx, provider_id=_provider_id, platform=_platform,
                reason=_reason, endpoint_code=_endpoint_code)

        # 仅「任务本身无 provider」（本地任务）才允许 bwrap。
        from .detect import detect_capabilities
        caps = detect_capabilities(self._env)
        if caps.get("bwrap_available"):
            factory = self._registry["bwrap"]
            return (factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine), "")

        return (None, "")

    def _raise_provider_unavailable(self, ctx: SandboxContext, *, provider_id: str,
                                    platform: str, reason: str,
                                    endpoint_code: str = "") -> None:
        """有 provider 锚的任务云沙箱不可用 → 抛 SandboxProviderUnavailable。

        消息与字段只含 provider 标识/平台/原因，绝不回显 endpoint（可能带 userinfo）
        或 api_key 等凭据。审计与 error 日志各留一条，便于事后定位「哪类 provider
        不可用把任务挡在建箱前」。
        """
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
        except Exception as e:  # noqa: BLE001 - 审计失败不得掩盖 fail-closed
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

        # 3. 显式允许裸跑 → NullProvider（安全兜底：detect_capabilities 从不设
        # allow_unsaved=True，此分支当前不触发。保留给未来紧急逃生开关用）
        if caps.get("allow_unsandboxed"):
            factory = self._registry.get("null")
            if factory:
                return (factory(audit=self._audit, credential=self._credential, seccomp=self._seccomp, alert_engine=self._alert_engine), "")

        return (None, "")

    def _select_cloud_provider(self, caps: dict, exec_backend: str = "", runtime_id: int | None = None) -> tuple[SandboxProvider | None, str]:
        cache_key = f"{runtime_id or 0}:{exec_backend}"
        if not hasattr(self, '_cloud_provider_cache'):
            self._cloud_provider_cache = {}  # type: dict
            self._cloud_provider_cache_time = {}  # type: dict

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
            # 按 runtime 的 provider 作用域解析模板，禁止跨 provider 兜底。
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
