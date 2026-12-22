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

# bot_seen_messages 是 runtime 基表；本模块会被 mgmt 进程里的 IM 引擎调用，
# 必须走 runtime owner 连接（单库拓扑自动回落 session_manager.db）。
db, db_lock = db_pair("runtime")

_SEEN_MSG_TTL = SEEN_TTL_SECS
_SEEN_MSG_MAX_LOAD = SEEN_MAX
# 待写队列上界：与内存去重集合同界。待写 id 超出该上界时内存集合也已不再保留它们，
# 继续排队只会无界占用内存；超界丢弃最旧并计数，DB 不可写期间队列规模有上界。
_PENDING_MAX = _SEEN_MSG_MAX_LOAD


def _load_seen_msg_ids(app_id: str, channel: str = "feishu"):
    """按 seen_at 从新到旧返回该 app 的最近去重消息（顺序供淘汰判定）。

    DB 读失败返回 None：冷启动首次查询遇瞬时失败时不置 loaded，下条消息重新查库，
    避免整段进程生命周期按空集判定而重复处理。
    """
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
    """清理该 app 的过期 seen 行；同时释放 app→channel 映射，避免只增不减。"""
    # 先落完待写再删过期，避免刚记下的消息被 DELETE 的 cutoff 竞态误删。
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
    """清空测试用进程内 seen 状态；与后台 flush 线程共用锁。"""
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
    """非飞书五渠道只入队不连接 flush；统一后台线程按节拍把全部待写落库。"""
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
        except Exception as exc:  # noqa: BLE001 - 后台线程不得退出
            log.warning("seen flush loop failed: %r", exc)


def flush_all_pending() -> int:
    """把当前所有 app 的待写消息批量落库（后台调度与测试共用）。"""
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
        # DB 读失败：本次按空集判定，但不置 loaded，下条消息重新查库。
        return st
    with _STATE_LOCK:
        if not st.loaded:
            # 装载按新→旧返回；反转成旧→新，使超上界时 popitem(last=False) 淘汰最旧。
            merged = OrderedDict((mid, None) for mid in reversed(ids))
            with _PENDING_LOCK:
                pending = list(_PENDING.get(app_id) or ())
            # DB 读失败窗口内本地已记入/待写的 id 保留在最新端，不被 DB 快照覆盖。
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
    """追加待写并按上界裁剪：超界丢弃最旧，丢弃条数计入指标。"""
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
    """原子「未见则记录」：True=首次见到（应处理），False=重复（应跳过）。"""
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
    """冷启动读取该 app 的已见消息（旧→新），供渠道侧 seen_loader 复用。"""
    if channel:
        _remember_channel(app_id, channel)
    st = _ensure_loaded(app_id, channel=channel)
    with _STATE_LOCK:
        return list(st.ids)


def flush_seen_msg_ids(app_id: str, channel: str = "") -> int:
    """把该 app 的待写消息一次批量落库，返回写入条数；无待写返回 0。"""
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
    except Exception as exc:  # noqa: BLE001 - 落库失败保留待写，下轮重试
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
