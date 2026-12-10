import time

CLAIM_ACTIVITY_WINDOW_SECONDS = 600

RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS = 1200

_MAX_ROWS_PER_TASK = 50

_MIN_REPEAT_STEPS = 2
_MAX_REPEAT_STEPS = 200

_SEMANTIC_EMPTY_INPUTS = frozenset(("", "{}", "[]", "null", '""'))


def epoch_of(value) -> float | None:
    if not value:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        _v = parse_dt(value)
        return float(_v) if _v is not None else None
    except Exception:
        return None


def has_recent_activity(cursor, task_id, window_seconds: int,
                        now_epoch: float | None = None) -> bool:
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return False
    _cutoff = (now_epoch if now_epoch is not None else time.time()) - float(window_seconds)
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and _e >= _cutoff:
            return True
    return False


def last_activity_epoch(cursor, task_id):
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return None
    latest = None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and (latest is None or _e > latest):
            latest = _e
    return latest


def last_progress_epoch(cursor, task_id):
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "AND (type IS NULL OR type<>'heartbeat') "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return None
    latest = None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and (latest is None or _e > latest):
            latest = _e
    return latest


def last_heartbeat_epoch(cursor, task_id):
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? AND type='heartbeat' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,))
        row = cursor.fetchone()
    except Exception:
        return None
    if not row:
        return None
    return epoch_of(row[0])


def has_no_recent_activity(cursor, task_id, window_seconds: int,
                           now_epoch: float | None = None) -> bool:
    return not has_recent_activity(cursor, task_id, window_seconds, now_epoch=now_epoch)



_PROGRESS_PROBE_ROWS = 20


def _latest_epoch_of(cursor, task_id, types=None) -> float | None:
    try:
        if types:
            _types = tuple(types)
            _ph = ",".join("?" * len(_types))
            cursor.execute(
                f"SELECT created_at FROM task_messages WHERE task_id=? AND type IN ({_ph}) "
                "ORDER BY id DESC LIMIT ?", (task_id, *_types, _PROGRESS_PROBE_ROWS))
        else:
            cursor.execute(
                "SELECT created_at FROM task_messages WHERE task_id=? "
                "ORDER BY id DESC LIMIT ?", (task_id, _PROGRESS_PROBE_ROWS))
        rows = cursor.fetchall()
    except Exception:
        return None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None:
            return _e
    return None


def progress_timestamps(cursor, task_id, tool_types=None, progress_types=None,
                        reasoning_types=None) -> dict:
    from src.domains.runtime.engine import liveness
    return {
        "last_activity_at": _latest_epoch_of(cursor, task_id),
        "last_tool_call_at": _latest_epoch_of(
            cursor, task_id, tool_types or liveness.TOOL_CALL_EVENT_TYPES),
        "last_reasoning_at": _latest_epoch_of(
            cursor, task_id, reasoning_types or liveness.REASONING_EVENT_TYPES),
        "last_effective_progress_at": _latest_epoch_of(
            cursor, task_id, progress_types or liveness.EFFECTIVE_PROGRESS_EVENT_TYPES),
    }


def _tool_input_fingerprint(tool, input_json) -> str:
    import hashlib
    import json as _json
    _tool = str(tool or "").strip().lower()
    _raw = input_json if isinstance(input_json, str) else ""
    _norm = _raw.strip()
    if _norm:
        try:
            _obj = _json.loads(_norm)
            if _obj is None or _obj == {} or _obj == []:
                return ""
            _norm = _json.dumps(_obj, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False)
        except Exception:
            pass
    if _norm in _SEMANTIC_EMPTY_INPUTS:
        return ""
    return hashlib.sha1(f"{_tool}\n{_norm}".encode("utf-8", "replace")).hexdigest()[:16]


def repeated_tool_steps(cursor, task_id, window_seconds: int, min_repeats: int,
                        now_epoch: float | None = None) -> dict | None:
    try:
        _min = int(min_repeats)
    except (TypeError, ValueError):
        return None
    if _min < _MIN_REPEAT_STEPS:
        return None
    if _min > _MAX_REPEAT_STEPS:
        return None
    _limit = min(max(_min, _MAX_ROWS_PER_TASK), _MAX_REPEAT_STEPS)
    try:
        cursor.execute(
            "SELECT seq, tool, input_json, created_at FROM task_messages "
            "WHERE task_id=? AND type='tool_use' ORDER BY id DESC LIMIT ?",
            (task_id, _limit))
        rows = cursor.fetchall()
    except Exception:
        return None
    if not rows:
        return None
    _cutoff = (now_epoch if now_epoch is not None else time.time()) - float(window_seconds)
    _latest_epoch = epoch_of(rows[0][3])
    if _latest_epoch is None or _latest_epoch < _cutoff:
        return None

    _base_fp = ""
    _base_tool = ""
    _repeats = 0
    _skipped = 0
    _first_seq = None
    _last_seq = None
    for _seq, _tool, _input_json, _created in rows:
        _epoch = epoch_of(_created)
        if _epoch is not None and _epoch < _cutoff:
            break
        _fp = _tool_input_fingerprint(_tool, _input_json)
        if not _fp:
            _skipped += 1
            continue
        if not _base_fp:
            _base_fp = _fp
            _base_tool = str(_tool or "").strip()
            _repeats = 1
            _first_seq = _last_seq = _seq
            continue
        if _fp != _base_fp:
            break
        _repeats += 1
        _first_seq = _seq
    if _repeats < _min:
        return None
    return {
        "tool": _base_tool,
        "fingerprint": _base_fp,
        "repeats": _repeats,
        "skipped": _skipped,
        "first_seq": _first_seq,
        "last_seq": _last_seq,
        "window_seconds": float(window_seconds),
    }
