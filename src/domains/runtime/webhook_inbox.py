from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

# 300s 来源见本文件顶部 CONSUMED_RETENTION_HOURS 处的实测（最大消费 5s，60 倍余量）
DEFAULT_LEASE_SECONDS = 300
DEFAULT_MAX_ATTEMPTS = 5
# 限流延后重投：命中 bot 建单推荐限流时不判失败，把投递放回 pending 等窗口腾位。
# 三个取值的来源（与上方 300s/24h/5 次同口径，均为生产实测推导）：
#   · 窗口 5 条/60s/仓/进程（_BOT_OPEN_RECOMMEND_LIMIT/WINDOW_SECONDS）→ 单进程稳态
#     排空速率 5 张/分钟。实测洪峰：37 秒 18 张（2026-12-15 单仓 agent 反馈），
#     按该速率排空需 ~3.6 分钟；单仓单日峰值 189 张（2026-12-08），排空需 ~38 分钟。
#   · RATE_LIMIT_DEFER_WINDOW_SECONDS=1800：取 30 分钟 = 实测洪峰（3.6 分钟）的 8 倍，
#     覆盖单仓单进程 ≤150 张的洪水；更大的洪水有意在第 30 分钟按旧口径丢弃并落
#     event_skipped 台账（分段止损，避免无界堆积）。
#   · RATE_LIMIT_DEFER_MIN_SECONDS=0.5：消费循环 poll_interval=1.0s（下方
#     webhook_inbox_loop），最小延后取半轮，保证「到点即被下一轮认领」而不会退化
#     成 0（0 会在同一轮立刻重抓，空转）。
#   · RATE_LIMIT_DEFER_MAX_SECONDS=300：单次延后上限。窗口推算出的等待上界是 60s
#     （窗口长度），加 10% 抖动后 <66s；300s 只兜住异常等待（多进程同时洪水、最早
#     槽位濒临过期），超出的按 300s 排队——延后是排队语义，不是精确调度。
RATE_LIMIT_DEFER_WINDOW_SECONDS = 1800
RATE_LIMIT_DEFER_MIN_SECONDS = 0.5
RATE_LIMIT_DEFER_MAX_SECONDS = 300.0
# 延后预算用尽后的终态：与 consumed（成功）区分开，监控与清理都能看出「这条是丢的」。
DROP_STATUS = "dropped"
# Issue #4458 复审（Required-3）：5xx 落库的**占位行**状态。它不参与 claim
# （claim 只看 pending/failed/processing），只为在「enqueue 失败 / 仓删失败」这两条
# 没有真实投递行的路径上留下 last_error/attempts；上游重投同一 delivery 时由
# enqueue_webhook 升级成 pending（不会把真实重投吞成 duplicate）。
FAILURE_PLACEHOLDER_STATUS = "orphan_5xx"
# 消费期租约续期间隔：取租约的 1/6（PR #1854 的 60s/10s 同比例）。流水线时长可能
# 远超租约，不续期就会被第二个 worker 重复认领 → 同一投递双跑。
LEASE_RENEW_INTERVAL = DEFAULT_LEASE_SECONDS / 6
# 清理：只清 consumed（已完成）且超过 24h 的行；pending/failed 永不清（长故障期
# 间投递必须保活）。dead 与 dropped（延后预算用尽的丢弃终态）保留 7 天供排查后再清。
# 数值来源（2026-11-23 本机生产库实测，复审 B2）：
#   SELECT COUNT(*), SUM(status='consumed'), MAX(attempts) FROM grape_t_webhook_inbox;
#   → 330 条投递 / 330 条 consumed / 最大 attempts = 0（即零重试）
#   SELECT TIMESTAMPDIFF(SECOND, claimed_at, finished_at) ... → 最短 0s、均值 0.31s、最长 5s
# 据此取：租约 300s = 实测最大消费时长 5s 的 60 倍；保留期 24h / dead 7d / 轮询 1.0s
# 由该分布推导（1s 轮询给单条投递增加 <1s 端到端延迟，远小于 5s 上界）。
CONSUMED_RETENTION_HOURS = 24
DEAD_RETENTION_DAYS = 7
# attempts/backoff 依据：实测 330 条投递零重试（MAX(attempts)=0），说明单次消费成功率极高；
# 5 次上限用于吸收上游瞬时故障（平台在故障期会持续重投，见各平台 webhook 重投策略），
# 5s→900s 指数退避把 5 次尝试压在 ~15 分钟内，避免长时间占住 worker 又给上游恢复留窗口。
# 超期仍未消费成功的 pending/failed 搬归档（A7 有界增长）；保留期取 30 天，大于
# 平台重投窗口一个量级，排障时仍可回看。
PENDING_ARCHIVE_DAYS = 30
# 归档本身也要有保留期，否则「只写不删」把无界增长从主表搬到归档表（复审 A7 残留）。
# 180 天口径（审查 B2）：归档行只来自 dead 投递与超 30 天未消费的 pending，实测 330 条
# 投递中这些行为 0，写入速率远低于主表；保留 180 天 = 最长活跃保留期 30 天的 6 倍，
# 覆盖一个季度内的故障复盘窗口，同时让归档表保持有界。
# 复核脚本与原始结果见 docs/issue-3580/measurements.md。
ARCHIVE_RETENTION_DAYS = 180
# 清扫节奏 1h（审查 B2）：单次 purge 实测 3 ms（400 行）/ 158 ms（50k 行，约现有投递量
# 的 150 倍），成本远低于收益；1h = 消费保留期 24h 的 1/24 → 过期行最长滞留 1 小时，
# 相对 24h 桶的溢出 ≤4%。复跑口径见 measurements.md §7.1。
PURGE_INTERVAL_SECONDS = 3600
# 60s 口径（审查 B2）：obs_metric_rollup 的 resolution='minute' 桶粒度就是 1 分钟，
# 导出快于此间隔只会反复覆盖同一桶（白写），慢于它则面板出现空桶；取 60s 与之对齐。
METRICS_INTERVAL_SECONDS = 60

_DELIVERY_HEADERS = (
    "x-gitlab-event-uuid",
    "x-github-delivery",
    "x-gitcode-delivery",
    "x-request-id",
)

_SENSITIVE_HEADERS = frozenset({
    "x-gitlab-token", "x-gitcode-token", "x-hub-signature",
    "x-hub-signature-256", "authorization", "cookie",
})


def _redacted_headers(headers: dict) -> dict:
    out = {}
    for k, v in (headers or {}).items():
        key = str(k).lower()
        out[key] = "***" if key in _SENSITIVE_HEADERS else v
    return out


def new_inbox_id() -> str:
    import uuid

    return uuid.uuid4().hex


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _future(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def delivery_id_from(headers: dict, body: bytes) -> str:
    _h = {str(k).lower(): v for k, v in (headers or {}).items()}
    for name in _DELIVERY_HEADERS:
        v = str(_h.get(name) or "").strip()
        if v:
            return v[:128]
    return "sha256:" + hashlib.sha256(body or b"").hexdigest()


def enqueue_webhook(*, repo_key: str, provider: str, event_header: str,
                    body: bytes, headers: dict,
                    delivery_id: str = "",
                    max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict:
    if not repo_key:
        raise ValueError("repo_key required")
    did = (delivery_id or delivery_id_from(headers, body))[:128]
    payload = (body or b"").decode("utf-8", errors="replace")
    headers_json = json.dumps(_redacted_headers(headers), ensure_ascii=False)
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status FROM grape_t_webhook_inbox "
            "WHERE repo_key=? AND delivery_id=?", (repo_key, did))
        row = c.fetchone()
        if row:
            if row[1] == FAILURE_PLACEHOLDER_STATUS:
                # 5xx 落库留下的占位行不是有效投递：上游重投必须**入队**，
                # 否则 duplicate=True 会静默吞掉这次真实重投（见 record_webhook_failure）。
                return _promote_placeholder(
                    c, row[0], provider=provider, event_header=event_header,
                    payload=payload, headers_json=headers_json, now=now,
                    max_attempts=int(max_attempts))
            return {"id": row[0], "status": row[1], "duplicate": True}
        try:
            # Issue #3580 复审：显式写 last_error —— MySQL 下 TEXT 列带不了 DEFAULT ''，
            # 省略该列会在严格模式报 1364（SQLite 测不出来）。
            # 主键由客户端生成（A12）：自增 id 在搬迁/回绕后不再全局唯一，
            # 而 id 是对外投递句柄；这里入队即写入 UUID。
            inbox_id = new_inbox_id()
            c.execute(
                "INSERT INTO grape_t_webhook_inbox "
                "(id, repo_key, provider, delivery_id, event_header, payload, headers, "
                " status, attempts, max_attempts, next_attempt_at, last_error, "
                " created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (inbox_id, repo_key, provider or "", did, event_header or "", payload,
                 headers_json, "pending", 0, int(max_attempts), now, "", now, now))
            db.commit()
            return {"id": inbox_id, "status": "pending", "duplicate": False}
        except Exception as e:
            # 并发同投递：唯一键冲突后读已有行（不静默吞掉其它错误）
            db.rollback()
            c.execute(
                "SELECT id, status FROM grape_t_webhook_inbox "
                "WHERE repo_key=? AND delivery_id=?", (repo_key, did))
            row = c.fetchone()
            if row:
                if row[1] == FAILURE_PLACEHOLDER_STATUS:
                    return _promote_placeholder(
                        c, row[0], provider=provider, event_header=event_header,
                        payload=payload, headers_json=headers_json, now=now,
                        max_attempts=int(max_attempts))
                return {"id": row[0], "status": row[1], "duplicate": True}
            log.warning(f"webhook_inbox enqueue failed {repo_key}/{did}: {e}")
            raise


def _promote_placeholder(c, inbox_id: str, *, provider: str, event_header: str,
                         payload: str, headers_json: str, now: str,
                         max_attempts: int) -> dict:
    c.execute(
        "UPDATE grape_t_webhook_inbox SET provider=?, event_header=?, payload=?, headers=?, "
        "status='pending', max_attempts=?, next_attempt_at=?, updated_at=? "
        "WHERE id=? AND status=?",
        (provider or "", event_header or "", payload, headers_json, int(max_attempts),
         now, now, inbox_id, FAILURE_PLACEHOLDER_STATUS))
    db.commit()
    log.info(f"webhook inbox promoted failure placeholder {inbox_id} to pending")
    return {"id": inbox_id, "status": "pending", "duplicate": False, "promoted": True}


_FAILURE_LOCK = threading.Lock()


def _open_failure_conn():
    try:
        from src.kernel.mysql_compat import get_db_backend
        if get_db_backend() == "mysql":
            from src.kernel.db_registry import dsn_of, lib_enabled, new_connection
            if lib_enabled() and dsn_of("runtime"):
                return new_connection("runtime", autocommit=False), True
        else:
            from src.kernel.session_manager import new_sqlite_connection
            return new_sqlite_connection(), True
    except Exception as _e:  # noqa: BLE001 - 独立连接失败降级共享连接
        log.debug(f"webhook inbox failure conn unavailable, fallback to shared db: {_e}")
    return db, False


def record_webhook_failure(*, repo_key: str, provider: str, headers: dict,
                           body: bytes, error: str,
                           delivery_id: str = "") -> dict:
    if not repo_key:
        return {"updated": False, "reason": "missing repo_key"}
    try:
        did = (delivery_id or delivery_id_from(headers or {}, body or b""))[:128]
    except Exception:  # noqa: BLE001
        did = ""
    if not did:
        return {"updated": False, "reason": "missing delivery_id"}
    text = (error or "")[:2000]
    now = _now()
    conn = None
    owned = False
    try:
        conn, owned = _open_failure_conn()
        with _FAILURE_LOCK:
            c = conn.cursor()
            # Issue #4458 复审（Required-3）：**upsert**。enqueue 失败的投递已经
            # rollback、仓删事件根本不入队，两条 500 路径按 UPDATE 打不中任何行
            # （updated=False），last_error/attempts 全丢。改为先 INSERT 占位行再
            # 冲突更新：占位行 status=FAILURE_PLACEHOLDER_STATUS 不参与 claim，
            # 上游重投时由 enqueue_webhook 升级成 pending（不吞事件）。
            # payload 留空：失败消息本身已进 last_error，占位行只为留痕、避免大字段膨胀。
            c.execute(
                "INSERT INTO grape_t_webhook_inbox "
                "(id, repo_key, provider, delivery_id, event_header, payload, headers, "
                " status, attempts, max_attempts, next_attempt_at, last_error, "
                " created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(repo_key, delivery_id) DO UPDATE SET "
                "last_error=excluded.last_error, attempts=attempts+1, "
                "updated_at=excluded.updated_at",
                (new_inbox_id(), repo_key, str(provider or ""), did, "", "", "{}",
                 FAILURE_PLACEHOLDER_STATUS, 1, 0, "", text, now, now))
            updated = int(c.rowcount or 0)
            conn.commit()
        return {"updated": updated > 0, "rows": updated, "delivery_id": did}
    except Exception as e:  # noqa: BLE001 - 埋点失败不得改变 webhook 响应
        log.debug(f"webhook inbox failure record skipped {repo_key}/{did}: {e}")
        try:
            if conn is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"updated": False, "reason": type(e).__name__}
    finally:
        if owned and conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def claim_next(owner: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> "dict | None":
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, repo_key, provider, delivery_id, event_header, payload, headers, "
            "attempts, max_attempts, created_at FROM grape_t_webhook_inbox "
            "WHERE ((status IN ('pending','failed') AND next_attempt_at<=?) "
            "       OR (status='processing' AND lease_expires_at<? AND lease_expires_at!='')) "
            "AND (claim_owner='' OR lease_expires_at<?) "
            # 主键改 UUID 后不能再按 id 排序：随机序会打乱同仓事件顺序（closed 先于
            # opened 被消费）。按 created_at（ISO 字面量，字典序=时间序）再按 id 兜底，
            # 配合 idx_webhook_inbox_status_created(status, created_at) 走索引。
            "ORDER BY created_at, id LIMIT 1", (now, now, now))
        row = c.fetchone()
        if not row:
            return None
        _id = row[0]
        lease = _future(lease_seconds)
        c.execute(
            "UPDATE grape_t_webhook_inbox SET status='processing', claim_owner=?, "
            "claimed_at=?, lease_expires_at=?, updated_at=? "
            "WHERE id=? AND ((status IN ('pending','failed') AND next_attempt_at<=?) "
            "                OR (status='processing' AND lease_expires_at<?)) "
            "AND (claim_owner='' OR lease_expires_at<?)",
            (owner, now, lease, now, _id, now, now, now))
        if c.rowcount != 1:
            db.rollback()
            return None
        db.commit()
        return {
            "id": _id,
            "repo_key": row[1],
            "provider": row[2],
            "delivery_id": row[3],
            "event_header": row[4],
            "payload": row[5],
            "headers": row[6],
            "attempts": row[7],
            "max_attempts": row[8],
            # 延后预算按墙钟算（_defer_wait_seconds），认领就要把入队时间带出去。
            "created_at": row[9],
        }


def renew_claim(item_id: str, owner: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_webhook_inbox SET lease_expires_at=?, updated_at=? "
            "WHERE id=? AND claim_owner=? AND status='processing'",
            (_future(lease_seconds), now, str(item_id), owner))
        ok = c.rowcount == 1
        db.commit()
        return ok


def finish_claim(item_id: str, owner: str, *, ok: bool, error: str = "",
                 base_backoff: int = 5, max_backoff: int = 900) -> dict:
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT attempts, max_attempts FROM grape_t_webhook_inbox "
            "WHERE id=? AND claim_owner=? AND status='processing'",
            (str(item_id), owner))
        row = c.fetchone()
        if not row:
            return {"id": str(item_id), "status": "lost"}
        attempts, max_attempts = int(row[0]), int(row[1])
        if ok:
            # 成功也保留 note（如「unhosted: skipped」）：这条投递为什么被消费掉，
            # 事后只能从库里看，不能只活在一次日志里。
            c.execute(
                "UPDATE grape_t_webhook_inbox SET status='consumed', finished_at=?, "
                "last_error=?, claim_owner='', lease_expires_at='', updated_at=? "
                "WHERE id=? AND claim_owner=?",
                (now, (error or "")[:2000], now, str(item_id), owner))
            db.commit()
            return {"id": str(item_id), "status": "consumed", "attempts": attempts}
        attempts += 1
        status = "failed" if attempts < max_attempts else "dead"
        delay = min(max_backoff, base_backoff * (2 ** max(0, attempts - 1)))
        c.execute(
            "UPDATE grape_t_webhook_inbox SET status=?, attempts=?, last_error=?, "
            "claim_owner='', lease_expires_at='', next_attempt_at=?, updated_at=? "
            "WHERE id=? AND claim_owner=?",
            (status, attempts, (error or "")[:2000], _future(delay), now,
             str(item_id), owner))
        db.commit()
        return {"id": str(item_id), "status": status, "attempts": attempts}


def _defer_jitter(delay: float, item_id: str) -> float:
    """给延后时长加 0~10% 抖动：同仓洪峰里被一起延后的投递错开唤醒。

    没有抖动时，同一秒被延后的 N 条投递算出几乎相同的 retry_after，同刻被重新认领、
    同刻再撞窗口，整批按同一节拍空转到预算耗尽。用投递 id 的哈希做确定性偏移
    （同一条投递每次算出的值固定，便于复算与断言），不引入随机源。
    """
    _h = int(hashlib.sha256(str(item_id).encode("utf-8")).hexdigest()[:8], 16)
    return max(0.0, float(delay or 0)) * (0.1 * ((_h % 1000) / 1000.0))


def defer_claim(item_id: str, owner: str, *, delay: float, reason: str = "") -> dict:
    """限流延后：把在租的投递放回 pending，delay 秒后再投，不判失败。

    与 finish_claim(ok=False) 的分工：那条路径把投递算成失败并按指数退避、几次即
    dead；而限流命中说明平台此刻只是不许立刻派发，不是这条投递有问题——按 dead
    处理会把洪水期的单丢掉。所以这里只改状态与下一次尝试时间，**不动 attempts**：
    attempts 始终是「真实尝试次数」，延后不消耗 max_attempts 的判死预算。
    延后多久的预算由 created_at 推算的墙钟窗口（RATE_LIMIT_DEFER_WINDOW_SECONDS）
    兜底，见 _consume_one。
    """
    now = _now()
    _delay = float(delay or 0) + _defer_jitter(delay, item_id)
    _delay = max(RATE_LIMIT_DEFER_MIN_SECONDS,
                 min(_delay, RATE_LIMIT_DEFER_MAX_SECONDS))
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_webhook_inbox SET status='pending', "
            "next_attempt_at=?, claim_owner='', lease_expires_at='', last_error=?, "
            "updated_at=? WHERE id=? AND claim_owner=? AND status='processing'",
            (_future(_delay), (reason or "")[:2000], now, str(item_id), owner))
        if not c.rowcount:
            db.rollback()
            return {"id": str(item_id), "status": "lost"}
        db.commit()
        return {"id": str(item_id), "status": "deferred", "retry_after": _delay}


def drop_claim(item_id: str, owner: str, *, reason: str = "") -> dict:
    """延后预算用尽：把投递置为可区分的终态 ``dropped``，而不是记成 consumed 成功。

    落 consumed 会让丢单进「消费成功」口径（24h 后按成功清理、监控看不出），
    所以单独一个终态：不参与 claim，按 dead 同口径归档保留，指标单列。
    """
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_webhook_inbox SET status=?, finished_at=?, last_error=?, "
            "claim_owner='', lease_expires_at='', updated_at=? "
            "WHERE id=? AND claim_owner=? AND status='processing'",
            (DROP_STATUS, now, (reason or "")[:2000], now, str(item_id), owner))
        if not c.rowcount:
            db.rollback()
            return {"id": str(item_id), "status": "lost"}
        db.commit()
        return {"id": str(item_id), "status": DROP_STATUS}


def inbox_stats() -> dict:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, COUNT(*) FROM grape_t_webhook_inbox GROUP BY status")
        return {str(r[0]): int(r[1]) for r in c.fetchall()}


def _iso_to_epoch(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return _epoch_from_iso_text(value)


def _epoch_from_iso_text(value) -> float | None:
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def inbox_metrics() -> dict:
    out = {"pending": 0, "processing": 0, "claimed": 0, "failed": 0,
           "dead": 0, "consumed": 0, DROP_STATUS: 0,
           "oldest_pending_age_s": 0.0, "lease_expired": 0, "retries_total": 0,
           "open_rows": 0}
    _OPEN = ("pending", "processing", "failed")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, COUNT(*) FROM grape_t_webhook_inbox GROUP BY status")
            for status, n in c.fetchall():
                key = str(status or "")
                if key in out:
                    out[key] = int(n)
                elif key:
                    out[key] = int(n)
            out["claimed"] = out["processing"]
            c.execute("SELECT COUNT(*), COALESCE(SUM(attempts), 0) FROM grape_t_webhook_inbox "
                      "WHERE status IN ('pending','processing','failed')")
            row = c.fetchone() or (0, 0)
            out["open_rows"] = int(row[0] or 0)
            out["retries_total"] = int(row[1] or 0)
            c.execute("SELECT MIN(created_at) FROM grape_t_webhook_inbox "
                      "WHERE status IN ('pending','failed')")
            oldest = (c.fetchone() or [None])[0]
            epoch = _iso_to_epoch(oldest)
            if epoch is not None:
                out["oldest_pending_age_s"] = max(0.0, time.time() - epoch)
            c.execute("SELECT COUNT(*) FROM grape_t_webhook_inbox "
                      "WHERE status='processing' AND lease_expires_at<>'' AND lease_expires_at<?",
                      (_now(),))
            out["lease_expired"] = int((c.fetchone() or [0])[0] or 0)
    except Exception as e:  # noqa: BLE001 - 指标失败绝不影响消费
        log.warning(f"webhook inbox metrics failed: {e}")
    return out


def emit_inbox_metrics() -> dict:
    stats = inbox_metrics()
    try:
        from src.domains.insight import public as _insight
        if not _insight.available():
            return stats
        # 状态口径与 inbox_metrics 一致（processing 是租约占用的真实状态）
        for metric in ("pending", "processing", "failed", "dead", "consumed", DROP_STATUS,
                       "open_rows", "retries_total", "lease_expired"):
            if metric in stats:
                _insight.record_metric(f"webhook_inbox_{metric}", float(stats.get(metric) or 0),
                                       dim_key="global")
        _insight.record_metric("webhook_inbox_oldest_pending_age_s",
                               float(stats.get("oldest_pending_age_s") or 0.0), dim_key="global")
    except Exception as e:  # noqa: BLE001
        log.debug(f"webhook inbox metrics export skipped: {e}")
    return stats


def worker_owner() -> str:
    return f"{os.environ.get('HOSTNAME', 'event')}:{os.getpid()}"


def ensure_webhook_inbox_archive_table() -> bool:
    from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_ARCHIVE_DDL

    try:
        with db_lock:
            c = db.cursor()
            c.execute(_WEBHOOK_INBOX_ARCHIVE_DDL)
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001 - 归档表建不出来不阻断主表消费
        log.warning(f"webhook inbox archive table ensure failed: {e}")
        return False


_INBOX_COLUMNS = (
    "id", "repo_key", "provider", "delivery_id", "event_header", "payload", "headers",
    "status", "attempts", "max_attempts", "claim_owner", "claimed_at", "lease_expires_at",
    "next_attempt_at", "last_error", "created_at", "updated_at", "finished_at",
)


def migrate_inbox_ids_to_uuid() -> bool:
    import uuid

    from src.kernel.mysql_compat import get_db_backend

    mysql = get_db_backend() == "mysql"
    try:
        with db_lock:
            c = db.cursor()
            if mysql:
                c.execute("SELECT data_type FROM information_schema.columns "
                          "WHERE table_schema=DATABASE() AND table_name=? AND column_name=?",
                          ("grape_t_webhook_inbox", "id"))
                row = c.fetchone()
            else:
                c.execute("PRAGMA table_info(grape_t_webhook_inbox)")
                row = next((r for r in c.fetchall() if str(r[1]) == "id"), None)
                row = [str(row[2])] if row else None
            col_type = str((row[0] if row else "") or "").lower()
            if not col_type or "int" not in col_type:
                return False
            log.warning(f"webhook inbox: migrating legacy autoincrement id -> uuid "
                        f"(current type {col_type})")
            c.execute("SELECT " + ", ".join(_INBOX_COLUMNS) + " FROM grape_t_webhook_inbox")
            rows = c.fetchall()
            if mysql:
                c.execute("ALTER TABLE grape_t_webhook_inbox MODIFY id VARCHAR(64) NOT NULL")
                for r in rows:
                    c.execute("UPDATE grape_t_webhook_inbox SET id=? WHERE id=?",
                              (uuid.uuid4().hex, r[0]))
            else:
                from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_DDL

                c.execute("ALTER TABLE grape_t_webhook_inbox RENAME TO grape_t_webhook_inbox_legacy")
                c.execute(_WEBHOOK_INBOX_DDL)
                placeholders = ",".join(["?"] * len(_INBOX_COLUMNS))
                for r in rows:
                    values = list(r)
                    values[0] = uuid.uuid4().hex
                    c.execute(f"INSERT INTO grape_t_webhook_inbox "
                              f"({', '.join(_INBOX_COLUMNS)}) VALUES ({placeholders})", values)
                c.execute("DROP TABLE grape_t_webhook_inbox_legacy")
            db.commit()
            return True
    except Exception as e:  # noqa: BLE001 - 迁移失败不阻断消费（下次启动重试）
        log.warning(f"webhook inbox id migration failed: {e}")
        try:
            db.rollback()
        except Exception as rollback_err:  # noqa: BLE001 - 回滚失败掩盖不了既发错误，但要留痕
            log.debug(f"webhook inbox id migration rollback failed: {rollback_err}")
        return False


def ensure_webhook_inbox_table() -> bool:
    from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_DDL

    try:
        with db_lock:
            c = db.cursor()
            c.execute(_WEBHOOK_INBOX_DDL)
            db.commit()
        migrate_inbox_ids_to_uuid()
        # 归档表必须先建：索引遍历同时覆盖两张表，归档表缺失会让
        # idx_webhook_inbox_archived 报 "no such table" 被跳过（B1 同类静默缺口）。
        ensure_webhook_inbox_archive_table()
        from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_INDEXES

        with db_lock:
            c = db.cursor()
            # 索引 SQL 必须在两个后端都能执行：MySQL 无 IF NOT EXISTS + TEXT 需前缀长度，
            # SQLite 恰好相反（支持 IF NOT EXISTS、不支持前缀长度）。按后端择一，
            # 任一后端静默跳过都会让 A7 的索引治理只在一边生效（评审 B1）。
            from src.kernel.mysql_compat import get_db_backend

            _mysql = get_db_backend() == "mysql"
            for table, name, mysql_cols, sqlite_cols in _WEBHOOK_INBOX_INDEXES:
                try:
                    if _mysql:
                        c.execute("SELECT COUNT(*) FROM information_schema.statistics "
                                  "WHERE table_schema=DATABASE() AND table_name=? AND index_name=?",
                                  (table, name))
                        if int((c.fetchone() or [0])[0] or 0) == 0:
                            c.execute(f"CREATE INDEX {name} ON {table} {mysql_cols}")
                    else:
                        c.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {sqlite_cols}")
                except Exception as e:  # noqa: BLE001 - 建索引失败不阻断收件箱消费
                    log.warning(f"webhook inbox index {name} skipped: {e}")
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001 - 建表失败由 worker 循环逐轮重试
        log.warning(f"webhook inbox ensure table failed: {e}")
        return False


def is_still_hosted(repo_key: str) -> bool:
    try:
        from src.kernel.gsb.provider import get_service

        cfg = get_service("mgmt").get_repo_webhook_config(repo_key) or {}
        return bool(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook inbox hosting recheck unavailable (repo={repo_key}): {e}")
        return True


def _rate_limited_retry_after(exc: BaseException):
    """限流命中异常 → 异常本身（带 retry_after/issue_id）；不是限流异常返回 None。"""
    try:
        from src.domains.runtime.pipeline.event_pipeline import BotOpenRateLimited
    except Exception:  # noqa: BLE001 - 导入失败按普通失败处理
        return None
    return exc if isinstance(exc, BotOpenRateLimited) else None


def _rate_limit_drop_note(repo_key: str, item: dict, exc) -> str:
    """延后预算用尽时补一条 event_skipped，保持与旧「限流丢弃」同一口径可查。"""
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(repo_key, str(item.get("event_header") or ""),
                             "bot_open_recommend_rate_limited", "",
                             issue_id=getattr(exc, "issue_id", "") or "")
    except Exception as e:  # noqa: BLE001 - 留痕失败不能改变丢弃语义
        log.warning(f"webhook inbox rate-limit drop note failed id={item.get('id')}: {e}")
    return "dropped: bot_open_recommend_rate_limited"


def _defer_wait_seconds(item: dict) -> float:
    """投递从入队到现在的墙钟秒数——延后预算按时间算，不占 attempts。"""
    epoch = _iso_to_epoch(item.get("created_at"))
    if epoch is None:
        return 0.0
    return max(0.0, time.time() - epoch)


def _launch_pipeline(pipeline, body: bytes, headers: dict, account: str,
                     repo_key: str) -> None:
    """调用流水线；只有真实 run_pipeline 接受 ``defer_rate_limited``。"""
    kwargs: dict = {"account": account, "repo_key_override": repo_key}
    try:
        import inspect
        if "defer_rate_limited" in inspect.signature(pipeline).parameters:
            kwargs["defer_rate_limited"] = True
        else:
            # 静默退化会正好复现本改动要修的丢单形态：至少留一条警告供排查。
            log.warning("webhook pipeline rejects defer_rate_limited, rate-limited "
                        f"deliveries fall back to dropping (pipeline={pipeline})")
    except (TypeError, ValueError):
        log.warning("webhook pipeline signature uninspectable, rate-limited deliveries "
                    f"fall back to dropping (pipeline={pipeline})")
    pipeline(body, headers, **kwargs)


def _row_matches_tokens(row: dict, tokens) -> bool:
    header = str(row.get("event_header") or "").lower()
    payload = str(row.get("payload") or "").lower()
    return any(tok in header or tok in payload for tok in tokens)


def scan_inbox_events_after(*, after_created_at: str = "", after_id: str = "",
                            tokens=(), limit: int = 0) -> dict:
    """按 (created_at, id) 游标扫描收件箱并在内存中筛选 token 命中行。

    runtime 仍是 `grape_t_webhook_inbox` 唯一 owner；mgmt 进程只读，不领取/不改状态。
    游标条件命中 idx_webhook_inbox_created_id，避免对 event_header/payload 做
    前导通配 LOWER(...) LIKE 导致的全表扫描；返回的 cursor 覆盖已扫描的非命中行，
    保证消费方游标始终前进。
    """
    toks = [str(t or "").strip().lower() for t in (tokens or ()) if str(t or "").strip()]
    batch = int(limit or 0)
    if not toks or batch <= 0:
        return {"events": [], "cursor": [after_created_at, after_id],
                "scanned": 0, "has_more": False}
    from src.kernel import db_registry

    events: list[dict] = []
    last_at = after_created_at
    last_id = after_id
    scanned = 0
    has_more = False
    with db_registry.cursor_for("runtime") as c:
        while len(events) < batch:
            where = ""
            params: list = []
            if last_at or last_id:
                where = "WHERE (created_at > ? OR (created_at = ? AND id > ?)) "
                params.extend([last_at, last_at, str(last_id or "")])
            c.execute(
                "SELECT id, repo_key, provider, event_header, payload, created_at "
                f"FROM grape_t_webhook_inbox {where}"
                "ORDER BY created_at, id LIMIT ?",
                tuple(params + [batch]),
            )
            rows = c.fetchall()
            cols = [d[0] for d in (c.description or [])] if c.description else []
            page = [dict(zip(cols, row)) for row in rows] if cols else [dict(row) for row in rows]
            if not page:
                has_more = False
                break
            scanned += len(page)
            stopped_early = False
            for idx, row in enumerate(page):
                last_at = str(row.get("created_at") or "")
                last_id = str(row.get("id") or "")
                if _row_matches_tokens(row, toks):
                    events.append(row)
                    if len(events) >= batch:
                        stopped_early = idx < len(page) - 1
                        break
            if stopped_early:
                has_more = True
                break
            if len(page) < batch:
                has_more = False
                break
            has_more = True
    return {"events": events, "cursor": [last_at, last_id],
            "scanned": scanned, "has_more": has_more}


def _consume_one(item: dict, owner: str, *, pipeline=None) -> dict:
    repo_key = item["repo_key"]
    if not is_still_hosted(repo_key):
        log.info(f"webhook inbox skip unhosted id={item['id']} repo={repo_key}")
        return finish_claim(item["id"], owner, ok=True, error="unhosted: skipped")
    headers = {}
    try:
        headers = json.loads(item.get("headers") or "{}")
    except Exception:
        headers = {}
    body = (item.get("payload") or "").encode("utf-8")
    try:
        _payload = json.loads(body)
    except Exception:
        _payload = {}
    from src.kernel.webhook_events import is_member_event, is_repo_rename_event

    _event_header = str(item.get("event_header") or "")
    if is_member_event(_event_header, _payload) or is_repo_rename_event(_event_header, _payload):
        log.info(f"webhook inbox authz event delegated to mgmt id={item['id']} "
                 f"repo={repo_key} event={_event_header}")
        return finish_claim(item["id"], owner, ok=True,
                            error="delegated: mgmt authz event")
    if pipeline is None:
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline
        pipeline = run_pipeline
    account = repo_key.split(":", 1)[-1]
    try:
        _launch_pipeline(pipeline, body, headers, account, repo_key)
    except Exception as e:  # noqa: BLE001
        _limited = _rate_limited_retry_after(e)
        if _limited is not None:
            waited = _defer_wait_seconds(item)
            if waited >= RATE_LIMIT_DEFER_WINDOW_SECONDS:
                log.warning(f"webhook inbox rate-limit defer budget exhausted "
                            f"id={item['id']} repo={repo_key} waited={waited:.0f}s")
                return drop_claim(item["id"], owner,
                                  reason=_rate_limit_drop_note(repo_key, item, _limited))
            log.info(f"webhook inbox deferred id={item['id']} repo={repo_key} "
                     f"waited={waited:.0f}s retry_after={_limited.retry_after:.1f}s")
            return defer_claim(item["id"], owner, delay=_limited.retry_after,
                               reason=f"deferred: {_limited} (waited={waited:.0f}s)")
        log.warning(f"webhook inbox consume failed id={item['id']}: {e}")
        return finish_claim(item["id"], owner, ok=False, error=str(e))
    return finish_claim(item["id"], owner, ok=True)


async def _run_with_lease(item: dict, owner: str, *, pipeline=None,
                          renew_interval: float = LEASE_RENEW_INTERVAL) -> dict:
    import asyncio

    task = asyncio.create_task(
        asyncio.to_thread(_consume_one, item, owner, pipeline=pipeline))
    while not task.done():
        done, _ = await asyncio.wait({task}, timeout=renew_interval)
        if done:
            break
        try:
            renewed = await asyncio.to_thread(renew_claim, item["id"], owner)
        except Exception as e:  # noqa: BLE001 - 续租失败不能把仍在跑的任务判失败
            log.warning(f"webhook inbox lease renew failed id={item['id']}: {e}")
            continue
        if not renewed:
            # 租约已被别人拿走：这条投递可能已在别处重跑，交给 finish 的
            # claim_owner 条件判 lost（不会覆盖别人的结果）。
            log.warning(f"webhook inbox lease lost id={item['id']} owner={owner}")
            break
    return await task


_ARCHIVE_COLUMNS = ("repo_key, provider, delivery_id, event_header, payload, headers, "
                    "status, attempts, max_attempts, claim_owner, claimed_at, lease_expires_at, "
                    "next_attempt_at, last_error, created_at, updated_at, finished_at")


# Issue #4458 B 组：purge 分段大小。实测事故形态是「一次 DELETE 扫全表」在
# db_lock 里跑 100s 级；按批 select→delete 把单次持锁上界压到一批的代价。
PURGE_BATCH_SIZE = 500


def _purge_segment(table: str, where: str, params: tuple, *,
                   archive: bool = False) -> int:
    from src.kernel.db_lock_metrics import segmented_hold

    if table != "grape_t_webhook_inbox":
        raise ValueError(f"unexpected purge table: {table}")
    deleted = 0
    segment = 0
    while True:
        segment += 1
        with segmented_hold(db_lock, job=f"webhook_inbox_purge:{table}", segment=segment):
            c = db.cursor()
            c.execute(f"SELECT id FROM {table} WHERE {where} LIMIT {int(PURGE_BATCH_SIZE)}",
                      params)
            ids = [r[0] for r in c.fetchall()]
            if not ids:
                db.commit()
                break
            marks = ",".join(["?"] * len(ids))
            if archive:
                try:
                    c.execute(
                        f"INSERT INTO grape_t_webhook_inbox_archive ({_ARCHIVE_COLUMNS}) "
                        f"SELECT {_ARCHIVE_COLUMNS} FROM grape_t_webhook_inbox "
                        f"WHERE id IN ({marks})", tuple(ids))
                except Exception as e:  # noqa: BLE001 - 归档表缺失时退回原删除行为
                    log.warning(f"webhook inbox archive unavailable, falling back to delete: {e}")
            c.execute(f"DELETE FROM {table} WHERE id IN ({marks})", tuple(ids))
            n = int(c.rowcount or 0)
            deleted += n
            db.commit()
            if n == 0 and len(ids) < int(PURGE_BATCH_SIZE):
                break
    return deleted


def purge_finished(retention_hours: int = CONSUMED_RETENTION_HOURS,
                   dead_days: int = DEAD_RETENTION_DAYS) -> dict:
    consumed_before = (datetime.now(timezone.utc)
                       - timedelta(hours=retention_hours)).isoformat()
    dead_before = (datetime.now(timezone.utc) - timedelta(days=dead_days)).isoformat()
    stale_before = (datetime.now(timezone.utc)
                    - timedelta(days=PENDING_ARCHIVE_DAYS)).isoformat()
    archived_before = (datetime.now(timezone.utc)
                       - timedelta(days=ARCHIVE_RETENTION_DAYS)).isoformat()

    consumed = _purge_segment(
        "grape_t_webhook_inbox",
        "status='consumed' AND finished_at!='' AND finished_at<?", (consumed_before,))
    dead = _purge_segment(
        "grape_t_webhook_inbox",
        "status='dead' AND updated_at<?", (dead_before,), archive=True)
    # 延后预算用尽的丢弃行与 dead 同口径：先归档再删，保留期 = DEAD_RETENTION_DAYS，
    # 否则新终态没有清理路径，等于把无界增长换了个行数（A7）。
    dropped = _purge_segment(
        "grape_t_webhook_inbox",
        "status=? AND updated_at<?", (DROP_STATUS, dead_before), archive=True)
    stale = _purge_segment(
        "grape_t_webhook_inbox",
        "status IN ('pending','failed') AND created_at<?", (stale_before,), archive=True)
    # Issue #4458 复审（Required-3）：5xx 占位行也必须**有界**——它不参与 claim，
    # 不会自己转成 consumed/dead，只靠本段按 dead 同口径（7 天）先归档再删。
    orphan = _purge_segment(
        "grape_t_webhook_inbox",
        "status=? AND updated_at<?", (FAILURE_PLACEHOLDER_STATUS, dead_before), archive=True)
    archive_deleted = 0
    # 归档表无主键 id（唯一键是 repo_key/delivery_id/archived_at），保留单批删除；
    # 它只承接 dead/超期 pending，量级远小于主表，不是事故中的 100s 持有路径。
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_webhook_inbox_archive WHERE archived_at<?",
                      (archived_before,))
            archive_deleted = c.rowcount if c.rowcount and c.rowcount > 0 else 0
            db.commit()
    except Exception as e:  # noqa: BLE001 - 归档表缺失时跳过
        log.debug(f"webhook inbox archive retention skipped: {e}")

    if consumed or dead or dropped or stale or orphan or archive_deleted:
        log.info(f"webhook inbox purged consumed={consumed} dead={dead} "
                 f"dropped={dropped} stale_pending={stale} orphan_5xx={orphan} "
                 f"archive_deleted={archive_deleted}")
    return {"consumed": consumed, "dead": dead, "dropped": dropped,
            "stale_pending": stale, "orphan_5xx": orphan,
            "archive_deleted": archive_deleted}


async def webhook_inbox_loop(poll_interval: float = 1.0) -> None:
    import asyncio

    owner = worker_owner()
    log.info(f"webhook inbox worker started (owner={owner})")
    last_purge = time.time()
    last_metrics = 0.0
    while True:
        try:
            if time.time() - last_metrics >= METRICS_INTERVAL_SECONDS:
                last_metrics = time.time()
                try:
                    from src.kernel.db_lock_metrics import background_owner
                    with background_owner("webhook_inbox_metrics"):
                        await asyncio.to_thread(emit_inbox_metrics)
                except Exception as e:  # noqa: BLE001 - 指标导出失败不影响消费
                    log.warning(f"webhook inbox metrics emit failed: {e}")
            if time.time() - last_purge >= PURGE_INTERVAL_SECONDS:
                last_purge = time.time()
                try:
                    from src.kernel.db_lock_metrics import background_owner
                    with background_owner("webhook_inbox_purge"):
                        await asyncio.to_thread(purge_finished)
                except Exception as e:  # noqa: BLE001 - 清理失败不影响消费
                    log.warning(f"webhook inbox purge failed: {e}")
            from src.kernel.db_lock_metrics import background_owner
            with background_owner("webhook_inbox_claim"):
                item = await asyncio.to_thread(claim_next, owner)
            if item is None:
                await asyncio.sleep(poll_interval)
                continue
            from src.kernel.otel import feature_span
            with feature_span("webhook_inbox.consume", {
                    "inbox.id": item.get("id") if isinstance(item, dict) else 0,
                    "repo_key": (item or {}).get("repo_key", "") if isinstance(item, dict) else ""}):
                from src.kernel.db_lock_metrics import background_owner
                with background_owner("webhook_inbox_consume"):
                    await _run_with_lease(item, owner)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"webhook inbox loop error: {e}")
            await asyncio.sleep(poll_interval)