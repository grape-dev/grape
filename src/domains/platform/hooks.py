from __future__ import annotations

import json
import os

from src.kernel.config import log

_ENABLED = os.environ.get("GRAPE_PLATFORM_LINK_HOOKS", "1") != "0"


def _run(what: str, fn) -> None:
    if not _ENABLED:
        return
    try:
        fn()
    except Exception as e:
        log.warning("platform-link hook %s failed (不影响主流程): %s: %s", what, type(e).__name__, e)


def _targets(session, oauth_provider: str) -> list[str]:
    from src.kernel.persistence.repositories_platform_object import (
        ChannelRepoLinkRepo,
        RepoPlatformRepo,
    )

    targets = [str(link.repo_provider)
               for link in ChannelRepoLinkRepo.list_by_oauth(session, oauth_provider)]
    if RepoPlatformRepo.get(session, oauth_provider) is not None and oauth_provider not in targets:
        targets.insert(0, oauth_provider)
    return targets


def _has_pat(session, user_id: str, repo_provider: str) -> bool:
    try:
        from sqlalchemy import select

        from src.kernel.persistence.models import UserCredentialModel

        row = session.execute(
            select(UserCredentialModel.user_id).where(
                UserCredentialModel.user_id == str(user_id),
                UserCredentialModel.provider == repo_provider,
                UserCredentialModel.kind == "pat",
            )
        ).first()
        return bool(row)
    except Exception:
        return True


def _active_identities(user_id: str) -> list[str]:
    try:
        from src.domains.mgmt.public import get_user_identities

        return [str(i.get("provider")) for i in (get_user_identities(str(user_id)) or []) if i.get("provider")]
    except Exception:
        return []


def _has_other_source(session, user_id: str, repo_provider: str, exclude: str) -> bool:
    if exclude != "pat" and _has_pat(session, user_id, repo_provider):
        return True
    if exclude != "oauth":
        for ch in _active_identities(user_id):
            if repo_provider in _targets(session, ch):
                return True
    return False


def _kick_user_projects_refresh(user_id: str) -> None:
    def _do():
        try:
            from src.domains.mgmt.public import invalidate_user_repos

            invalidate_user_repos(str(user_id))
        except Exception as e:
            log.warning("platform-link hook refresh projects failed (不影响主流程): %s", e)

    if not _ENABLED:
        return
    try:
        import threading

        threading.Thread(target=_do, daemon=True, name=f"d109-projects-{user_id}").start()
    except Exception:
        _do()


def _kick_vcs_role_backfill(user_id: str, trigger: str) -> None:
    try:
        from src.domains.authz.vcs_role_sync import enqueue_user_candidates
        enqueue_user_candidates(str(user_id), trigger=trigger)
    except Exception as e:
        log.warning("vcs role backfill enqueue failed (不影响主流程): %s", e)


def on_oauth_login(user_id: str, oauth_provider: str) -> None:

    def _do():
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo
        from src.kernel.persistence.uow import uow

        with uow() as s:
            for repo_provider in _targets(s, oauth_provider):
                UserRepoPlatformLinkRepo.link(s, str(user_id), repo_provider)

    _run(f"on_oauth_login({user_id},{oauth_provider})", _do)
    _kick_user_projects_refresh(user_id)
    _kick_vcs_role_backfill(user_id, "oauth-login")


def on_oauth_unbound(user_id: str, oauth_provider: str) -> None:

    def _do():
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo
        from src.kernel.persistence.uow import uow

        with uow() as s:
            for repo_provider in _targets(s, oauth_provider):
                if _has_other_source(s, user_id, repo_provider, exclude="oauth"):
                    continue
                UserRepoPlatformLinkRepo.revoke(s, str(user_id), repo_provider, "oauth_unbound")

    _run(f"on_oauth_unbound({user_id},{oauth_provider})", _do)
    _kick_user_projects_refresh(user_id)


def on_pat_saved(user_id: str, repo_provider: str) -> None:

    def _do():
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo
        from src.kernel.persistence.uow import uow

        with uow() as s:
            UserRepoPlatformLinkRepo.link(s, str(user_id), str(repo_provider))

    _run(f"on_pat_saved({user_id},{repo_provider})", _do)
    _kick_user_projects_refresh(user_id)


def on_pat_deleted(user_id: str, repo_provider: str) -> None:

    def _do():
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo
        from src.kernel.persistence.uow import uow

        with uow() as s:
            if _has_other_source(s, user_id, str(repo_provider), exclude="pat"):
                return
            UserRepoPlatformLinkRepo.revoke(s, str(user_id), str(repo_provider), "credential_deleted")

    _run(f"on_pat_deleted({user_id},{repo_provider})", _do)
    _kick_user_projects_refresh(user_id)


def on_platform_disabled(user_id: str, repo_provider: str) -> None:

    def _do():
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo
        from src.kernel.persistence.uow import uow

        with uow() as s:
            UserRepoPlatformLinkRepo.revoke(s, str(user_id), str(repo_provider), "disabled_by_user")

    _run(f"on_platform_disabled({user_id},{repo_provider})", _do)
    _kick_user_projects_refresh(user_id)