from __future__ import annotations

import threading
import time
from collections import OrderedDict

from src.kernel.config import log
from src.kernel import im_seen_metrics as seen_metrics
from src.kernel import im_dedup_metrics as dedup_metrics
from src.domains.runtime.im.adapters.common.seen import (
    SEEN_FLUSH_INTERVAL_SECS, SEEN_MAX, SEEN_TTL_SECS,
)
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("runtime")

_SEEN_MSG_TTL = SEEN_TTL_SECS
_SEEN_MSG_MAX_LOAD = SEEN_MAX
_PENDING_MAX = _SEEN_MSG_MAX_LOAD


def _load_seen_msg_ids(app_id: str, channel: str = "feishu"):
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    try:
        with feature_span("im.seen.cold_load", {"channel": channel or "shared"}), \
                feature_profile({"feature": "im.seen", "operation": "cold_load"}):
            cutoff = time.time() - _SEEN_MSG_TTL
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT message_id FROM bot_seen_messages WHERE app_id=? AND seen_at>? "
                    "ORDER BY seen_at DESC LIMIT ?",
                    (app_id, cutoff, _SEEN_MSG_MAX_LOAD))
                rows = [r[0] for r in c.fetchall()]
        dedup_metrics.roundtrip_inc(channel or "shared", "cold_load")
        return rows
    except Exception:
        return None


def cleanup_seen_msg_ids(app_id: str, channel: str = "") -> None:
    flush_seen_msg_ids(app_id, channel=channel)
    try:
        cutoff = time.time() - _SEEN_MSG_TTL
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM bot_seen_messages WHERE app_id=? AND seen_at<?", (app_id, cutoff))
            db.commit()
        dedup_metrics.roundtrip_inc(
            channel or _channel_for_app(app_id, "shared"), "cleanup")
    except Exception:
        pass
    finally:
        _remember_channel(app_id, "")



class _SeenState:
    __slots__ = ("loaded", "ids")

    def __init__(self):
        self.loaded = False
        self.ids: "OrderedDict[str, None]" = OrderedDict()


_STATE_LOCK = threading.Lock()
_STATES: dict[str, _SeenState] = {}
_PENDING_LOCK = threading.Lock()
_PENDING: dict[str, list] = {}
_CHANNEL_LOCK = threading.Lock()
_CHANNEL_BY_APP: dict[str, str] = {}
_FLUSH_THREAD: "threading.Thread | None" = None
_FLUSH_THREAD_LOCK = threading.Lock()
_FLUSH_STOP = threading.Event()


def _remember_channel(app_id: str, channel: str) -> None:
    with _CHANNEL_LOCK:
        if channel:
            _CHANNEL_BY_APP[app_id] = channel
        else:
            _CHANNEL_BY_APP.pop(app_id, None)


def _channel_for_app(app_id: str, default: str = "shared") -> str:
    with _CHANNEL_LOCK:
        return _CHANNEL_BY_APP.get(app_id) or default


def _reset_for_tests(app_id: str = "") -> None:
    with _STATE_LOCK, _PENDING_LOCK, _CHANNEL_LOCK:
        if app_id:
            _STATES.pop(app_id, None)
            _PENDING.pop(app_id, None)
            _CHANNEL_BY_APP.pop(app_id, None)
            return
        _STATES.clear()
        _PENDING.clear()
        _CHANNEL_BY_APP.clear()


def _ensure_flush_thread() -> None:
    global _FLUSH_THREAD
    t = _FLUSH_THREAD
    if t is not None and t.is_alive():
        return
    with _FLUSH_THREAD_LOCK:
        t = _FLUSH_THREAD
        if t is not None and t.is_alive():
            return
        _FLUSH_STOP.clear()
        _FLUSH_THREAD = threading.Thread(
            target=_flush_loop, name="im-seen-flush", daemon=True)
        _FLUSH_THREAD.start()


def _flush_loop() -> None:
    while not _FLUSH_STOP.wait(SEEN_FLUSH_INTERVAL_SECS):
        try:
            flush_all_pending()
        except Exception as exc:
            log.warning("seen flush loop failed: %r", exc)


def flush_all_pending() -> int:
    with _PENDING_LOCK:
        apps = list(_PENDING.keys())
    total = 0
    for app_id in apps:
        total += flush_seen_msg_ids(app_id)
    return total


def _state(app_id: str) -> _SeenState:
    st = _STATES.get(app_id)
    if st is None:
        with _STATE_LOCK:
            st = _STATES.get(app_id)
            if st is None:
                st = _STATES[app_id] = _SeenState()
    return st


def _ensure_loaded(app_id: str, channel: str = "feishu") -> _SeenState:
    st = _state(app_id)
    if st.loaded:
        return st
    ids = _load_seen_msg_ids(app_id, channel=channel)
    if ids is None:
        return st
    with _STATE_LOCK:
        if not st.loaded:
            merged = OrderedDict((mid, None) for mid in reversed(ids))
            with _PENDING_LOCK:
                pending = list(_PENDING.get(app_id) or ())
            for mid in list(st.ids) + pending:
                if mid in merged:
                    merged.move_to_end(mid)
                else:
                    merged[mid] = None
            while len(merged) > _SEEN_MSG_MAX_LOAD:
                merged.popitem(last=False)
            st.ids = merged
            st.loaded = True
    return st


def _remember(st: _SeenState, message_id: str) -> None:
    st.ids[message_id] = None
    st.ids.move_to_end(message_id)
    while len(st.ids) > _SEEN_MSG_MAX_LOAD:
        st.ids.popitem(last=False)


def _enqueue_pending(app_id: str, ids: list) -> None:
    with _PENDING_LOCK:
        pending = _PENDING.setdefault(app_id, [])
        pending.extend(ids)
        overflow = len(pending) - _PENDING_MAX
        if overflow > 0:
            del pending[:overflow]
    if overflow > 0:
        seen_metrics.flush_inc("dropped", overflow)
    if ids:
        _ensure_flush_thread()


def check_and_mark_seen(app_id: str, message_id: str, channel: str = "feishu") -> bool:
    if not message_id:
        return True
    if channel:
        _remember_channel(app_id, channel)
    st = _ensure_loaded(app_id, channel=channel)
    with _STATE_LOCK:
        if message_id in st.ids:
            return False
        _remember(st, message_id)
    _enqueue_pending(app_id, [message_id])
    return True


def load_seen_ids(app_id: str, channel: str = "feishu") -> list:
    if channel:
        _remember_channel(app_id, channel)
    st = _ensure_loaded(app_id, channel=channel)
    with _STATE_LOCK:
        return list(st.ids)


def flush_seen_msg_ids(app_id: str, channel: str = "") -> int:
    with _PENDING_LOCK:
        batch = _PENDING.pop(app_id, [])
    if not batch:
        return 0
    now = time.time()
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    try:
        with feature_span("im.seen.flush", {"batch": len(batch)}), \
                feature_profile({"feature": "im.seen", "operation": "flush"}):
            with db_lock:
                c = db.cursor()
                c.executemany(
                    "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                    [(app_id, mid, now) for mid in batch])
                db.commit()
    except Exception as exc:
        with _PENDING_LOCK:
            pending_len = len(_PENDING.get(app_id, [])) + len(batch)
        log.warning("flush seen msg ids failed app_id=%s batch=%d pending=%d: %s",
                    app_id, len(batch), pending_len, exc)
        seen_metrics.flush_inc("failed")
        _enqueue_pending(app_id, batch)
        return 0
    seen_metrics.flush_inc("flushed", len(batch))
    dedup_metrics.roundtrip_inc(
        channel or _channel_for_app(app_id, "feishu"), "flush")
    return len(batch)
