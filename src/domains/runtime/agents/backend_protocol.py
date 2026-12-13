from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class AgentBackend(Protocol):

    name: str
    binary: str
    # 凭据通道能力位（可选类属性，未声明按 False）：
    # - ``scrubs_parent_env``：该后端会把父 env 里的 token 类变量洗掉；
    # - ``auth_file_channel``：凭据经 0600 文件下发（``prepare_env`` 返回值）。
    # 契约：自报 scrub 的引擎必须同时声明 ``auth_file_channel``；运行时按文件通道
    # fail-closed 兜底（``executor._backend_auth_file_channel``），漏声明不再发假就绪。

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
