from __future__ import annotations

import errno
import logging
import re
import time
from typing import Any, Callable, Iterator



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

# health 缓存 TTL（秒）——健康时缓存 30s，不健康时缓存 5s（快速重试）
_HEALTH_TTL_HEALTHY = 30
_HEALTH_TTL_UNHEALTHY = 5

HEALTH_FAILURE_CHECKER = "checker_error"
HEALTH_FAILURE_UNREACHABLE = "unreachable"
HEALTH_FAILURE_PLATFORM = "platform_error"

_NETWORK_ERRNOS = frozenset({
    errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH,
    errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN,
})

# 文案兜底只认带 HTTP 前缀的状态码（复审 F4）：裸三位数会把
# 「request timed out after 500ms」误读成 500 → 归 platform_error 抬错排障方向。
# 属性路径（status_code/http_status/code）仍按数值判定，不受此限。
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
    except ImportError as _ie:  # pragma: no cover - socket 恒可用
        # 可选依赖兜底：只吞 ImportError 并出声（静默 except 会越过
        # tests/silent_except_baseline.json 的 ratchet；cloud_base 为本 PR 新增文件）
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
    except ImportError as _ie:  # pragma: no cover - requests 可选依赖
        log.debug(f"network probe skipped requests import: {type(_ie).__name__}: {_ie}")
    try:
        import httpx
        # TransportError 覆盖 ConnectError/ConnectTimeout/ReadTimeout/WriteTimeout/
        # PoolTimeout/NetworkError 等网络层失败；HTTPStatusError 不在此族（走状态码分支）。
        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError as _ie:  # pragma: no cover - httpx 可选依赖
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
    except ImportError as _ie:  # pragma: no cover - requests 可选依赖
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
    # 未知异常来源——按检查侧异常落类，保证 reason 非空且不伪装成平台不可达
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
    ):
        self.issue_id = issue_id
        self.repo_key = repo_key
        self.provider_name = provider_name
        # [沙箱平台列显示] provider_id 随上报传给服务端——grape_t_cloud_sandboxes.provider_id
        # 落库后列表 JOIN 凭据名显示（跟随改名），不再依赖建箱时快照
        self.provider_id = provider_id
        self.platform = platform or provider_name
        self.user_id = user_id
        self._engine_type = engine_type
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
        """上报台账状态；返回上报通道的结论（``{"skipped": bool, "state": str}``，可缺省）。

        上报通道自己持台账读：进程内 reporter 先读后写，HTTP 端点在同一把锁内读-拒；
        本类只把结论交回调用方，不重复读台账。
        """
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
        # 初始化沙箱（DNS 修复、安装 agent、配置凭据）——子类实现
        # 失败时 kill 沙箱 + 标记 killed，防止泄漏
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
        return self

    def __exit__(self, *exc) -> None:
        """退出即销毁平台箱（P0 2026-12-18；P2-3 复查确认**平台无关的统一语义**）。

        该语义对全部 ``CloudSandboxBase`` 子类生效（DevBox / CubeSandbox / 未来云
        后端），不按平台分叉：``cleanup()`` 只释放客户端句柄、不销毁平台箱，退出路径
        若不 kill，任务 completed/exit0 后台账行永久 running（desired 停在 creating），
        平台侧箱却已 404。Cube 的 ``cleanup()`` 同样只 ``close()``，因此
        ``CubeSandboxInstance.__exit__`` 必须继续委托本实现，不得改成只 cleanup；
        ``tests/runtime/test_cubesandbox.py::TestExitKillConvergence`` 覆盖 Cube 的
        正常结束 / kill 失败 / 幂等重入三条路径。

        退出路径统一用 ``kill(on_exit=True)``：成功报 killed 并结案本地账本；失败报
        kill_failed（不再补 running，避免 running→kill_failed 打架写）。
        """
        if self._sandbox_id and not self._killed:
            _killed = False
            try:
                _killed = bool(self.kill(on_exit=True))
            except Exception as _ke:  # noqa: BLE001 - 收尾必须继续走到 cleanup
                log.warning(f"[{self.provider_name}] kill on exit failed for "
                            f"{self._sandbox_id}: {_ke}")
            if not _killed:
                # 不得伪装 running：平台箱可能仍活，落 kill_failed 交孤儿清扫下轮重试
                # （kill_failed 在 RECLAIMABLE_SANDBOX_STATES 内，不再是永久 running 行）。
                self._report_state(state="kill_failed")
        try:
            self.cleanup()
        except Exception as _ce:  # noqa: BLE001 - cleanup 异常不得掩盖任务结果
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
        # INTERACTIVE_STDIN 由实现方声明：本类不实现命令通道 stdin（``send_stdin``
        # 直接抛 NotImplementedError），在这里乐观声明会让未覆写本属性的后端在
        # prompt 交付时被判定「有 stdin」，正文交出去后静默丢失。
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
        # 续租即活性信号：孤儿判据的第一条腿是台账 ``last_refresh_at``，而它此前只在
        # 创建/状态迁移时写一次——不在这里回写，双条件会退化成「执行消息静默」单条件，
        # 长静默的真实在跑任务被误回收（REQ-D03）。
        # 上报只推进 live 行（端点/进程内 reporter 各自读台账后拒绝非 live），被拒即本轮
        # 续租信号作废：台账已被判死（kill_failed 等）的行不得被续租写回 running（CS7-10）。
        # ``agent_installed=1`` 不可省：上报端点无条件覆盖该列，缺省经
        # ``agent_installed or 0`` 会每轮把建箱后写下的 1 抹成 0（CS3-08）。
        _res = self._report_state(state="running", agent_installed=1)
        if isinstance(_res, dict) and _res.get("skipped"):
            log.warning(f"[{self.provider_name}] renewal report abandoned for "
                        f"{self._sandbox_id or '-'}: ledger state={_res.get('state') or '-'}")

    def kill(self, *, on_exit: bool = False) -> bool:
        """销毁平台箱并收敛台账；``on_exit`` 标记调用方是 ``__exit__``。

        - 成功：置 ``_killed``、报 ``killed``、结案本地账本（语义不变）。
        - 失败：``__exit__`` 调用时这里不再写任何状态，由调用方落 ``kill_failed``；
          显式 kill（携带 ``on_exit=False``）沿用 P2-6：报 ``running`` 让 idle reaper 扫到。
        - 已 killed：幂等返回 True，不再打平台——重杀已销毁的箱只会拿到 404，
          被误判成失败后又把台账写回 running，正是「退出已收敛的行被复活」的来源。
        """
        if self._killed:
            return True
        result = self._do_kill()
        if result:
            self._killed = True
            self._report_state(state="killed")
            # [Issue #4453 QA-O3] kill 成功即结案账本行（探针批/任务收尾），
            # 避免收割线程 60s 后再 connect+get_info 白查一次 404。
            _sid = self._sandbox_id or ""
            if _sid:
                try:
                    from ..ledger import get_ledger
                    _lg = get_ledger()
                    if _lg is not None:
                        _lg.set_state(_sid, "killed")
                except Exception as _le:  # noqa: BLE001 - 记账失败不影响 kill 结果
                    log.debug(f"[{self.provider_name}] ledger kill write failed: {_le}")
        else:
            # P2-6 修复：kill 失败时显式报告 state=running，确保 idle reaper 能扫到。
            # 退出路径例外：__exit__ 紧接着会落 kill_failed，这里再补 running 只会
            # 让台账出现「running → kill_failed」的打架写。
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
        pass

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

        # 缓存过期或首次——同步 ping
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
            reason = health_failure_reason(e, target_url=self._health_target())
            log.warning(f"[{self.provider_name}] health check failed: {reason}")
            self._health_cache = HealthStatus(healthy=False, last_check=now, reason=reason)

        self._health_cache_time = now
        return self._health_cache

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
            # 子类没实现 _do_kill_sandbox，回退到旧逻辑
            return self._legacy_kill_sandbox(sandbox_id)
        try:
            result = self._do_kill_sandbox(sandbox_id)
            log.info(f"[{self.provider_name}] kill_sandbox: {sandbox_id} result={result}")
            return result
        except Exception as e:
            err_str = str(e).lower()
            if "not found" in err_str or "404" in err_str or "does not exist" in err_str:
                log.info(f"[{self.provider_name}] kill_sandbox: {sandbox_id} already gone (not found), marking as killed")
                return True
            log.error(f"[{self.provider_name}] kill_sandbox {sandbox_id} failed: {e}")
            return False

    def _legacy_kill_sandbox(self, sandbox_id: str) -> bool:
        raise NotImplementedError(f"{self.provider_name} must implement _do_kill_sandbox or kill_sandbox")


# 单引擎 --version 探测超时：箱内冷启动实测 12-15s，15s 会卡在边界上。
_PROBE_VERSION_TIMEOUT = 30


class ProbeEngineTimeout(RuntimeError):
    """建箱层引擎探测因超时未完成（区别于「引擎未安装」）。

    上报给编排层时必须算作探测失败——空结果会被写成 ok=true 负缓存，
    下一轮直接跳过该模板，冷启动慢的引擎就永远探测不到。
    """


class E2BAdapterBase:
    # 类级派生：descriptor 单源。用 __import__ 而非顶层 import 是刻意的——
    # 是模块级求值（类体中），顶层 import 会放大时序问题；registry 为纯 JSON

    _PROBE_WHITELIST = tuple(
        __import__("src.domains.runtime.engine.descriptor", fromlist=["get_registry"])
        .get_registry().sandbox_probe_engines()
    )

    @staticmethod
    def _box_acp_deep_check(engine_name: str) -> bool:
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().sandbox_acp_deep_check(engine_name)

    def _probe_engines_shell(self, sandbox) -> list:
        out = []
        _MISS_MARKS = ("command not found", "not found", "no such file", "is not recognized")
        for engine in self._PROBE_WHITELIST:
            try:
                # 超时 15s → 30s：箱内冷启动实测 12-15s（懒装依赖 + ACP 初始化），
                # 15s 正好卡在边界上，慢一拍的模板会被判成「无引擎」。
                ec, ver = sandbox.run_cmd(f"{engine} --version 2>&1 | head -1", timeout=_PROBE_VERSION_TIMEOUT)
                _v = (ver or "").strip().splitlines()[0][:64] if (ver or "").strip() else ""
                _vl = _v.lower()
                if ec == 0 and _v and not any(m in _vl for m in _MISS_MARKS):
                    # [ACP 深检 2026-11-06] hermes 的 ACP 依赖是可选 extra（pip install
                    # hermes[acp]），--version 不触碰 ACP 模块——"有 hermes 无 ACP"的模板
                    # 会带病注册，任务期才以 ImportError 炸（acp_bootstrap.py 背景注记的
                    # 同型缺陷，本机引擎路径已修、沙箱模板探测路径此前未同步）。修复：
                    # --version 通过后对 `hermes acp` 发真实 initialize+session/new
                    # 握手（base64 免引号嵌套），响应含 jsonrpc 即 ACP 可用；失败/超时
                    # 不上报（宁缺勿假，与 spec §5.6 一致）。
                    if self._box_acp_deep_check(engine):
                        # [握手公式复刻 weekly-10 2026-11-11] 旧 echo 短管道在 v0.19.0
                        # 原理性失效（<sandbox-host> 箱内实测三组对照）：
                        #   ① echo(立即 EOF) → adapter 处理完 initialize 但不写 stdout(0字节)
                        #   ② 首次 initialize 懒装 boto3 ~16s > timeout 15 → 必超时
                        #   ③ (echo...; sleep 40) stdin 握住 → 497B 完整 jsonrpc 响应
                        # weekly-10 三处本机探测(acp_bootstrap/local_probe/engine_probe)
                        # 全部是 Popen+stdin 握住+逐行读——移植到 run_cmd 单发命令环境，
                        # 用「写后握住 N 秒」管道复刻该语义：base64 解出两条请求(带换行)，
                        # sleep 握住 stdin 越过懒装窗口，grep -c 计数含 jsonrpc 的响应行。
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
                            # 深检失败不上报（不注册调不通的引擎），但不能静默：
                            # 「有 --version 无 ACP」的模板带病注册后只在任务期炸。
                            log.warning(f"[engine-probe] ACP deep check failed for {engine} "
                                        f"— not registering it this round")
                            continue
                    out.append({"engine": engine, "version": _v, "source": "shell"})
            except Exception as _e:
                if self._is_probe_timeout(_e):
                    # 超时不是「引擎不存在」：抛给编排层算本轮探测失败，
                    # 不写 ok=true 负缓存，退避后重探。
                    log.warning(f"[engine-probe] {engine} --version timeout after "
                                f"{_PROBE_VERSION_TIMEOUT}s — likely cold start, "
                                f"re-probe next round: {_e}")
                    raise ProbeEngineTimeout(f"{engine} version probe timed out") from _e
                # 单引擎探测失败不拖垮整批
                log.warning(f"engine probe failed for one engine, keep batch: {_e}")
                continue
        return out

    @staticmethod
    def _is_probe_timeout(exc: BaseException) -> bool:
        """按结构化信号判定超时（异常类型 / errno / cause 链），不靠消息文本。

        消息里出现 "timed out" 的普通异常不算超时——DSL 层可能只是复述文案。
        """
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
