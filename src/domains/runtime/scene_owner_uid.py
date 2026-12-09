"""Unified resolver for the account that owns an issue/scene (issue #4486).

Why this exists
---------------
When ``issue_state.scene_user_id`` is written as ``0`` every task dispatched from
that issue inherits ``agent_tasks.user_id = 0``. A scene node bound to a
``scope=user`` engine can then never be claimed: ``claim_by_tag`` requires
``t.user_id = <engine owner account id>`` and 0 matches nobody, while the
dispatch-side scope check treats an invalid user id as "not blocking". The task
sits in ``queued`` until the stale sweeper fails it, with no log line that
explains why.

The mapping tables were not the problem (identity rows exist and resolve); the
problem is that two write paths stored a literal 0:

* switching an issue to another scene on hand-off without backfilling the owner
  (older implementation wrote 0 and overwrote a previously valid owner);
* issues opened by a bot/external account whose login has no platform mapping.

This module centralizes the "who owns this pipeline" lookup. It returns an
empty string when nothing resolves; callers must pass ``None`` to
``set_issue_scene`` in that case (keep the stored value / leave it empty) and
must never write ``0``.

Resolution order (earlier wins)
-------------------------------
1. ``preferred_uid`` supplied by the caller (already-resolved issue owner, etc.)
2. explicit platform logins (issue creator / event actor) via external identities
3. the same names treated as platform account names (legacy shape)
4. ``devops_pipeline_scene.created_by`` of the target scene
5. ``devops_pipeline_scene.user_id`` of a user-scoped scene row

Note: ``task.user_id`` also selects the GitCode token used to execute the
task (dispatch identity). Level 4/5 therefore means "the pipeline owner runs
it", which is the intended semantic for a personal scene; a shared scene is
expected to resolve at level 1/2 and never reach them.
"""

from collections.abc import Iterable
from typing import Any

__all__ = ["resolve_scene_owner_uid", "normalize_uid"]

_MAX_CANDIDATES = 8


def _log_debug(message: str) -> None:
    """Best-effort debug log; never raises (resolver is on a hot path)."""
    try:
        from src.kernel.config import log

        log.debug(message)
    except Exception:  # noqa: BLE001 - logging must not break resolution
        return


def _has_uid(value: Any) -> bool:
    from src.kernel.user_ids import has_user_id

    return has_user_id(value)


def normalize_uid(value: Any) -> str:
    """账号 id 归一：空/0/None 一律视为「不可用」，返回 ""（Issue #5187 复审公开）。"""
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in ("", "0", "none", "null") else text


_clean = normalize_uid


def _provider_of(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import parse_repo_key

        return str((parse_repo_key(repo_key) or ("", "", ""))[0] or "")
    except Exception:  # noqa: BLE001 - provider lookup is best effort
        return ""


def _uid_by_platform_login(provider: str, login: str) -> str:
    """Platform login -> account id (authoritative external-identity rows)."""
    if not provider or not login:
        return ""
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login

        uid = resolve_user_id_by_platform_login(provider, login)
        return _clean(uid) if _has_uid(uid) else ""
    except Exception:  # noqa: BLE001
        return ""


def _uid_by_account_name(name: str) -> str:
    """Platform account name -> account id (legacy login != username shape)."""
    if not name:
        return ""
    try:
        from src.domains.mgmt.public import account_id_by_username_ci_any

        uid = account_id_by_username_ci_any(name)
        return _clean(uid) if _has_uid(uid) else ""
    except Exception:  # noqa: BLE001
        return ""


def resolve_scene_owner_uid(repo_key: str, scene_id: str,
                            candidates: Iterable[Any] = (),
                            preferred_uid: Any = None) -> str:
    """Resolve the owning account id; return "" when unresolvable (never "0").

    ``repo_key`` selects the provider and the repository-scoped scene row.
    With an empty ``scene_id`` only levels 1-3 run.
    """
    if _has_uid(preferred_uid):
        return _clean(preferred_uid)

    provider = _provider_of(repo_key)
    seen: list[str] = []
    for cand in candidates or ():
        name = _clean(cand)
        if not name or name in seen:
            continue
        seen.append(name)
        if len(seen) > _MAX_CANDIDATES:
            break
        uid = _uid_by_platform_login(provider, name) or _uid_by_account_name(name)
        if uid:
            return uid

    scene = _clean(scene_id)
    if not scene:
        return ""
    try:
        from src.domains.mgmt.public import scene_created_by_any

        creator = _clean(scene_created_by_any(scene, repo_key or ""))
        if creator:
            uid = _uid_by_account_name(creator) or _uid_by_platform_login(provider, creator)
            if uid:
                return uid
    except Exception as exc:  # noqa: BLE001 - scene row may be absent/unreadable
        _log_debug(f"scene creator lookup failed scene={scene} repo={repo_key}: {exc}")
    try:
        from src.domains.mgmt.public import scene_owner_uid_any

        uid = _clean(scene_owner_uid_any(scene, repo_key or ""))
        if _has_uid(uid):
            return uid
    except Exception as exc:  # noqa: BLE001 - same source, best effort only
        _log_debug(f"scene owner uid lookup failed scene={scene} repo={repo_key}: {exc}")
    return ""