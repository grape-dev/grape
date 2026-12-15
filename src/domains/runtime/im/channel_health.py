from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

TABLE = "grape_t_channel_health"
ALERT_RULE = "wechat_channel_unavailable"

# 单实例「连续 ≥2 次」的判定窗口：小时级风控循环（暂停 1h → 恢复 → 再暂停）落在窗口内。
PAUSE_ALERT_CONSECUTIVE = 2
PAUSE_REPEAT_WINDOW_SECONDS = 7200.0
# 全实例判定窗口（Spec：全实例 1h 内均暂停 → 立即告警）。
PAUSE_ALERT_WINDOW_SECONDS = 3600.0
# 暂停态过期阈值：只标记「该行超过该时长没有新写入」（stale），不代表渠道已恢复。
# 暂停与可用解耦：只要没有成功路径写入 last_ok_at 并 record_resume，就仍判为 paused。
PAUSE_STATE_TTL_SECONDS = 7200.0
# 失败日志聚合窗口（Spec：每实例每小时 ≤1 条汇总）。
LOG_WINDOW_SECONDS = 3600.0
# 成功轮询/投递刷新 last_ok_at 的最小间隔：轮询秒级执行，每一次都写库会放大写压力。
# QA B2（Issue #6583）：当前 300s 为临时工作值，定案需实测收敛。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批 IM 渠道健康节流新增（channel_health.py），非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：last_ok_at 陈旧窗口=值本身（300s 内可用性判定不刷新）
#   4. 回退路径：env LAST_OK_REFRESH_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要轮询频率与可用性判定延迟容忍度实测来收敛
#      （间隔过大可用性陈旧，过小写库压力放大）>
LAST_OK_REFRESH_SECONDS = 300.0  # <undecided: pending-values>
# 多主控下 peer 暂停态的刷新周期（PR #1983 审查 Required）：「全实例 1h 内均暂停」
# 判定按该 TTL 重读 store——长跑进程的内存快照只到启动那一刻，跨主控 peer 之后
# 写入的暂停行看不到会漏告警。单实例阈值仍走内存（本进程写侧，真源）。
PEER_STATE_REFRESH_SECONDS = 30.0

RECOVER_ACTIONS = ("relogin", "clear_pause", "retry_now")

_TIME_FMT = "%Y-%m-%d %H:%M:%S"


def _iso(ts: float) -> str:
    try:
        value = float(ts or 0.0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return time.strftime(_TIME_FMT, time.gmtime(value))


@dataclass
class ChannelHealthState:

    installation_id: str = ""
    channel_type: str = ""
    instance_id: str = ""
    owner_id: str = ""
    paused: bool = False
    last_pause_at: float = 0.0
    next_retry_at: float = 0.0
    pause_count: int = 0
    consecutive_pauses: int = 0
    last_pause_reason: str = ""
    last_resume_at: float = 0.0
    last_ok_at: float = 0.0
    alert_state: str = ""
    alerted_at: float = 0.0
    alert_reason: str = ""
    degraded_count: int = 0
    last_degraded_at: float = 0.0
    last_degraded_to: str = ""
    last_degraded_ok: bool = False
    last_recover_action: str = ""
    last_recover_at: float = 0.0
    updated_at: float = 0.0
    extra: dict = field(default_factory=dict)

    def to_dict(self, now: Optional[float] = None) -> dict:
        now = float(now if now is not None else time.time())
        stale = bool(self.paused and self.last_pause_at
                     and now - self.last_pause_at > PAUSE_STATE_TTL_SECONDS)
        # 可用性以最近一次成功为准，不再由「暂停态是否过期」反推：
        # stale 只表示没有新写入，渠道仍可能不可用。
        available = bool(not self.paused and self.last_ok_at
                         and now - self.last_ok_at <= PAUSE_ALERT_WINDOW_SECONDS)
        out = {
            "installation_id": self.installation_id,
            "channel_type": self.channel_type,
            "instance_id": self.instance_id,
            "owner_id": self.owner_id,
            "paused": bool(self.paused),
            "stale": stale,
            "available": available,
            "last_pause_at": _iso(self.last_pause_at),
            "last_pause_at_ts": float(self.last_pause_at or 0.0),
            "next_retry_at": _iso(self.next_retry_at),
            "next_retry_at_ts": float(self.next_retry_at or 0.0),
            "pause_count": int(self.pause_count or 0),
            "consecutive_pauses": int(self.consecutive_pauses or 0),
            "last_pause_reason": self.last_pause_reason,
            "last_resume_at": _iso(self.last_resume_at),
            "last_ok_at": _iso(self.last_ok_at),
            "last_ok_at_ts": float(self.last_ok_at or 0.0),
            "alert_state": self.alert_state,
            "alerted_at": _iso(self.alerted_at),
            "alert_reason": self.alert_reason,
            "degraded_count": int(self.degraded_count or 0),
            "last_degraded_at": _iso(self.last_degraded_at),
            "last_degraded_to": self.last_degraded_to,
            "last_degraded_ok": bool(self.last_degraded_ok),
            "last_recover_action": self.last_recover_action,
            "last_recover_at": _iso(self.last_recover_at),
            "updated_at": _iso(self.updated_at),
        }
        if self.extra:
            out["extra"] = dict(self.extra)
        return out



_COLUMNS = (
    "installation_id", "channel_type", "instance_id", "owner_id", "paused",
    "last_pause_at", "next_retry_at", "pause_count", "consecutive_pauses",
    "last_pause_reason", "last_resume_at", "last_ok_at", "alert_state", "alerted_at",
    "alert_reason", "degraded_count", "last_degraded_at", "last_degraded_to",
    "last_degraded_ok", "last_recover_action", "last_recover_at", "updated_at",
)

_INSERT = (
    "INSERT INTO " + TABLE + " (" + ", ".join(_COLUMNS) + ") VALUES ("
    + ", ".join(["?"] * len(_COLUMNS)) + ")"
    " ON CONFLICT(installation_id) DO UPDATE SET "
    + ", ".join(
        col + "=" + (
            # 已被某实例认领的 firing 是跨实例共享的强状态：仍在暂停的实例回写认领前的
            # 旧快照（pending/空态）不得把它降级，否则窗口内会被再次认领。恢复（paused=0）
            # 或写入 firing 本身不受此保护，正常 resolved 转换照常落库。
            "CASE WHEN " + TABLE + ".alert_state='firing' AND excluded.paused=1"
            " AND excluded.alert_state<>'firing' THEN " + TABLE + ".alert_state"
            " ELSE excluded.alert_state END"
            if col == "alert_state" else
            "CASE WHEN " + TABLE + ".alert_state='firing' AND excluded.paused=1"
            " AND excluded.alerted_at<" + TABLE + ".alerted_at THEN " + TABLE + ".alerted_at"
            " ELSE excluded.alerted_at END"
            if col == "alerted_at" else
            "CASE WHEN " + TABLE + ".alert_state='firing' AND excluded.paused=1"
            " AND excluded.alert_state<>'firing' THEN " + TABLE + ".alert_reason"
            " ELSE excluded.alert_reason END"
            if col == "alert_reason" else
            "excluded." + col
        )
        for col in _COLUMNS if col != "installation_id")
)


def _default_conn_factory() -> Any:
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    return _connect(default_db_path())


class ChannelHealthStore:

    def __init__(self, conn_factory: Optional[Callable[[], Any]] = None,
                 ensure_ddl: bool = True) -> None:
        self._conn_factory = conn_factory or _default_conn_factory
        self._ensure_ddl = bool(ensure_ddl)
        self._ensured = False

    def _conn(self):
        conn = self._conn_factory()
        if self._ensure_ddl and not self._ensured:
            try:
                from src.domains.runtime.schema_ddl import _CHANNEL_HEALTH_DDL
                conn.execute(_CHANNEL_HEALTH_DDL)
                conn.commit()
            except Exception as e:
                log.warning("[im-channel-health] ensure table skipped: %s", e)
            else:
                self._ensured = True
        return conn

    def load(self) -> dict[str, ChannelHealthState]:
        try:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT " + ", ".join(_COLUMNS) + " FROM " + TABLE).fetchall()
            finally:
                try:
                    conn.close()
                except Exception as e:
                    log.debug("[im-channel-health] close skipped: %s", e)
        except Exception as e:
            log.warning("[im-channel-health] load failed: %s", e)
            return {}
        out: dict[str, ChannelHealthState] = {}
        for row in rows or []:
            try:
                state = _row_to_state(row)
            except Exception as e:
                log.warning("[im-channel-health] bad row skipped: %s", e)
                continue
            out[state.installation_id] = state
        return out

    def get(self, installation_id: str) -> Optional[ChannelHealthState]:
        return self.load().get(str(installation_id or ""))

    def upsert(self, state: ChannelHealthState) -> bool:
        try:
            conn = self._conn()
            try:
                conn.execute(_INSERT, tuple(_state_to_row(state)))
                conn.commit()
            finally:
                try:
                    conn.close()
                except Exception as e:
                    log.debug("[im-channel-health] close skipped: %s", e)
            return True
        except Exception as e:
            # 写失败不阻断渠道主链路（暂停/恢复语义在内存里已生效），但必须可见。
            log.warning("[im-channel-health] persist failed inst=%s: %s",
                        state.installation_id, e)
            return False

    def ensure_row(self, installation_id: str, channel_type: str = "",
                   instance_id: str = "", now: float = 0.0) -> bool:
        """确保该安装有状态行；认领式 firing 的条件 UPDATE 需要行已存在。"""
        inst = str(installation_id or "")
        if not inst:
            return False
        try:
            conn = self._conn()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO " + TABLE +
                    " (installation_id, channel_type, instance_id, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (inst, str(channel_type or ""), str(instance_id or ""),
                     float(now or 0.0)))
                conn.commit()
            finally:
                try:
                    conn.close()
                except Exception as e:
                    log.debug("[im-channel-health] close skipped: %s", e)
            return True
        except Exception as e:
            log.warning("[im-channel-health] ensure row failed inst=%s: %s", inst, e)
            return False

    def try_claim_alert(self, installation_id: str, window_seconds: float,
                        now: float) -> bool:
        """条件 UPDATE 认领 firing：rowcount=1 才表示本实例是窗口内唯一产出告警者。

        `alert_state<>'firing'` 覆盖 resolved/pending/空态；`alerted_at` 越过窗口
        后允许再次 firing，持续不可用仍可被感知。多实例并发时数据库行锁保证互斥。
        """
        inst = str(installation_id or "")
        if not inst:
            return False
        try:
            conn = self._conn()
            try:
                cur = conn.execute(
                    "UPDATE " + TABLE + " SET alert_state='firing', alerted_at=? "
                    "WHERE installation_id=? "
                    "AND (alert_state<>'firing' OR alerted_at<=?)",
                    (float(now), inst, float(now) - float(window_seconds)))
                conn.commit()
                claimed = int(cur.rowcount or 0) == 1
            finally:
                try:
                    conn.close()
                except Exception as e:
                    log.debug("[im-channel-health] close skipped: %s", e)
            return claimed
        except Exception as e:
            log.warning("[im-channel-health] claim alert failed inst=%s: %s", inst, e)
            return False


def _state_to_row(state: ChannelHealthState) -> list:
    return [
        state.installation_id, state.channel_type, state.instance_id,
        state.owner_id,
        1 if state.paused else 0,
        float(state.last_pause_at or 0.0), float(state.next_retry_at or 0.0),
        int(state.pause_count or 0), int(state.consecutive_pauses or 0),
        state.last_pause_reason, float(state.last_resume_at or 0.0),
        float(state.last_ok_at or 0.0),
        state.alert_state, float(state.alerted_at or 0.0), state.alert_reason,
        int(state.degraded_count or 0), float(state.last_degraded_at or 0.0),
        state.last_degraded_to, 1 if state.last_degraded_ok else 0,
        state.last_recover_action, float(state.last_recover_at or 0.0),
        float(state.updated_at or 0.0),
    ]


def _row_to_state(row) -> ChannelHealthState:
    data = dict(zip(_COLUMNS, row))
    return ChannelHealthState(
        installation_id=str(data.get("installation_id") or ""),
        channel_type=str(data.get("channel_type") or ""),
        instance_id=str(data.get("instance_id") or ""),
        owner_id=str(data.get("owner_id") or ""),
        paused=bool(int(data.get("paused") or 0)),
        last_pause_at=float(data.get("last_pause_at") or 0.0),
        next_retry_at=float(data.get("next_retry_at") or 0.0),
        pause_count=int(data.get("pause_count") or 0),
        consecutive_pauses=int(data.get("consecutive_pauses") or 0),
        last_pause_reason=str(data.get("last_pause_reason") or ""),
        last_resume_at=float(data.get("last_resume_at") or 0.0),
        last_ok_at=float(data.get("last_ok_at") or 0.0),
        alert_state=str(data.get("alert_state") or ""),
        alerted_at=float(data.get("alerted_at") or 0.0),
        alert_reason=str(data.get("alert_reason") or ""),
        degraded_count=int(data.get("degraded_count") or 0),
        last_degraded_at=float(data.get("last_degraded_at") or 0.0),
        last_degraded_to=str(data.get("last_degraded_to") or ""),
        last_degraded_ok=bool(int(data.get("last_degraded_ok") or 0)),
        last_recover_action=str(data.get("last_recover_action") or ""),
        last_recover_at=float(data.get("last_recover_at") or 0.0),
        updated_at=float(data.get("updated_at") or 0.0),
    )



class HourlyLogAggregator:

    def __init__(self, window_seconds: float = LOG_WINDOW_SECONDS,
                 clock: Callable[[], float] = time.time) -> None:
        self._window = float(window_seconds or LOG_WINDOW_SECONDS)
        self._clock = clock
        self._buckets: dict[tuple[str, str], dict] = {}

    def note(self, instance: str, reason: str, detail: str = "") -> Optional[dict]:
        now = self._clock()
        key = (str(instance or ""), str(reason or ""))
        window = int(now // self._window)
        bucket = self._buckets.get(key)
        if bucket is None:
            self._buckets[key] = {"window": window, "count": 1, "first_at": now,
                                  "last_at": now, "detail": str(detail or "")[:200]}
            return None
        if bucket["window"] != window:
            summary = self._summary(key, bucket)
            self._buckets[key] = {"window": window, "count": 1, "first_at": now,
                                  "last_at": now, "detail": str(detail or "")[:200]}
            return summary
        bucket["count"] += 1
        bucket["last_at"] = now
        if not bucket["detail"] and detail:
            bucket["detail"] = str(detail)[:200]
        return None

    def pending(self, instance: str, reason: str) -> int:
        bucket = self._buckets.get((str(instance or ""), str(reason or "")))
        return int(bucket["count"]) if bucket else 0

    def flush(self) -> list[dict]:
        out = []
        for key, bucket in list(self._buckets.items()):
            if bucket["count"] >= 1:
                out.append(self._summary(key, bucket))
            self._buckets.pop(key, None)
        return out

    def _summary(self, key: tuple[str, str], bucket: dict) -> dict:
        window_start = float(bucket["window"]) * self._window
        return {
            "instance": key[0],
            "reason": key[1],
            "count": int(bucket["count"]),
            "window_start": _iso(window_start),
            "window_start_ts": window_start,
            "first_at": _iso(bucket["first_at"]),
            "last_at": _iso(bucket["last_at"]),
            "detail": bucket.get("detail", ""),
        }


def log_summary(prefix: str, summary: dict) -> None:
    log.warning(
        "%s failures aggregated for channel state: inst=%s reason=%s count=%d "
        "window_start=%s last_at=%s sample=%s",
        prefix, summary.get("instance", ""), summary.get("reason", ""),
        int(summary.get("count") or 0), summary.get("window_start", ""),
        summary.get("last_at", ""), summary.get("detail", ""))



class ChannelHealthTracker:

    def __init__(self, *, store: Optional[ChannelHealthStore] = None,
                 metrics: Any = None, instance_id: str = "",
                 clock: Callable[[], float] = time.time,
                 alert_sink: Optional[Callable[[dict, str], None]] = None,
                 installations_provider: Optional[Callable[[], list]] = None) -> None:
        self._store = store
        self._metrics = metrics
        self._instance_id = str(instance_id or "")
        self._clock = clock
        self._alert_sink = alert_sink
        self._installations_provider = installations_provider
        self._states: dict[str, ChannelHealthState] = {}
        self._loaded = False
        # 本进程写过的安装（写侧真源，peer 刷新不覆盖）；上次 peer 重读 store 的时刻
        self._local_ids: set[str] = set()
        self._peer_refreshed_at = float("-inf")


    def _load(self) -> None:
        if self._loaded or self._store is None:
            self._loaded = True
            return
        try:
            self._states = self._store.load()
        except Exception as e:
            log.warning("[im-channel-health] state load failed: %s", e)
            self._states = {}
        self._loaded = True

    def _state(self, installation_id: str, channel_type: str = "") -> ChannelHealthState:
        self._load()
        key = str(installation_id or "")
        state = self._states.get(key)
        if state is None:
            state = ChannelHealthState(installation_id=key, channel_type=channel_type,
                                       instance_id=self._instance_id)
            self._states[key] = state
        elif channel_type and not state.channel_type:
            state.channel_type = channel_type
        return state

    def state(self, installation_id: str, channel_type: str = "") -> dict:
        now = self._clock()
        return self._state(installation_id, channel_type).to_dict(now)

    def snapshot(self) -> list[dict]:
        self._load()
        now = self._clock()
        rows = [s.to_dict(now) for s in self._states.values() if s.installation_id]
        rows.sort(key=lambda r: r.get("last_pause_at_ts") or 0.0, reverse=True)
        return rows

    def is_paused(self, installation_id: str, now: Optional[float] = None) -> bool:
        key = str(installation_id or "")
        if not key:
            return False
        # 过期（stale）不等于可用：暂停态在无新写入时仍保持暂停，是否恢复由成功路径
        # 记录 last_ok_at 并调用 record_resume 决定。
        return bool(self._state(key).paused)

    def paused_ids(self, now: Optional[float] = None) -> set[str]:
        self._load()
        now = float(now if now is not None else self._clock())
        return {inst for inst in list(self._states) if self.is_paused(inst, now)}


    def record_pause(self, installation_id: str, channel_type: str = "",
                     reason: str = "", next_retry_at: Optional[float] = None) -> dict:
        now = self._clock()
        state = self._state(installation_id, channel_type)
        # 登记在 `_should_alert`（内部可能 `_refresh_peers`）之前：否则首次暂停时本安装
        # 还没进 `_local_ids`，peer 重读会用 store 旧行新建的对象替换掉本次正在修改的
        # 状态对象 → 库 paused=1 而内存 paused=0（PR #1983 R2 复审 Critical）。
        self._mark_local(state.installation_id)
        repeat = bool(state.last_pause_at
                      and now - state.last_pause_at <= PAUSE_REPEAT_WINDOW_SECONDS)
        state.consecutive_pauses = (state.consecutive_pauses + 1) if repeat else 1
        state.paused = True
        state.last_pause_at = now
        state.next_retry_at = float(next_retry_at if next_retry_at is not None
                                    else now)
        state.pause_count += 1
        state.last_pause_reason = str(reason or "")[:200]
        state.instance_id = self._instance_id or state.instance_id
        state.updated_at = now
        if not state.owner_id:
            state.owner_id = self._lookup_owner(state.installation_id)

        alert, alert_reason = self._should_alert(state, channel_type, now)
        if alert and self._store is not None:
            # 先确保状态行存在（认领靠条件 UPDATE 命中已有行），再向 DB 认领 firing：
            # 多 worker 实例并发写同一安装时，只有 rowcount=1 的那次产出告警。
            row_ready = self._store.ensure_row(
                state.installation_id, state.channel_type or channel_type,
                self._instance_id or state.instance_id, now)
            if row_ready and self._store.try_claim_alert(
                    state.installation_id, PAUSE_ALERT_WINDOW_SECONDS, now):
                self._emit_alert(state, channel_type, alert_reason, now)
            elif row_ready:
                self._adopt_alert(state, alert_reason)
                log.info(
                    "[im-channel-health] alert=%s suppressed inst=%s type=%s "
                    "instance=%s reason=%s alerted_at=%s —— 同安装在告警窗口内已 firing，"
                    "本实例不重复告警",
                    ALERT_RULE, state.installation_id,
                    state.channel_type or channel_type, state.instance_id,
                    alert_reason, _iso(state.alerted_at))
            else:
                # 状态行不可用（库故障）：降级为进程内判定，宁可重复也不静默丢告警。
                self._emit_alert(state, channel_type, alert_reason, now)
        elif alert:
            self._emit_alert(state, channel_type, alert_reason, now)
        else:
            self._settle_pending(state)
            log.warning(
                "[im-channel-health] channel paused inst=%s type=%s instance=%s "
                "reason=%s consecutive=%d next_retry_at=%s alert=pending",
                state.installation_id, state.channel_type or channel_type,
                state.instance_id, state.last_pause_reason,
                state.consecutive_pauses, _iso(state.next_retry_at))

        self._count_paused(state.installation_id)
        self._persist(state)
        return state.to_dict(now)

    def _emit_alert(self, state: ChannelHealthState, channel_type: str,
                    alert_reason: str, now: float) -> None:
        state.alert_state = "firing"
        state.alerted_at = now
        state.alert_reason = alert_reason
        log.error(
            "[im-channel-health] alert=%s inst=%s type=%s instance=%s reason=%s "
            "consecutive=%d next_retry_at=%s —— 微信渠道不可用（会话失效 ret=-14），"
            "需归属人重新扫码绑定；通知已按渠道健康降级",
            ALERT_RULE, state.installation_id, state.channel_type or channel_type,
            state.instance_id, alert_reason, state.consecutive_pauses,
            _iso(state.next_retry_at))
        self._count_alert()
        if self._alert_sink is not None:
            try:
                self._alert_sink(state.to_dict(now), alert_reason)
            except Exception as e:
                log.warning("[im-channel-health] alert sink failed: %s", e)

    def _adopt_alert(self, state: ChannelHealthState, fallback_reason: str) -> None:
        """认领失败：不产出告警，但把库里 firing 的告警时间/归属人带回本地状态。"""
        peer = None
        if self._store is not None:
            try:
                peer = self._store.get(state.installation_id)
            except Exception as e:
                log.warning("[im-channel-health] alert owner read failed: %s", e)
        state.alert_state = "firing"
        if peer is not None and peer.alert_state == "firing":
            state.alerted_at = float(peer.alerted_at or 0.0)
            state.alert_reason = peer.alert_reason or fallback_reason
            if peer.owner_id and not state.owner_id:
                state.owner_id = peer.owner_id
        else:
            state.alert_reason = state.alert_reason or fallback_reason

    def _settle_pending(self, state: ChannelHealthState) -> None:
        """未达告警阈值：保留库里其它实例的 firing，避免本实例 pending 覆盖掉告警。"""
        peer = None
        if self._store is not None:
            try:
                peer = self._store.get(state.installation_id)
            except Exception as e:
                log.warning("[im-channel-health] peer alert read failed: %s", e)
        if peer is not None and peer.alert_state == "firing":
            state.alert_state = "firing"
            state.alerted_at = float(peer.alerted_at or 0.0)
            state.alert_reason = peer.alert_reason
        else:
            state.alert_state = "pending"

    def record_resume(self, installation_id: str, channel_type: str = "") -> Optional[dict]:
        state = self._state(installation_id, channel_type)
        now = self._clock()
        if not state.paused:
            # 成功轮询同样刷新可用性真源 last_ok_at；按刷新周期节流，避免每次轮询写库。
            if state.last_ok_at and now - state.last_ok_at < LAST_OK_REFRESH_SECONDS:
                return None
            state.last_ok_at = now
            state.updated_at = now
            self._persist(state)
            return None
        paused_for = max(0.0, now - state.last_pause_at) if state.last_pause_at else 0.0
        state.paused = False
        state.last_resume_at = now
        state.last_ok_at = now
        if state.alert_state in ("firing", "pending"):
            state.alert_state = "resolved"
            log.info("[im-channel-health] alert=%s resolved inst=%s type=%s "
                     "paused_for=%.0fs", ALERT_RULE, state.installation_id,
                     state.channel_type or channel_type, paused_for)
        state.updated_at = now
        self._persist(state)
        return state.to_dict(now)

    def record_ok(self, installation_id: str, channel_type: str = "") -> Optional[dict]:
        """成功投递/轮询登记 last_ok_at（节流）；可用性由此派生。"""
        state = self._state(installation_id, channel_type)
        now = self._clock()
        if state.last_ok_at and now - state.last_ok_at < LAST_OK_REFRESH_SECONDS:
            return None
        state.last_ok_at = now
        state.updated_at = now
        self._persist(state)
        return state.to_dict(now)

    def clear_pause(self, installation_id: str, channel_type: str = "") -> dict:
        now = self._clock()
        state = self._state(installation_id, channel_type)
        state.paused = False
        state.consecutive_pauses = 0
        state.alert_state = "resolved" if state.alert_state else state.alert_state
        state.next_retry_at = 0.0
        state.last_recover_action = "clear_pause"
        state.last_recover_at = now
        state.updated_at = now
        self._persist(state)
        log.info("[im-channel-health] pause cleared by operator inst=%s type=%s",
                 state.installation_id, state.channel_type or channel_type)
        return state.to_dict(now)

    def mark_recover(self, installation_id: str, action: str,
                     channel_type: str = "") -> dict:
        now = self._clock()
        state = self._state(installation_id, channel_type)
        state.next_retry_at = now
        state.last_recover_action = str(action or "")
        state.last_recover_at = now
        state.updated_at = now
        self._persist(state)
        log.info("[im-channel-health] recover requested inst=%s type=%s action=%s",
                 state.installation_id, state.channel_type or channel_type, action)
        return state.to_dict(now)

    def record_degraded_delivery(self, installation_id: str, channel_type: str,
                                 to: str = "", ok: bool = False) -> dict:
        now = self._clock()
        state = self._state(installation_id, channel_type)
        state.degraded_count += 1
        state.last_degraded_at = now
        state.last_degraded_to = str(to or "")
        state.last_degraded_ok = bool(ok)
        state.updated_at = now
        self._persist(state)
        log.info("[im-channel-health] notify degraded inst=%s from=%s to=%s ok=%s",
                 state.installation_id, state.channel_type or channel_type,
                 state.last_degraded_to or "<none>", state.last_degraded_ok)
        return state.to_dict(now)


    def _mark_local(self, installation_id: str) -> None:
        key = str(installation_id or "")
        if key:
            self._local_ids.add(key)

    def _refresh_peers(self, now: float, keep: str = "") -> None:
        if self._store is None:
            return
        if now - self._peer_refreshed_at <= PEER_STATE_REFRESH_SECONDS:
            return
        self._peer_refreshed_at = now
        try:
            peers = self._store.load()
        except Exception as e:
            log.warning("[im-channel-health] peer state refresh failed: %s", e)
            return
        keep = str(keep or "")
        for inst, peer in peers.items():
            if inst in self._local_ids or inst == keep:
                continue
            self._states[inst] = peer

    def _should_alert(self, state: ChannelHealthState, channel_type: str,
                      now: float) -> tuple[bool, str]:
        if state.consecutive_pauses >= PAUSE_ALERT_CONSECUTIVE:
            return True, (f"consecutive_pauses={state.consecutive_pauses} "
                          f"within={int(PAUSE_REPEAT_WINDOW_SECONDS)}s")
        # peer 状态短 TTL 重读（多主控漏告警修复）；跳过本次正在写入的安装
        self._refresh_peers(now, keep=state.installation_id)
        population = self._population(channel_type)
        if len(population) >= 2:
            recent = 0
            for inst in population:
                peer = self._states.get(inst)
                if peer is None or not peer.paused:
                    continue
                if now - float(peer.last_pause_at or 0.0) <= PAUSE_ALERT_WINDOW_SECONDS:
                    recent += 1
            if recent >= len(population):
                return True, (f"all_instances_paused={recent}/{len(population)} "
                              f"within={int(PAUSE_ALERT_WINDOW_SECONDS)}s")
        return False, ""

    def _lookup_owner(self, installation_id: str) -> str:
        """从安装快照取归属人，供 firing 闭环通知与看板展示。"""
        if self._installations_provider is None:
            return ""
        inst = str(installation_id or "")
        try:
            rows = self._installations_provider() or []
        except Exception as e:
            log.warning("[im-channel-health] owner lookup failed inst=%s: %s", inst, e)
            return ""
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("installation_id") or row.get("id") or "") != inst:
                continue
            return str(row.get("owner_user_id") or row.get("owner_id") or "")
        return ""

    def _population(self, channel_type: str) -> list[str]:
        if self._installations_provider is None:
            return []
        kind = str(channel_type or "").strip().lower()
        try:
            rows = self._installations_provider() or []
        except Exception as e:
            log.warning("[im-channel-health] installations provider failed: %s", e)
            return []
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            inst = str(row.get("installation_id") or row.get("id") or "")
            if not inst:
                continue
            if kind and str(row.get("channel_type") or kind).strip().lower() != kind:
                continue
            if str(row.get("status") or "active").lower() != "active":
                continue
            out.append(inst)
        return out

    def _count_paused(self, installation_id: str) -> None:
        fn = getattr(self._metrics, "record_channel_paused", None)
        if fn is None:
            return
        try:
            fn(installation_id)
        except Exception as e:
            log.debug("[im-channel-health] metrics record skipped: %s", e)

    def _count_alert(self) -> None:
        fn = getattr(self._metrics, "record_channel_alert", None)
        if fn is None:
            return
        try:
            fn(ALERT_RULE)
        except Exception as e:
            log.debug("[im-channel-health] metrics alert skipped: %s", e)

    def _persist(self, state: ChannelHealthState) -> None:
        if self._store is None:
            return
        # 写过的安装登记为「本进程写侧」：peer 刷新（_refresh_peers）不覆盖其内存态
        self._local_ids.add(state.installation_id)
        try:
            self._store.upsert(state)
        except Exception as e:
            log.warning("[im-channel-health] persist error inst=%s: %s",
                        state.installation_id, e)



_STORE: Optional[ChannelHealthStore] = None


def default_store() -> ChannelHealthStore:
    global _STORE
    if _STORE is None:
        _STORE = ChannelHealthStore(ensure_ddl=False)
    return _STORE


def _reset_for_tests() -> None:
    global _STORE
    _STORE = None


def health_rows() -> list[dict]:
    try:
        states = default_store().load()
    except Exception as e:
        log.warning("[im-channel-health] health_rows failed: %s", e)
        return []
    now = time.time()
    rows = [s.to_dict(now) for s in states.values() if s.installation_id]
    rows.sort(key=lambda r: r.get("last_pause_at_ts") or 0.0, reverse=True)
    return rows


def recent_successful_channels(user_id: Any, limit: int = 200) -> list[str]:
    try:
        from src.domains.runtime.im.outbox import recent_sent_channels
        return recent_sent_channels(user_id, limit=limit)
    except Exception as e:
        log.debug("[im-channel-health] recent channels read skipped: %s", e)
        return []


def _wake_pending_rows(installation_id: str) -> None:
    try:
        from src.domains.runtime.im.outbox import wake_pending_rows
        wake_pending_rows(installation_id)
    except Exception as e:
        log.debug("[im-channel-health] outbox wake skipped inst=%s: %s", installation_id, e)


def recover_channel(installation_id: str, action: str,
                    engine: Any = None, tracker: Optional[ChannelHealthTracker] = None) -> dict:
    inst = str(installation_id or "")
    act = str(action or "").strip().lower()
    if act not in RECOVER_ACTIONS:
        raise ValueError(f"unknown recover action: {action}")
    if tracker is None and engine is not None:
        tracker = getattr(engine, "health_tracker", None)
    if tracker is None:
        return {"ok": False, "reason": "engine_unavailable", "action": act,
                "installation_id": inst}
    if act == "clear_pause":
        state = tracker.clear_pause(inst)
        _wake_pending_rows(inst)
        return {"ok": True, "action": act, "installation_id": inst, "reason": "",
                "health": state}

    supervisor = getattr(engine, "supervisor", None) if engine is not None else None
    channel = None
    if supervisor is not None:
        getter = getattr(supervisor, "channel_for", None)
        if getter is not None:
            try:
                channel = getter(inst)
            except Exception as e:
                log.warning("[im-channel-health] channel lookup failed inst=%s: %s", inst, e)
    woken = False
    if channel is not None:
        request = getattr(channel, "request_retry", None)
        if request is not None:
            try:
                woken = bool(request())
            except Exception as e:
                log.warning("[im-channel-health] request_retry failed inst=%s: %s", inst, e)
    if not woken:
        # 本进程没有这条安装的连接循环在跑（典型：该安装租约在别的主控）→
        # 不改状态，明确报 channel_not_running（管理台可重试/换机执行）。
        return {"ok": False, "action": act, "installation_id": inst,
                "reason": "channel_not_running"}
    state = tracker.mark_recover(inst, act)
    _wake_pending_rows(inst)
    if act == "relogin" and supervisor is not None:
        kick = getattr(supervisor, "kick", None)
        if kick is not None:
            try:
                kick()
            except Exception as e:
                log.warning("[im-channel-health] supervisor kick failed: %s", e)
    return {"ok": woken, "action": act, "installation_id": inst,
            "reason": "" if woken else "channel_not_running", "health": state}


__all__ = [
    "TABLE", "ALERT_RULE", "PAUSE_ALERT_CONSECUTIVE", "PAUSE_REPEAT_WINDOW_SECONDS",
    "PAUSE_ALERT_WINDOW_SECONDS", "PAUSE_STATE_TTL_SECONDS", "LOG_WINDOW_SECONDS",
    "PEER_STATE_REFRESH_SECONDS", "LAST_OK_REFRESH_SECONDS",
    "RECOVER_ACTIONS", "ChannelHealthState", "ChannelHealthStore",
    "ChannelHealthTracker", "HourlyLogAggregator", "log_summary",
    "default_store", "health_rows", "recover_channel", "recent_successful_channels",
]