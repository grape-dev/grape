import os
import re
from datetime import datetime, timedelta, timezone

_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

PROBE_FAILURE_STATUSES = frozenset(
    {"fail", "failed", "spawn_failed", "model_unreachable"})

PROBE_CONCURRENT_STATUS = "concurrent_occupied"
PROBE_CONCURRENT_MARKERS = (
    "concurrent_occupied", "concurrent", "occupied", "busy",
    "at capacity", "in use", "already running",
)
_PROBE_STRUCTURAL_MARKERS = (
    "address already in use", "eaddrinuse",
    "port is in use", "port already in use",
)
_PROBE_STRUCTURAL_IN_USE_RE = re.compile(
    r"\b(?:port|address|addr)\b[^\n]{0,40}\bin use\b"
    r"|:\d{1,5}\b[^\n]{0,40}\bin use\b"
)


def _is_structural_probe_failure(text: str) -> bool:
    return (any(m in text for m in _PROBE_STRUCTURAL_MARKERS)
            or bool(_PROBE_STRUCTURAL_IN_USE_RE.search(text)))
PROBE_CLAIMABLE_STATUSES = frozenset({"ok", "pending", ""})


def is_concurrent_occupied(probe_status: str = "", probe_reason: str = "",
                           error: str = "") -> bool:
    ps = (probe_status or "").strip().lower()
    if ps == PROBE_CONCURRENT_STATUS:
        return True
    text = f"{probe_reason or ''} {error or ''}".lower()
    if _is_structural_probe_failure(text):
        return False
    return any(m in text for m in PROBE_CONCURRENT_MARKERS)


def probe_status_allows_claim(probe_status: str = "", probe_reason: str = "") -> bool:
    ps = (probe_status or "").strip().lower()
    if ps in PROBE_CLAIMABLE_STATUSES:
        return True
    return is_concurrent_occupied(ps, probe_reason)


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


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO timestamp accepting a trailing ``Z`` as UTC."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def parse_dt(s: str) -> float | None:
    if not s:
        return None
    try:
        dt = parse_iso_datetime(s)
        if dt.tzinfo is None:
            from src.kernel.time_utils import _db_backend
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
    if status in ("online", "active", "upgrading"):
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


def heartbeat_stale_threshold() -> int:
    """单一心跳失联阈值（秒）：`max(stale, heartbeat_interval × misses)`。

    Issue #6556 REQ-D14：`heartbeat_live`（mgmt 场景面）与
    `health_scorer._heartbeat_state`（健康分/落库面）必须共用同一阈值源，
    避免调参场景下同一 last_seen 在两处得出相反结论。
    env 可调：HEALTH_HEARTBEAT_STALE_SECONDS（未设置时回退 RUNTIME_STALE_SECONDS，
    默认 100s）、RUNTIME_HEARTBEAT_INTERVAL（默认 15s）、
    HEALTH_HEARTBEAT_MISSES_THRESHOLD（默认 3）。
    """
    try:
        stale = int(os.environ.get("HEALTH_HEARTBEAT_STALE_SECONDS") or
                    os.environ.get("RUNTIME_STALE_SECONDS") or
                    str(_STALE_SECONDS))
    except (TypeError, ValueError):
        stale = _STALE_SECONDS
    try:
        interval = float(os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", "15"))
    except (TypeError, ValueError):
        interval = 15.0
    try:
        misses = int(os.environ.get("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3"))
    except (TypeError, ValueError):
        misses = 3
    return int(max(stale, interval * max(1, misses)))


HEARTBEAT_REASON_LOST = "heartbeat_lost"
HEARTBEAT_REASON_EXPIRED = "heartbeat_expired"
RUNTIME_STATUS_UPGRADING = "upgrading"


def is_upgrading_status(status) -> bool:
    return (status or "") == RUNTIME_STATUS_UPGRADING


def heartbeat_failure_reason(status, last_seen_at,
                             stale_seconds: int | None = None) -> str:
    """远端引擎心跳判定的单一判据与原因码真源。

    返回空串 = 心跳存活；否则返回单一词表原因码：
    - ``heartbeat_lost``：status 不在存活状态集合或无心跳记录；
    - ``heartbeat_expired``：心跳记录超过阈值（heartbeat_stale_threshold）。

    upgrading 是存活中间态：仍按 last_seen_at 判活，超时同样降级为
    heartbeat_expired（Issue #7819 / REQ-D14）。

    Issue #6556 REQ-D14：health_scorer._heartbeat_state（健康分/落库面）与
    mgmt scenes engine-status 均复用本函数，禁止各自维护 status/last_seen 判据。
    """
    _status = status or ""
    if _status not in ("online", "active") and not is_upgrading_status(_status):
        return HEARTBEAT_REASON_LOST
    _ts = parse_dt(last_seen_at or "")
    if _ts is None:
        return HEARTBEAT_REASON_LOST
    _stale = stale_seconds if stale_seconds is not None else heartbeat_stale_threshold()
    if datetime.now(timezone.utc).timestamp() - _ts > _stale:
        return HEARTBEAT_REASON_EXPIRED
    return ""


def upgrading_claim_block_reason(status, last_seen_at,
                                 stale_seconds: int | None = None) -> str:
    """upgrading 行在认领面的统一阻断原因（单一判据：心跳存活优先）。"""
    if not is_upgrading_status(status):
        return ""
    return heartbeat_failure_reason(status, last_seen_at,
                                    stale_seconds=stale_seconds) or RUNTIME_STATUS_UPGRADING


def heartbeat_live(status, last_seen_at, stale_seconds: int | None = None) -> bool:
    """远端引擎「心跳存活」判定：status ∈ {online, active} + last_seen_at 在阈值内。

    Issue #6556：把存活维度独立成单一真源（委托 heartbeat_failure_reason 判据），
    供 mgmt 区分「心跳达标但健康位/探活判否（probe_failed）」与「真失联
    （heartbeat_lost/heartbeat_expired）」。本机直连引擎不参与远端心跳
    （见 derive_local_runtime_health）。
    """
    return not heartbeat_failure_reason(status, last_seen_at, stale_seconds)


def _record_install_denied() -> None:
    try:
        from src.domains.insight.observability import record_engine_install_denied
        record_engine_install_denied()
    except Exception:
        pass


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    _stale = stale_seconds if stale_seconds is not None else _STALE_SECONDS
    if not (credential_id or 0):
        _installed = installed if installed is not None else 1
        return derive_local_runtime_health(bool(_installed), bool(healthy)) == "online"
    if installed is not None and not int(installed or 0):
        _record_install_denied()
        return False
    if heartbeat_failure_reason(status, last_seen_at,
                                stale_seconds=_stale):
        return False
    if (healthy if healthy is not None else 0) != 1:
        return False
    return True


def engine_claimable_ok(credential_id, status, healthy, installed, last_seen_at,
                        stale_seconds: int | None = None) -> bool:
    """引擎在认领/派发/观察面的统一可认领判据。

    与认领链共用 upgrading_claim_block_reason 与 engine_health_ok：
    fresh upgrading 在认领链拒收，候选/派发/观察面必须给出同一不可认领结论。
    """
    if upgrading_claim_block_reason(status, last_seen_at,
                                    stale_seconds=stale_seconds):
        return False
    return engine_health_ok(credential_id, status, healthy, installed,
                            last_seen_at, stale_seconds=stale_seconds)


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
