
from fastapi import HTTPException

from src.kernel.agent_roles import REPO_WRITERS, to_role
from src.kernel.config import log

REPO_CREDENTIAL_INCOMPLETE = "REPO_CREDENTIAL_INCOMPLETE"

WRITE_REPO_AGENTS = frozenset({"coding", "sre"})


def is_write_repo_agent(agent_name: str) -> bool:
    return to_role(str(agent_name or "").strip().lower()) in REPO_WRITERS

_MISSING_LABELS = {
    "webhook": "webhook",
    "webhook_secret": "验签密钥",
    "push_credential": "推送凭据",
}


def _missing_labels(missing) -> str:
    labels = [_MISSING_LABELS.get(str(m), str(m)) for m in (missing or [])]
    return "、".join(labels) if labels else "凭据不完整"


REQUIRED_FOR_WRITE = ("push_credential",)


def repo_credential_incomplete(repo_key: str,
                               needs=REQUIRED_FOR_WRITE) -> "dict | None":
    if not repo_key:
        return None
    try:
        from src.domains.mgmt.user.db import (
            credential_state_fields,
            managed_repo_credential_state,
        )
        fields = credential_state_fields(managed_repo_credential_state(repo_key))
    except Exception as e:
        log.warning(f"repo credential guard: state lookup failed {repo_key}: {e}")
        return None
    missing = list(fields.get("missing") or [])
    blocking = [m for m in missing if str(m) in set(needs)]
    if not blocking:
        return None
    out = dict(fields)
    out["blocking"] = blocking
    out["missing"] = missing
    return out


def _is_platform_admin(user) -> bool:
    if not isinstance(user, dict):
        return False
    if bool(user.get("is_platform_admin")):
        return True
    return str(user.get("role") or "") == "admin"


def require_repo_credentials_complete(repo_key: str, action_label: str = "",
                                      user=None,
                                      allow_incomplete_credentials: bool = False) -> None:
    fields = repo_credential_incomplete(repo_key)
    if not fields:
        return None
    if allow_incomplete_credentials and _is_platform_admin(user):
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit(
                "repo_credential_incomplete_forced",
                user_id=str((user or {}).get("id") or ""),
                operator_id=str((user or {}).get("id") or ""),
                detail={"repo_key": repo_key, "action": action_label,
                        "missing": list(fields.get("missing") or [])})
        except Exception as e:
            log.warning(f"repo credential guard: force audit failed {repo_key}: {e}")
        return None
    from src.domains.mgmt.user.db import get_host_vcs_username
    try:
        host_login = get_host_vcs_username(repo_key) or ""
    except Exception:
        host_login = ""
    blocking = list(fields.get("blocking") or fields.get("missing") or [])
    missing = list(fields.get("missing") or [])
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": REPO_CREDENTIAL_INCOMPLETE,
        "message": (f"该仓库托管凭据不完整（缺少{_missing_labels(blocking)}），"
                    f"{action_label or '本次操作'}需要可用的推送凭据。"
                    "请先在设置页「仓库接入」补齐后再试。"),
        "message_key": "settings.host.half_hosted_hint",
        "missing_fields": blocking,
        "repo_missing_fields": missing,
        "host_user_login": host_login,
        "repair": {"view": "settings", "section": "repo_access",
                   "repo_key": repo_key},
        "force_allowed": True,
    })
