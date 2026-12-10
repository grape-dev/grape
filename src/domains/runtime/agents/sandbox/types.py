from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Iterator, Protocol


class SandboxState(Enum):
    PREPARED = "prepared"
    ACTIVE = "active"
    CLEANED = "cleaned"


class IsolationLevel(Enum):
    PROCESS = "process"
    CONTAINER = "container"
    MICROVM = "microvm"


class SandboxMode(Enum):
    REQUIRED = "required"
    PREFERRED = "preferred"
    DISABLED = "disabled"


class ExecutionMode(str, Enum):
    LOCAL_BWRAP = "local_bwrap"
    CLOUD_SDK = "cloud_sdk"
    NONE = "none"


class Capability(Enum):
    STREAMING_STDOUT = "streaming_stdout"
    STREAMING_STDERR = "streaming_stderr"
    INTERACTIVE_STDIN = "interactive_stdin"
    BACKGROUND = "background"
    FILE_WRITE = "file_write"
    FILE_READ = "file_read"


class CredentialMode(str, Enum):
    ENVS = "envs"
    VAULT = "vault"
    PROXY = "proxy"


class UnsupportedCapability(Exception):
    pass


@dataclass
class HealthStatus:
    healthy: bool
    last_check: float = 0.0
    reason: str = ""


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    duration: float = 0.0


class ExecHandle(Protocol):
    def wait(self, timeout: float | None = None) -> CommandResult: ...
    def stream_stdout(self) -> Iterator[str]: ...
    def send_stdin(self, data: str | bytes) -> None: ...
    def close_stdin(self) -> None: ...
    def kill(self) -> None: ...
    @property
    def pid(self) -> int | None: ...
    @property
    def exit_code(self) -> int | None: ...


class AlertSeverity(Enum):
    CRITICAL = ("critical", 40)
    HIGH = ("high", 30)
    MEDIUM = ("medium", 20)
    LOW = ("low", 10)
    INFO = ("info", 0)

    def __new__(cls, label: str, weight: int):
        obj = object.__new__(cls)
        obj._value_ = label
        obj.weight = weight        # type: ignore[attr-defined]
        return obj

    weight: int  # type hint for Pyright

    def __lt__(self, other):
        if self.__class__ is other.__class__:
            return self.weight < other.weight
        return NotImplemented


@dataclass
class WhitelistRule:
    id: int
    backend_name: str
    domain: str
    method: str
    path_prefix: str = "*"
    scheme: str = "https"
    port: int = 443


@dataclass(frozen=True)
class CompiledRule:
    id: int
    domain: str
    method: str
    path_prefix_norm: str
    scheme: str
    port: int
