from __future__ import annotations
from typing import Any, Protocol, runtime_checkable, Callable, Iterator

from .types import (
    SandboxState, IsolationLevel, ExecutionMode, Capability,
    CredentialMode, CommandResult, ExecHandle, HealthStatus,
)


@runtime_checkable
class Sandbox(Protocol):

    execution_mode: ExecutionMode

    def cleanup(self) -> None:
        ...

    def is_active(self) -> bool: ...
    def kill(self) -> bool:
        ...
    def __enter__(self) -> "Sandbox": ...
    def __exit__(self, *exc) -> None:
        ...


@runtime_checkable
class LocalSandbox(Sandbox, Protocol):

    state: SandboxState

    def prepare_env(self, env: dict[str, str], engine_backend: Any, resource_stack: Any = None) -> None:
        ...

    def wrap(self, cmd: list[str], proc_env: dict[str, str] | None = None) -> list[str]:
        ...

    def popen_kwargs(self) -> dict:
        ...


@runtime_checkable
class CloudSandbox(Sandbox, Protocol):
    sandbox_id: str

    @property
    def capabilities(self) -> set[Capability]: ...

    @property
    def credential_mode(self) -> CredentialMode: ...

    def bind_credential(
        self,
        name: str,
        *,
        value: str | None = None,
        vault_ref: str | None = None,
    ) -> None:
        ...

    def set_llm_env(self, env: dict[str, str]) -> None:
        ...

    def run_command(
        self,
        cmd: str,
        *,
        envs: dict[str, str] | None = None,
        cwd: str | None = None,
        stdin: bool = False,
        timeout: float | None = None,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
        background: bool = False,
    ) -> ExecHandle:
        ...

    def send_stdin(self, data: str | bytes) -> None: ...
    def close_stdin(self) -> None: ...

    def write_file(self, path: str, data: str | bytes) -> None: ...
    def read_file(self, path: str) -> str: ...
    def read_file_bytes(self, path: str) -> bytes: ...
    def file_exists(self, path: str) -> bool: ...
    def list_files(self, path: str) -> list: ...

    def is_running(self) -> bool: ...
    def reconnect(self) -> None: ...
    def refresh(self, duration: int = 300) -> None:
        ...

    def kill(self) -> bool: ...
    def __enter__(self) -> "CloudSandbox": ...


@runtime_checkable
class SandboxProvider(Protocol):

    name: str

    def is_available(self) -> bool:
        ...

    def isolation_level(self) -> IsolationLevel:
        ...

    def create_sandbox(
        self, cwd: str, exec_backend: str, task_id: str = "",
        runtime_id: int | None = None,
        **kwargs,
    ) -> Sandbox:
        ...


@runtime_checkable
class CloudSandboxProvider(SandboxProvider, Protocol):

    name: str
    execution_mode: ExecutionMode

    def is_configured(self) -> bool:
        ...

    def health(self) -> "HealthStatus":
        ...

    def is_available(self) -> bool:
        ...

    def isolation_level(self) -> IsolationLevel: ...

    def create_sandbox(
        self,
        cwd: str = "",
        exec_backend: str = "",
        task_id: str = "",
        runtime_id: int | None = None,
        *,
        issue_id: str = "",
        repo_key: str = "",
        template_id: str = "",
        envs: dict[str, str] | None = None,
        timeout: int = 3600,
    ) -> CloudSandbox:
        ...

    def connect_sandbox(self, sandbox_id: str) -> CloudSandbox:
        ...

    def kill_sandbox(self, sandbox_id: str) -> bool:
        ...
