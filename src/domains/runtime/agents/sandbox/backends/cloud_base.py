"""云沙箱公共基类——生命周期管理、kill 模板方法、health 缓存。

零 DB 依赖——cloud_base 不管部署在 A 机器还是 B 机器都不直接查 DB。
状态上报通过 state_reporter 回调注入：
- A 机器（manager.prepare）：传 DB 版回调，直接写 grape_t_cloud_sandboxes 表
- B 机器（cloud_worker）：传 HTTP 版回调，调 report_sandbox_status API
- state_reporter=None：不上报（debugging 用）

LLM 凭据统一从外部注入 _llm_env，不在基类查 DB。

每环节新建模式（2026-09-25 确认）：
- __enter__: 直接 create + init，不复用已有沙箱
- __exit__: 调 cleanup() 关 SDK 连接，不 kill 远端沙箱
- kill 由 cloud_worker finally 统一处理

_init_sandbox 编排（v4 重构——模板方法 + 能力声明 + EnginePlugin）：
- 基类编排固定流程：check_environment → extract_llm_cred → install → grape-cli → configure → clone
- 引擎安装/配置按 engine_type 策略分派（engine_strategies.py）
- 平台差异通过 PlatformAdapter 能力声明吸收（supports_long_cmd / needs_entry_point_wrapper）
- cred 进 ctx（ctx.llm_cred），install/configure 签名统一
- inject_env_var 通用辅助，不在 PlatformAdapter Protocol 上

平台子类只需实现：
- _do_create() → 平台 SDK create
- _do_connect(sandbox_id) → 平台 SDK connect（idle reaper kill 用）
- _do_kill() → 平台 SDK kill
- _do_run_command(...) → 平台 SDK commands.run（适配层）
- _do_write_file(...) → 平台 SDK filesystem.write
- _do_read_file(...) → 平台 SDK filesystem.read
- _do_refresh() → 平台 SDK refresh/set_timeout
- _do_is_running() → 平台 SDK is_running
- _do_reconnect() → 平台 SDK reconnect
- PlatformAdapter 原语：run_cmd / run_long_cmd / write_file / get_home / check_environment
- 能力声明：supports_long_cmd / needs_entry_point_wrapper
"""
from __future__ import annotations

import errno
import logging
import re
import time
from typing import Any, Callable, Iterator

# ---- USP ExecSession 协议（docs/sandbox/usp-sandbox-protocol-spec.md §2）----
# 语义锚点 E2B CommandHandle：commands 与 pty 返回统一 handle 形态。
# 核心代码（executor/hermes_acp）只依赖本协议，平台 SDK 类型不出 backends。


class ExecSession:
    """执行会话契约——PTY 型会话的协议基类。

    消费面与既有 PtyHandle 一一对应（send_stdin/迭代/wait/kill/pid），
    迁移期 mock/fake 只换类型不改行为。

    wait() 契约：**永不抛平台 SDK 异常**——平台实现的 SDK 异常退出码
    提取（executor 时代 `exit (?:status|code) (\\d+)` 正则）在各自实现内
    消化，契约只承诺返回 int（异常不可解析时 -1）。

    close_stdin 契约：平台差异吸收——cube SDK PtyHandle 无此方法（no-op）、
    devbox CloseStdin 可能 500（容错吞掉）。实现不得向调用方抛错。
    """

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

# ---- 健康检查失败分类（Issue #5009）----
# reason 结构：``<类别>: <详情>``；详情至少含异常类型 / 目标 URL / HTTP 状态码之一，
# 使运维能区分「检查侧异常」「平台不可达」「平台返回异常」。
HEALTH_FAILURE_CHECKER = "checker_error"      # SDK 未装、endpoint/凭据配置缺失
HEALTH_FAILURE_UNREACHABLE = "unreachable"    # 连接超时 / DNS / 连接被拒
HEALTH_FAILURE_PLATFORM = "platform_error"    # HTTP 非 2xx / 平台返回非 ok 状态

# errno 判据——网络栈层面的不可达（不用异常文案猜测）
_NETWORK_ERRNOS = frozenset({
    errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH,
    errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN,
})

# 文案兜底只认带 HTTP 前缀的状态码（复审 F4）：裸三位数会把
# 「request timed out after 500ms」误读成 500 → 归 platform_error 抬错排障方向。
# 属性路径（status_code/http_status/code）仍按数值判定，不受此限。
_HTTP_STATUS_RE = re.compile(r"\bHTTP[ _-]?([45]\d{2})\b", re.IGNORECASE)


def _http_status_of(exc: BaseException) -> int:
    """从异常提取 HTTP 状态码（SDK/requests 异常属性优先，其次异常文案）。"""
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
    """网络层不可达判据：errno / socket / requests / httpx 连接与超时异常。

    DevBox SDK 走 httpx（devbox.py `_get_client` 传入 http_transport），
    其 ConnectError/ConnectTimeout/ReadTimeout 等均继承 httpx.TransportError；
    httpx.HTTPStatusError 不在 TransportError 族内，仍由状态码分支归 platform_error。
    """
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
        # urllib3 MaxRetry / NewConnectionError 均包在 requests.ConnectionError 内；
        # 其它 RequestException（HTTPError 已在状态码分支处理）归网络不可达。
        # 配置类异常（缺 schema / URL 非法 / 缺 URL）不是平台不可达——归 platform_error，
        # 否则排障会被引到「网络不通」的错误方向（复审 CS3-04）。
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
    """检查侧异常判据：SDK 导入失败、endpoint/凭据解析失败、TLS 配置错误。"""
    if isinstance(exc, ImportError):  # ModuleNotFoundError ⊂ ImportError（SDK 未安装）
        return True
    if isinstance(exc, ValueError):   # endpoint/凭据解析、配置字段非法
        return True
    try:
        import requests.exceptions as rex
        if isinstance(exc, (rex.SSLError, rex.InvalidURL)):
            return True
    except ImportError as _ie:  # pragma: no cover - requests 可选依赖
        log.debug(f"checker probe skipped requests import: {type(_ie).__name__}: {_ie}")
    return False


def health_failure_reason(exc: BaseException, *, target_url: str = "") -> str:
    """把健康检查异常组装成可定位的 reason（Issue #5009）。

    分类优先级：检查侧配置错误 > 网络不可达 > HTTP 非 2xx（Spec 约定）。
    返回形如 ``unreachable: ConnectTimeout @ http://host:3000: <msg>``；
    ``healthy`` 布尔语义不变——本函数只产出非空 reason。
    """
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
    """兼容 ``_do_health_check`` 的两种返回形态：bool 或 (healthy, reason)。"""
    if isinstance(result, tuple):
        if not result:
            return False, ""
        healthy = bool(result[0])
        reason = str(result[1] or "").strip() if len(result) > 1 else ""
        return healthy, reason
    return bool(result), ""


_HEALTH_OK_STATUSES = frozenset({"ok", "healthy", "up", "running", "pass", "true", "success"})


def health_from_probe_result(result, *, target_url: str = "") -> tuple[bool, str]:
    """把平台 health 探测的**返回值**（非异常路径）归一为 (healthy, reason)。

    SDK 常见形态是 ``{"status": "ok"}``；非 ok 状态（如 ``{"status": "error",
    "code": 503}``）属「平台返回异常」→ ``platform_error`` 并带状态码。
    无 status 字段时回退旧语义 ``bool(result)``，保持 healthy 布尔契约不变。
    """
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
    """云沙箱公共逻辑——生命周期管理、refresh 定时器、kill 清理。

    零 DB 依赖——状态上报通过 state_reporter 回调，LLM 凭据从 _llm_env 读取。
    不继承 Protocol——靠结构匹配 CloudSandbox Protocol。
    平台子类继承此基类，实现 _do_* 抽象方法。
    """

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
        self._sandbox: Any = None              # SDK 沙箱实例（子类在 _do_create/_do_connect 时赋值）
        self._sandbox_id: str | None = None
        self._credentials: dict[str, str] = {}     # bind_credential 存的凭证（ENVS 模式）
        self._init_envs: dict[str, str] = {}        # executor 探测变量（_HERMES_VENV_PYTHON 等）
        self._state_reporter = state_reporter       # 状态上报回调（DB 版或 HTTP 版）
        self._llm_env: dict[str, str] = {}          # LLM 凭据（外部注入，不从 DB 查）
        self._ctx: SandboxContext | None = None     # _make_context 时构造
        self._repo_url: str = ""                     # 仓库 URL（configure_repo 设置）
        self._bot_token: str = ""                    # bot token（configure_repo 设置）
        self._work_branch: str = ""                  # 工作分支（configure_repo 设置）
        self.state = SandboxState.ACTIVE            # Protocol 契约——云沙箱创建后即为 ACTIVE
        self._killed = False                        # BUG-C 修复：kill 后 exit 不报告 running

    # ---- 状态上报 ----

    def _report_state(self, *, state: str, last_refresh_at: str = "", agent_installed: int | None = None):
        """通过 state_reporter 回调上报沙箱状态。无 reporter 时 no-op。"""
        if self._state_reporter is None:
            return
        try:
            self._state_reporter(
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

    def _post_create_hook(self) -> None:
        """SDK 对象创建后的平台特定初始化钩子。子类 override。"""
        pass

    # ---- 上下文管理 ----

    def __enter__(self) -> "CloudSandboxBase":
        """每环节新建——直接 create + init，不复用已有沙箱。"""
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
            self._killed = True  # BUG-2 修复：标记 killed 防止 exit 覆盖为 running
            self._report_state(state="killed")
            raise
        self._report_state(state="running", agent_installed=1)
        return self

    def __exit__(self, *exc) -> None:
        """每环节新建——exit 调 cleanup() 关 SDK 连接，不 kill 远端沙箱。

        kill 由 cloud_worker finally 统一处理。
        BUG-C 修复：kill 后不再报告 state="running"（覆盖 killed 状态）。
        """
        if self._sandbox_id and not self._killed:
            self._report_state(state="running", last_refresh_at=_now_iso())
        self.cleanup()  # 关 SDK 连接，不 kill 远端沙箱

    # ---- 凭证绑定 ----

    def bind_credential(self, name: str, *, value: str | None = None, vault_ref: str | None = None):
        """绑定凭证到沙箱。

        ENVS 模式（DevBox 一期）：value 存到 _credentials，run_command() 时作为 env 注入。
        VAULT 模式（CubeSandbox）：vault_ref 调平台 API，子类 override 此方法。
        """
        if value is not None:
            self._credentials[name] = value
        elif vault_ref is not None:
            # VAULT 模式——子类应 override 处理
            raise NotImplementedError(f"{self.provider_name} does not support vault_ref credential binding")

    def set_llm_env(self, env: dict[str, str]) -> None:
        """注入 LLM 凭据环境变量。

        外部调用方（cloud_worker 从 /env API 取、manager.prepare 从 DB 查）调此方法。
        _init_sandbox 从 self._llm_env 读取，不直接查 DB。
        """
        self._llm_env = dict(env)

    # ---- 公共属性 ----

    @property
    def sandbox_id(self) -> str:
        if not self._sandbox_id:
            raise RuntimeError("sandbox not entered yet")
        return self._sandbox_id

    @property
    def capabilities(self) -> set[Capability]:
        """默认能力集——子类可 override 增减。"""
        return {Capability.STREAMING_STDOUT, Capability.INTERACTIVE_STDIN}

    @property
    def credential_mode(self) -> CredentialMode:
        """默认 ENVS 模式——子类可 override 为 VAULT。"""
        return CredentialMode.ENVS

    def supports_pty(self) -> bool:
        """声明此沙箱是否支持 PTY 交互。默认 False，CubeSandbox override 为 True。

        用于 _run_cloud_sandbox 判断是否走 PTY 分支。
        显式能力声明，替代 hasattr(sandbox._sandbox, 'pty') 隐式探测。
        """
        return False

    # ---- USP ExecSession 契约（docs/sandbox/usp-sandbox-protocol-spec.md §2）----

    def pty_create(self, rows: int = 50, cols: int = 200,
                   cwd=None, envs=None, timeout=None) -> "ExecSession":
        """创建 PTY 型 ExecSession。

        supports_pty()=False 的平台调用即 RuntimeError——显式拒绝而非
        hasattr 隐式探测。平台 SDK 类型（如 PtySize）封在各自实现内，
        核心代码只依赖 ExecSession 协议。
        """
        raise RuntimeError(f"{type(self).__name__} does not support PTY")

    # ---- 模板方法：子类必须实现 ----

    def _do_create(self) -> str:
        """平台 SDK create——返回 sandbox_id。"""
        raise NotImplementedError

    def _do_connect(self, sandbox_id: str) -> None:
        """平台 SDK connect——连接已有沙箱。"""
        raise NotImplementedError

    def _do_kill(self) -> bool:
        """平台 SDK kill——销毁沙箱。"""
        raise NotImplementedError

    def _do_refresh(self, duration: int | None = None) -> None:
        """平台 SDK refresh——续期。``duration`` 为本次续期时长（秒）。"""
        raise NotImplementedError

    def _do_is_running(self) -> bool:
        """平台 SDK is_running——轻量存活检测。"""
        raise NotImplementedError

    def _do_reconnect(self) -> None:
        """平台 SDK reconnect——断线重连。"""
        raise NotImplementedError

    @property
    def engine_type(self) -> str:
        return self._engine_type

    # ---- PlatformAdapter 能力声明（子类 override）----

    @property
    def supports_long_cmd(self) -> bool:
        """是否支持长时间命令（gRPC deadline 适配等）。默认 False。"""
        return False

    @property
    def needs_entry_point_wrapper(self) -> bool:
        """是否需要手动创建 entry_point wrapper（pip --target 不生成时）。默认 False。"""
        return False

    # ---- PlatformAdapter 原语（子类实现）----

    def run_cmd(self, cmd: str, timeout: int = 60) -> tuple[int, str]:
        """执行命令，返回 (exit_code, stdout)。子类实现。"""
        raise NotImplementedError

    def run_long_cmd(self, cmd: str, timeout: int) -> tuple[int, str]:
        """执行长时间命令。supports_long_cmd=False 时 fallback 到 run_cmd（传 timeout）。"""
        return self.run_cmd(cmd, timeout=timeout)

    def write_file(self, path: str, content: str | bytes) -> None:
        """写文件到沙箱。子类实现。"""
        raise NotImplementedError

    def get_home(self) -> str:
        """获取沙箱 $HOME 路径。子类实现。"""
        raise NotImplementedError

    def check_environment(self) -> None:
        """平台环境检测。子类 override。CubeSandbox 预装环境默认 pass。"""
        pass

    # ---- SandboxContext 构造 ----

    def _make_context(self) -> SandboxContext:
        """构造策略操作的 context——打包平台原语 + 元数据。"""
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
        """惰性构造 SandboxContext。"""
        if self._ctx is None:
            self._ctx = self._make_context()
        return self._ctx

    # ---- _init_sandbox 编排 ----

    def _init_sandbox(self) -> None:
        """编排引擎初始化——固定流程，策略分派按 engine_type。

        平台子类不再 override 此方法，改为提供 PlatformAdapter 原语。
        引擎安装/配置策略从 ENGINE_REGISTRY 按 engine_type 分派。
        """
        if not self._sandbox:
            raise RuntimeError("sandbox not created")

        ctx = self.ctx

        # 1. 平台环境检测
        ctx.check_environment()

        # 2. LLM cred 写进 ctx
        ctx.llm_cred = self._extract_llm_cred()

        # 3. 引擎安装（策略分派）
        plugin = get_engine_plugin(self._engine_type)
        if plugin:
            plugin.installer.install(ctx)
            log.info(f"[{self.provider_name}] engine '{self._engine_type}' installed for {self._sandbox_id}")
        else:
            log.warning(f"[{self.provider_name}] no installer for engine_type='{self._engine_type}', skipping install")

        # 4. 引擎配置（策略分派）
        if plugin:
            plugin.configurator.configure(ctx)
            log.info(f"[{self.provider_name}] engine config applied for {self._sandbox_id}")

        # 5. 同步 ctx.env_vars 到沙箱 _credentials
        self._sync_env_vars()

    def _extract_llm_cred(self) -> dict | None:
        """从 _llm_env 提取 LLM cred dict。通用步骤，只写一次。"""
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
        """把 ctx.inject_env_var 注入的环境变量同步到沙箱 _credentials 和 _init_envs。

        _credentials: 执行时作为环境变量注入引擎进程（_safe_env.update(_credentials)）。
        _init_envs: executor 从此读取 _HERMES_VENV_PYTHON 等探测变量。
        两个都需要写入，否则 executor 读不到 _post_install 探测的路径。
        """
        for k, v in self.ctx.env_vars.items():
            self._credentials[k] = v
            self._init_envs[k] = v

    # ---- 公共方法（委托给子类）----

    def is_running(self) -> bool:
        return self._do_is_running()

    def reconnect(self) -> None:
        self._do_reconnect()

    def refresh(self, duration: int = 300) -> None:
        """续期。成功=沙箱存活且续期。抛异常=沙箱已死。"""
        # [Issue #4453 QA-R1] duration 必须真正下传到平台 set_timeout——
        # 之前在这里被丢弃，首轮续租把建箱的 TTL+60 顶回固定 3600s。
        self._do_refresh(duration)

    def kill(self) -> bool:
        result = self._do_kill()
        if result:
            self._killed = True  # BUG-C 修复：标记已 kill，exit 不再报告 running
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
            # P2-6 修复：kill 失败时显式报告 state=running，确保 idle reaper 能扫到
            self._report_state(state="running")
        return result

    def send_stdin(self, data: str | bytes) -> None:
        raise NotImplementedError(f"{self.provider_name} send_stdin not implemented")

    def close_stdin(self) -> None:
        raise NotImplementedError(f"{self.provider_name} close_stdin not implemented")

    # write_file 已移到 PlatformAdapter 原语区域（上方 run_cmd / write_file / get_home）

    def read_file(self, path: str) -> str:
        raise NotImplementedError(f"{self.provider_name} read_file not implemented")

    def list_files(self, path: str) -> list:
        raise NotImplementedError(f"{self.provider_name} list_files not implemented")

    def run_command(self, cmd: str, merge_credentials: bool = True, **kwargs) -> ExecHandle:
        """在沙箱内执行命令。子类 _do_run_command 实现平台适配。

        merge_credentials=True（默认）：合并 bind_credential 绑定的凭证到 envs（主命令需要）。
        merge_credentials=False：不合并（辅助命令如 mkfifo/cat/kill 不需要 LLM Key）。
        """
        envs = dict(kwargs.pop("envs", None) or {})
        if merge_credentials:
            envs.update(self._credentials)
        kwargs["envs"] = envs
        return self._do_run_command(cmd, **kwargs)

    def _do_run_command(self, cmd: str, **kwargs) -> ExecHandle:
        raise NotImplementedError(f"{self.provider_name} _do_run_command not implemented")

    # ---- 仓库配置（通用接口）----

    def configure_repo(self, *, repo_url: str, bot_token: str,
                       work_branch: str, username: str = "") -> None:
        """配置仓库信息 + clone。子类 override 补 grape-cli 配置 + git clone。
        executor 调此方法，不直接设私有属性。
        只管仓库通用四要素：repo_url / bot_token / work_branch / username。
        username 由 `vcs.clone_endpoint.clone_username` 按平台卡 clone_auth 派生
        （gitee=真实账号名；gitcode/github=x-access-token；gitlab=oauth2），
        子类传给 git 的 Basic/askpass，不再各自写常量。
        grape-cli server_url / token 由子类构造时从 config 设置。
        """
        self._repo_url = repo_url
        self._bot_token = bot_token
        self._work_branch = work_branch
        self._clone_username = username

    @property
    def repo_dir(self) -> str:
        """沙箱内仓库目录（cwd 用）。子类 override 返回平台路径。"""
        return ""

    @property
    def skill_dir(self) -> str:
        """沙箱内 skill 目录（prompt 替换用）。子类 override 返回平台路径。"""
        return ""

    def cleanup(self) -> None:
        """释放本地资源（SDK 连接）。远程沙箱继续跑。"""
        # 子类可 override 关 SDK 连接

    def is_active(self) -> bool:
        return self._sandbox_id is not None and self._do_is_running()


class CloudProviderBase:
    """云沙箱 Provider 公共逻辑——health 缓存。

    子类实现：
    - is_configured() → 检查配置
    - _do_health_check() → 平台 API ping（轻量 /health 端点）
    - create_sandbox() → 创建 CloudSandbox 实例
    - connect_sandbox() → 从 sandbox_id 恢复
    - kill_sandbox() → 销毁沙箱
    """

    execution_mode = ExecutionMode.CLOUD_SDK

    def __init__(self, *, audit=None, credential=None, alert_engine=None):
        self._audit = audit
        self._credential = credential
        self._alert_engine = alert_engine
        self._health_cache: HealthStatus | None = None
        self._health_cache_time: float = 0.0

    def _audit_external_call(self, op: str, task_id: str, outcome: str,
                             duration_ms: int, detail: dict | None = None) -> None:
        """外部平台调用审计（arch-guard F6/C2）：把 create/connect/kill 等外部调用
        写入注入的 audit 链——调用方、操作、结果、耗时。best-effort：审计失败
        不影响主流程，仅告警。"""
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
        """组合判断：is_configured AND health.healthy。"""
        return self.is_configured() and self.health().healthy

    def health(self) -> HealthStatus:
        """返回缓存的健康状态，不阻塞。

        健康时缓存 30s，不健康时缓存 5s（快速重试）。
        首次调用同步 ping 一次，之后惰性刷新。

        Issue #5009：`healthy=false` 时 reason 必须非空且可定位——
        异常经 `health_failure_reason()` 分类（checker/unreachable/platform），
        子类返回 unhealthy 但无详情时兜底标注检查侧异常。
        """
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
        """健康检查探测目标 URL——子类 override 供 reason 定位。"""
        return ""

    def _do_health_check(self):
        """平台 API ping——子类实现。超时 1-2s。

        返回 ``bool``（兼容旧实现）或 ``(healthy, reason)``；后者可携带
        可定位的失败原因（Issue #5009）。
        """
        raise NotImplementedError

    def is_configured(self) -> bool:
        """配置是否完整——子类实现。"""
        raise NotImplementedError

    def isolation_level(self):
        from ..types import IsolationLevel
        return IsolationLevel.MICROVM

    def create_sandbox(self, cwd="", exec_backend="", task_id="", runtime_id=None, template_id="", **kwargs):
        """创建云沙箱——子类实现 _do_create。

        template_id 从 grape_t_sandbox_templates 表查出来传入（模板路由）。
        空字符串表示用配置文件的默认 template_id（向后兼容）。
        state_reporter 通过 kwargs 传入（调用方决定 DB 版或 HTTP 版）。
        """
        raise NotImplementedError

    def connect_sandbox(self, sandbox_id: str, issue_id: str = "", repo_key: str = ""):
        """从已有 sandbox_id 恢复连接——子类实现。

        issue_id/repo_key 可选传入供 state_reporter 使用。
        """
        raise NotImplementedError

    def kill_sandbox(self, sandbox_id: str) -> bool:
        """通用 kill——先查状态再 kill。子类实现 _do_kill_sandbox(sandbox_id)。

        已不存在的沙箱直接返回 True（标 killed），避免反复 kill 失败。
        子类的 _do_kill_sandbox 负责：connect + is_running + kill。
        """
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
        """旧逻辑回退——子类未实现 _do_kill_sandbox 时用。"""
        raise NotImplementedError(f"{self.provider_name} must implement _do_kill_sandbox or kill_sandbox")


# 单引擎 --version 探测超时：箱内冷启动实测 12-15s，15s 会卡在边界上。
_PROBE_VERSION_TIMEOUT = 30


class ProbeEngineTimeout(RuntimeError):
    """建箱层引擎探测因超时未完成（区别于「引擎未安装」）。

    上报给编排层时必须算作探测失败——空结果会被写成 ok=true 负缓存，
    下一轮直接跳过该模板，冷启动慢的引擎就永远探测不到。
    """


class E2BAdapterBase:
    """E2B 系云平台 Adapter 公共基类（cube/devbox 同族共用）。

    [2026-12-01 devbox probe 缺失复盘] DevBoxAdapter 此前未声明/未实现
    probe_engines，worker 探测批按 MANIFEST capabilities 门控静默跳过
    （engines_detected 恒 0、无告警日志）。探测逻辑本就平台无关——只依赖
    沙箱实例的 run_cmd(cmd, timeout) -> (exit_code, stdout)（CloudSandboxBase
    原语），cube 与 devbox（同为 E2B 系）零差异。上提到本基类，接入方只需
    继承 + MANIFEST capabilities 声明 "probe_engines"（声明与实现的同步由
    test_manifest_capability_impl 契约测试保证）。
    """

    # [引擎探测 spec][B5] 白名单 = descriptor sandbox_installable 引擎（箱内
    # CLI 名经 sandbox.probe_cli，hwcloud=别名 aishell）——刻意边界：不扫任意
    # 二进制（安全+误报控制）。UHP 引擎池接入后清单自然扩大。
    # 类级派生：descriptor 单源。用 __import__ 而非顶层 import 是刻意的——
    # descriptor 经 engine 依赖链可能回引 backends（循环 import 风险），且此处
    # 是模块级求值（类体中），顶层 import 会放大时序问题；registry 为纯 JSON
    # 加载无副作用，import 期求值安全。
    _PROBE_WHITELIST = tuple(
        __import__("src.domains.runtime.engine.descriptor", fromlist=["get_registry"])
        .get_registry().sandbox_probe_engines()
    )

    @staticmethod
    def _box_acp_deep_check(engine_name: str) -> bool:
        """[B5] 箱内 ACP 深检派发位来自 descriptor（sandbox.acp_deep_check，
        仅 hermes；alias 归一——'aishell'→hwcloud 为假）。深检 shell 公式是
        引擎 quirk，留本类实现处不描述化。"""
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().sandbox_acp_deep_check(engine_name)

    def _probe_engines_shell(self, sandbox) -> list:
        """建箱层探测：对已建箱沙箱跑白名单引擎 --version。

        sandbox 只需提供 run_cmd(cmd, timeout) -> (exit_code, stdout)
        （CloudSandboxBase 平台原语，沙箱实例即满足）。
        返回统一格式 [{"engine", "version", "source": "shell"}]。
        [修复 2026-11-03] E2E 实证：bash 的 "cmd 2>&1 | head -1" 在命令不存在时
        exit code 取自 head（=0）且 stdout 变成 "command not found" 错误文本——
        之前误判为已安装。增加输出语义校验：含 not found/No such file 的
        输出一律视为未安装。
        """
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
        """[引擎探测] 探测平台模板内预装引擎（元数据层 + 建箱层）。

        元数据层（免费）：CubeSandbox/DevBox 模板 API 均无预装清单元数据
        （envd_version 是 envd 自身版本非引擎清单）——元数据层返回空，由调用方
        决定是否建箱层。建箱层（低成本）由 worker 侧调用 _probe_engines_shell
        （建箱→白名单扫描→kill，即建即杀幂等）。

        返回统一格式 [{"engine", "version", "source"}]；无探测结果返回 []
        （不是 None——None 语义留给"平台不支持探测"）。
        本方法职责：元数据层（E2B 系无引擎元数据，恒空）；配置可达性校验
        由调用方另行 health_check，建箱层由 worker 编排（成本决策在调用方）。
        """
        # 元数据层: E2B 系平台模板无引擎元数据 → 返回空, 调用方走建箱层
        return []


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
