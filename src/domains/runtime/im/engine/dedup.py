from __future__ import annotations

import enum
import logging
import threading
import time
import uuid
from collections import OrderedDict
from typing import Optional, Protocol

from ..adapters.common.seen import SEEN_FLUSH_INTERVAL_SECS, SEEN_MAX
from ..channel.message import InboundMessage
from src.kernel import im_dedup_metrics as dedup_metrics
from src.kernel import im_seen_metrics as seen_metrics
from src.kernel.env_values import env_positive_float, env_positive_int

log = logging.getLogger(__name__)

_PARTITION_MAX = SEEN_MAX
_PENDING_MAX = SEEN_MAX
# 已装载分区刷新周期：后台线程按该周期重建活跃分区，跨进程 release/claim 变更最迟
# 在该周期后可见（最终一致，默认与落库节拍 3s 相同）；热路径 seen() 只读内存。
_LOAD_REFRESH_SECS = SEEN_FLUSH_INTERVAL_SECS
# 分区空闲阈值：超过该时长未触达的分区停止刷新并从内存/已装载集淘汰，下次触达
# 重新冷启动装载，使后台刷新只覆盖近期活跃分区。
# 值待决策：<undecided: 需要分区活跃间隔分布与淘汰后冷启动重装成本测量>；
# 登记见 docs/issue-7728/pending-values.md。
_PARTITION_IDLE_SECS = env_positive_float(
    "GRAPE_IM_DEDUP_PARTITION_IDLE_SECS", 60.0)
# 分区锁按固定条带分桶，避免每个历史 installation 永久占用一把锁。
# 值待决策：<undecided: 需要活跃 installation 并发分布与哈希条带碰撞等待测量>；
# 登记见 docs/issue-7728/pending-values.md。
_PARTITION_LOCK_STRIPES = env_positive_int(
    "GRAPE_IM_DEDUP_PARTITION_LOCK_STRIPES", 64)
# 装载窗口内并发写入/淘汰导致快照代次失效时的重读次数；rationale:
# 冲突只存在于极短装载窗口，重读一次即可避开；持续冲突由下次触达重新冷启动。
_COLD_LOAD_ATTEMPTS = 2


class Verdict(str, enum.Enum):
    CLAIM = "claim"
    DROP = "drop"


class DedupStore(Protocol):
    def try_claim(self, installation_id: str, message_id: str, token: str,
                  *, channel: str = "") -> bool: ...
    def mark(self, installation_id: str, message_id: str, *,
             persisted: bool = False, channel: str = "") -> bool: ...
    def release(self, installation_id: str, message_id: str,
                *, channel: str = "") -> None: ...
    def seen(self, installation_id: str, message_id: str,
             *, channel: str = "") -> bool: ...


class InMemoryDedupStore:
    """In-process dedup store retained only for unit tests / embedded Router use.

    Production wiring uses ``SqliteDedupStore`` (memory hot path + batch flush).
    Do not wire this class into engine_wiring; state is intentionally not shared
    across processes and has no bound.
    """

    def __init__(self) -> None:
        self._rows: dict[tuple, tuple] = {}

    def try_claim(self, installation_id: str, message_id: str, token: str,
                  *, channel: str = "") -> bool:
        key = (installation_id, message_id)
        if key in self._rows:
            return False
        self._rows[key] = ("claimed", token)
        return True

    def mark(self, installation_id: str, message_id: str, *,
             persisted: bool = False, channel: str = "") -> bool:
        key = (installation_id, message_id)
        if key not in self._rows:
            return False
        state, token = self._rows[key]
        self._rows[key] = ("marked", token)
        return True

    def release(self, installation_id: str, message_id: str,
                *, channel: str = "") -> None:
        self._rows.pop((installation_id, message_id), None)

    def seen(self, installation_id: str, message_id: str,
             *, channel: str = "") -> bool:
        return (installation_id, message_id) in self._rows


class SqliteDedupStore:
    """Unified engine dedup store: bounded memory hot path + background batch flush.

    Key semantics match seen_store: (installation/app identity, message_id).
    Installed partitions are loaded from ``grape_t_channel_inbound_dedup``;
    the background worker rebuilds them on a short interval so cross-process
    claim/release changes become visible, while ``seen()`` reads memory only.
    Claim is an atomic DB insert shared across processes; mark/release mutate
    memory, queue bounded batch mutations, and serialize with flush so a stale
    snapshot cannot resurrect a released row.
    """

    def __init__(self) -> None:
        self._memory: dict[str, OrderedDict] = {}
        self._loaded: set[str] = set()
        self._activity: dict[str, float] = {}
        self._generation: dict[str, int] = {}
        self._epoch = 0
        self._pending: dict[str, OrderedDict] = {}
        self._inflight: dict[str, OrderedDict] = {}
        self._channels: dict[str, str] = {}
        self._state_lock = threading.RLock()
        self._pending_lock = threading.Lock()
        self._partition_locks = [
            threading.RLock() for _ in range(_PARTITION_LOCK_STRIPES)]
        self._thread: Optional[threading.Thread] = None
        self._thread_lock = threading.Lock()
        self._stop = threading.Event()

    def _lock_for(self, installation_id: str) -> threading.RLock:
        return self._partition_locks[
            (hash(installation_id) & 0x7FFFFFFFFFFFFFFF)
            % _PARTITION_LOCK_STRIPES]

    def _touch_locked(self, installation_id: str) -> None:
        self._activity[installation_id] = time.monotonic()

    def _next_epoch_locked(self) -> int:
        self._epoch += 1
        return self._epoch

    def _bump_generation_locked(self, installation_id: str) -> None:
        # 代次取自单调不复用的进程内 epoch：分区淘汰 pop 后重新装载也不会
        # 回到旧代次，避免在途旧快照因代次相等而被接受。
        self._generation[installation_id] = self._next_epoch_locked()

    def _existing_or_empty_locked(self, installation_id: str) -> OrderedDict:
        self._touch_locked(installation_id)
        existing = self._memory.get(installation_id)
        if existing is not None:
            return existing
        empty: OrderedDict = OrderedDict()
        self._memory[installation_id] = empty
        return empty

    # ---- memory / cold start ----

    def _ensure_loaded(self, installation_id: str, channel: str = "") -> OrderedDict:
        # 代次变化说明装载窗口内发生了并发写入/淘汰：有内存直接用（本地变更更新），
        # 无内存则重读一次 DB，避免把空 setdefault 当成已装载快照。
        for _attempt in range(_COLD_LOAD_ATTEMPTS):
            with self._state_lock:
                if channel:
                    self._channels[installation_id] = channel
                self._touch_locked(installation_id)
                st = self._memory.get(installation_id)
                if st is not None and installation_id in self._loaded:
                    return st
                gen = self._generation.get(installation_id)
                if gen is None:
                    gen = self._next_epoch_locked()
                    self._generation[installation_id] = gen
            rows = self._load_rows(installation_id)
            if rows is None:
                with self._state_lock:
                    return self._existing_or_empty_locked(installation_id)
            merged = self._merge_snapshot(installation_id, rows,
                                          expected_generation=gen)
            if merged is not None:
                self._ensure_worker()
                return merged
            with self._state_lock:
                existing = self._memory.get(installation_id)
                if existing is not None:
                    self._ensure_worker()
                    return existing
        with self._state_lock:
            return self._existing_or_empty_locked(installation_id)

    def _merge_snapshot(self, installation_id: str, rows,
                        *, expected_generation: Optional[int] = None):
        with self._lock_for(installation_id):
            with self._state_lock:
                if expected_generation is not None and \
                        self._generation.get(installation_id, 0) != expected_generation:
                    return None
                with self._pending_lock:
                    pending = list(
                        (self._pending.get(installation_id) or {}).items())
                    inflight = list(
                        (self._inflight.get(installation_id) or {}).items())
                # DB 是跨进程权威，本地未落库/在途变更叠加其上；已释放的行不因旧快照复活。
                merged: OrderedDict = OrderedDict()
                for mid, state, token in reversed(rows):
                    merged[mid] = (state or "marked", token or "")
                for mid, (state, token, _ch) in inflight + pending:
                    if state == "deleted":
                        merged.pop(mid, None)
                        continue
                    merged[mid] = (state, token)
                    merged.move_to_end(mid)
                while len(merged) > _PARTITION_MAX:
                    merged.popitem(last=False)
                self._memory[installation_id] = merged
                self._loaded.add(installation_id)
                self._bump_generation_locked(installation_id)
                return merged

    def refresh_loaded(self) -> int:
        """Reload active loaded partitions from DB; DB reads stay outside locks."""
        now = time.monotonic()
        self._evict_idle(now)
        with self._state_lock:
            installed = [inst for inst in self._loaded
                         if now - self._activity.get(inst, 0.0)
                         <= _PARTITION_IDLE_SECS]
        refreshed = 0
        for installation_id in installed:
            with self._state_lock:
                if installation_id not in self._loaded:
                    continue
                gen = self._generation.get(installation_id, 0)
            rows = self._load_rows(installation_id, op="refresh")
            if rows is None:
                continue
            if self._merge_snapshot(installation_id, rows,
                                    expected_generation=gen) is not None:
                refreshed += 1
        return refreshed

    def _evict_idle(self, now: Optional[float] = None) -> int:
        now = time.monotonic() if now is None else now
        with self._state_lock:
            idle = [inst for inst in self._loaded
                    if now - self._activity.get(inst, 0.0)
                    > _PARTITION_IDLE_SECS]
        evicted = 0
        for installation_id in idle:
            with self._lock_for(installation_id):
                with self._state_lock:
                    if installation_id not in self._loaded:
                        continue
                    if now - self._activity.get(installation_id, 0.0) \
                            <= _PARTITION_IDLE_SECS:
                        continue
                    with self._pending_lock:
                        if (self._pending.get(installation_id)
                                or self._inflight.get(installation_id)):
                            continue
                    self._memory.pop(installation_id, None)
                    self._loaded.discard(installation_id)
                    self._activity.pop(installation_id, None)
                    self._channels.pop(installation_id, None)
                    self._generation.pop(installation_id, None)
                    evicted += 1
        return evicted

    def _load_rows(self, installation_id: str, *, op: str = "cold_load"):
        with self._state_lock:
            ch = self._channels.get(installation_id) or "shared"
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span(f"im.dedup.{op}", {"channel": ch}), \
                feature_profile({"feature": "im.dedup", "operation": op}):
            try:
                from src.domains.mgmt import public as _mgmt_public
                rows = _mgmt_public.inbound_dedup_load(
                    installation_id, limit=_PARTITION_MAX)
            except Exception as exc:  # noqa: BLE001 - DB 读失败不置 loaded，下条重试
                log.warning("dedup %s failed inst=%s: %r",
                            op, installation_id, exc)
                return None
            dedup_metrics.roundtrip_inc(ch, op)
            return rows

    @staticmethod
    def _remember(st: OrderedDict, message_id: str, state: str, token: str) -> None:
        st[message_id] = (state, token)
        st.move_to_end(message_id)
        while len(st) > _PARTITION_MAX:
            st.popitem(last=False)

    # ---- bounded pending batch ----

    def _enqueue(self, installation_id: str, message_id: str, state: str,
                 token: str, channel: str) -> None:
        dropped = 0
        with self._state_lock:
            effective_channel = channel or self._channels.get(installation_id, "")
            with self._pending_lock:
                queue = self._pending.setdefault(installation_id, OrderedDict())
                if message_id in queue:
                    queue.move_to_end(message_id)
                queue[message_id] = (state, token, effective_channel)
                overflow = len(queue) - _PENDING_MAX
                if overflow > 0:
                    for _ in range(overflow):
                        queue.popitem(last=False)
                    dropped = overflow
        if dropped:
            seen_metrics.flush_inc("dropped", dropped)
            log.warning("im dedup pending overflow, dropped=%d inst=%s",
                        dropped, installation_id)
        self._ensure_worker()

    def _discard_pending(self, installation_id: str, message_id: str) -> None:
        with self._state_lock:
            with self._pending_lock:
                queue = self._pending.get(installation_id)
                if queue is not None:
                    queue.pop(message_id, None)
                    if not queue:
                        self._pending.pop(installation_id, None)

    def _ensure_worker(self) -> None:
        t = self._thread
        if t is not None and t.is_alive():
            return
        with self._thread_lock:
            t = self._thread
            if t is not None and t.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._worker_loop, name="im-dedup-worker", daemon=True)
            self._thread.start()

    def _worker_loop(self) -> None:
        last_refresh = last_flush = time.monotonic()
        while True:
            now = time.monotonic()
            flush_at = last_flush + SEEN_FLUSH_INTERVAL_SECS
            refresh_at = (last_refresh + _LOAD_REFRESH_SECS
                          if _LOAD_REFRESH_SECS > 0 else float("inf"))
            wait = max(0.0, min(flush_at, refresh_at) - now)
            if self._stop.wait(wait):
                return
            now = time.monotonic()
            if _LOAD_REFRESH_SECS > 0 and now - last_refresh >= _LOAD_REFRESH_SECS:
                last_refresh = time.monotonic()
                try:
                    self.refresh_loaded()
                except Exception as exc:  # noqa: BLE001 - 后台线程不得退出
                    log.warning("im dedup refresh loop failed: %r", exc)
            if now - last_flush >= SEEN_FLUSH_INTERVAL_SECS:
                last_flush = time.monotonic()
                try:
                    self.flush()
                except Exception as exc:  # noqa: BLE001 - 后台线程不得退出
                    log.warning("im dedup flush loop failed: %r", exc)

    def flush(self) -> int:
        """Persist all queued mutations per partition; requeue on failure."""
        with self._state_lock:
            with self._pending_lock:
                batches = {inst: list(q.items())
                           for inst, q in self._pending.items() if q}
                if not batches:
                    return 0
                self._pending.clear()
                for installation_id, items in batches.items():
                    self._inflight[installation_id] = OrderedDict(
                        (mid, val) for mid, val in items)
        applied_total = 0
        for installation_id, items in batches.items():
            ops: list[tuple] = []
            channel_counts: dict[str, int] = {}
            for message_id, (state, token, channel) in items:
                ops.append((installation_id, message_id, state, token))
                with self._state_lock:
                    fallback_ch = self._channels.get(installation_id)
                ch = str(channel or fallback_ch or "shared")
                channel_counts[ch] = channel_counts.get(ch, 0) + 1
            from src.kernel.otel import feature_span
            from src.kernel.profiling import feature_profile
            with self._lock_for(installation_id):
                try:
                    with feature_span("im.dedup.flush", {"ops": len(ops)}), \
                            feature_profile({"feature": "im.dedup",
                                             "operation": "flush"}):
                        from src.domains.mgmt import public as _mgmt_public
                        applied = _mgmt_public.inbound_dedup_apply_batch(ops)
                except Exception as exc:  # noqa: BLE001 - 落库失败保留待写下轮重试
                    log.warning("im dedup batch flush failed ops=%d: %r",
                                len(ops), exc)
                    self._requeue({installation_id: items})
                    self._clear_inflight([installation_id])
                    continue
                self._clear_inflight([installation_id])
            for ch in channel_counts:
                dedup_metrics.roundtrip_inc(ch, "flush")
            applied_total += int(applied)
        return applied_total

    def _clear_inflight(self, installations) -> None:
        with self._state_lock:
            with self._pending_lock:
                for installation_id in installations:
                    self._inflight.pop(installation_id, None)
                    self._bump_generation_locked(installation_id)

    def _requeue(self, snapshot: dict) -> None:
        dropped = 0
        with self._state_lock:
            with self._pending_lock:
                for installation_id, items in snapshot.items():
                    queue = self._pending.setdefault(installation_id, OrderedDict())
                    for message_id, val in reversed(items):
                        if message_id not in queue:
                            queue[message_id] = val
                    overflow = len(queue) - _PENDING_MAX
                    if overflow > 0:
                        for _ in range(overflow):
                            queue.popitem(last=False)
                        dropped += overflow
        if dropped:
            seen_metrics.flush_inc("dropped", dropped)
            log.warning("im dedup requeue dropped=%d", dropped)

    def close(self) -> None:
        """Stop the background worker and flush remaining mutations within a bound."""
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)
        flusher = threading.Thread(
            target=self._flush_for_close, name="im-dedup-close-flush", daemon=True)
        flusher.start()
        flusher.join(timeout=1.0)
        if flusher.is_alive():
            log.warning("im dedup close flush timed out; unflushed mutations dropped")

    def _flush_for_close(self) -> None:
        try:
            self.flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("im dedup close flush failed: %r", exc)

    # ---- DedupStore protocol ----

    def seen(self, installation_id: str, message_id: str,
             *, channel: str = "") -> bool:
        with self._state_lock:
            if channel:
                self._channels[installation_id] = channel
            self._touch_locked(installation_id)
            if installation_id in self._loaded:
                st = self._memory.get(installation_id)
                if st is not None:
                    return message_id in st
        st = self._ensure_loaded(installation_id, channel)
        with self._state_lock:
            self._touch_locked(installation_id)
            st = self._memory.get(installation_id, st)
            return message_id in st

    def try_claim(self, installation_id: str, message_id: str, token: str,
                  *, channel: str = "") -> bool:
        self._ensure_loaded(installation_id, channel)
        with self._lock_for(installation_id):
            with self._state_lock:
                self._touch_locked(installation_id)
                st = self._memory.get(installation_id)
                if st is None:
                    st = self._memory.setdefault(
                        installation_id, OrderedDict())
                if message_id in st:
                    return False
                ch = channel or self._channels.get(installation_id) or "shared"
            dedup_metrics.message_inc(ch)
            try:
                from src.domains.mgmt import public as _mgmt_public
                claimed = _mgmt_public.inbound_dedup_claim(
                    installation_id, message_id, token)
            except Exception as exc:  # noqa: BLE001 - DB 不可用时不重复处理
                log.warning("im dedup claim failed inst=%s: %r",
                            installation_id, exc)
                return False
            dedup_metrics.roundtrip_inc(ch, "claim")
            with self._state_lock:
                self._touch_locked(installation_id)
                if not claimed:
                    if message_id not in st:
                        self._remember(st, message_id, "marked", "")
                        self._bump_generation_locked(installation_id)
                    return False
                self._remember(st, message_id, "claimed", token)
                self._bump_generation_locked(installation_id)
            return True

    def mark(self, installation_id: str, message_id: str, *,
             persisted: bool = False, channel: str = "") -> bool:
        self._ensure_loaded(installation_id, channel)
        with self._lock_for(installation_id):
            with self._state_lock:
                self._touch_locked(installation_id)
                st = self._memory.get(installation_id)
                if st is None or message_id not in st:
                    return False
                _state, token = st[message_id]
                self._remember(st, message_id, "marked", token)
            # persisted=True: append_message 已在同事务把 dedup 位推进到 marked；
            # 正常路径不再额外写库（热路径 DB 往返保持 ≤1）；未落库时保留待写。
            if persisted:
                self._discard_pending(installation_id, message_id)
            else:
                self._enqueue(installation_id, message_id, "marked", token, channel)
            return True

    def release(self, installation_id: str, message_id: str,
                *, channel: str = "") -> None:
        self._ensure_loaded(installation_id, channel)
        with self._lock_for(installation_id):
            with self._state_lock:
                self._touch_locked(installation_id)
                st = self._memory.get(installation_id)
                if st is not None:
                    st.pop(message_id, None)
                ch = channel or self._channels.get(installation_id) or "shared"
            self._discard_pending(installation_id, message_id)
            try:
                from src.domains.mgmt import public as _mgmt_public
                _mgmt_public.inbound_dedup_release(installation_id, message_id)
                dedup_metrics.roundtrip_inc(ch, "release")
            except Exception as exc:  # noqa: BLE001 - 删除失败暂存待下轮重试
                log.warning("im dedup release failed inst=%s: %r",
                            installation_id, exc)
                self._enqueue(installation_id, message_id, "deleted", "", channel)
            with self._state_lock:
                self._bump_generation_locked(installation_id)

class InboundDedup:

    def __init__(self, store: DedupStore) -> None:
        self._store = store
        self._tokens: dict[tuple, str] = {}

    def close(self) -> None:
        close = getattr(self._store, "close", None)
        if callable(close):
            close()

    @staticmethod
    def _channel_of(msg: InboundMessage) -> str:
        ctype = getattr(getattr(msg, "source", None), "channel_type", None)
        return str(getattr(ctype, "value", ctype) or "")

    def try_claim(self, installation_id: str, msg: InboundMessage) -> Verdict:
        mid = msg.message_id or msg.event_id
        channel = self._channel_of(msg)
        if self._store.seen(installation_id, mid, channel=channel):
            return Verdict.DROP
        token = str(uuid.uuid4())
        if not self._store.try_claim(installation_id, mid, token, channel=channel):
            return Verdict.DROP
        self._tokens[(installation_id, mid)] = token
        return Verdict.CLAIM

    def mark(self, installation_id: str, msg: InboundMessage, *,
             persisted: bool = False) -> None:
        mid = msg.message_id or msg.event_id
        self._store.mark(installation_id, mid, persisted=persisted,
                         channel=self._channel_of(msg))
        self._tokens.pop((installation_id, mid), None)

    def release(self, installation_id: str, msg: InboundMessage) -> None:
        mid = msg.message_id or msg.event_id
        self._store.release(installation_id, mid, channel=self._channel_of(msg))
        self._tokens.pop((installation_id, mid), None)


__all__ = ["Verdict", "DedupStore", "InMemoryDedupStore",
           "SqliteDedupStore", "InboundDedup"]
