from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from pydantic import BaseModel

from src.api.deps import (check_repo_access, get_user_or_none,
                          require_admin as _require_admin, require_org_member)

from src.domains.runtime import public as _rt_auth
_require_credential = _rt_auth.require_credential

from src.kernel.config import log

from src.kernel.db_lock_metrics import LockAcquireTimeout

from src.domains.insight.observability.overview import DEFAULT_RANGE, RANGE_SPECS, RepoNotVisible, build_overview

router = APIRouter(prefix="/api/obs", tags=["observability"])

def require_admin(
    request: Request = None,
    authorization: str = Header(None),
    _contract_visibility: dict | None = Depends(get_user_or_none),
) -> dict:
    return _require_admin(request=request, authorization=authorization)


@router.get(
    "/overview",
    operation_id="obs_overview",
    summary="Observability overview aggregates",
    description=(
        "Aggregated overview for the Observability section (KPIs, task outcome trend, "
        "token usage trend, model share). Results are always restricted to the caller's "
        "visible repositories; an out-of-scope ?repo returns 404. "
        "A section whose source could not be read in this request is named in `degraded` "
        "and its aggregates are null instead of 0, so a failed read never renders as "
        "\"nothing happened\". "
        "Platform infrastructure metrics (DB pools, host topology) are intentionally excluded."
    ),
)
def obs_overview(
    repo: str = "",
    range: str = DEFAULT_RANGE,
    user: dict = Depends(require_org_member),
):
    _range = range if range in RANGE_SPECS else DEFAULT_RANGE
    try:
        return build_overview(user, repo=repo, range_str=_range)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/overview failed user={user.get('id')} repo={repo!r} range={_range}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "overview failed"})

@router.get(
    "/queue-triage",
    operation_id="obs_queue_triage",
    summary="Queue triage: waiting tasks timeline + idle runtimes",
    description=(
        "Issue #4471: makes the 'dispatched-but-unclaimed' segment observable. Returns "
        "waiting tasks (queued/dispatched, not yet started) with their four-point timeline "
        "(enqueued / queue baseline / session created / task started) and derived "
        "queue_wait_seconds, plus online-but-idle runtimes and the 'waiting while idle' "
        "correlation. Results are restricted to repositories visible to the caller; an "
        "out-of-scope ?repo returns 404."
    ),
)
def obs_queue_triage(
    repo: str = "",
    wait_threshold_seconds: int | None = None,
    no_session_timeout_seconds: int | None = None,
    idle_threshold_seconds: int | None = None,
    limit: int | None = None,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability.overview import (
        RepoNotVisible, _scope_keys, is_personal_scope,
    )
    from src.domains.runtime import public as _rt_public
    if wait_threshold_seconds is None or no_session_timeout_seconds is None:
        _tw, _tn = _rt_public.waiting_claim_thresholds()
        if wait_threshold_seconds is None:
            wait_threshold_seconds = _tw
        if no_session_timeout_seconds is None:
            no_session_timeout_seconds = _tn
    if idle_threshold_seconds is None:
        idle_threshold_seconds = _rt_public.idle_engine_threshold()
    try:
        keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    if not keys:
        return {
            "generated_at": "", "wait_threshold_seconds": int(wait_threshold_seconds),
            "no_session_timeout_seconds": int(no_session_timeout_seconds),
            "idle_threshold_seconds": int(idle_threshold_seconds),
            "repo_keys_truncated": False,
            "repo_keys_total": 0,
            "summary": {"waiting_total": 0, "breached_total": 0, "idle_runtimes": 0,
                        "waiting_while_idle": 0},
            "waiting": [], "idle_runtimes": [], "waiting_while_idle": [],
        }
    _org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(_org_id)
    from src.domains.runtime.engine.waiting_claim import (
        REPO_KEYS_CAP, TRIAGE_LIMIT_DEFAULT, TRIAGE_LIMIT_MAX)
    _truncated = len(keys) > REPO_KEYS_CAP
    _limit_val = max(1, min(int(limit or TRIAGE_LIMIT_DEFAULT), TRIAGE_LIMIT_MAX))
    try:
        resp = _rt_public.queue_triage(
            repo_keys=keys[:REPO_KEYS_CAP],
            wait_threshold_seconds=int(wait_threshold_seconds),
            no_session_timeout_seconds=int(no_session_timeout_seconds),
            idle_threshold_seconds=int(idle_threshold_seconds),
            limit=_limit_val,
            org_id=_org_id, personal_org=_is_personal,
            uname=str(user.get("username") or ""),
        )
        resp["repo_keys_truncated"] = _truncated
        resp["repo_keys_total"] = len(keys)
        return resp
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/queue-triage failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "queue triage failed"})


@router.get(
    "/alerts",
    operation_id="obs_alerts",
    summary="Observability alerts (banner + panel)",
    description=(
        "Alert banner and panel data for the Observability overview: firing summary plus "
        "recent events and the rule list. User-facing results only ever contain "
        "level='user' events on repositories visible to the caller; platform-level rules "
        "(DB pool, aborted connects, all-runtimes-offline, HTTP 5xx) are never returned here."
    ),
)
def obs_alerts(
    status: str = "",
    limit: int = 50,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    from src.kernel.repo_key import to_repo_key
    try:
        if repo:
            try:
                check_repo_access(user, to_repo_key(repo))
            except HTTPException:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
        _limit = max(1, min(int(limit or 50), 200))
        return {
            "summary": alerts_mod.firing_summary(user, repo=repo),
            "events": alerts_mod.list_events(user, status=status, limit=_limit, repo=repo),
            "rules": alerts_mod.list_rules(level="user"),
        }
    except HTTPException:
        raise
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/alerts failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "alerts failed"})

@router.post(
    "/alerts/{event_id}/silence",
    operation_id="obs_alert_silence",
    summary="Silence an alert event",
    description=("Silence an alert event for N minutes (notifications suppressed, the event "
                 "is still recorded). Only events on the caller's visible repositories can be "
                 "silenced; anything else returns 404."),
)
@audited
def obs_alert_silence(
    event_id: int,
    minutes: int = 60,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ok = alerts_mod.silence_event(event_id, minutes, user)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "event not found"})
    return {"ok": True, "event_id": event_id, "minutes": max(1, int(minutes))}

@router.post(
    "/alerts/rules/{rule_id}/toggle",
    operation_id="obs_alert_rule_toggle",
    summary="Enable/disable an alert rule",
    description="Enable or disable a user-facing alert rule.",
)
@audited
def obs_alert_rule_toggle(
    rule_id: int,
    enabled: bool = True,
    user: dict = Depends(require_admin),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    if not alerts_mod.set_rule_enabled(rule_id, bool(enabled)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "toggle failed"})
    return {"ok": True, "rule_id": rule_id, "enabled": bool(enabled)}

@router.post(
    "/alerts/rules/{rule_id}/threshold",
    operation_id="obs_alert_rule_threshold",
    summary="Update an alert rule threshold",
    description="Update the threshold of a user-facing alert rule.",
)
@audited
def obs_alert_rule_threshold(
    rule_id: int,
    threshold: float,
    user: dict = Depends(require_admin),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    if not alerts_mod.set_rule_threshold(rule_id, float(threshold)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "update failed"})
    return {"ok": True, "rule_id": rule_id, "threshold": float(threshold)}

@router.post(
    "/alerts/rules/{rule_id}/notify",
    operation_id="obs_alert_rule_notify",
    summary="Set alert rule notification channels",
    description=("Set the notification channels of a user-facing alert rule. "
                 "Comma-separated: 'feishu' (private message via the recipient's own chat bot), "
                 "'webhook' (OBS_ALERT_WEBHOOK_URL). Empty = record only, never push."),
)
@audited
def obs_alert_rule_notify(
    rule_id: int,
    channels: str = "",
    user: dict = Depends(require_admin),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    _allowed = {"feishu", "webhook"}
    _chans = [c.strip() for c in (channels or "").split(",") if c.strip()]
    bad = [c for c in _chans if c not in _allowed]
    if bad:
        raise HTTPException(status_code=400, detail={"code": 400,
                                                    "message": f"unsupported channel: {','.join(bad)}"})
    if not alerts_mod.set_rule_notify(rule_id, ",".join(_chans)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "update failed"})
    return {"ok": True, "rule_id": rule_id, "channels": ",".join(_chans)}

@router.post(
    "/alerts/test-notify",
    operation_id="obs_alert_test_notify",
    summary="Send a test alert to myself",
    description=("Send a test alert message to the caller's own IM identity (via their own chat bot) "
                 "so the notification channel can be verified end to end. Returns reason=no_open_id / "
                 "no_bot / send_failed when it cannot be delivered."),
)
@audited
async def obs_alert_test_notify(user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import alerts as alerts_mod
    try:
        return await alerts_mod.send_test_notification(user)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/alerts/test-notify failed user={user.get('id')}: {e}")
        return {"ok": False, "reason": "exception", "message": str(e)}

class SerialPRReleaseBody(BaseModel):
    repo: str
    pr_number: int
    reason: str = ""

@router.post(
    "/alerts/serial-pr/release",
    operation_id="obs_alert_serial_pr_release",
    summary="Manually release a blocked serial PR",
    description=(
        "Issue #6704: manually release a PR stuck in the serial-PR blocked state. Only "
        "repositories visible to the caller can be released (404 otherwise), and only "
        "PRs currently in the blocked state are accepted (404); invalid arguments return "
        "400 and a failed release write returns 5xx. The PR is "
        "excluded from the blocked metrics for the release TTL "
        "(GRAPE_SERIAL_PR_RELEASE_TTL_DAYS, default 30d), its firing serial-PR alert events "
        "are resolved immediately, and the release is audited (who/when/why). Returns the "
        "repository's blocked count before and after the release."
    ),
)
def obs_alert_serial_pr_release(body: SerialPRReleaseBody,
                                user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import alerts as alerts_mod
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.domains.runtime import public as runtime_public
    from src.kernel.repo_key import to_repo_key

    rk = to_repo_key(str(body.repo or ""))
    if rk not in set(visible_repo_keys(user)):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    res = runtime_public.serial_pr_manual_release(
        rk, int(body.pr_number or 0),
        released_by=str(user.get("username") or ""), reason=str(body.reason or ""))
    if not res.get("ok"):
        reason = str(res.get("reason") or "")
        if reason == "bad_request":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "bad request"})
        if reason == "pr_not_blocked":
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": "pr not found or not blocked"})
        raise HTTPException(status_code=500, detail={"code": 500, "message": "release failed"})
    resolved_n = alerts_mod.resolve_serial_pr_events(rk)
    return {"ok": True, "repo": rk, "pr_number": int(body.pr_number or 0),
            "blocked_before": res.get("blocked_before"),
            "blocked_after": res.get("blocked_after"),
            "already_released": bool(res.get("already_released")),
            "resolved_events": resolved_n}


class LogRecordBody(BaseModel):
    ts: str = ""
    level: str = ""
    msg: str = ""
    component: str = ""
    task_id: str = ""
    repo_key: str = ""
    trace_id: str = ""
    runtime_id: int = 0

class LogIngestBody(BaseModel):
    records: list[LogRecordBody] = []
    runtime_id: int = 0

@router.post(
    "/logs/ingest",
    operation_id="obs_logs_ingest",
    summary="Ingest worker logs (WARNING/ERROR)",
    description=(
        "Batch ingest of WARNING/ERROR log lines from a worker (authenticated with the worker's "
        "rta_ credential). INFO is intentionally dropped — it stays in the local file logs. "
        "Secrets are redacted before storage; task/repo context is extracted from the message "
        "so the lines become visible under the owning repository."
    ),
)
def obs_logs_ingest(body: LogIngestBody, credential_id: int = Depends(_require_credential)):
    from src.domains.insight.observability import logs as logs_mod

    src = f"worker-{credential_id}"
    try:
        from src.domains.runtime import public as runtime_public
        row = runtime_public.dashboard_credential_name_device(credential_id)
        if row:
            src = row[1] or row[0] or src
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.debug(f"obs/logs/ingest credential name lookup failed cred={credential_id}: {e}")

    recs = []
    for r in body.records:
        d = r.model_dump() if hasattr(r, "model_dump") else r.dict()
        if not d.get("runtime_id"):
            d["runtime_id"] = int(body.runtime_id or 0)
        d["source"] = src
        recs.append(d)
    n = logs_mod.ingest(recs, default_source=src)
    return {"ok": True, "ingested": n, "received": len(recs), "source": src}

@router.get(
    "/logs",
    operation_id="obs_logs",
    summary="Search observability logs",
    description=(
        "Search WARNING/ERROR logs stored on the master (cross-machine). Results are restricted "
        "to repositories visible to the caller; rows without repository context (process/platform "
        "logs) are never returned here. Filters: level, source, repo, task_id, runtime_id, "
        "trace_id, keyword, time range; newest first. Rows without a task/engine key carry "
        "task_id=null / runtime_id=null."
    ),
)
def obs_logs(
    level: str = "",
    source: str = "",
    repo: str = "",
    task_id: str = "",
    runtime_id: int = 0,
    trace_id: str = "",
    q: str = "",
    since: str = "",
    until: str = "",
    limit: int = 100,
    offset: int = 0,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import logs as logs_mod
    from src.domains.insight.observability.time_window import InvalidTimeRange
    try:
        return logs_mod.query(user, level=level, source=source, repo=repo, task_id=task_id,
                              runtime_id=runtime_id, trace_id=trace_id, q=q,
                              since=since, until=until, limit=limit, offset=offset)
    except InvalidTimeRange as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/logs failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "logs failed"})

@router.get(
    "/logs/sources",
    operation_id="obs_logs_sources",
    summary="Log sources available in the caller's scope",
    description="Distinct log sources (master / worker names) present in the caller's visible scope.",
)
def obs_logs_sources(user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import logs as logs_mod
    try:
        res = logs_mod.query(user, limit=1)
        return {"sources": (res.get("facets") or {}).get("sources", []),
                "levels": (res.get("facets") or {}).get("levels", {})}
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/logs/sources failed: {e}")
        return {"sources": [], "levels": {}}

@router.get(
    "/trace/{trace}",
    operation_id="obs_trace",
    summary="Task trace timeline",
    description=(
        "Rebuild a task's execution timeline (no OTel): enqueue → dispatch → engine steps "
        "(task_messages) → terminal, plus token usage, events and matching log lines. "
        "Accepts either a task-level trace id or a pipeline-level one (all tasks of the same "
        "issue share a pipeline trace). Restricted to the caller's visible repositories; "
        "an unknown or out-of-scope trace returns 404."
    ),
)
def obs_trace(trace: str, with_steps: bool = True, user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import trace as trace_mod
    try:
        data = trace_mod.timeline(user, trace, with_steps=with_steps)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/trace failed user={user.get('id')} trace={trace!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "trace failed"})
    if not data.get("tasks"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "trace not found"})
    return data

@router.get(
    "/trace",
    operation_id="obs_trace_by_issue",
    summary="Pipeline timeline by issue",
    description=(
        "Timeline of the whole development flow of one issue (all tasks sharing the pipeline "
        "trace id). Same visibility rules as /trace/{trace}."
    ),
)
def obs_trace_by_issue(
    repo: str = Query(...),
    issue_id: str = Query(...),
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import trace as trace_mod
    try:
        data = trace_mod.pipeline_by_issue(user, repo, issue_id)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/trace by issue failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "trace failed"})
    if not data.get("tasks"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "trace not found"})
    return data

@router.post(
    "/trace/stamp",
    operation_id="obs_trace_stamp",
    summary="Backfill trace ids for legacy tasks",
    description="Backfill trace_id / pipeline_trace_id for tasks created before tracing existed.",
)
def obs_trace_stamp(user: dict = Depends(require_admin)):
    from src.domains.insight.observability import trace as trace_mod
    n = trace_mod.stamp_missing(trigger="manual", op="manual_stamp")
    return {"ok": True, "stamped": n}

@router.get(
    "/runtimes/history",
    operation_id="obs_runtime_history",
    summary="Engine resource history (devices section)",
    description=(
        "Per-engine resource history (CPU / memory / disk / health score) for the Devices "
        "section resource curves. Only engines visible to the caller are returned "
        "(same visibility rule as the device list); an unknown or out-of-scope ?runtime_id "
        "returns 404."
    ),
)
def obs_runtime_history(
    range: str = "6h",
    runtime_id: int = 0,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import rollup
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys

    try:
        repo_keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})

    runtimes = []
    try:
        from src.domains.mgmt.public import is_org_personal
        from src.domains.runtime import public as runtime_public

        _org_id = str(user.get("org_id") or "")
        _personal = True
        if _org_id:
            try:
                _personal = bool(is_org_personal(_org_id))
            except LockAcquireTimeout:
                raise
            except Exception as e:
                log.debug(f"obs/runtimes/history org personal lookup failed org={_org_id}: {e}")
                _personal = False
        rows = runtime_public.runtime_credentials_visible_rows(
            org_id=_org_id, personal_org=_personal,
            uname=user.get("username") or "", repo_keys=repo_keys)
        runtimes = [{"id": int(r[0]), "device_name": r[1] or "", "name": r[2] or ""}
                    for r in rows]
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/runtimes/history list failed: {e}")

    visible_ids = [r["id"] for r in runtimes]
    if runtime_id:
        if int(runtime_id) not in visible_ids:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        visible_ids = [int(runtime_id)]

    try:
        data = rollup.runtime_history(visible_ids, range_str=range)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/runtimes/history failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "history failed"})

    data["runtimes"] = [r for r in runtimes if r["id"] in set(visible_ids)]
    return data

@router.get(
    "/lock-hold",
    operation_id="obs_lock_hold",
    summary="db lock hold windows (10min buckets, p95/p99/over-threshold)",
    description=(
        "Lock-hold window buckets aggregated from db_lock watchdog samples (Issue #6809): "
        "per 10-minute bucket and owner/service, sample count, hold p95/p99 (seconds) and "
        "holds_over_threshold (samples held >= 120s). Filters: owner, service, hours. "
        "Series is regression-consistent with the watchdog log samples of the same owner."
    ),
)
def obs_lock_hold(
    owner: str = "",
    service: str = "",
    hours: int = 6,
    user: dict = Depends(require_admin),
):
    from datetime import datetime, timedelta, timezone
    from src.domains.insight.observability import metric_rollup
    from src.domains.insight.observability.alert_policy import (
        JOINT_LOCK_OVER_S,
    )
    try:
        span = max(1, min(int(hours or 6), 24 * 40))
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=span)
        rows = metric_rollup.lock_hold_windows(start, end, owner=owner, service=service)
        return {"window_hours": span, "owner": owner, "service": service,
                "threshold_hold_s": JOINT_LOCK_OVER_S,
                "rows": rows, "total": len(rows)}
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/lock-hold failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "lock-hold failed"})


class IncidentIssueBody(BaseModel):
    dedup_key: str
    issue_url: str


@router.post(
    "/incident-issue",
    operation_id="obs_incident_issue_register",
    summary="Register the issue covering an incident",
    description=(
        "Attach the link of the issue that already covers this incident to the incident "
        "ledger row (Issue #6809). The link is also backfilled onto same-upstream ledger rows "
        "inside the 6h family window, so subsequent joint alerts and fallback filing reuse it "
        "instead of prompting a duplicate issue. Unknown dedup_key returns 404."
    ),
)
def obs_incident_issue_register(
    payload: IncidentIssueBody,
    user: dict = Depends(require_admin),
):
    from src.domains.insight.observability import alerts as alerts_mod
    try:
        updated = alerts_mod.register_incident_issue(payload.dedup_key, payload.issue_url)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/incident-issue failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "incident-issue failed"})
    if not updated:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "incident not found"})
    try:
        from src.domains.mgmt import public as _mgmt_public
        _mgmt_public.log_audit(
            "obs_incident_issue_register",
            user_id=user.get("id") or user.get("user_id") or 0,
            operator_id=user.get("id") or user.get("user_id") or 0,
            detail={"dedup_key": payload.dedup_key, "issue_url": payload.issue_url,
                    "updated_rows": int(updated)},
        )
    except LockAcquireTimeout:
        raise
    except Exception as audit_exc:
        log.warning(f"obs/incident-issue audit failed dedup_key={payload.dedup_key}: {audit_exc}")
    return {"ok": True, "dedup_key": payload.dedup_key, "updated": updated}


@router.get(
    "/events",
    operation_id="obs_events",
    summary="Unified event view (multi-source)",
    description=(
        "Unified event stream (design §6.9): alert rules (monitor), data gaps, mutations, "
        "task incidents (stuck/failed) and change events (merged PRs) normalized into one "
        "shape with first-seen time, duration and a suggested next step. Results are always "
        "restricted to the caller's visible repositories and devices; platform-level alerts "
        "and platform audit actions are never returned here (the latter live in the admin API). "
        "The `q` parameter is a server-side keyword filter (alert rule name/dim key, change "
        "title/actor/issue, task fields) — it searches the whole source, not just the loaded page. "
        "Pagination uses an opaque cursor: pass the `next_cursor` of the previous page back as "
        "`before` (null `next_cursor` means the end). `truncated_sources` lists sources whose "
        "fetch window was saturated, i.e. older items may exist beyond the returned cursor. "
        "Per-source freshness/coverage metadata are in `source_meta` (every requested "
        "source is listed, computed over the fetch window before cursor paging, with "
        "`max_last_seen_at`/`lag_sec`/`covered_repos`/`coverage_basis`): the task source "
        "additionally reports `dropped_unregistered` and structured `dropped_repos` "
        "(`{source, repo_key}`) — task incidents from repos outside the caller's "
        "registered visible set that were silently dropped before (Issue #7548), now "
        "explicit. `scope` states the visibility basis (visible_repos vs global) and "
        "differs from the dashboard ops overview org-level scope by design."
    ),
)
def obs_events(
    sources: str = "",
    state: str = "",
    repo: str = "",
    limit: int = 100,
    q: str = "",
    before: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import events_view
    from src.domains.insight.observability.overview import RepoNotVisible

    _limit = max(1, min(int(limit or 100), 500))
    want = [s.strip() for s in str(sources or "").split(",") if s.strip()]
    try:
        return events_view.unified_events(user, sources=want, state=state, repo=repo,
                                          limit=_limit, allow_audit=False, q=q, before=before)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/events failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "events failed"})


@router.get(
    "/pr-family",
    operation_id="obs_pr_family",
    summary="Error-family PR patrol (read-only)",
    description=(
        "Issue #6727: read-only patrol correlating error-family issue -> fix PR -> "
        "promotion PR (dev-* -> dev). Returns a fixed-column table "
        "(issue/pr/base/head/age/blocking_codes/parent_pr/needs_action_by), promotion PRs "
        "singled out, and alert rows where only the parent PR escalates (children are "
        "annotated blocked-on-parent). Idempotent, no write side effects. Scope restricted "
        "to the caller's visible repositories; an out-of-scope ?repo returns 404."
    ),
)
def obs_pr_family(
    repo: str = "",
    age_hours: float = 0,
    promotion_age_hours: float = 0,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import pr_family
    from src.domains.insight.observability.overview import RepoNotVisible

    try:
        return pr_family.patrol(
            user, repo=repo,
            age_hours=age_hours if age_hours > 0 else None,
            promotion_age_hours=promotion_age_hours if promotion_age_hours > 0 else None)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/pr-family failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "pr-family failed"})


@router.get(
    "/pr-family/recurrence",
    operation_id="obs_pr_family_recurrence",
    summary="Error-family recurrence check before filing an issue (read-only)",
    description=(
        "Issue #6727: read-only pre-filing check. Given an existing family issue and its "
        "repository, returns the existing issue number plus in-flight (not yet merged) PR "
        "numbers with create_new=false — backfill the existing issue instead of filing a "
        "new one. Reuses the patrol's in-flight PR query; no write side effects."
    ),
)
def obs_pr_family_recurrence(
    repo: str = "",
    issue: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import pr_family
    from src.domains.insight.observability.overview import RepoNotVisible

    try:
        return pr_family.recurrence_check(user, repo=repo, issue=issue)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/pr-family/recurrence failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "recurrence failed"})

@router.get(
    "/events/failed-result-gap",
    operation_id="obs_events_failed_result_gap",
    summary="Failed events with empty result ratio (cross-repo)",
    description=(
        "Issue #476: cross-repo ratio of failed events whose result is empty or only a "
        "legacy marker (pre-#476 undiagnosable failures). Scope restricted to the caller's "
        "visible repositories. Returns total_failed / empty_result / legacy / with_diag and "
        "ratios plus recent empty-or-legacy samples."
    ),
)
def obs_events_failed_result_gap(
    limit: int = 20,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import failed_gap
    _limit = max(1, min(int(limit or 20), 100))
    try:
        return failed_gap.failed_result_gap(user, limit=_limit)
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/events/failed-result-gap failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "failed-result-gap failed"})

@router.get(
    "/metrics/series",
    operation_id="obs_metrics_series",
    summary="Business metric time series (from the rollup table)",
    description=(
        "Minute/hour time series for business metrics (task outcome, success rate, queue wait, "
        "duration, token usage) read from obs_metric_rollup (design §6.2). Series are aggregated "
        "over the caller's visible repositories; there is no platform-wide ('global') series on "
        "the user-facing side — use the admin API for that."
    ),
)
def obs_metrics_series(
    metric: str = "task_success_rate,task_done,task_failed",
    repo: str = "",
    hours: int = 6,
    resolution: str = "minute",
    user: dict = Depends(require_org_member),
):
    from datetime import datetime, timedelta, timezone
    from src.domains.insight.observability import metric_rollup
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys

    res = (resolution or "minute").strip().lower()
    if res not in (metric_rollup.RES_MINUTE, metric_rollup.RES_HOUR):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "resolution must be minute|hour"})
    mets = [m.strip() for m in str(metric or "").split(",") if m.strip()]
    bad = [m for m in mets if m not in metric_rollup.ALL_METRICS]
    if not mets or bad:
        raise HTTPException(status_code=400, detail={"code": 400,
                                                     "message": f"unknown metric: {bad or 'empty'}"})
    try:
        repo_keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    span = max(1, min(int(hours or 6), 24 * 40))
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=span)
    dims = [f"repo:{k}" for k in repo_keys]
    data = metric_rollup.series(mets, dims, start, now, res)
    status = metric_rollup.rollup_status(now)
    return {"resolution": res, "hours": span, "dim_keys": dims, "series": data,
            "scanned_repos": len(repo_keys), "global": False,
            "source": "rollup", "available": status["available"],
            "rollup_lag_minutes": status["lag_minutes"]}

@router.get(
    "/slo",
    operation_id="obs_slo_list",
    summary="SLO / error budget (caller's visible repositories)",
    description=(
        "Health conclusions for the caller: per-SLO state (ok/warning/breached/no_data), current "
        "value, target and remaining error budget. Buckets are hourly; the bad-bucket ratio method "
        "gives the budget. Engine-availability SLOs are platform targets and are only exposed on "
        "the admin API. Scope is always the caller's visible repositories (never platform-wide)."
    ),
)
def obs_slo_list(repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import slo as slo_mod
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        return {"slos": slo_mod.list_summaries(user=user, global_scope=False, repo=repo),
                "global": False, "repo": str(repo or "")}
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/slo failed user={user.get('id')} repo={repo!r}"
                    f" error={type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "slo failed"})

@router.get(
    "/slo/{slo_id}",
    operation_id="obs_slo_detail",
    summary="One SLO with its burn-down series",
    description="Same scope rules as the list; includes the burn series (ideal vs used budget %).",
)
def obs_slo_detail(slo_id: int, repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import slo as slo_mod
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        data = slo_mod.detail(int(slo_id), user=user, global_scope=False, repo=repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/slo/{slo_id} failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "slo failed"})
    if not data:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "slo not found"})
    return data

def _obs_token_engine_ids(user: dict, repo: str = "") -> list:
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        from src.domains.insight.observability.alerts import visible_runtime_dim_keys
        keys = sorted(visible_repo_keys(user or {}))
        dims = visible_runtime_dim_keys(user or {}, keys)
        return [int(str(d).split(":", 1)[1]) for d in dims if str(d).startswith("runtime:")]
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs tokens visible engines failed: {e}")
        return []

def _obs_token_scope(repo: str, user: dict) -> None:
    if not repo:
        return
    from src.domains.insight.observability.overview import RepoNotVisible, visible_repo_keys
    from src.kernel.repo_key import to_repo_key
    want = set(repo_key_candidates(to_repo_key(repo)))
    if not (want & set(visible_repo_keys(user or {}))):
        raise RepoNotVisible(repo)

@router.get("/tokens/engines", operation_id="obs_tokens_engines",
            summary="Token usage per engine (caller's visible engines/repos)")
def obs_tokens_engines(range: str = "24h", repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.engine_totals(user=user, repo=repo, range_str=range,
                                 engine_ids=_obs_token_engine_ids(user, repo))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/tokens/engines failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/tasks", operation_id="obs_tokens_tasks",
            summary="Token usage per task/run")
def obs_tokens_tasks(range: str = "24h", repo: str = "", limit: int = 100, run_kind: str = "",
                     user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.task_totals(user=user, repo=repo, range_str=range, run_kind=run_kind,
                               limit=max(1, min(int(limit or 100), 500)))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/tokens/tasks failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/issues/{issue_id}/stages", operation_id="obs_tokens_issue_stages",
            summary="Token usage per stage event of one issue (e.g. vod -> issue)")
def obs_tokens_issue_stages(issue_id: str, range: str = "30d", repo: str = "",
                            user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.issue_stages(issue_id, user=user, repo=repo, range_str=range)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/tokens/issues failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/stages", operation_id="obs_tokens_stages",
            summary="Token usage grouped by issue x stage (visible scope)")
def obs_tokens_stages(range: str = "24h", repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.stage_totals(user=user, repo=repo, range_str=range)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/tokens/stages failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})



_PLUGIN_RANGE_MAX_HOURS = 720
_PLUGIN_BUCKETS_MAX = 240


@router.get(
    "/plugin-calls/summary",
    operation_id="obs_plugin_calls_summary",
    summary="Plugin call aggregates (per-plugin usage / failure rate / trend)",
    description=(
        "Aggregated plugin call stats for the Observability plugins section: per-plugin "
        "calls, failed (outcome failed|timeout), failure rate, avg duration, last call "
        "time and a bucketed trend series (auto granularity: hourly <= 72h, daily above; "
        "?buckets only coarsens). Default buckets=24 so the trend card renders out of the "
        "box; buckets=0 disables the series. Scope is always the caller's visible "
        "repositories; machine-level calls without a repo are excluded; an out-of-scope "
        "?repo returns 404."
    ),
)
def obs_plugin_calls_summary(
    range_hours: int = 24,
    repo: str = "",
    ts_end: str = "",
    buckets: int = 24,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _rh = max(1, min(int(range_hours or 24), _PLUGIN_RANGE_MAX_HOURS))
        _bk = max(0, min(int(buckets or 0), _PLUGIN_BUCKETS_MAX))
        return pa.stats(user, range_hours=_rh, ts_end=ts_end, repo=repo,
                        include_last_called=True, include_series=True, buckets=_bk)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/plugin-calls/summary failed user={user.get('id')}"
                    f" repo={repo!r} range={range_hours}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin calls failed"})


@router.get(
    "/plugin-calls",
    operation_id="obs_plugin_calls",
    summary="Plugin call audit detail (paged, redacted)",
    description=(
        "Paged plugin call audit rows for the Observability plugins section. Each row "
        "carries the audit fields (plugin / command / adapter / outcome / exit_code / "
        "task_id / runtime_id / repo_key) and a redacted error_json; secrets are masked "
        "before storage and masked again on the way out. Filters: plugin, command, "
        "adapter, outcome, repo, task_id, keyword, time range, duration min/max (ms), "
        "limit/offset. Scope is the caller's visible repositories (machine-level calls "
        "are excluded); an out-of-scope ?repo returns 404."
    ),
)
def obs_plugin_calls(
    plugin: str = "",
    command: str = "",
    adapter: str = "",
    outcome: str = "",
    repo: str = "",
    task_id: str = "",
    q: str = "",
    since: str = "",
    until: str = "",
    duration_min: int | None = None,
    duration_max: int | None = None,
    limit: int = 100,
    offset: int = 0,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    from src.domains.insight.observability.time_window import InvalidTimeRange
    try:
        return pa.query(user, plugin=plugin, command=command, adapter=adapter,
                        outcome=outcome, repo=repo, task_id=task_id, q=q,
                        since=since, until=until,
                        duration_min=duration_min, duration_max=duration_max,
                        limit=limit, offset=offset)
    except InvalidTimeRange as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/plugin-calls failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin calls failed"})


@router.get(
    "/plugin-coverage",
    operation_id="obs_plugin_coverage",
    summary="Plugin install coverage matrix (registry facts x engine self-reports)",
    description=(
        "Cross-engine plugin coverage matrix for the Observability plugins section. "
        "Rows come from the install registry grape_t_plugin_registry (the only source of "
        "install facts); each cell reflects the engine's self-reported installed_plugins "
        "(source=runtime_self_report) as a HINT only — it never overrides the registry "
        "fact, and an engine that did not report a plugin yields presence=missing. "
        "Columns are the installed engines bound to the caller's visible credentials; "
        "include_disabled=true keeps disabled rows (marked status=disabled), the default "
        "filters them via the single disabled-plugin entry point. An out-of-scope ?repo "
        "returns 404."
    ),
)
def obs_plugin_coverage(
    include_disabled: bool = False,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        return pa.coverage(user, repo=repo, include_disabled=bool(include_disabled))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/plugin-coverage failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin coverage failed"})


from src.kernel.repo_key import repo_key_candidates


def _visible_repo_keys_or_404(user: dict, repo: str) -> set:
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys
    try:
        return set(_scope_keys(user, repo))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})


@router.get("/sandbox-setup", operation_id="obs_sandbox_setup",
            summary="Cloud sandbox setup failures/retries by reason and provider (visible scope)")
def obs_sandbox_setup(window_sec: int = 300, repo: str = "",
                      user: dict = Depends(require_org_member)):
    from datetime import datetime, timedelta, timezone
    from src.domains.runtime import public as _rt_obs
    try:
        _win = max(60, min(int(window_sec or 300), 86400))
        _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_win)).isoformat()
        _visible = _visible_repo_keys_or_404(user, repo)
        _rows = []
        for (repo_key, reason, provider, failed, retried, exhausted) in \
                _rt_obs.alerts_sandbox_setup_metrics(_cutoff):
            if repo_key not in _visible:
                continue
            _rows.append({"repo_key": repo_key, "reason": reason, "provider": provider,
                          "setup_failed": failed, "retry_total": retried,
                          "retry_exhausted": exhausted})
        _rows.sort(key=lambda r: (-r["setup_failed"], r["repo_key"], r["reason"]))
        return {"window_sec": _win, "rows": _rows}
    except HTTPException:
        raise
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/sandbox-setup failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "sandbox setup metrics failed"})


@router.get("/sandbox-resource", operation_id="obs_sandbox_resource",
            summary="Sandbox platform throttling/resource exhaustion requeues (visible repos only)")
def obs_sandbox_resource(window_sec: int = 300, repo: str = "",
                         user: dict = Depends(require_org_member)):
    from datetime import datetime, timedelta, timezone
    from src.domains.runtime import public as _rt_obs
    try:
        _win = max(60, min(int(window_sec or 300), 86400))
        _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_win)).isoformat()
        _visible = _visible_repo_keys_or_404(user, repo)
        _rows = []
        for (repo_key, reason, provider, requeued, throttled, resource) in \
                _rt_obs.alerts_sandbox_resource_metrics(_cutoff):
            if repo_key not in _visible:
                continue
            _rows.append({"repo_key": repo_key, "reason": reason, "provider": provider,
                          "requeue_count": requeued, "throttled_count": throttled,
                          "resource_count": resource})
        _rows.sort(key=lambda r: (-r["requeue_count"], r["repo_key"], r["reason"]))
        return {"window_sec": _win, "rows": _rows}
    except HTTPException:
        raise
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/sandbox-resource failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500,
                            detail={"code": 500, "message": "sandbox resource metrics failed"})


@router.get(
    "/repo-pipeline",
    operation_id="obs_repo_pipeline",
    summary="Observability repo pipeline snapshot (delivery / non-delivery / review tables)",
    description=(
        "Read-only per-repository pipeline snapshot split into delivery, non-delivery and "
        "PR review/guard tables. Visibility follows the observability overview: an empty "
        "or out-of-scope ?repo returns 404. Data comes from the background snapshot store; "
        "an expired snapshot triggers one asynchronous refresh while returning the previous "
        "snapshot, and a VCS failure keeps the last successful snapshot marked stale. "
        "Delivery rows and totals return all_time_* metrics (all-time total issues, "
        "close rate, junk rate) alongside the legacy 30-day monthly_* fields and the "
        "integer thresholds.monthly_window_days, which keep their previous semantics "
        "during the compatibility period."
    ),
)
def obs_repo_pipeline(
    repo: str = "",
    force: bool = False,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import repo_pipeline as rp
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys
    if not repo:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    try:
        keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    if not keys:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    try:
        return rp.response_for_repo(keys[0], force=bool(force))
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"obs/repo-pipeline failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "repo pipeline failed"})
