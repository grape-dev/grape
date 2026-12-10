from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class AgentBackend(Protocol):

    name: str
    binary: str

    def build_remote_invocation(
        self, prompt: str, session_id: str = ""
    ) -> tuple[list[str] | str, str | None]: ...


@runtime_checkable
class ProtocolAware(Protocol):

    @property
    def protocol(self) -> str: ...


@runtime_checkable
class CloudBackendProvider(Protocol):

    def cloud_backend(self) -> AgentBackend: ...


@runtime_checkable
class PTYAware(Protocol):

    def pty_wrapper_name(self) -> str | None: ...
    def pty_use_ndjson_common(self) -> bool: ...
    def pty_needs_stdin_payload(self) -> bool: ...
    def pty_prepare_env(self, env: dict, session_id: str) -> None: ...


@runtime_checkable
class SessionStaleDetector(Protocol):

    def detect_session_stale(self, done: dict) -> bool: ...
