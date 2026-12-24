from __future__ import annotations

from src.kernel.config import log


def issue_dispatch_lease_key(repo_key: str, issue_number) -> str:
    """Issue 级派发租约键：``repo_key + issue_number``（Issue #7290）。

    同仓同 Issue 的派发串行化口径独立于目标节点，用于「同一 Issue 同时只有一个
    coding 会话」。Issue 号去前缀归一，非法/空值不产出可用租约（返回空串）。
    """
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
    except Exception as e:  # noqa: BLE001 - 契约不可用时保持旧行为
        log.debug(f"[dispatch-identity] contract call failed: {e}")
        return "", ""
