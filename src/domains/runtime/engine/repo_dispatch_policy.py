from __future__ import annotations

import os
import re
import threading
import time

from src.kernel.config import log
from src.kernel.repo_key import (
    canonical_repo_key,
    from_repo_key,
    parse_repo_key,
    repo_key_claim_fold,
)

REASON_PRIVATE_REPO_UNBOUND = "private_repo_unbound_engine"
REASON_PRIVATE_REPO_PUBLIC_WORKER = "private_repo_public_worker_forbidden"
REASON_PRIVATE_REPO_UNAVAILABLE = "private_repo_dedicated_unavailable"

# B2 env-required placeholders (no measured source yet; see
# docs/issue-7926/pending-values.md). Unset/invalid values fail safe:
# privacy caching stays disabled and VCS probe uses the existing client default timeout.
def _privacy_cache_max() -> int | None:
    raw = (os.environ.get("GRAPE_REPO_PRIVACY_CACHE_MAX") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _privacy_probe_timeout() -> int | None:
    raw = (os.environ.get("GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


_privacy_cache: dict[str, tuple[float, bool]] = {}
_privacy_lock = threading.Lock()

_DISPATCH_GUARD_ANCHOR = "_grape_runtime_private_repo_dispatch_guard_total"
_dispatch_guard_total = None
try:
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, _DISPATCH_GUARD_ANCHOR, None)
    if _existing is not None:
        _dispatch_guard_total = _existing
    else:
        from prometheus_client import Counter
        _dispatch_guard_total = Counter(
            "grape_runtime_private_repo_dispatch_guard_total",
            "private repo dispatch guard decisions by action and reason (issue #7926)",
            ["action", "reason"], registry=_reg)
        setattr(_reg, _DISPATCH_GUARD_ANCHOR, _dispatch_guard_total)
except Exception as _e_dispatch_metrics:
    _dispatch_guard_total = None
    log.warning(f"dispatch guard counter unavailable: {type(_e_dispatch_metrics).__name__}: {_e_dispatch_metrics}")


def _metrics_guard_inc(action: str, reason: str) -> None:
    if _dispatch_guard_total is not None:
        try:
            _dispatch_guard_total.labels(action=action, reason=reason).inc()
        except Exception as _exc:
            log.warning(f"private repo dispatch guard metric failed "
                        f"action={action} reason={reason}: "
                        f"{type(_exc).__name__}: {_exc}")


def _privacy_ttl() -> float | None:
    raw = (os.environ.get("GRAPE_REPO_PRIVACY_TTL_SECONDS") or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


def _privacy_negative_ttl() -> float | None:
    raw = (os.environ.get("GRAPE_REPO_PRIVACY_NEGATIVE_TTL_SECONDS") or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


def clear_privacy_cache() -> None:
    with _privacy_lock:
        _privacy_cache.clear()


def _privacy_cache_get(key: str) -> bool | None:
    ttl = _privacy_ttl()
    if ttl is None or ttl <= 0 or _privacy_cache_max() is None:
        return None
    with _privacy_lock:
        entry = _privacy_cache.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            _privacy_cache.pop(key, None)
            return None
        return value


_PRIVACY_USE_DEFAULT_TTL = object()


def _privacy_cache_put(key: str, value: bool, *,
                       ttl=_PRIVACY_USE_DEFAULT_TTL) -> None:
    effective_ttl = _privacy_ttl() if ttl is _PRIVACY_USE_DEFAULT_TTL else ttl
    cache_max = _privacy_cache_max()
    if effective_ttl is None or effective_ttl <= 0 or cache_max is None:
        return
    now = time.monotonic()
    with _privacy_lock:
        if len(_privacy_cache) >= cache_max:
            expired = [k for k, (exp, _v) in _privacy_cache.items() if exp <= now]
            for k in expired:
                _privacy_cache.pop(k, None)
            if len(_privacy_cache) >= cache_max:
                _privacy_cache.clear()
        _privacy_cache[key] = (now + effective_ttl, bool(value))


def _probe_repo_privacy(repo_key: str) -> bool | None:
    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        return None
    try:
        from src.domains.mgmt.public import repo_token_with_refresh
        token = repo_token_with_refresh(repo_key) or ""
    except Exception as e:
        log.debug(f"repo_privacy_state: token lookup failed repo={repo_key}: {e}")
        return None
    if not token:
        log.info(f"repo_privacy_state: no VCS token for repo={repo_key}, fail-closed")
        return None
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _timeout = _privacy_probe_timeout()
        if _timeout is None:
            info = VcsApiClient(provider, token, owner, repo).get_repo_info()
        else:
            info = VcsApiClient(provider, token, owner, repo).get_repo_info(
                timeout=_timeout)
    except Exception as e:
        log.warning(f"repo_privacy_state: vcs probe failed repo={repo_key}: {e}")
        return None
    if not isinstance(info, dict) or info.get("error"):
        log.warning(f"repo_privacy_state: vcs probe indeterminate repo={repo_key} "
                    f"error={info.get('error') if isinstance(info, dict) else type(info).__name__}")
        return None
    if info.get("private") is not None:
        return bool(info.get("private"))
    visibility = str(info.get("visibility") or "").strip().lower()
    if visibility:
        return visibility in ("private", "internal")
    log.warning(f"repo_privacy_state: vcs response lacks visibility repo={repo_key}")
    return None


def repo_privacy_state(repo_key: str) -> bool | None:
    if not repo_key:
        return None
    cache_key = canonical_repo_key(repo_key) or repo_key
    cached = _privacy_cache_get(cache_key)
    if cached is not None:
        return cached
    state = _probe_repo_privacy(repo_key)
    if state is None:
        _privacy_cache_put(cache_key, True, ttl=_privacy_negative_ttl())
        return None
    _privacy_cache_put(cache_key, state)
    return state


_SYNTHETIC_REPO_KEY_RE = re.compile(r"^chat:\d+(?::[^/]+)?$")


def _is_synthetic_repo_key(repo_key: str) -> bool:
    return bool(_SYNTHETIC_REPO_KEY_RE.fullmatch(str(repo_key or "").strip()))


def repo_is_private(repo_key: str) -> bool:
    if not repo_key or _is_synthetic_repo_key(repo_key):
        return False
    return repo_privacy_state(repo_key) is not False


def repo_owner_login(repo_key: str) -> str:
    _provider, owner, _repo = parse_repo_key(repo_key or "")
    return str(owner or "").strip()


def _member_repo_scope_authorized(member: dict, repo_key: str, *,
                                  user_id=0, repo_sets: dict | None = None) -> bool:
    if not isinstance(member, dict):
        return False
    try:
        cid = int(member.get("credential_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid <= 0:
        return False
    scope = str(member.get("scope") or "global").strip().lower()
    owner_id = str(member.get("owner_id") or "").strip()
    owner_name = str(member.get("owner_name") or "").strip()
    if scope == "repo":
        from src.domains.runtime.public import (
            credential_repo_set_with_primary,
            repo_set_excludes,
        )
        own = credential_repo_set_with_primary(
            cid, owner_id, cache=repo_sets, log_tag="repo_dispatch_policy")
        folded = repo_key_claim_fold(from_repo_key(repo_key or ""))
        return not repo_set_excludes(own, folded)
    if scope == "user":
        uid = str(user_id or "").strip()
        if uid and owner_id and owner_id == uid:
            return True
        repo_owner = repo_owner_login(repo_key)
        if owner_name and repo_owner and owner_name.lower() == repo_owner.lower():
            return True
        if not owner_name and owner_id:
            try:
                from src.domains.mgmt.public import get_grape_account_by_id
                acc = get_grape_account_by_id(owner_id) or {}
                acc_name = str(acc.get("username") or "").strip()
                if acc_name and repo_owner and acc_name.lower() == repo_owner.lower():
                    return True
            except Exception as e:
                log.warning(f"private repo authorization owner lookup failed owner={owner_id}: {e}")
        return False
    return False


def _member_private_repo_auth_reason(member: dict, repo_key: str, *,
                                     user_id=0, repo_sets: dict | None = None,
                                     enforce_loop: bool = False, scene_id: str = "",
                                     agent_type: str = "", pool_engine_ids: str = "",
                                     pool_selector: str = "") -> str:
    if not isinstance(member, dict) or not member.get("runtime_id"):
        _metrics_guard_inc("reject", REASON_PRIVATE_REPO_UNAVAILABLE)
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if not _member_repo_scope_authorized(member, repo_key, user_id=user_id,
                                         repo_sets=repo_sets):
        _metrics_guard_inc("reject", REASON_PRIVATE_REPO_PUBLIC_WORKER)
        return REASON_PRIVATE_REPO_PUBLIC_WORKER
    if enforce_loop:
        from src.domains.runtime.engine.engine_select import private_repo_loop_allows
        if not private_repo_loop_allows(
                member, repo_key, scene_id=scene_id, agent_type=agent_type,
                user_id=user_id, pool_engine_ids=pool_engine_ids,
                pool_selector=pool_selector):
            _metrics_guard_inc("reject", REASON_PRIVATE_REPO_UNBOUND)
            return REASON_PRIVATE_REPO_UNBOUND
    return ""


def engine_authorized_for_private_repo(member: dict, repo_key: str, *,
                                       user_id=0, repo_sets: dict | None = None,
                                       enforce_loop: bool = False, scene_id: str = "",
                                       agent_type: str = "", pool_engine_ids: str = "",
                                       pool_selector: str = "") -> bool:
    return not _member_private_repo_auth_reason(
        member, repo_key, user_id=user_id, repo_sets=repo_sets,
        enforce_loop=enforce_loop, scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)


def _guard_private_repo_members(members: list[dict], repo_key: str, *,
                                user_id=0, repo_sets: dict | None = None,
                                enforce_loop: bool = False, scene_id: str = "",
                                agent_type: str = "", pool_engine_ids: str = "",
                                pool_selector: str = ""
                                ) -> tuple[list[dict], str, list[dict]]:
    allowed: list[dict] = []
    dropped: list[dict] = []
    for member in members or []:
        reason = _member_private_repo_auth_reason(
            member, repo_key, user_id=user_id, repo_sets=repo_sets,
            enforce_loop=enforce_loop, scene_id=scene_id, agent_type=agent_type,
            pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
        if not reason:
            allowed.append(member)
        else:
            dropped.append({"runtime_id": member.get("runtime_id") if isinstance(member, dict) else None,
                            "name": (member.get("name") or "") if isinstance(member, dict) else "",
                            "reason": reason})
    if allowed:
        return allowed, "", dropped
    return [], private_repo_dropped_reason(dropped), dropped


def private_repo_guard(members: list[dict], repo_key: str, *,
                       user_id=0, repo_sets: dict | None = None,
                       enforce_loop: bool = False, scene_id: str = "",
                       agent_type: str = "", pool_engine_ids: str = "",
                       pool_selector: str = ""
                       ) -> tuple[list[dict], str, list[dict]]:
    if not repo_key or not repo_is_private(repo_key):
        return list(members or []), "", []
    return _guard_private_repo_members(
        members, repo_key, user_id=user_id, repo_sets=repo_sets,
        enforce_loop=enforce_loop, scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)


_UNAVAILABLE_DROP_REASONS = {
    REASON_PRIVATE_REPO_UNAVAILABLE,
    "offline",
    "stale",
    "role",
    "capability",
}


def private_repo_dropped_reason(dropped) -> str:
    reasons = [str(item.get("reason") or "")
               for item in (dropped or []) if isinstance(item, dict)]
    if not reasons:
        return REASON_PRIVATE_REPO_UNBOUND
    if any(reason in _UNAVAILABLE_DROP_REASONS for reason in reasons):
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if any(reason == REASON_PRIVATE_REPO_UNBOUND for reason in reasons):
        return REASON_PRIVATE_REPO_UNBOUND
    if any(reason == REASON_PRIVATE_REPO_PUBLIC_WORKER for reason in reasons):
        return REASON_PRIVATE_REPO_PUBLIC_WORKER
    return REASON_PRIVATE_REPO_UNAVAILABLE


def _member_from_runtime_row(row) -> dict:
    return {
        "runtime_id": int(row[0] or 0),
        "scope": row[4] or row[1] or "global",
        "owner_id": row[5] or row[2] or "",
        "owner_name": row[6] or "",
        "credential_id": row[3] or 0,
    }


def _load_runtime_members(ids, cursor=None) -> dict[int, dict] | None:
    if not ids:
        return {}
    sql = (
        "SELECT r.id, COALESCE(r.scope,'global'), COALESCE(r.owner_id,''), "
        "COALESCE(r.credential_id,0), COALESCE(rc.scope,''), COALESCE(rc.owner_id,''), "
        "COALESCE(rc.owner_name,'') "
        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc "
        "ON rc.id=r.credential_id "
        f"WHERE r.id IN ({','.join('?' * len(ids))})"
    )
    try:
        if cursor is not None:
            cursor.execute(sql, tuple(ids))
            rows = cursor.fetchall()
        else:
            from src.domains.runtime.db_read import runtime_read
            from src.domains.runtime.engine import service as _svc
            with runtime_read(_svc._rt_db) as c:
                c.execute(sql, tuple(ids))
                rows = c.fetchall()
    except Exception as e:
        log.warning(f"private repo runtime member read failed ids={ids}: {e}")
        return None
    by_id = {}
    for row in rows or []:
        member = _member_from_runtime_row(row)
        by_id[member["runtime_id"]] = member
    return by_id


def private_repo_guard_ids(engine_ids, repo_key: str, *,
                           user_id=0, cursor=None,
                           repo_sets: dict | None = None,
                           enforce_loop: bool = False, scene_id: str = "",
                           agent_type: str = "", pool_engine_ids: str = "",
                           pool_selector: str = ""
                           ) -> tuple[list[int], str, list[dict]]:
    ids: list[int] = []
    seen_ids: set[int] = set()
    for raw in engine_ids or []:
        try:
            rid = int(raw)
        except (TypeError, ValueError) as _exc:
            log.debug(f"private repo dispatch guard skipped non-numeric engine id: {_exc}")
            continue
        if rid > 0 and rid not in seen_ids:
            seen_ids.add(rid)
            ids.append(rid)
    if not repo_key or not repo_is_private(repo_key):
        return ids, "", []
    if not ids:
        return [], REASON_PRIVATE_REPO_UNBOUND, []
    by_id = _load_runtime_members(ids, cursor)
    if by_id is None:
        dropped = [{"runtime_id": rid, "name": "", "reason": REASON_PRIVATE_REPO_UNAVAILABLE}
                   for rid in ids]
        return [], REASON_PRIVATE_REPO_UNAVAILABLE, dropped
    members: list[dict] = []
    dropped: list[dict] = []
    for rid in ids:
        member = by_id.get(rid)
        if member is not None:
            members.append(member)
        else:
            dropped.append({"runtime_id": rid, "name": "",
                            "reason": REASON_PRIVATE_REPO_UNAVAILABLE})
    allowed_members, _reason, member_dropped = _guard_private_repo_members(
        members, repo_key, user_id=user_id, repo_sets=repo_sets,
        enforce_loop=enforce_loop, scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
    dropped.extend(member_dropped)
    if allowed_members:
        return [m["runtime_id"] for m in allowed_members], "", dropped
    return [], private_repo_dropped_reason(dropped), dropped


_UNSET_MEMBER = object()


def private_repo_runtime_member(runtime_id: int, cursor=None) -> dict:
    rid = int(runtime_id)
    by_id = _load_runtime_members([rid], cursor)
    if not by_id:
        return {}
    return by_id.get(rid) or {}


def claim_engine_private_repo_reason(cursor, runtime_id: int, repo_key: str,
                                     task_user_id=0, repo_set_cache: dict | None = None,
                                     *, scene_id: str = "", agent_type: str = "",
                                     pool_engine_ids: str = "",
                                     pool_selector: str = "",
                                     member: dict | object = _UNSET_MEMBER) -> str:
    if not repo_key or not repo_is_private(repo_key):
        return ""
    rid = int(runtime_id)
    if member is _UNSET_MEMBER:
        by_id = _load_runtime_members([rid], cursor)
        if by_id is None:
            log.warning(f"private repo claim guard read failed runtime={runtime_id} "
                        f"repo={repo_key}")
            return REASON_PRIVATE_REPO_UNAVAILABLE
        member = by_id.get(rid)
    if not member:
        log.warning(f"private repo claim guard runtime missing runtime={runtime_id} "
                    f"repo={repo_key}")
        return REASON_PRIVATE_REPO_UNAVAILABLE
    reason = _member_private_repo_auth_reason(
        member, repo_key, user_id=task_user_id, repo_sets=repo_set_cache,
        enforce_loop=True, scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
    if reason:
        log.warning(f"private repo claim guard rejected runtime={runtime_id} "
                    f"repo={repo_key} reason_code={reason} scope={member['scope']} "
                    f"owner={member['owner_id'] or member['owner_name']}")
    return reason


def private_repo_direct_block_reason(repo_key: str, *, scene_id: str = "",
                                     agent_type: str = "", user_id: int = 0,
                                     engine_id: int = 0,
                                     pool_engine_ids: str = "",
                                     pool_selector: str = "") -> str:
    if not repo_key or not repo_is_private(repo_key):
        return ""
    if engine_id:
        allowed, reason, dropped = private_repo_guard_ids(
            [engine_id], repo_key, user_id=user_id, enforce_loop=True,
            scene_id=scene_id, agent_type=agent_type,
            pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
        if not allowed:
            return reason or REASON_PRIVATE_REPO_PUBLIC_WORKER
        log.warning(f"private repo {repo_key} blocks local direct fallback for "
                    f"authorized runtime_id={engine_id} dropped={dropped}")
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if not scene_id or not agent_type:
        return REASON_PRIVATE_REPO_UNBOUND
    return REASON_PRIVATE_REPO_UNAVAILABLE


def private_repo_filter_runtime(runtime_id, repo_key: str, *,
                                user_id=0, cursor=None, enforce_loop: bool = False,
                                scene_id: str = "", agent_type: str = "",
                                pool_engine_ids: str = "", pool_selector: str = "",
                                log_fn=None, context: str = "") -> tuple[int, str]:
    try:
        rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        rid = 0
    if not repo_key or not repo_is_private(repo_key):
        return rid, ""
    if rid <= 0:
        return 0, REASON_PRIVATE_REPO_UNBOUND
    allowed, reason, dropped = private_repo_guard_ids(
        [rid], repo_key, user_id=user_id, cursor=cursor, enforce_loop=enforce_loop,
        scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
    if allowed:
        return rid, ""
    effective = reason or REASON_PRIVATE_REPO_PUBLIC_WORKER
    if log_fn is not None:
        log_fn(f"{context} private repo {repo_key} rejects "
               f"unauthorized runtime_id={rid} reason_code={effective} "
               f"dropped={dropped}")
    return 0, effective


def private_repo_filter_pool(engine_ids, repo_key: str, *,
                             user_id=0, cursor=None, enforce_loop: bool = False,
                             scene_id: str = "", agent_type: str = "",
                             pool_engine_ids: str = "", pool_selector: str = "",
                             log_fn=None, context: str = ""
                             ) -> tuple[list[int], str, list[dict]]:
    requested = list(engine_ids or [])
    if not repo_key or not repo_is_private(repo_key):
        return requested, "", []
    allowed, reason, dropped = private_repo_guard_ids(
        requested, repo_key, user_id=user_id, cursor=cursor, enforce_loop=enforce_loop,
        scene_id=scene_id, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)
    if log_fn is not None and (dropped or not allowed):
        log_fn(f"{context} private repo {repo_key} pool guard "
               f"requested={requested} allowed={allowed} "
               f"reason_code={reason or REASON_PRIVATE_REPO_UNBOUND} "
               f"dropped={dropped}")
    return allowed, reason, dropped


def private_repo_loop_scene(repo_key: str, *, issue_id: str = "") -> tuple[str, int, str]:
    try:
        from src.domains.runtime.engine.target_repo_dispatch import (
            resolve_issue_scene_binding,
        )
        scene, uid = resolve_issue_scene_binding(repo_key, issue_id)
        return scene, uid, ""
    except Exception as e:
        log.warning(f"private repo loop scene resolve failed repo={repo_key}: {e}")
        return "", 0, REASON_PRIVATE_REPO_UNAVAILABLE


def private_repo_pool_for_scene(engine_ids, repo_key: str, *,
                                scene_id: str = "", scene_uid: int = 0,
                                scene_err: str = "", user_id: int = 0,
                                agent_type: str = "", cursor=None,
                                log_fn=None, context: str = ""
                                ) -> tuple[list[int], str, list[dict]]:
    requested = list(engine_ids or [])
    if not repo_key or not repo_is_private(repo_key):
        return requested, "", []
    if scene_err:
        if log_fn is not None:
            log_fn(f"{context} private repo {repo_key} loop scene resolve failed "
                   f"reason_code={scene_err}")
        return [], scene_err, []
    if not requested:
        return [], REASON_PRIVATE_REPO_UNBOUND, []
    allowed, reason, dropped = private_repo_filter_pool(
        requested, repo_key, user_id=user_id or scene_uid, cursor=cursor,
        enforce_loop=True, scene_id=scene_id, agent_type=agent_type,
        log_fn=log_fn, context=context)
    if allowed:
        return allowed, reason, dropped
    return allowed, reason or REASON_PRIVATE_REPO_UNBOUND, dropped


def private_repo_loop_pool_guard(engine_ids, repo_key: str, *,
                                 issue_id: str = "", user_id: int = 0,
                                 agent_type: str = "", cursor=None,
                                 log_fn=None, context: str = ""
                                 ) -> tuple[list[int], str, list[dict]]:
    if not repo_key or not repo_is_private(repo_key):
        return list(engine_ids or []), "", []
    scene, scene_uid, scene_err = private_repo_loop_scene(repo_key, issue_id=issue_id)
    return private_repo_pool_for_scene(
        engine_ids, repo_key, scene_id=scene, scene_uid=scene_uid,
        scene_err=scene_err, user_id=user_id, agent_type=agent_type,
        cursor=cursor, log_fn=log_fn, context=context)


def private_repo_loop_runtime_guard(runtime_id, repo_key: str, *,
                                    issue_id: str = "", user_id: int = 0,
                                    agent_type: str = "", cursor=None,
                                    pool_engine_ids: str = "",
                                    pool_selector: str = "",
                                    log_fn=None, context: str = ""
                                    ) -> tuple[int, str]:
    if not repo_key or not repo_is_private(repo_key):
        try:
            return int(runtime_id or 0), ""
        except (TypeError, ValueError):
            return 0, ""
    scene, scene_uid, scene_err = private_repo_loop_scene(repo_key, issue_id=issue_id)
    if scene_err:
        if log_fn is not None:
            log_fn(f"{context} private repo {repo_key} loop scene resolve failed "
                   f"reason_code={scene_err}")
        return 0, scene_err
    return private_repo_filter_runtime(
        runtime_id, repo_key, user_id=user_id or scene_uid, cursor=cursor,
        enforce_loop=True, scene_id=scene, agent_type=agent_type,
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector,
        log_fn=log_fn, context=context)


def private_repo_chat_dispatch_reason(repo_key: str, *, agent_type: str = "chat",
                                      user_id: int = 0, engine_id: int = 0,
                                      kind: str = "", issue_id: str = "") -> str:
    if not repo_key or not repo_is_private(repo_key):
        return ""
    scene, scene_uid, scene_err = private_repo_loop_scene(repo_key, issue_id=issue_id)
    if scene_err:
        return scene_err
    uid = user_id or scene_uid or 0
    if not engine_id:
        return REASON_PRIVATE_REPO_UNBOUND
    if kind == "direct":
        return private_repo_direct_block_reason(
            repo_key, scene_id=scene, agent_type=agent_type, user_id=uid,
            engine_id=engine_id)
    allowed, reason, _ = private_repo_guard_ids(
        [engine_id], repo_key, user_id=uid, enforce_loop=True,
        scene_id=scene, agent_type=agent_type)
    return "" if allowed else (reason or REASON_PRIVATE_REPO_UNBOUND)
