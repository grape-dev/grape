from __future__ import annotations

__all__ = [
    "ensure_providers_registered",
]

_PROVIDERS_REGISTERED = False


def ensure_providers_registered() -> None:
    global _PROVIDERS_REGISTERED
    if _PROVIDERS_REGISTERED:
        return
    _PROVIDERS_REGISTERED = True

    from src.kernel.gsb.provider import register_provider
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.contracts.local.runtime_local import RuntimeServiceLocal
    from src.domains.contracts.local.insight_local import InsightServiceLocal
    from src.domains.contracts.remote.mgmt_remote import MgmtServiceRemote
    from src.domains.contracts.remote.runtime_remote import RuntimeServiceRemote
    from src.domains.contracts.remote.insight_remote import InsightServiceRemote

    register_provider("mgmt", MgmtServiceLocal, MgmtServiceRemote)
    register_provider("runtime", RuntimeServiceLocal, RuntimeServiceRemote)
    register_provider("insight", InsightServiceLocal, InsightServiceRemote)
