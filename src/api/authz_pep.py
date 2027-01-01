
from __future__ import annotations

import os

from src.kernel.config import log

MODES = ("off", "shadow", "enforce")
DEFAULT_MODE = "shadow"
_GSB_CLIENT = None


class AuthzUnavailable(RuntimeError):
    pass


def mode() -> str:
    value = os.environ.get("GRAPE_AUTHZ_MODE", DEFAULT_MODE).strip().lower()
    return value if value in MODES else "off"


def check(*, subject: str, capability: str, scope: str,
          actor: str | None = None, credential: dict | None = None,
          task_id: str | None = None) -> dict:
    payload = {
        "subject": subject, "capability": capability, "scope": scope,
        "actor": actor, "credential": credential or {"kind": "jwt", "tier": "write"},
        "task_id": task_id,
    }
    try:
        from src.kernel.gsb.provider import caller_domain
        domain = caller_domain()
    except Exception:
        domain = None
    try:
        if domain == "mgmt":
            from src.domains.authz import facade
            return facade.check(payload)
        if domain not in ("runtime", "insight"):
            raise AuthzUnavailable(f"AUTHZ_PROCESS_DOMAIN_UNKNOWN: {domain!r}")
        global _GSB_CLIENT
        if _GSB_CLIENT is None:
            from src.kernel.gsb.client import GsbClient
            _GSB_CLIENT = GsbClient("mgmt", caller_name=os.environ.get("GRAPE_SERVICE_NAME", "authz-pep"))
        return _GSB_CLIENT.post("/internal/authz/check", json_data=payload, idempotent=True)
    except AuthzUnavailable:
        raise
    except Exception as exc:
        raise AuthzUnavailable(str(exc)) from exc


def enforce_modules() -> set[str]:
    raw = os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "")
    return {m.strip() for m in raw.split(",") if m.strip()}


def module_of(capability: str) -> str:
    parts = capability.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else capability


def module_enforced(capability: str) -> bool:
    mod = module_of(capability)
    return any(mod == m or mod.startswith(m + ".") for m in enforce_modules())


def mode_for(capability: str) -> str:
    base = mode()
    if base in ("off", "enforce"):
        return base
    return "enforce" if module_enforced(capability) else "shadow"


def authorize(*, subject: str, capability: str, scope: str,
              actor: str | None = None, credential: dict | None = None,
              task_id: str | None = None) -> tuple[bool, dict]:
    m = mode_for(capability)
    if m == "off":
        return True, {"mode": "off", "reason": "AUTHZ_OFF"}

    try:
        res = check(subject=subject, capability=capability, scope=scope,
                    actor=actor, credential=credential, task_id=task_id)
    except AuthzUnavailable as exc:
        if m == "shadow":
            log.warning(f"[AUTHZ] shadow unavailable: {exc}")
            return True, {"mode": "shadow", "reason": "AUTHZ_UNAVAILABLE"}
        raise

    if m == "shadow":
        if not res.get("allow"):
            log.warning(
                f"[AUTHZ] shadow deny subject={subject} cap={capability} "
                f"scope={scope} reason={res.get('reason')}"
            )
        return True, {**res, "mode": "shadow"}

    return bool(res.get("allow")), {**res, "mode": "enforce"}