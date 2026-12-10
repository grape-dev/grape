import logging
from datetime import datetime, timezone

from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES, _PRIO_GLOBAL

log = logging.getLogger(__name__)

_DEFAULT_MAX_CONCURRENT = 1


def role_rows(c, runtime_id):
    rows = c.execute(
        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1",
        (int(runtime_id),)).fetchall()
    tags = [str(r[0] or "").strip().lower() for r in rows if str(r[0] or "").strip()]
    return tags, [t for t in tags if t == "all" or t in KNOWN_AGENT_ROLES]


def has_role_rows(c, runtime_id) -> bool:
    rows = c.execute(
        "SELECT tag FROM engine_capabilities WHERE runtime_id=?",
        (int(runtime_id),)).fetchall()
    for (t,) in rows:
        _t = str(t or "").strip().lower()
        if _t == "all" or _t in KNOWN_AGENT_ROLES:
            return True
    return False


def ensure_role_caps(c, runtime_id, declared=None, user_set=None, now_iso=None, source="unknown"):
    try:
        rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        return []
    if not rid:
        return []
    if has_role_rows(c, rid):
        return []
    if declared is None or user_set is None:
        row = c.execute(
            "SELECT ifnull(role_tags,''), ifnull(tags_user_set,0) FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()
        if not row:
            return []
        if declared is None:
            declared = _parse_declared(row[0])
        if user_set is None:
            user_set = row[1] or 0
    _valid = [str(t).strip().lower() for t in (declared or []) if str(t).strip()]
    _valid = [t for t in dict.fromkeys(_valid) if t in KNOWN_AGENT_ROLES]
    _write = _valid or ["all"]
    _now = now_iso or datetime.now(timezone.utc).isoformat()
    _domain = ("all",) + tuple(KNOWN_AGENT_ROLES)
    _in = ",".join("?" * len(_domain))
    _written = []
    if not _write:
        return _written
    _rows_sql = " UNION ALL ".join(
        "SELECT ? AS runtime_id, ? AS tag, %d AS max_concurrent, %d AS priority,"
        " 1 AS enabled, ? AS created_at, ? AS updated_at"
        % (_DEFAULT_MAX_CONCURRENT, _PRIO_GLOBAL) for _t in _write)
    _cur = c.execute(
        "INSERT INTO engine_capabilities "
        "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
        "SELECT runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at FROM ("
        + _rows_sql + ") AS _rows WHERE NOT EXISTS ("
        "  SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag IN (" + _in + "))",
        tuple(v for _t in _write for v in (rid, _t, _now, _now)) + (rid, *_domain))
    try:
        _n = getattr(_cur, "rowcount", 0)
    except Exception:  # noqa: BLE001
        _n = 0
    if _n:
        _written = list(_write)
    if _written:
        log.info("role caps backfilled by ensure: rid=%s tags=%s declared=%s user_set=%s source=%s",
                 rid, _written, declared or [], int(user_set or 0), source)
    return _written


def _parse_declared(raw) -> list:
    import json
    try:
        _p = json.loads(raw or "[]")
        return _p if isinstance(_p, list) else []
    except Exception:  # noqa: BLE001 - 坏声明按无声明处理（补 all）
        return []