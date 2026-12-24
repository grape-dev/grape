from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxOrigin:
    origin_kind: str
    origin_job_id: str
    template_id: str = ""
    engine_type: str = ""
    job_type: str = ""
    status: str = ""


class SandboxOriginPort(ABC):
    @abstractmethod
    def resolve_probe_origin(self, job_id: str, provider_id: str = "") -> SandboxOrigin | None:
        pass

    @abstractmethod
    def bind_probe_sandbox(self, job_id: str, provider_id: str, template_id: str,
                           engines: list, now_iso: str) -> int:
        pass

    @abstractmethod
    def mark_sandbox_terminal(self, sandbox_id: str, state: str, now_iso: str,
                              error: str = "", provider_id: str = "",
                              terminal_reason: str = "") -> int:
        pass


def get_sandbox_origin_port() -> SandboxOriginPort:
    from src.domains.contracts.local.sandbox_origin_local import SandboxOriginLocal
    return SandboxOriginLocal()
