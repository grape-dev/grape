"""VCS 角色对账、回填与绑定收敛计划。"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from src.domains.authz.vcs_role_sync_bindings import (
    _binding_snapshot_state, apply_snapshot,
)
from src.domains.authz.vcs_role_sync_common import (
    CandidateScanError, _env_float, _meta_get, _meta_set,
)
from src.domains.authz.vcs_role_sync_roles import project_snapshot
from src.domains.authz.vcs_role_sync_snapshot import save_snapshot
from src.kernel.config import log

_SYNC_FAILURE_ACTIONS = ("error", "grant_error", "skip_scope_unresolved", "skip_no_subject")


def _candidate_cursor(item: dict) -> str:
    return f"{item.get('uid') or ''}\x00{item.get('repo_key') or ''}"


def _plan_change(uid, repo_key: str, snapshot: dict, scope_ref: str) -> dict:
    state, target = project_snapshot(snapshot or {})
    plan = {"state": state, "target": target, "action": "noop",
            "add": [], "remove": [], "manual_override": False}
    if not scope_ref:
        plan["action"] = "skip_scope_unresolved"
        return plan
    current = _binding_snapshot_state(uid, repo_key, scope_ref)
    if current.get("error"):
        plan["action"] = "error"
        return plan
    sync_codes = list(current["sync"])
    legacy_codes = list(current["legacy"])
    manual_codes = list(current["manual"])
    if state == "unknown":
        plan["action"] = "preserve_unknown"
        return plan
    if manual_codes:
        plan["manual_override"] = True
        plan["remove"] = sync_codes
        plan["action"] = "manual_override"
        return plan
    if state == "denied":
        plan["remove"] = sync_codes
        plan["action"] = "revoked_denied"
        return plan
    if legacy_codes:
        plan["action"] = "preserve_legacy"
        return plan
    if not target:
        plan["remove"] = sync_codes
        plan["action"] = "revoked_no_target"
        return plan
    plan["add"] = [target] if target not in sync_codes else []
    plan["remove"] = [code for code in sync_codes if code != target]
    plan["action"] = "synced" if plan["add"] or plan["remove"] else "noop"
    return plan


def _apply_probed_snapshot(uid, repo_key: str, snapshot: dict, *,
                           scope: str | None = None, trigger: str = "") -> dict:
    save_snapshot(uid, repo_key, snapshot)
    result = apply_snapshot(uid, repo_key, snapshot, scope=scope)
    result["trigger"] = trigger
    return result


def _record_last_run(out: dict) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _meta_set("vcs_role_sync_last_run_at", ts)
    _meta_set("vcs_role_sync_last_result", "ok" if int(out.get("failed") or 0) == 0 else "failed")
    counts = {k: int(out.get(k) or 0) for k in
              ("candidates", "add", "remove", "keep", "unknown",
               "manual_override", "legacy", "failed")}
    _meta_set("vcs_role_sync_last_counts", json.dumps(counts, separators=(",", ":")))


def reconcile_vcs_roles(*, dry_run: bool = False, limit: int = 0,
                        batch_size: int | None = None,
                        rate_limit_seconds: float | None = None,
                        probe=None) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("vcs.sync.reconcile", {
            "dry_run": bool(dry_run),
            "batch_size": int(batch_size or 0),
    }), feature_profile({"feature": "vcs.sync", "operation": "reconcile"}):
        return _reconcile_vcs_roles(dry_run=dry_run, limit=limit,
                                    batch_size=batch_size,
                                    rate_limit_seconds=rate_limit_seconds,
                                    probe=probe)


def _reconcile_vcs_roles(*, dry_run: bool = False, limit: int = 0,
                        batch_size: int | None = None,
                        rate_limit_seconds: float | None = None,
                        probe=None) -> dict:
    from src.domains.authz import vcs_role_sync as core

    try:
        candidates = core.list_backfill_candidates()
    except CandidateScanError as exc:
        log.warning(f"[VCS_ROLE_SYNC] reconcile candidate scan failed: {exc}")
        out = {"dry_run": bool(dry_run), "candidates": 0,
               "add": 0, "remove": 0, "keep": 0, "unknown": 0,
               "manual_override": 0, "legacy": 0, "failed": 1, "applied": 0,
               "error": "candidate_scan_failed", "items": []}
        if not dry_run:
            _record_last_run(out)
        return out
    out = {"dry_run": bool(dry_run), "candidates": len(candidates),
           "add": 0, "remove": 0, "keep": 0, "unknown": 0,
           "manual_override": 0, "legacy": 0, "failed": 0, "applied": 0,
           "items": []}
    if limit and int(limit) > 0:
        todo = candidates[:int(limit)]
    else:
        todo = candidates
    size = batch_size if batch_size is not None else int(_env_float("GRAPE_AUTHZ_SYNC_BATCH_SIZE", 0))
    if size and size > 0 and len(todo) > size:
        cursor = _meta_get("vcs_role_sync_cursor")
        if cursor:
            head = [c for c in todo if _candidate_cursor(c) > cursor]
            tail = [c for c in todo if _candidate_cursor(c) <= cursor]
            todo = head + tail
        todo = todo[:size]
    rate = (rate_limit_seconds if rate_limit_seconds is not None
            else _env_float("GRAPE_AUTHZ_SYNC_RATE_LIMIT_SECONDS", 0.0))
    probe_fn = probe or core.probe_snapshot
    last_cursor = ""
    for index, item in enumerate(todo):
        uid = str(item.get("uid") or "")
        rk = str(item.get("repo_key") or "")
        if not uid or not rk:
            continue
        last_cursor = _candidate_cursor(item)
        scope_ref = str(item.get("scope") or "")
        if not scope_ref:
            try:
                scope_ref = core.repo_scope_for(rk)
            except Exception:  # noqa: BLE001
                scope_ref = ""
        try:
            snapshot = probe_fn(uid, rk)
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            out["items"].append({"uid": uid, "repo_key": rk, "action": "probe_failed",
                                 "error": str(exc)[:200]})
            log.warning(f"[VCS_ROLE_SYNC] reconcile probe failed uid={uid} repo={rk}: {exc}")
            continue
        plan = core._plan_change(uid, rk, snapshot, scope_ref)
        action = plan["action"]
        if action == "preserve_unknown":
            out["unknown"] += 1
        elif action == "manual_override":
            out["manual_override"] += 1
        elif action == "preserve_legacy":
            out["legacy"] += 1
        out["add"] += len(plan["add"])
        out["remove"] += len(plan["remove"])
        if action in ("noop", "preserve_unknown", "manual_override", "preserve_legacy"):
            out["keep"] += 1
        if action in _SYNC_FAILURE_ACTIONS:
            out["failed"] += 1
        if action != "noop":
            out["items"].append({
                "uid": uid, "repo_key": rk, "action": action,
                "state": plan["state"], "add": list(plan["add"]),
                "remove": list(plan["remove"]),
            })
        if dry_run or action in _SYNC_FAILURE_ACTIONS:
            continue
        try:
            result = _apply_probed_snapshot(uid, rk, snapshot, scope=scope_ref,
                                            trigger="reconcile")
            out["applied"] += 1
            if str(result.get("action") or "") in _SYNC_FAILURE_ACTIONS:
                out["failed"] += 1
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            log.warning(f"[VCS_ROLE_SYNC] reconcile apply failed uid={uid} repo={rk}: {exc}")
        if rate > 0 and index + 1 < len(todo):
            time.sleep(rate)
    if not dry_run:
        if last_cursor:
            _meta_set("vcs_role_sync_cursor", last_cursor)
        _record_last_run(out)
        core._consume_member_pending()
    return out