"""VCS 角色快照 → 仓库级 authz 绑定分层同步。

写权限不再由 personal-owner/org-owner 自带，而由每仓上游 VCS 角色快照生成
`granted_by=vcs-role-sync` 的仓库级绑定。手工绑定（非 sync/link-org）优先，
legacy `link-org` 绑定保留不自动撤；`unknown` 只标记 stale、不动绑定。
"""

from __future__ import annotations

import math
import os

from src.domains.authz import db, service
from src.domains.authz.vcs_role_sync_bindings import (
    _active_repo_bindings, _binding_snapshot_state, _revoke_sync, apply_snapshot,
    probe_snapshot, sync_user_repo,
)
from src.domains.authz.vcs_role_sync_candidates import (
    _repo_keys_for_scopes, list_backfill_candidates, list_repo_related_users,
    list_user_sync_candidates,
)
from src.domains.authz.vcs_role_sync_common import (
    CandidateScanError, SnapshotScanError, _canonical_repo_key, _clamp_ratio,
    _env_float, _meta_get, _meta_set, _mgmt_rows, _parse_iso_utc, _row_pair,
    _subject_ref,
)
from src.domains.authz.vcs_role_sync_executor import (
    _ASYNC_WORKERS, _PENDING, _PENDING_LOCK, _cancel_pending_timers, _debounce_seconds,
    _executor, _schedule_debounced, _shutdown_sync_executor, _spawn_async,
)
from src.domains.authz.vcs_role_sync_member_pending import (
    _MEMBER_EVENT_TOKENS, _canon_event_header, _decode_member_pending,
    _delete_member_pending, _encode_member_pending, _list_member_pending,
    _member_pending_key, _prune_member_pending, _record_member_pending,
    _user_provider_logins, parse_member_event,
)
from src.domains.authz.vcs_role_sync_migration import (
    _migrate_scope_bindings, migrate_repo_authz, migrate_scope_authz,
)
from src.domains.authz.vcs_role_sync_reconcile import (
    _SYNC_FAILURE_ACTIONS, _apply_probed_snapshot, _candidate_cursor, _plan_change,
    _reconcile_vcs_roles, _record_last_run, reconcile_vcs_roles,
)
from src.domains.authz.vcs_role_sync_roles import (
    REPO_ROLE_BUNDLES, VCS_ROLE_BUNDLE, _LEGACY_SOURCE, _SYNC_SOURCE, canonical_role,
    project_snapshot,
)
from src.domains.authz.vcs_role_sync_snapshot import (
    _snapshot_state_map, get_snapshot, save_snapshot,
)
from src.domains.authz.vcs_role_sync_status import (
    _sync_thresholds, enforce_gate, sync_status,
)
from src.domains.authz.vcs_role_sync_webhook import consume_webhook_events
from src.kernel.config import log


def repo_scope_for(repo_key: str) -> str:
    from src.api.authz_pep_guard import resolve_repo_scope
    return resolve_repo_scope(repo_key)


def _safe_sync(uid: str, repo_key: str, trigger: str) -> None:
    try:
        sync_user_repo(uid, repo_key, trigger=trigger)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] async sync failed uid={uid} repo={repo_key}: {exc}")


def enqueue_sync(uid, repo_key: str, *, trigger: str = "") -> bool:
    uid_s = str(uid or "").strip()
    rk = str(repo_key or "").strip()
    if not uid_s or not rk:
        return False
    _spawn_async(lambda: _safe_sync(uid_s, rk, trigger),
                 f"vcs-sync-{uid_s}-{rk}")
    return True


def enqueue_repo_users(repo_key: str, *, trigger: str = "",
                       extra_users=None) -> int:
    rk = _canonical_repo_key(repo_key)
    users = set(list_repo_related_users(rk))
    for uid in extra_users or ():
        uid_s = str(uid or "").strip()
        if uid_s and uid_s != "0":
            users.add(uid_s)
    if not users:
        return 0
    ordered = sorted(users)

    def _run():
        for uid in ordered:
            _safe_sync(uid, rk, trigger)

    _spawn_async(_run, f"vcs-sync-repo-{rk}")
    return len(ordered)


def enqueue_user_candidates(uid, *, trigger: str = "login") -> bool:
    uid_s = str(uid or "").strip()
    if not uid_s:
        return False

    def _run():
        for rk in list_user_sync_candidates(uid_s):
            _safe_sync(uid_s, rk, trigger)
        _consume_member_pending_for_user(uid_s)

    return _schedule_debounced(f"user:{uid_s}", _run, f"vcs-sync-user-{uid_s}")


def refresh_user_role(uid, repo_key: str, *, trigger: str = "manual") -> dict:
    return sync_user_repo(uid, repo_key, trigger=trigger)


def _consume_member_pending_for_user(uid: str, trigger: str = "") -> int:
    identities = _user_provider_logins(uid)
    if not identities:
        return 0
    consumed = 0
    for key, data in _list_member_pending():
        if (data["provider"], data["login"].lower()) not in identities:
            continue
        entry_trigger = trigger or f"member-pending:{data['action']}"
        try:
            result = sync_user_repo(str(uid), data["repo_key"], trigger=entry_trigger)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending sync failed: {exc}")
            continue
        if result.get("state") in ("ok", "denied"):
            _delete_member_pending([key])
            consumed += 1
    return consumed


def _consume_member_pending() -> int:
    consumed = 0
    for key, data in _list_member_pending():
        try:
            from src.domains.mgmt.public import resolve_user_id_by_platform_login
            uid = str(resolve_user_id_by_platform_login(
                data["provider"], data["login"]) or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending resolve failed: {exc}")
            continue
        if not uid:
            continue
        try:
            result = sync_user_repo(uid, data["repo_key"],
                                    trigger=f"member-pending:{data['action']}")
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending sync failed uid={uid}: {exc}")
            continue
        if result.get("state") in ("ok", "denied"):
            _delete_member_pending([key])
            consumed += 1
    _prune_member_pending()
    return consumed


def handle_member_event(provider: str, repo_key: str, event_header: str,
                        payload: dict) -> dict:
    parsed = parse_member_event(provider, repo_key, event_header, payload)
    if parsed is None:
        return {"handled": False}
    action = parsed["action"]
    login = parsed["login"]
    if not login:
        return {"handled": True, "enqueued": False, "action": action,
                "reason": "MEMBER_LOGIN_MISSING"}
    uid = 0
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login
        uid = resolve_user_id_by_platform_login(parsed["provider"], login) or 0
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member user lookup failed provider={provider}: {exc}")
    if not uid:
        _record_member_pending(parsed["provider"], parsed["repo_key"], login, action)
        return {"handled": True, "enqueued": False, "action": action,
                "reason": "USER_NOT_MAPPED"}
    enqueued = enqueue_sync(str(uid), parsed["repo_key"],
                            trigger=f"webhook-member:{action}")
    return {"handled": True, "enqueued": bool(enqueued), "action": action,
            "uid": str(uid)}


def backfill_vcs_roles(*, dry_run: bool = False, limit: int = 0) -> dict:
    return reconcile_vcs_roles(dry_run=dry_run, limit=limit)


_SYNC_TASKS: set = set()


def start_vcs_role_sync_scheduler(interval: float | None = None):
    from src.domains.mgmt.user.periodic_worker import (
        run_blocking_cycle, run_periodic_loop, start_periodic_task,
    )

    raw_interval = (interval if interval is not None else
                    _env_float("GRAPE_AUTHZ_SYNC_RECONCILE_INTERVAL_SECONDS", 300.0))
    try:
        interval_s = float(raw_interval)
    except (TypeError, ValueError):
        interval_s = 300.0
    if not math.isfinite(interval_s) or interval_s <= 0:
        interval_s = 300.0
    raw_initial = os.environ.get(
        "GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS", "60").strip()
    try:
        initial = float(raw_initial) if raw_initial else 60.0
    except ValueError:
        initial = 60.0
    if not math.isfinite(initial) or initial < 0:
        initial = 0.0

    async def _cycle():
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("vcs.sync.cycle", {"interval": interval_s}), \
                feature_profile({"feature": "vcs.sync", "operation": "cycle"}):
            try:
                await run_blocking_cycle(consume_webhook_events)
                await run_blocking_cycle(reconcile_vcs_roles)
                status = await run_blocking_cycle(sync_status)
                if status.get("alerts"):
                    log.warning(
                        f"[VCS_ROLE_SYNC] gate alerts={','.join(status['alerts'])} "
                        f"coverage={status['coverage']} pending={status['pending']}"
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[VCS_ROLE_SYNC] reconcile cycle failed: {exc}")

    def _factory():
        return run_periodic_loop("vcs role sync", interval_s, initial, _cycle)

    return start_periodic_task("vcs-role-sync-reconcile", _factory, _SYNC_TASKS,
                               f"VCS role sync scheduler (interval={interval_s}s)")


async def stop_vcs_role_sync_scheduler():
    import asyncio

    _cancel_pending_timers()
    from src.domains.mgmt.user.periodic_worker import stop_periodic_tasks
    await stop_periodic_tasks(_SYNC_TASKS, "VCS role sync scheduler")
    await asyncio.to_thread(_shutdown_sync_executor, True)