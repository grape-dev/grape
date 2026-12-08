"""IM 通知 outbox（Issue #2261 B1）—— 跨进程/跨主控投递的落库与消费。

背景：`schedule_notify` 是 fire-and-forget —— 通知由「处理请求的那个进程」发出：
  - B/C 进程（event/worker）没有引擎 → 恒 engine_down；
  - 多主控下租约分散（每个安装一个 lease_owner），非租约持有者的那台发不出去；
  - 失败不重试、不落库，错过即永久丢失。

本模块做的事：
  1. **入队**（enqueue）：notify_user 解析目标后逐渠道写入 `grape_t_channel_outbound_card`
     （复用既有表，004 迁移补列）。`out_track_id = sha1(uid|kind|repo|issue|channel|inst)[:40]`
     主键天然幂等 —— 同一事件在 A/B/C 三进程并发触发只产生 1 行。
  2. **消费**（OutboxConsumer）：A 进程（与单进程入口）lifespan 各起一份协程，1s 轮询：
     只处理 `lease_owner == self.instance_id` 的行（读 grape_t_channel_lease，**只读**——
     租约获取/续期语义归 #869，本模块不改 bot_lease.py），复用 notify._deliver() 投递。
     投递前置 `pending → sending`（claim_for_sending 原子认领）：行在发送期间持有唯一
     投递权，与 notify_user 内联投递互斥（QA #1314 M1：双发送竞态根除）。
  3. **重试**：失败 attempt_count+1，按 1/2/4/8s 四档退避写 next_retry_at
     （1 首发 + 4 次退避重试 = 5 次尝试，第 5 次失败终态）；
     attempt_count>=5 或超过 expires_at（入队 +10min）置 failed/expired，不再无限重试。
  4. **可观测**（counts/recent_undelivered/list_rows）：供 /api/im/status、/api/im/outbound。

时间口径：与 bot_lease 一致 —— 列里存 Python UTC 字符串（"%Y-%m-%d %H:%M:%S"），
不用 SQL NOW()（MySQL 服务器本地时间 CST 与 UTC 差 8h 会让 TTL 判断错位）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from src.kernel.issue_ident import native_issue_number  # Issue #3055
from typing import Any, Optional

log = logging.getLogger(__name__)

# 渠道租约表（grape_t_channel_lease）归 mgmt：归属判定的两条只读语句在该域 public，
# 本模块只传「自己这条连接」当执行上下文（单库/测试拓扑复用，自有 DSN 由该域接管）。
from src.domains.mgmt import public as _mgmt_public
from src.kernel.user_ids import norm_uid

_TABLE = "grape_t_channel_outbound_card"

POLL_INTERVAL = 1.0          # 消费者轮询周期（秒）—— ≤30s 送达验收留足余量
BATCH_LIMIT = 50             # 单批最多处理行数
MAX_ATTEMPTS = 5             # 超过即 failed（1 首发 + 4 退避重试）
RETRY_BACKOFF = (1, 2, 4, 8)      # 秒；第 n 次失败后取 RETRY_BACKOFF[n-1]（截断）
CONSUMER_BACKOFF_STEPS = (1, 2, 4)  # 消费者连续失败退避倍数（封顶 4x，Issue #3588）
TTL_SECONDS = 600            # 入队 +10min 过期（expires_at）

# 保留期（20261113 性能整改）：sent/failed/expired 超过 N 天物理删除，防止表无限增长。
# 0 = 不清理（仅排障期临时关）。逐轮最多删 PURGE_LIMIT 行，避免长事务。
RETENTION_DAYS = int(os.environ.get("GRAPE_IM_OUTBOX_RETENTION_DAYS", "7") or 7)
PURGE_LIMIT = 500
PURGE_EVERY_ROUNDS = 60      # 每 60 轮（≈1 分钟）清一次，不给 1s 轮询加固定开销

# 渠道暂停（Issue #3799）行回 pending 的最小退避：暂停期不投递，但行必须离开
# 「每秒可认领」状态，否则 1s 轮询每轮认领+释放同一行（PR #1983 R2 复审 Required）。
PAUSED_RETRY_SECONDS = 60.0
# 暂停期「N delivery(ies) deferred」INFO 的最小输出间隔（按窗口/状态变化打一次）。
PAUSED_LOG_INTERVAL = 60.0

_TRACK_ID_LEN = 40           # out_track_id 截断长度（sha1 前 40 位）
_ERROR_LEN = 500             # last_error 落库截断长度
_REASON_LEN = 200            # 异常 reason 截断长度


def new_expiry(seconds: float = TTL_SECONDS) -> str:
    """公开口径：N 秒后的 UTC 过期时间串（入队方/测试统一使用，不碰私有 _future_str）。"""
    return _future_str(seconds)


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _future_str(seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + seconds))


def _parse_ts(value: str) -> float:
    """'YYYY-MM-DD HH:MM:SS'（UTC）→ epoch 秒；空/坏值 → 0（视为已过期由调用方处理）。"""
    from datetime import datetime, timezone
    try:
        return datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def out_track_id(user_id: int | str, kind: str, repo_key: str, issue_number: int,
                 channel_type: str, installation_id: str, event_key: str = "") -> str:
    """跨进程幂等单号：sha1(uid|kind|repo|issue|channel|inst[|event])[:40]。

    UID 归一走 ``norm_uid``：纯数字仍以 int 参与 sha1（既有单号不漂移），D105 后的
    UUID 账号原样字符串参与（Issue #3510：旧实现对 UUID ``int()`` 抛 ValueError 导致
    静默丢通知）。

    event_key 为空 = 旧口径（同一 (user,kind,repo,issue,channel,inst) 永远同一行，用于
    「同一事件多进程并发只发一次」）。当上一次触达已落终态（sent/failed/expired）时，
    调用方传事件桶（`_event_bucket()`）派生**新单号**，避免同 Issue 同 kind 的后续通知
    被历史行静默吞掉（架构守护 Critical-2）。
    """
    import hashlib
    uid = norm_uid(user_id or 0)
    raw = f"{uid}|{kind or ''}|{repo_key or ''}|{native_issue_number(issue_number or 0)}" \
          f"|{channel_type or ''}|{installation_id or ''}"
    if event_key:
        raw += f"|{event_key}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_TRACK_ID_LEN]


class _SharedConn:
    """共享域连接的薄包装：委托 execute/commit，close() 为 no-op。

    `db_registry.domain_db` 返回的是按线程缓存的域连接，由 registry 统一管理生命周期；
    outbox 的调用点习惯 `conn = _conn() ... finally: conn.close()`，包装后关闭动作变成
    空操作，避免把共享连接关掉。
    """

    def __init__(self, conn):
        self._c = conn

    def execute(self, *args, **kwargs) -> Any:
        # 三库拓扑下 domain_db 返回的是 DBAPI 连接（如 _CompatConn / pymysql.Connection，
        # 只有 cursor().execute，没有 .execute），直接委托会让 outbox 消费循环每轮抛
        # AttributeError（'Connection' object has no attribute 'execute'），
        # 每秒一条 warning 且投递全停。此处按 cursor 兜底，sqlite/兼容连接保持原路。
        ex = getattr(self._c, "execute", None)
        if callable(ex):
            return ex(*args, **kwargs)
        cur = self._c.cursor()
        cur.execute(*args, **kwargs)
        return cur

    def commit(self):
        return self._c.commit()

    def rollback(self):
        return self._c.rollback()

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


def _conn():
    """outbox 表（归 mgmt）的**唯一**连接入口：三库拓扑下读写/状态机一律走归属库。

    表归属见 configs/table_ownership.json。dev/prod 三库拓扑下 worker 进程默认库是
    runtime：只用进程连接会让「写 mgmt、读/认领 runtime」分叉——行写进去无人认领，
    状态流转又打在另一份库上（架构守护 A11）。因此整表（enqueue/claim/mark_*/get_row/
    counts）统一经 `domain_db("mgmt")` 取归属连接；单库/共库拓扑（含测试进程内库）
    `domain_route` 返回 process，直接用进程连接，零回归。
    """
    try:
        from src.kernel.db_registry import domain_db, domain_route

        if domain_route("mgmt") == "owner":
            shared = domain_db("mgmt")
            if shared is not None:
                return _SharedConn(shared)
    except Exception as e:  # noqa: BLE001 - 归属库不可用时退回进程库，绝不阻断投递
        log.warning(f"[outbox] mgmt owner conn unavailable, fallback to process db: {e}")
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    return _connect(default_db_path())


# ---------------------------------------------------------------- 仓储（同步，供线程内调用）

def enqueue(*, out_track_id: str, installation_id: str, channel_type: str,
            channel_chat_id: str, payload: dict, expires_at: str,
            status: str = "pending", last_error: str = "",
            replace: bool = False, chat_type: str = "p2p") -> bool:
    """写入一行 outbox（默认 INSERT OR IGNORE：同单号已存在 → 不动它，返回 False）。

    payload：kind/text/repo_key/issue_number/conv_id/user_id 等投递所需的全部字段。
    no_binding 场景直接传 status='failed', last_error='no_binding'（一步落终态，
    消除「入队 pending → 再置 failed」两步写之间的崩溃窗口）。
    replace=True（notify-test 自检杠杆）：INSERT OR REPLACE，重复点击允许重发
    （dedupe=False 时使用；正常业务路径恒为 INSERT OR IGNORE 防重复投递）。
    """
    now = _now_str()
    verb = "INSERT OR REPLACE INTO" if replace else "INSERT OR IGNORE INTO"
    # 连接统一由 _conn() 解析（表归 mgmt：三库拓扑走归属库，单库/测试走进程库）
    conn = _conn()
    try:
        cur = conn.execute(
            f"{verb} {_TABLE} "
            "(out_track_id, installation_id, channel_type, channel_chat_id, chat_type, "
            " payload, status, attempt_count, next_retry_at, expires_at, last_error, "
            " created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,0,?,?,?,?,?)",
            (out_track_id, installation_id, channel_type, channel_chat_id or "", chat_type or "p2p",
             json.dumps(payload or {}, ensure_ascii=False), status,
             now, expires_at, last_error, now, now),
        )
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()


def _row_to_dict(row) -> dict:
    return {
        "out_track_id": str(row[0] or ""),
        "installation_id": str(row[1] or ""),
        "channel_type": str(row[2] or ""),
        "channel_chat_id": str(row[3] or ""),
        "status": str(row[4] or ""),
        "attempt_count": int(row[5] or 0),
        "next_retry_at": str(row[6] or ""),
        "expires_at": str(row[7] or ""),
        "last_error": str(row[8] or ""),
        "payload": json.loads(row[9] or "{}") if row[9] else {},
        "updated_at": str(row[10] or ""),
        "created_at": str(row[11] or ""),
    }


_COLS = ("out_track_id, installation_id, channel_type, channel_chat_id, status, "
         "attempt_count, next_retry_at, expires_at, last_error, payload, "
         "updated_at, created_at")


def lease_owner_of(installation_id: str, channel_type: str = "") -> str:
    """该安装当前租约的 owner（grape_t_channel_lease 归 mgmt，只读）。空 = 无租约。"""
    key = f"{channel_type}:{installation_id}" if channel_type else installation_id
    try:
        conn = _conn()
        try:
            return _mgmt_public.lease_owner_by_key(key, cursor=conn.cursor())
        finally:
            conn.close()
    except Exception as e:
        log.warning("[outbox] lease owner read failed inst=%s: %s", installation_id, e)
        return ""


def claim_for_sending(out_track_id: str) -> bool:
    """原子认领一行（pending → sending）：发送期间的行级互斥（QA #1314 M1）。

    rowcount>0 = 认领成功，本实例获得该行的唯一投递权；
    失败 = 已被内联投递/其他轮次认领（sending）或已终态——调用方不得再投。
    """
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='sending', updated_at=? "
            f"WHERE out_track_id=? AND status='pending'",
            (_now_str(), out_track_id))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()


def owned_installations(instance_id: str) -> list[tuple]:
    """本实例当前持有租约的 (installation_id, channel_type) 列表（只读 lease 表，归 mgmt）。

    用于把归属过滤**下推到取批 SQL**：否则全局 `ORDER BY created_at LIMIT 50` 先截断、
    再在 Python 里按 owner 过滤，别的安装积压 ≥50 行时本实例永远取不到自己的行
    （架构守护 Critical-1：多主控投递饥饿）。
    """
    if not instance_id:
        return []
    conn = _conn()
    try:
        rows = _mgmt_public.lease_owned_installations_by_owner(instance_id,
                                                              cursor=conn.cursor())
    except Exception as e:
        log.warning("[outbox] list owned installations failed: %s", e)
        return []
    finally:
        conn.close()
    return [(str(r[0]), str(r[1] or "")) for r in rows or []]


def claim_batch(instance_id: str, *, now: Optional[str] = None, limit: int = BATCH_LIMIT) -> list[dict]:
    """取本实例可消费的一批行（status='pending' AND 到期 AND 未过期 AND 本实例持租约）。

    归属判定：行的 (installation_id, channel_type) 对应租约 owner == instance_id。
    无租约的行**跳过**（租约可能在别的实例手里；本实例不抢——防重复发送）。

    20261113 修（架构守护 Critical-1）：归属过滤先下推到取批 SQL（`owned_installations`
    → `(installation_id, channel_type) IN (...)`），取不到也只会是本实例自己没有待投行，
    不会被别的安装积压饿死；仍保留逐行 owner 复核，防取批后租约转手的竞态。

    20261113 性能整改：整批共用一条连接、一次 commit（原先逐行开连接+commit）。
    原子性不变：仍是逐行 `UPDATE ... WHERE status='pending'`，以 rowcount 判定认领成功。
    """
    now = now or _now_str()
    owned = owned_installations(instance_id)
    if not owned:
        return []                     # 本实例不持任何租约：没有可投的行（也无需扫表）
    rows = _pending_rows(now, limit, owned)
    if not rows:
        return []
    out: list[dict] = []
    owner_cache: dict[str, str] = {}
    owned_set = set(owned)
    conn = _conn()
    try:
        for row in rows:
            inst, ctype = row["installation_id"], row["channel_type"]
            lkey = f"{inst}:{ctype}"
            owner = owner_cache.get(lkey)
            if owner is None:
                owner = lease_owner_of(inst, ctype)
                owner_cache[lkey] = owner
            if owner != instance_id or (inst, ctype) not in owned_set:
                continue
            if _parse_ts(row["expires_at"]) <= time.time():
                conn.execute(
                    f"UPDATE {_TABLE} SET status='expired', updated_at=? "
                    "WHERE out_track_id=? AND status IN ('pending','sending')",
                    (now, row["out_track_id"]))
                continue
            cur = conn.execute(
                f"UPDATE {_TABLE} SET status='sending', updated_at=? "
                "WHERE out_track_id=? AND status='pending'",
                (now, row["out_track_id"]))
            if (getattr(cur, "rowcount", 0) or 0) == 0:
                continue          # 已被内联投递/其他轮次认领
            out.append(row)
            if len(out) >= limit:
                break
        conn.commit()
    finally:
        conn.close()
    return out


def _pending_rows(now: str, limit: int, owned: Optional[list] = None) -> list[dict]:
    """取到期待投行；owned 给定时只取这些 (installation_id, channel_type) 的行。

    归属过滤放在 SQL 里（而不是先全局 LIMIT 再在 Python 里丢），否则别的安装积压
    会把本实例的批次挤掉（Critical-1 饥饿）。参数按 OR 组展开，个数受租约实例数量约束。
    """
    conn = _conn()
    try:
        params: list = [now]
        own_sql = ""
        if owned:
            pairs = owned[:50]          # 参数上限（单实例持有的安装数远小于此）
            own_sql = " AND (" + " OR ".join(
                "(installation_id=? AND channel_type=?)" for _ in pairs) + ")"
            for inst, ctype in pairs:
                params.extend([inst, ctype])
        params.append(int(limit))
        rows = conn.execute(
            f"SELECT {_COLS} FROM {_TABLE} "
            "WHERE status='pending' AND (next_retry_at='' OR next_retry_at<=?)"
            f"{own_sql} "
            "ORDER BY created_at LIMIT ?", tuple(params)).fetchall()
    finally:
        conn.close()
    return [_row_to_dict(r) for r in rows or []]


def mark_sent(out_track_id: str) -> None:
    """sending → sent（attempt_count 不动：那是失败计数，不随成功递增——QA #1314 m3）。

    单行版（内联投递路径用）；消费者一轮 50 行走 `mark_sent_many`（一次 commit）。
    """
    conn = _conn()
    try:
        conn.execute(
            f"UPDATE {_TABLE} SET status='sent', last_error='', updated_at=? "
            f"WHERE out_track_id=? AND status='sending'",
            (_now_str(), out_track_id))
        conn.commit()
    finally:
        conn.close()


def mark_failed(out_track_id: str, reason: str) -> str:
    """失败：退避写 next_retry_at；attempt_count>=5 → failed。返回新 status。

    单行版（内联投递路径用）；消费者批量收尾用 `mark_failed_many`（同语义、单 commit）。

    乐观锁收窄写窗口（QA #1314 m6）：UPDATE 带 status IN ('pending','sending')，
    行已被并发方（API retry 置 pending/attempt=0、或已终态）改变时 rowcount=0 →
    放弃本次写入并返回 ''（调用方记日志，下一轮重算），不覆盖并发方的结果。
    """
    row = _get(out_track_id)
    if not row:
        return ""
    attempts = int(row.get("attempt_count", 0)) + 1
    new_status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
    backoff = RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)] if new_status == "pending" else 0
    next_retry = _future_str(backoff) if new_status == "pending" else ""
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status=?, attempt_count=?, next_retry_at=?, "
            f"last_error=?, updated_at=? WHERE out_track_id=? "
            f"AND status IN ('pending','sending') AND attempt_count=?",
            (new_status, attempts, next_retry, str(reason or "send_failed")[:_ERROR_LEN],
             _now_str(), out_track_id, int(row.get("attempt_count", 0))))
        conn.commit()
        if (getattr(cur, "rowcount", 0) or 0) == 0:
            return ""
        return new_status
    finally:
        conn.close()


def mark_sent_many(tracks: list[str]) -> int:
    """批量 sending → sent（一条 SQL、一次 commit；消费者一轮收尾用）。

    20261113 性能整改：50 行逐行 commit 实测 94ms → 一条 IN 更新 ~2ms。
    返回实际变更行数。attempt_count 不动（失败计数语义不变）。
    """
    tracks = [t for t in (tracks or []) if t]
    if not tracks:
        return 0
    conn = _conn()
    try:
        q = ",".join("?" * len(tracks))
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='sent', last_error='', updated_at=? "
            f"WHERE out_track_id IN ({q}) AND status='sending'",
            (_now_str(), *tracks))
        conn.commit()
        return int(getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def mark_failed_many(items: list[tuple[str, str]]) -> dict:
    """批量失败收尾：一次读 attempt_count、单连接单 commit，逐行算退避。

    语义与 mark_failed 一致（乐观锁 attempt_count 匹配、>=MAX_ATTEMPTS 落 failed）。
    items = [(out_track_id, reason)]。返回 {track: 新状态或 ''（未写入）}。
    """
    items = [(t, r) for t, r in (items or []) if t]
    if not items:
        return {}
    tracks = [t for t, _ in items]
    out: dict = {}
    conn = _conn()
    try:
        q = ",".join("?" * len(tracks))
        rows = conn.execute(
            f"SELECT out_track_id, attempt_count FROM {_TABLE} "
            f"WHERE out_track_id IN ({q})", tracks).fetchall()
        old = {str(r[0]): int(r[1] or 0) for r in rows or []}
        now = _now_str()
        for track, reason in items:
            if track not in old:
                out[track] = ""
                continue
            attempts = old[track] + 1
            new_status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
            backoff = (RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)]
                       if new_status == "pending" else 0)
            next_retry = _future_str(backoff) if new_status == "pending" else ""
            cur = conn.execute(
                f"UPDATE {_TABLE} SET status=?, attempt_count=?, next_retry_at=?, "
                "last_error=?, updated_at=? WHERE out_track_id=? "
                "AND status IN ('pending','sending') AND attempt_count=?",
                (new_status, attempts, next_retry,
                 str(reason or "send_failed")[:_ERROR_LEN], now, track, old[track]))
            out[track] = new_status if (getattr(cur, "rowcount", 0) or 0) else ""
        conn.commit()
        return out
    finally:
        conn.close()


def purge_old_rows(retention_days: Optional[int] = None,
                   limit: int = PURGE_LIMIT) -> int:
    """删除超过保留期的终态行（sent/failed/expired），返回删除行数。

    20261113 性能整改（防线二）：此前 outbox 只标记终态、从不删除，
    万人级折算 30 天 1.8M / 90 天 5.4M 行 → 状态接口随行数线性变慢。
    保留期取 GRAPE_IM_OUTBOX_RETENTION_DAYS（默认 7 天，0=不清理）；
    每轮最多删 limit 行（先取 id 再按主键删，两方言通用），避免长事务锁表。
    pending/sending 永不删除（那是还要投的行）。
    """
    days = RETENTION_DAYS if retention_days is None else int(retention_days)
    if days <= 0 or limit <= 0:
        return 0
    cutoff = _future_str(-days * 86400)
    conn = _conn()
    try:
        ids = [r[0] for r in conn.execute(
            f"SELECT out_track_id FROM {_TABLE} "
            "WHERE status IN ('sent','failed','expired') "
            "AND updated_at<>'' AND updated_at<? "
            "ORDER BY updated_at LIMIT ?", (cutoff, int(limit))).fetchall()]
        if not ids:
            return 0
        q = ",".join("?" * len(ids))
        # 单语句原子删除：带上终态条件，避免与 requeue_for_retry（failed/expired→pending）
        # 并发时把刚到重排队的行删掉（架构守护 Medium-1）
        cur = conn.execute(
            f"DELETE FROM {_TABLE} WHERE out_track_id IN ({q}) "
            "AND status IN ('sent','failed','expired')", ids)
        conn.commit()
        return int(getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def expire_overdue(now: Optional[str] = None) -> int:
    """把过期仍未 sent 的 pending/sending 行批量置 expired（消费者每轮顺手做）。

    比较用 <=（expires_at 等于当前秒即视为到期，避免整秒边界漏判）。
    """
    now = now or _now_str()
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='expired', updated_at=? "
            "WHERE status IN ('pending','sending') AND expires_at<>'' AND expires_at<=?",
            (now, now))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def mark_failed_no_attempt(out_track_id: str, reason: str) -> bool:
    """置 failed 但不计 attempt/退避（no_binding / offline 这类非发送失败的终态）。

    允许从 pending / sending 两态落终态（QA #1314 m2：去重路径回写不再被状态挡住）。
    返回是否实际写入。
    """
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='failed', last_error=?, updated_at=? "
            f"WHERE out_track_id=? AND status IN ('pending','sending')",
            (str(reason or "")[:_ERROR_LEN], _now_str(), out_track_id))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()


def _get(out_track_id: str) -> Optional[dict]:
    conn = _conn()
    try:
        row = conn.execute(
            f"SELECT {_COLS} FROM {_TABLE} WHERE out_track_id=?",
            (out_track_id,)).fetchone()
    finally:
        conn.close()
    return _row_to_dict(row) if row else None


def get_row(out_track_id: str) -> Optional[dict]:
    """公开读一行（API /retry 与测试用）。"""
    return _get(out_track_id)


def release_sending(out_track_id: str, retry_after: float = 0.0) -> bool:
    """sending → pending（内联投递 offline 中止时把行还给租约持有实例）。

    幂等：行不在 sending（已终态/未被认领）时不写。

    `retry_after>0`：同时把 `next_retry_at` 前移到 now+retry_after（PR #1983 R2
    复审 Required）。渠道暂停（`channel_paused`）会把行回 pending，而认领条件是
    `next_retry_at='' OR next_retry_at<=now`、消费者 1s 轮询——不前移就等于每秒
    「认领+释放」同一行（每行每轮 2 次 commit + 一条 INFO，1h 暂停即数千次）。
    """
    conn = _conn()
    try:
        now = _now_str()
        if float(retry_after or 0.0) > 0:
            cur = conn.execute(
                f"UPDATE {_TABLE} SET status='pending', next_retry_at=?, updated_at=? "
                f"WHERE out_track_id=? AND status='sending'",
                (_future_str(float(retry_after)), now, out_track_id))
        else:
            cur = conn.execute(
                f"UPDATE {_TABLE} SET status='pending', updated_at=? "
                f"WHERE out_track_id=? AND status='sending'",
                (now, out_track_id))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()


def wake_pending_rows(installation_id: str) -> int:
    """清掉某安装 pending 行的 `next_retry_at`（暂停恢复后立即补投）。

    `release_sending(retry_after=...)` 把暂停行推迟到渠道 `next_retry_at`（最长 1h）；
    人工 `retry_now / relogin / clear_pause` 提前恢复时必须把行拉回「立刻可认领」，
    否则「恢复后补投」会一直等到原暂停窗口结束。返回唤醒行数。
    """
    inst = str(installation_id or "")
    if not inst:
        return 0
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET next_retry_at='', updated_at=? "
            f"WHERE installation_id=? AND status='pending' AND next_retry_at!=''",
            (_now_str(), inst))
        conn.commit()
        return int(getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def requeue_for_retry(out_track_id: str) -> bool:
    """failed/expired → pending（手动重发入口；重置退避与 TTL）。"""
    row = _get(out_track_id)
    if not row or row.get("status") not in ("failed", "expired"):
        return False
    now = _now_str()
    conn = _conn()
    try:
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='pending', attempt_count=0, next_retry_at='', "
            f"expires_at=?, updated_at=? WHERE out_track_id=? "
            f"AND status IN ('failed','expired')",
            (_future_str(TTL_SECONDS), now, out_track_id))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()


def counts() -> dict:
    """按 status 计数（/api/im/status outbox 段）。"""
    conn = _conn()
    try:
        rows = conn.execute(
            f"SELECT status, COUNT(*) FROM {_TABLE} GROUP BY status").fetchall()
    except Exception as e:
        log.warning("[outbox] counts failed: %s", e)
        return {}
    finally:
        conn.close()
    out = {"pending": 0, "sending": 0, "sent": 0, "failed": 0, "expired": 0}
    for status, n in rows or []:
        out[str(status)] = int(n)
    return out


def recent_undelivered(limit: int = 20) -> list[dict]:
    """最近 N 条未送达（倒序）—— /api/im/status 暴露给任务中心。

    20261113 性能整改：过滤条件由 `status<>'sent'` 收窄成显式四态 IN 列表。
    原写法在 sent 占 99% 的表上等于全表扫描（200k 行实测 22ms、30 天后外推 199ms）；
    收窄后命中 (status, updated_at) 索引，成本只随「未送达行数」走，与总行数无关。
    """
    conn = _conn()
    try:
        rows = conn.execute(
            f"SELECT {_COLS} FROM {_TABLE} WHERE status IN "
            "('pending','sending','failed','expired') "
            "ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (int(limit),)).fetchall()
    except Exception as e:
        log.warning("[outbox] recent_undelivered failed: %s", e)
        return []
    finally:
        conn.close()
    out = []
    for row in rows or []:
        d = _row_to_dict(row)
        p = d.pop("payload", {}) or {}
        out.append({
            "out_track_id": d["out_track_id"],
            "kind": str(p.get("kind", "")),
            "user_id": p.get("user_id", 0),
            "repo_key": str(p.get("repo_key", "")),
            "issue_number": p.get("issue_number", 0),
            "channel_type": d["channel_type"],
            "installation_id": d["installation_id"],
            "status": d["status"],
            "reason": d["last_error"],
            "attempt_count": d["attempt_count"],
            "next_retry_at": d["next_retry_at"],
            "expires_at": d["expires_at"],
            "updated_at": d["updated_at"],
        })
    return out


def recent_sent_channels(user_id: int | str, limit: int = 200) -> list[str]:
    """该用户最近成功送达的渠道类型（MRU，最新在前）——渠道优选只读口（Issue #5453）。

    表无 user_id 列，归属信息在 payload JSON 里：取最近 ``status='sent'`` 若干行，
    在 Python 侧解析 payload 后用 ``norm_uid`` 与目标用户比对（跨 SQLite/MySQL 方言
    一致，不依赖库内 JSON 函数）。读失败 → 空列表（调用方回落原顺序，不阻断通知）。
    """
    uid = norm_uid(user_id or 0)
    if not uid:
        return []
    limit = max(1, min(int(limit or 200), 500))
    conn = _conn()
    try:
        rows = conn.execute(
            f"SELECT installation_id, channel_type, payload FROM {_TABLE} "
            "WHERE status='sent' ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (limit,)).fetchall()
    except Exception as e:
        log.warning("[outbox] recent_sent_channels failed: %s", e)
        return []
    finally:
        conn.close()
    out: list[str] = []
    seen: set[str] = set()
    for _inst, ctype, payload in rows or []:
        ct = str(ctype or "").strip()
        if not ct or ct in seen:
            continue
        try:
            p = json.loads(payload or "{}") if isinstance(payload, str) else (payload or {})
        except Exception:
            p = {}
        if norm_uid((p or {}).get("user_id") or 0) != uid:
            continue
        seen.add(ct)
        out.append(ct)
    return out


def list_rows(status: str = "", limit: int = 50) -> list[dict]:
    """出站明细查询（/api/im/outbound）。status 空 = 全部。"""
    limit = max(1, min(int(limit or 50), 200))
    conn = _conn()
    try:
        if status:
            rows = conn.execute(
                f"SELECT {_COLS} FROM {_TABLE} WHERE status=? "
                "ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                (status, limit)).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_COLS} FROM {_TABLE} "
                "ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                (limit,)).fetchall()
    except Exception as e:
        log.warning("[outbox] list_rows failed: %s", e)
        return []
    finally:
        conn.close()
    out = []
    for row in rows or []:
        d = _row_to_dict(row)
        p = d.pop("payload", {}) or {}
        d["kind"] = str(p.get("kind", ""))
        d["user_id"] = p.get("user_id", 0)
        d["repo_key"] = str(p.get("repo_key", ""))
        d["issue_number"] = p.get("issue_number", 0)
        d["conv_id"] = str(p.get("conv_id", ""))
        d["text"] = str(p.get("text", ""))
        out.append(d)
    return out


# ---------------------------------------------------------------- 消费者

def paused_retry_after(engine, rows: list[dict]) -> float:
    """渠道暂停行回 pending 的重试间隔（秒）：`max(PAUSED_RETRY_SECONDS, 渠道 next_retry_at)`。

    PR #1983 R2 复审 Required：暂停行不前移 `next_retry_at` 时，1s 轮询会每秒
    「认领 + 释放」同一行（每行每轮 2 次 commit）并每轮刷一条 INFO。取渠道
    `next_retry_at` 与 60s 的较大者——暂停窗口内不再认领，窗口到点自然补投。
    读健康态失败 → 退化为 60s（宁可稍晚一轮，也不回落到每秒热循环）。
    """
    delay = PAUSED_RETRY_SECONDS
    tracker = getattr(engine, "health_tracker", None)
    state_fn = getattr(tracker, "state", None)
    if state_fn is None:
        return delay
    now = time.time()
    for row in rows:
        try:
            snap = state_fn(str(row.get("installation_id") or ""),
                            str(row.get("channel_type") or ""))
        except Exception as e:      # 健康态读失败不影响释放（行照样回 pending）
            log.debug("[outbox] paused next_retry_at lookup skipped: %s", e)
            continue
        try:
            ts = float((snap or {}).get("next_retry_at_ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts > now:
            delay = max(delay, ts - now)
    return delay


def consumer_backoff_seconds(poll_interval: float, fail_streak: int) -> float:
    """消费者连续失败退避：1x/2x/4x 封顶（Issue #3588），成功由 run() 复位。"""
    idx = min(max(int(fail_streak), 1) - 1, len(CONSUMER_BACKOFF_STEPS) - 1)
    return poll_interval * CONSUMER_BACKOFF_STEPS[idx]


class OutboxConsumer:
    """A 进程 / 单进程入口的 outbox 消费协程。

    用法（lifespan）：

        consumer = OutboxConsumer(engine)
        task = asyncio.create_task(consumer.run())
        ...
        await consumer.stop()          # cancel + await

    引擎为 None（未启动/已停）→ 本轮跳过（不置失败：那不是行的问题）。
    """

    def __init__(self, engine, instance_id: str = "", *, poll_interval: float = POLL_INTERVAL):
        self._engine = engine
        self.instance_id = instance_id or getattr(engine, "instance_id", "") or ""
        self._poll_interval = poll_interval
        self._fail_streak = 0     # 连续失败计数（退避倍数与复位依据，Issue #3588）
        self._task: Optional[asyncio.Task] = None
        self._stopped = asyncio.Event()
        # 暂停期 deferral INFO 的窗口状态（积压行数变化或窗口滚动才再打一条）
        self._paused_logged_count = 0
        self._paused_logged_at = 0.0

    def set_engine(self, engine) -> None:
        """引擎句柄可替换（mode 切换重建引擎时消费者复用，instance_id 跟随新引擎）。"""
        self._engine = engine
        self.instance_id = getattr(engine, "instance_id", "") or self.instance_id

    def _log_paused(self, count: int, retry_after: float) -> None:
        """暂停期 deferral 日志：积压行数变化或 `PAUSED_LOG_INTERVAL` 窗口滚动才打一条。

        PR #1983 R2 复审 Required：原先每轮一条 INFO，1h 暂停 × 1s 轮询 = 数千条，
        与本次「失败日志收敛」目标相反。
        """
        now = time.time()
        if (count == self._paused_logged_count
                and now - self._paused_logged_at < PAUSED_LOG_INTERVAL):
            return
        self._paused_logged_count = count
        self._paused_logged_at = now
        log.info("[outbox] channel paused, %d delivery(ies) deferred, retry in %.0fs",
                 count, retry_after)

    async def run(self) -> None:
        log.info("[outbox] consumer started (instance=%s)", self.instance_id)
        # Issue #3588：连续失败退避（1x/2x/4x poll_interval，成功即复位）。
        # WAL/SHM 失效场景下 DB 操作经 stale-aware 连接自动重连；若重建后仍失败
        # （库本体暂不可用），退避避免空转打日志。认领态（pending→sending）持久
        # 化在库中，重连恢复后从上次位点继续，不会重复投递。
        while not self._stopped.is_set():
            wait = self._poll_interval
            try:
                await self.run_once()
                self._fail_streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Issue #3251：DB 打开失败已在 _connect 层按路径一次性 ERROR，
                # 消费轮不再逐轮 WARNING 刷屏（曾 2.5h 刷 5005 条拖死事件循环）。
                if getattr(e, "_db_open_logged", False):
                    log.debug("[outbox] consumer round skipped (db open failure already reported): %s", e)
                else:
                    log.warning("[outbox] consumer round failed: %s", e)
                # Issue #3588：连续失败退避（1x/2x/4x 封顶），成功时在 run() 头部复位。
                self._fail_streak += 1
                wait = consumer_backoff_seconds(self._poll_interval,
                                                 self._fail_streak)
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=wait)
            except Exception as _e:
                log.debug(f"src/domains/runtime/im/outbox.py best-effort skipped: {_e}")
        log.info("[outbox] consumer stopped")

    async def run_once(self) -> int:
        """处理一轮（公开给测试：不依赖 loop 计时）。返回处理的行数。

        20261113 性能整改：投递结果先收集、收尾落库批量写（mark_sent_many /
        mark_failed_many），把 50 行 × 2 次 commit 压成 2 次；另每
        PURGE_EVERY_ROUNDS 轮清一次过期终态行（purge_old_rows）。
        """
        self._round = getattr(self, "_round", 0) + 1
        expire_overdue()
        if PURGE_EVERY_ROUNDS > 0 and self._round % PURGE_EVERY_ROUNDS == 0:
            try:
                deleted = await asyncio.to_thread(purge_old_rows)
                if deleted:
                    log.info("[outbox] purged %d delivered rows (retention=%dd)",
                             deleted, RETENTION_DAYS)
            except Exception as e:
                log.warning("[outbox] purge failed: %s", e)
        engine = self._engine
        if engine is None:
            # 引擎句柄失效自愈：每轮从全局注册点刷新（模式翻转重建引擎后，
            # 即使外部忘了 set_engine，消费者也能拿到新引擎+新 instance_id）。
            engine = _resolve_engine_lazy()
            if engine is None:
                return 0
            self._engine = engine
            self.instance_id = getattr(engine, "instance_id", "") or self.instance_id
        instance_id = self.instance_id or getattr(engine, "instance_id", "")
        if not instance_id:
            return 0
        rows = await asyncio.to_thread(claim_batch, instance_id)
        if not rows:
            return 0
        from src.domains.runtime.im.notify import _deliver, build_cards_from_payload
        sent: list[str] = []
        failed: list[tuple[str, str]] = []
        paused_skips: list[dict] = []
        degraded_marks: list[dict] = []
        # 多渠并发投递（2026-11-18）：逐行顺序 await 会让先排到的渠道先到、另一个晚 1~2s，
        # 用户侧体感「不是同时收到」。这里按行并发，但同一 (installation, chat) 内用锁串行保序。
        _locks: dict[tuple, "asyncio.Lock"] = {}

        async def _deliver_one(_row):
            _payload = _row.get("payload") or {}
            _chat = _row.get("channel_chat_id") or ""
            _target = {"installation_id": _row["installation_id"],
                       "channel_type": _row["channel_type"]}
            _lock = _locks.setdefault((_row["installation_id"], _chat), asyncio.Lock())
            _card, _text_card = build_cards_from_payload(_payload)
            async with _lock:
                try:
                    _ok, _degraded, _reason = await _deliver(engine, _target, _chat, _card, _text_card)
                except Exception as _e:
                    _ok, _degraded, _reason = False, False, repr(_e)[:_REASON_LEN]
            return _row, _payload, _chat, _ok, _degraded, _reason

        results = await asyncio.gather(*[_deliver_one(r) for r in rows])
        for row, payload, chat_id, ok, degraded, reason in results:
            if ok:
                sent.append(row["out_track_id"])
                if degraded:
                    degraded_marks.append({"chat_id": chat_id,
                                           "conv": payload.get("conv_id") or "",
                                           "repo_key": payload.get("repo_key", ""),
                                           "issue_number": native_issue_number(payload.get("issue_number") or 0)})
            elif reason == "channel_paused":
                # Issue #3799：渠道被风控暂停 → 不算发送失败（不递增 attempt/退避），
                # 行回 pending；恢复后下一轮自然补投，内容不丢。
                paused_skips.append(row)
            else:
                failed.append((row["out_track_id"], reason or "send_failed"))

        # ---- 批量收尾（本批一次 commit，不再逐行）
        if sent:
            await asyncio.to_thread(mark_sent_many, sent)
        if paused_skips:
            # 回 pending 的同时前移 next_retry_at（PR #1983 R2 复审 Required）：
            # 否则 1s 轮询每秒认领+释放同一行，暂停 1h 即数千次无效写与日志。
            delay = await asyncio.to_thread(paused_retry_after, engine, paused_skips)
            for row in paused_skips:
                track = row["out_track_id"]
                try:
                    await asyncio.to_thread(release_sending, track, retry_after=delay)
                except Exception as e:
                    log.warning("[outbox] release paused row failed track=%s: %s", track, e)
            self._log_paused(len(paused_skips), delay)
        if failed:
            statuses = await asyncio.to_thread(mark_failed_many, failed)
            for track, reason in failed:
                log.info("[outbox] deliver failed track=%s reason=%s -> %s",
                         track, reason, statuses.get(track, ""))
        for m in degraded_marks:
            try:
                from src.domains.runtime.im.notify import _register_numbered_reply
                if m["conv"]:
                    await asyncio.to_thread(
                        _register_numbered_reply, m["chat_id"], m["conv"],
                        m["repo_key"], m["issue_number"])
            except Exception as _e:
                log.debug(f"src/domains/runtime/im/outbox.py best-effort skipped: {_e}")
        return len(rows)

    async def stop(self) -> None:
        self._stopped.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # 取消本任务就是 stop() 的正常结果。CancelledError 继承 BaseException，
                # 原来的 `except Exception` 接不住它 → 一路冒到 lifespan，导致
                # "Application shutdown failed"、uvicorn 退出码 3，systemd 反复重启
                # 并和旧进程抢端口（2026-11-15 crash loop 的直接触发点）。
                pass
            except Exception as _e:
                log.debug(f"src/domains/runtime/im/outbox.py best-effort skipped: {_e}")
        self._task = None

    def spawn(self) -> asyncio.Task:
        """lifespan 用：起协程并登记（stop 时 cancel+await）。"""
        self._stopped.clear()
        self._task = asyncio.get_running_loop().create_task(self.run())
        return self._task


def _resolve_engine_lazy():
    try:
        from src.domains.runtime.im.notify import resolve_engine
        return resolve_engine()
    except Exception:
        return None


def start_outbox_consumer(engine) -> Optional[OutboxConsumer]:
    """入口助手：起一个消费者协程（无运行 loop → None，单测/脚本场景）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    consumer = OutboxConsumer(engine)
    consumer.spawn()
    return consumer


def attach_outbox_consumer(app, engine) -> Optional[OutboxConsumer]:
    """lifespan 公共接线（QA #1314 M2/S3：grape_server 与 main 双入口共用，不再各写 40 行）。

    注册 set_running_app + 在 app.state 挂消费者并 spawn；engine 为 None 也起
    （消费者 run_once 每轮自 resolve_engine 自愈）。失败只告警不阻断启动。
    """
    try:
        from src.domains.runtime.im.notify import set_running_app
        set_running_app(app)
        consumer = start_outbox_consumer(engine)
        if consumer is None:
            return None
        app.state.outbox_consumer = consumer
        log.info("[outbox] consumer started (instance=%s)", consumer.instance_id)
        return consumer
    except Exception as e:
        log.warning("IM outbox consumer start failed: %s", e)
        return None


def stop_outbox_consumer(app) -> None:
    """lifespan 公共停机：先 cancel+await 消费者再由调用方停引擎（防竞态发给死渠道）。"""
    consumer = getattr(app.state, "outbox_consumer", None) \
        if getattr(app, "state", None) is not None else None
    if consumer is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        asyncio.get_running_loop().create_task(_stop_consumer_safe(consumer))
    except Exception as e:
        log.warning("IM outbox consumer stop failed: %s", e)


async def _stop_consumer_safe(consumer) -> None:
    try:
        await consumer.stop()
    except Exception as e:
        log.warning("IM outbox consumer stop failed: %s", e)


__all__ = [
    "OutboxConsumer", "start_outbox_consumer",
    "attach_outbox_consumer", "stop_outbox_consumer",
    "new_expiry", "release_sending",
    "enqueue", "claim_batch", "claim_for_sending", "mark_sent", "mark_failed",
    "mark_failed_no_attempt", "requeue_for_retry",
    "expire_overdue", "counts", "recent_undelivered", "list_rows", "get_row",
    "out_track_id", "lease_owner_of",
    "POLL_INTERVAL", "BATCH_LIMIT", "MAX_ATTEMPTS", "TTL_SECONDS",
]
