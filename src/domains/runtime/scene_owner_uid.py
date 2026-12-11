
from collections.abc import Iterable
from typing import Any

__all__ = ["resolve_scene_owner_uid", "normalize_uid"]

_MAX_CANDIDATES = 8


def _log_debug(message: str) -> None:
    try:
        from src.kernel.config import log

        log.debug(message)
    except Exception:  # noqa: BLE001 - logging must not break resolution
        return


def _has_uid(value: Any) -> bool:
    from src.kernel.user_ids import has_user_id

    return has_user_id(value)


def normalize_uid(value: Any) -> str:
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
    if not provider or not login:
        return ""
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login

        uid = resolve_user_id_by_platform_login(provider, login)
        return _clean(uid) if _has_uid(uid) else ""
    except Exception:  # noqa: BLE001
        return ""


def _uid_by_account_name(name: str) -> str:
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