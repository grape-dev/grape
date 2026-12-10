from __future__ import annotations

from src.kernel.config import log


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
