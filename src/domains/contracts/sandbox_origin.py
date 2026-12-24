"""Sandbox ownership cross-domain port.

Consumers depend on this contract only. Runtime/Mgmt public modules are adapters;
no consumer imports the other domain's public module or table directly.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxOrigin:
    origin_kind: str          # task | probe | unknown
    origin_job_id: str
    template_id: str = ""
    engine_type: str = ""
    job_type: str = ""
    status: str = ""


class SandboxOriginPort(ABC):
    @abstractmethod
    def resolve_probe_origin(self, job_id: str, provider_id: str = "") -> SandboxOrigin | None:
        """Runtime -> Mgmt: probe job id is opaque; Mgmt decides type/template."""

    @abstractmethod
    def bind_probe_sandbox(self, job_id: str, provider_id: str, template_id: str,
                           engines: list, now_iso: str) -> int:
        """Mgmt -> Runtime: attach evidence to the runtime-owned ledger row."""

    @abstractmethod
    def mark_sandbox_terminal(self, sandbox_id: str, state: str, now_iso: str,
                              error: str = "", provider_id: str = "",
                              terminal_reason: str = "") -> int:
        """Mgmt -> Runtime: terminalize a reclaimed sandbox row (provider-scoped).

        ``terminal_reason`` 落到台账 ``terminal_reason`` 列（列存在时），供事后
        对账区分「worker kill 成功/失败/清理」；旧库无该列时 adapter 静默跳过。
        """


def get_sandbox_origin_port() -> SandboxOriginPort:
    """Local adapter for single-process 3DB; split topology must supply a remote adapter."""
    from src.domains.contracts.local.sandbox_origin_local import SandboxOriginLocal
    return SandboxOriginLocal()
