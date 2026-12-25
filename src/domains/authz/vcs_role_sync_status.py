"""VCS 角色同步状态指标与门禁。"""

from __future__ import annotations

import math
import time

from src.domains.authz.vcs_role_sync_common import (
    CandidateScanError, _canonical_repo_key, _clamp_ratio, _env_float, _meta_get,
    _parse_iso_utc,
)
from src.domains.authz.vcs_role_sync_roles import _LEGACY_SOURCE, _SYNC_SOURCE
from src.kernel.config import log


def _sync_thresholds() -> dict:
    min_cov = _clamp_ratio(_env_float("GRAPE_AUTHZ_SYNC_MIN_COVERAGE", 0.8), 0.8)
    max_unknown = _clamp_ratio(_env_float("GRAPE_AUTHZ_SYNC_MAX_UNKNOWN_RATIO", 0.2), 0.2)
    interval = _env_float("GRAPE_AUTHZ_SYNC_RECONCILE_INTERVAL_SECONDS", 300.0)
    if not math.isfinite(interval) or interval <= 0:
        interval = 300.0
    max_age = _env_float("GRAPE_AUTHZ_SYNC_MAX_AGE_SECONDS", max(900.0, interval * 3))
    if not math.isfinite(max_age) or max_age <= 0:
        max_age = max(900.0, interval * 3)
    return {"min_coverage": min_cov, "max_unknown_ratio": max_unknown,
            "max_age_seconds": max_age}


def sync_status() -> dict:
    from src.domains.authz import db as _db
    from src.domains.authz import vcs_role_sync as core

    scan_failed = False
    try:
        candidates = core.list_backfill_candidates()
    except CandidateScanError as exc:
        log.warning(f"[VCS_ROLE_SYNC] status candidate scan failed: {exc}")
        candidates = []
        scan_failed = True
    total = len(candidates)
    flags_by_pair: dict[tuple[str, str], dict[str, bool]] = {}
    try:
        rows = _db.conn().execute(
            "SELECT DISTINCT s.external_ref, b.scope_ref, b.granted_by"
            " FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.status='active'"
            " AND u.code IN ('repo-viewer','repo-developer','repo-maintainer','repo-admin')"
        ).fetchall()
        for r in rows:
            ref = str(r[0] or "")
            if not ref.startswith("grape:"):
                continue
            scope = str(r[1] or "")
            granted_by = str(r[2] or "")
            slot = flags_by_pair.setdefault((ref[6:], scope),
                                            {"sync": False, "manual": False, "legacy": False})
            if granted_by == _SYNC_SOURCE:
                slot["sync"] = True
            elif granted_by == _LEGACY_SOURCE:
                slot["legacy"] = True
            else:
                slot["manual"] = True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] status binding scan failed: {exc}")
        scan_failed = True
    snapshot_scan_failed = False
    try:
        snapshot_state = core._snapshot_state_map()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] status snapshot scan failed: {exc}")
        snapshot_state = {}
        snapshot_scan_failed = True
    synced = 0
    pending = 0
    manual_override = 0
    legacy = 0
    denied = 0
    for c in candidates:
        uid = str(c.get("uid") or "")
        rk = _canonical_repo_key(str(c.get("repo_key") or "")).lower()
        scope = str(c.get("scope") or "")
        flags = flags_by_pair.get((uid, scope))
        if flags and flags["sync"]:
            synced += 1
        elif flags and flags["manual"]:
            manual_override += 1
        elif flags and flags["legacy"]:
            legacy += 1
        elif snapshot_state.get((uid, rk)) == "denied":
            denied += 1
        else:
            pending += 1
    eligible = synced + pending
    coverage = (synced / eligible) if eligible else 1.0
    snapshot_rows = len(snapshot_state)
    unknown_rows = sum(1 for v in snapshot_state.values() if v == "unknown")
    unknown_ratio = (unknown_rows / snapshot_rows) if snapshot_rows else 0.0
    last_run_at = _meta_get("vcs_role_sync_last_run_at")
    last_result = _meta_get("vcs_role_sync_last_result")
    from src.domains.authz.vcs_role_sync_webhook import _DEAD_TOTAL_KEY
    try:
        webhook_dead_letters = int(_meta_get(_DEAD_TOTAL_KEY) or 0)
    except ValueError:
        webhook_dead_letters = 0
    thresholds = _sync_thresholds()
    alerts: list[str] = []
    if webhook_dead_letters > 0:
        alerts.append("webhook_events_dead_lettered")
    if scan_failed:
        alerts.append("candidate_scan_failed")
    if snapshot_scan_failed:
        alerts.append("snapshot_scan_failed")
    if last_result == "failed":
        alerts.append("last_reconcile_failed")
    if total > 0:
        if coverage < thresholds["min_coverage"]:
            alerts.append("coverage_below_threshold")
        if unknown_ratio > thresholds["max_unknown_ratio"]:
            alerts.append("unknown_ratio_too_high")
        last_ts = _parse_iso_utc(last_run_at)
        if last_ts is None:
            alerts.append("reconcile_never_run")
        elif (time.time() - last_ts) > thresholds["max_age_seconds"]:
            alerts.append("reconcile_stale")
    status = {
        "ok": not alerts,
        "alerts": alerts,
        "candidates": total,
        "synced": synced,
        "pending": pending,
        "manual_override": manual_override,
        "legacy": legacy,
        "denied": denied,
        "coverage": round(coverage, 4),
        "unknown": unknown_rows,
        "snapshot_rows": snapshot_rows,
        "unknown_ratio": round(unknown_ratio, 4),
        "last_run_at": last_run_at,
        "last_result": last_result,
        "webhook_dead_letters": webhook_dead_letters,
        "thresholds": thresholds,
    }
    try:
        from src.domains.authz import observability as _obs
        _obs.observe_vcs_sync(status)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[VCS_ROLE_SYNC] observe status failed: {exc}")
    return status


def enforce_gate(status: dict | None = None) -> dict:
    status = status if status is not None else sync_status()
    return {"ok": bool(status["ok"]), "alerts": list(status["alerts"]),
            "coverage": status["coverage"], "pending": status["pending"],
            "unknown_ratio": status["unknown_ratio"],
            "last_run_at": status["last_run_at"],
            "last_result": status["last_result"],
            "thresholds": status["thresholds"]}