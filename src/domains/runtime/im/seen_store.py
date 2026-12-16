from __future__ import annotations

import threading
import time
from collections import OrderedDict

from src.kernel.owner_db import db_pair

# bot_seen_messages 是 runtime 基表；本模块会被 mgmt 进程里的 IM 引擎调用，
# 必须走 runtime owner 连接（单库拓扑自动回落 session_manager.db）。
db, db_lock = db_pair("runtime")

_SEEN_MSG_TTL = 86400 * 2
_SEEN_MSG_MAX_LOAD = 2000
_cutoff = None


def _load_seen_msg_ids(app_id: str) -> set:
    try:
        cutoff = time.time() - _SEEN_MSG_TTL
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT message_id FROM bot_seen_messages WHERE app_id=? AND seen_at>? "
                "ORDER BY seen_at DESC LIMIT ?",
                (app_id, cutoff, _SEEN_MSG_MAX_LOAD))
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()


def _persist_seen_msg_id(app_id: str, message_id: str) -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                (app_id, message_id, time.time()))
            db.commit()
    except Exception:
        pass


def _cleanup_seen_msg_ids(app_id: str) -> None:
    # 先落完待写再删过期，避免刚记下的消息被本条 DELETE 的 cutoff 竞态误删。
    flush_seen_msg_ids(app_id)
    try:
        cutoff = time.time() - _SEEN_MSG_TTL
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM bot_seen_messages WHERE app_id=? AND seen_at<?", (app_id, cutoff))
            db.commit()
    except Exception:
        pass


# ---------- 进程内有界去重集 + 后台批量落库（Issue #7100 R3） ----------
#
# 热路径（每条消息）只碰内存：查重、记入有界集合、排队待写，不做逐条 DB 写。
# 冷启动后该 app 的首条消息仍先 `_ensure_loaded` 查 DB（LIMIT _SEEN_MSG_MAX_LOAD），
# 进程重启不漏判。后台任务按批 flush（单次 executemany + commit），淘汰策略为
# 超上界时丢弃集合中最旧的条目（OrderedDict 头部），上界即 _SEEN_MSG_MAX_LOAD。

class _SeenState:
    __slots__ = ("loaded", "ids")

    def __init__(self):
        self.loaded = False
        self.ids: "OrderedDict[str, None]" = OrderedDict()


_STATE_LOCK = threading.Lock()
_STATES: dict[str, _SeenState] = {}
_PENDING_LOCK = threading.Lock()
_PENDING: dict[str, list] = {}


def _state(app_id: str) -> _SeenState:
    st = _STATES.get(app_id)
    if st is None:
        with _STATE_LOCK:
            st = _STATES.get(app_id)
            if st is None:
                st = _STATES[app_id] = _SeenState()
    return st


def _ensure_loaded(app_id: str) -> _SeenState:
    st = _state(app_id)
    if st.loaded:
        return st
    ids = _load_seen_msg_ids(app_id)
    with _STATE_LOCK:
        if not st.loaded:
            st.ids = OrderedDict((mid, None) for mid in ids)
            st.loaded = True
    return st


def _remember(st: _SeenState, message_id: str) -> None:
    st.ids[message_id] = None
    st.ids.move_to_end(message_id)
    while len(st.ids) > _SEEN_MSG_MAX_LOAD:
        st.ids.popitem(last=False)


def seen_msg_ids_seen(app_id: str, message_id: str) -> bool:
    """是否已见过（冷启动首查命中前会先加载一次 DB 快照）。"""
    st = _ensure_loaded(app_id)
    with _STATE_LOCK:
        return message_id in st.ids


def mark_seen_msg_id(app_id: str, message_id: str) -> None:
    """记入有界去重集合并排队后台批量落库，不做逐条 DB 写。"""
    if not message_id:
        return
    st = _ensure_loaded(app_id)
    with _STATE_LOCK:
        _remember(st, message_id)
    with _PENDING_LOCK:
        _PENDING.setdefault(app_id, []).append(message_id)


def check_and_mark_seen(app_id: str, message_id: str) -> bool:
    """原子「未见则记录」：True=首次见到（应处理），False=重复（应跳过）。"""
    if not message_id:
        return True
    st = _ensure_loaded(app_id)
    with _STATE_LOCK:
        if message_id in st.ids:
            return False
        _remember(st, message_id)
    with _PENDING_LOCK:
        _PENDING.setdefault(app_id, []).append(message_id)
    return True


def flush_seen_msg_ids(app_id: str) -> int:
    """把该 app 的待写消息一次批量落库，返回写入条数；无待写返回 0。"""
    with _PENDING_LOCK:
        batch = _PENDING.pop(app_id, [])
    if not batch:
        return 0
    now = time.time()
    try:
        with db_lock:
            c = db.cursor()
            c.executemany(
                "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                [(app_id, mid, now) for mid in batch])
            db.commit()
    except Exception:
        # 落库失败保留待写，下轮重试；同进程内存集合仍生效，不漏判。
        with _PENDING_LOCK:
            _PENDING.setdefault(app_id, []).extend(batch)
        return 0
    return len(batch)
