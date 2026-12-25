from __future__ import annotations

from src.kernel.config import log


def issue_dispatch_lease_key(repo_key: str, issue_number) -> str:
    from src.kernel.issue_ident import normalize_issue_ident

    num = normalize_issue_ident(issue_number)
    if not num:
        return ""
    return f"dispatch-lease:{str(repo_key or '').strip()}:#{num}"


def identity_for_actor(account_name: str, actor_name: str,
                       task_user_id: str = "") -> "tuple[str, str]":
    try:
        from src.domains.mgmt.public import dispatch_identity

        ident = dispatch_identity(
            task_user_id=task_user_id,
            account_name=account_name, actor_name=actor_name)
        uid = ident.user_id if getattr(ident, "applies", False) else ""
        source = ident.source.value if getattr(ident, "has_candidate", False) else ""
        return uid, source
    except Exception as e:
        log.debug(f"[dispatch-identity] contract call failed: {e}")
        return "", ""
