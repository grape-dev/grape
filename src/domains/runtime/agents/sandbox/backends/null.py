from __future__ import annotations

from ..api import Sandbox, SandboxProvider
from ..types import SandboxState, IsolationLevel, ExecutionMode
from ..credential import NullCredentialStrategy
from ..isolation.network import NullNetworkIsolation
from ..isolation.resource import NullResourceLimiter
from src.domains.runtime.agents.common.audit import NullAuditLogger


class NullSandbox:

    execution_mode = ExecutionMode.NONE

    def __init__(self, reason: str = ""):
        self._network = NullNetworkIsolation()
        self._limiter = NullResourceLimiter()
        self._audit = NullAuditLogger()
        self._credential = NullCredentialStrategy()
        self._state = SandboxState.PREPARED
        self._reason = reason

    @property
    def state(self) -> SandboxState:
        return self._state

    def prepare_env(self, env: dict[str, str], engine_backend: object, resource_stack: object | None = None) -> None:
        pass

    def wrap(self, cmd: list[str], proc_env: dict[str, str] | None = None) -> list[str]:
        if self._state == SandboxState.CLEANED:
            raise RuntimeError("Sandbox already cleaned")
        self._state = SandboxState.ACTIVE
        if proc_env is not None:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                      "http_proxy", "https_proxy", "all_proxy",
                      "NO_PROXY", "no_proxy",
                      "BUN_HTTP_PROXY", "GRPC_PROXY", "grpc_proxy"):
                proc_env.pop(k, None)
        return cmd

    def popen_kwargs(self) -> dict:
        return {}

    def cleanup(self) -> None:
        if self._state == SandboxState.CLEANED:
            return
        self._network.stop()
        self._limiter.release()
        self._state = SandboxState.CLEANED

    def is_active(self) -> bool:
        return False

    def kill(self) -> bool:
        return True

    def __enter__(self) -> "NullSandbox":
        if self._state == SandboxState.CLEANED:
            raise RuntimeError("Sandbox already cleaned")
        self._network.start("")
        self._limiter.prepare()
        self._state = SandboxState.ACTIVE
        return self

    def __exit__(self, *exc) -> None:
        self.cleanup()


class NullProvider:

    name = "null"

    def is_available(self) -> bool:
        # P0-18 修复：NullProvider 不是真正的沙箱，is_available 返回 False
        # 让 prepare() 的 fail-closed 逻辑对 REQUIRED 模式生效
        # PREFERRED 模式下 prepare() 会降级到 NullProvider（不经过 is_available 检查）
        return False

    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.PROCESS

    def create_sandbox(
        self, cwd: str, exec_backend: str, task_id: str = "",
        runtime_id: int | None = None, **kwargs,
    ) -> NullSandbox:
        return NullSandbox(reason="null provider")


class NullAdapter:
    platform = "null"
    display_name = "None"
    priority = 9999
    is_cloud = False

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config=None):
        return NullProvider()

    def parse_config_file(self, raw: dict):
        from .api import ParsedConfig
        return ParsedConfig(endpoint="", api_key="")
    def normalize_db_config(self, db_row: dict): return {}
    def prepare_artifacts(self, config, workdir, provider_id) -> None: pass
    def validate_extra_config(self, raw: dict): return {}
    def health_check(self, config: dict) -> tuple: return (True, "")
    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool: return True
    def ui_schema(self):
        from .api import FormSchema
        return FormSchema()
    def cleanup(self, provider_id: int, workdir: str) -> None: pass


PROVIDER = NullProvider
ADAPTER = NullAdapter()
