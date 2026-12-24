"""Local adapter: same-process access to the two domain public modules."""
from __future__ import annotations

from src.domains.contracts.sandbox_origin import SandboxOrigin, SandboxOriginPort


class SandboxOriginLocal(SandboxOriginPort):
    def resolve_probe_origin(self, job_id: str, provider_id: str = "") -> SandboxOrigin | None:
        from src.domains.mgmt.public import sandbox_probe_origin
        row = sandbox_probe_origin(str(job_id), str(provider_id))
        if not row:
            return None
        return SandboxOrigin(
            origin_kind="probe", origin_job_id=str(row.get("origin_job_id") or job_id),
            template_id=str(row.get("template_id") or ""),
            engine_type=str(row.get("engine_type") or ""),
            job_type=str(row.get("job_type") or ""), status=str(row.get("status") or ""))

    def bind_probe_sandbox(self, job_id: str, provider_id: str, template_id: str,
                           engines: list, now_iso: str) -> int:
        from src.domains.runtime.public import admin_bind_probe_sandbox
        return admin_bind_probe_sandbox(str(job_id), str(provider_id), str(template_id),
                                        engines or [], now_iso)

    def mark_sandbox_terminal(self, sandbox_id: str, state: str, now_iso: str,
                              error: str = "", provider_id: str = "",
                              terminal_reason: str = "") -> int:
        from src.domains.runtime.public import admin_mark_sandbox_terminal
        return admin_mark_sandbox_terminal(str(sandbox_id), str(state), now_iso, error,
                                           str(provider_id or ""),
                                           terminal_reason=terminal_reason)
