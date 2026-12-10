import os
from datetime import datetime, timedelta, timezone

_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

PROBE_FAILURE_STATUSES = frozenset(
    {"fail", "failed", "spawn_failed", "model_unreachable"})


def apply_runtime_state(c, runtime_id: int, status: str, last_seen_at: str) -> None:
    _now = datetime.now(timezone.utc).timestamp()
    _derived = None
    try:
        c.execute("SELECT credential_id, installed, healthy FROM agent_runtimes WHERE id=?",
                  (runtime_id,))
        _row = c.fetchone()
    except Exception:
        _row = None
    if _row and not (_row[0] or 0):
        _derived = derive_local_runtime_health(
            bool(_row[1] if _row[1] is not None else 1), bool(_row[2]))
    else:
        _derived = derive_runtime_health(status, last_seen_at, _now)
    try:
        c.execute(
            "UPDATE agent_runtimes SET status=?, last_seen_at=?, health=? WHERE id=?",
            (status, last_seen_at, _derived, runtime_id))
    except Exception:
        c.execute(
            "UPDATE agent_runtimes SET status=?, last_seen_at=? WHERE id=?",
            (status, last_seen_at, runtime_id))


def parse_dt(s: str) -> float | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            from src.api.time_utils import _db_backend
            if _db_backend() == "mysql":
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8), "CST"))
            else:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def derive_runtime_health(status: str, last_seen_at: str | None, now: float | None = None) -> str:
    _now = now if now is not None else datetime.now(timezone.utc).timestamp()
    ts = parse_dt(last_seen_at)
    if status in ("online", "active"):
        if ts is None:
            return "recently_lost"
        if _now - ts < _STALE_SECONDS:
            return "online"
        return "recently_lost"
    if ts is None:
        return "offline"
    offline_for = _now - ts
    if offline_for < _STALE_SECONDS:
        return "recently_lost"
    if offline_for > 6 * 24 * 3600:
        return "about_to_gc"
    return "offline"


def derive_local_runtime_health(installed: bool, healthy: bool) -> str:
    return "online" if (installed and healthy) else "offline"


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    _stale = stale_seconds if stale_seconds is not None else _STALE_SECONDS
    if not (credential_id or 0):
        _installed = installed if installed is not None else 1
        return derive_local_runtime_health(bool(_installed), bool(healthy)) == "online"
    if (status or "") not in ("online", "active"):
        return False
    if (healthy if healthy is not None else 0) != 1:
        return False
    _now = datetime.now(timezone.utc).timestamp()
    _ts = parse_dt(last_seen_at or "")
    if _ts is None:
        return False
    return _now - _ts <= _stale


def is_engine_reachable(credential_id, status, healthy, installed, last_seen_at,
                        probe_status: str | None = None,
                        stale_seconds: int | None = None) -> bool:
    if not engine_health_ok(credential_id, status, healthy, installed,
                            last_seen_at, stale_seconds=stale_seconds):
        return False
    if (credential_id or 0) and probe_status is not None:
        if (probe_status or "").strip().lower() in PROBE_FAILURE_STATUSES:
            return False
    return True


def check_skill_consistency(bound_skill: str, actual_skill: str,
                            declared: bool = False) -> dict:
    bound = (bound_skill or "").strip()
    actual = (actual_skill or "").strip()
    if not bound:
        return {"name": "skill_consistency", "ok": True, "mismatch": False,
                "bound": "", "actual": actual,
                "detail": "no bound skill; engine local cache may apply as fallback only"}
    if actual == bound:
        return {"name": "skill_consistency", "ok": True, "mismatch": False,
                "bound": bound, "actual": actual,
                "detail": "actual skill matches agent binding"}
    if declared:
        return {"name": "skill_consistency", "ok": True, "mismatch": True,
                "bound": bound, "actual": actual,
                "detail": (f"declared fallback: bound '{bound}' resolved to declared "
                           f"skill '{actual}' (server-sanctioned, Issue #617)")}
    return {"name": "skill_consistency", "ok": False, "mismatch": True,
            "bound": bound, "actual": actual,
            "detail": (f"skill mismatch: bound '{bound}' but about to execute "
                       f"'{actual}'; refusing execution (Issue #887)")}


def aggregate_skill_consistency(days: int = 7) -> dict:
    out = {"name": "skill_consistency", "status": "unknown", "refused_recent": 0,
           "window_days": int(days), "detail": ""}
    try:
        from datetime import timedelta
        from src.kernel.domain_db import cursor as _domain_cursor
        _since = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
        with _domain_cursor("runtime") as c:
            c.execute(
                "SELECT COUNT(*) FROM agent_tasks "
                "WHERE status='failed' AND result_text LIKE '[skill_mismatch]%' "
                "AND completed_at >= ?", (_since,))
            n = int(c.fetchone()[0] or 0)
        out["refused_recent"] = n
        if n:
            out["status"] = "warn"
            out["detail"] = (f"{n} task(s) refused by skill consistency gate in last "
                             f"{int(days)}d (bound-skill drift intercepted; check "
                             f"workspace/engine skill cache residue)")
        else:
            out["status"] = "ok"
            out["detail"] = (f"no skill-mismatch refusals in last {int(days)}d "
                             f"(Issue #887 gate active)")
        return out
    except Exception as e:
        out["detail"] = f"skill consistency aggregate failed: {e}"
        return out
