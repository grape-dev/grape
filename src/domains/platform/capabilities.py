from __future__ import annotations

from typing import Iterable

from src.kernel.config import log


def _hosting_from_modules() -> frozenset:
    from src.domains.runtime.public import hosting_full_flow_providers

    return frozenset(hosting_full_flow_providers())


def hosting_providers() -> frozenset:
    return _hosting_from_modules()


def _cards() -> set:
    try:
        from src.domains.runtime.public import list_vcs_platforms

        return set(list_vcs_platforms())
    except Exception as e:
        log.warning("capabilities: platform cards unavailable: %s", e)
        return set()


def _login_providers() -> set:
    try:
        from src.domains.mgmt.public import list_providers

        return set(list_providers())
    except Exception as e:
        log.warning("capabilities: login channels unavailable: %s", e)
        return set()


def known_providers() -> set:
    known = {"gitcode", "github", "gitlab"} | _cards() | _login_providers()
    try:
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.models_platform_object import RepoPlatformModel
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        with Session(get_engine()) as s:
            known |= {r.provider for r in s.execute(select(RepoPlatformModel.provider)).all()}
    except Exception as e:
        log.debug(f"platform capabilities: platform table read failed, card-only set: {e}")
    return known


def _rows():
    try:
        from src.domains.platform.importer import is_table_backed

        if not is_table_backed():
            return None
        from sqlalchemy.orm import Session
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import (
            OAuthChannelRepo,
            RepoPlatformRepo,
        )

        with Session(get_engine()) as s:
            return (
                list(RepoPlatformRepo.list_all(s, enabled_only=True)),
                list(OAuthChannelRepo.list_all(s, enabled_only=True)),
            )
    except Exception as e:
        log.warning("capabilities: table read failed, fallback to legacy: %s", e)
        return None


def platform_capabilities(provider: str) -> dict:
    hosting = hosting_providers()
    rows = _rows()
    caps_by_provider = {}
    login_set: set[str] = set()
    login = provider in _login_providers()
    configured = provider in _cards()
    enabled = True
    if rows is not None:
        platforms, channels = rows
        configured = any(p.provider == provider for p in platforms)
        enabled = any(p.provider == provider and bool(p.enabled) for p in platforms)
        login_set = {c.provider for c in channels}
        login = provider in login_set
    bot_accounts = _bot_summary(provider)
    return {
        "provider": provider,
        "login": login,
        "login_supported": login,
        "configured": configured,
        "enabled": enabled,
        "hosting": provider in hosting,
        "supports_bot_token": bool(bot_accounts),
        "supports_webhook_secret": False,
        "bot_username": (bot_accounts[0]["username"] if bot_accounts else ""),
        "bot_accounts": bot_accounts,
    }


def _bot_summary(provider: str) -> list[dict]:
    try:
        from sqlalchemy.orm import Session
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_engine()) as s:
            row = RepoPlatformRepo.get(s, provider)
            if row is None:
                return []
            username = getattr(row, "bot_username", "") or ""
            token_present = bool(getattr(row, "bot_token_enc", "") or "")
            if not username and not token_present:
                return []
            return [
                {
                    "username": username,
                    "is_default": True,
                    "status": ("active" if token_present else "disabled"),
                    "last_used_at": getattr(row, "bot_checked_at", "") or "",
                }
            ]
    except Exception:
        return []


def user_platform_view(user_id: str) -> dict:
    from src.kernel.persistence.repositories_platform_object import (
        UserRepoPlatformLinkRepo,
    )
    from src.domains.platform.credential_resolver import resolve_user_credential

    out: dict[str, dict] = {}
    try:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine

        with Session(get_engine()) as s:
            rows = list(UserRepoPlatformLinkRepo.list_by_user(s, str(user_id)))
    except Exception as e:
        log.warning("capabilities: user links read failed: %s", e)
        return {}
    for row in rows:
        p = str(row.repo_provider)
        cred = resolve_user_credential(str(user_id), p)
        out[p] = {
            "provider": p,
            "linked": not bool(row.revoked_at),
            "revoked_reason": row.revoked_reason or "",
            "available": bool(not row.revoked_at and cred.token),
            "source": cred.source,
            "diagnosis": {
                "declared_usable": cred.ok,
                "reason": cred.reason,
                "detail": cred.detail,
            },
        }
    return out


def all_capabilities(providers: Iterable[str] | None = None) -> dict:
    keys = sorted(set(providers) if providers else known_providers())
    return {p: platform_capabilities(p) for p in keys}
