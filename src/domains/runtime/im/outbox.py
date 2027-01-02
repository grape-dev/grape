from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from src.kernel.issue_ident import native_issue_number
from typing import Any, Optional

log = logging.getLogger(__name__)

from src.domains.mgmt import public as _mgmt_public
from src.kernel.user_ids import norm_uid
from src.kernel import im_dedup_metrics as dedup_metrics
from src.kernel.env_values import env_positive_float, env_positive_int

_TABLE = "grape_t_channel_outbound_card"

POLL_INTERVAL = env_positive_float("GRAPE_IM_OUTBOX_POLL_INTERVAL", 1.0)
MAX_IDLE_POLL_INTERVAL = env_positive_float(
    "GRAPE_IM_OUTBOX_MAX_IDLE_POLL_INTERVAL", 5.0)
OWNED_CACHE_TTL_SECONDS = env_positive_float(
    "GRAPE_IM_OUTBOX_OWNED_CACHE_TTL_SECONDS", 5.0)
EXPIRE_EVERY_ROUNDS = env_positive_int(
    "GRAPE_IM_OUTBOX_EXPIRE_EVERY_ROUNDS", 10)
BATCH_LIMIT = 50
MAX_ATTEMPTS = 5
RETRY_BACKOFF = (1, 2, 4, 8)
CONSUMER_BACKOFF_STEPS = (1, 2, 4)
TTL_SECONDS = 600

RETENTION_DAYS = env_positive_int("GRAPE_IM_OUTBOX_RETENTION_DAYS", 7)
PURGE_LIMIT = 500
PURGE_EVERY_ROUNDS = 60

PAUSED_RETRY_SECONDS = 60.0
PAUSED_LOG_INTERVAL = 60.0

_TRACK_ID_LEN = 40
_ERROR_LEN = 500
_REASON_LEN = 200


def new_expiry(seconds: float = TTL_SECONDS) -> str:
    return _future_str(seconds)


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _future_str(seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + seconds))


def _parse_ts(value: str) -> float:
    from datetime import datetime, timezone
    try:
        return datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def out_track_id(user_id: int | str, kind: str, repo_key: str, issue_number: int,
                 channel_type: str, installation_id: str, event_key: str = "") -> str:
    import hashlib
    uid = norm_uid(user_id or 0)
    raw = f"{uid}|{kind or ''}|{repo_key or ''}|{native_issue_number(issue_number or 0)}" \
          f"|{channel_type or ''}|{installation_id or ''}"
    if event_key:
        raw += f"|{event_key}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_TRACK_ID_LEN]


class _SharedConn:

    def __init__(self, conn):
        self._c = conn

    def execute(self, *args, **kwargs) -> Any:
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
    try:
        from src.kernel.db_registry import domain_db, domain_route

        if domain_route("mgmt") == "owner":
            shared = domain_db("mgmt")
            if shared is not None:
                return _SharedConn(shared)
    except Exception as e:
        log.warning(f"[outbox] mgmt owner conn unavailable, fallback to process db: {e}")
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    return _connect(default_db_path())



_WAKE_LOCK = threading.Lock()
_WAKE_EVENTS: set = set()


def _register_wake(loop, ev) -> None:
    with _WAKE_LOCK:
        _WAKE_EVENTS.add((loop, ev))


def _unregister_wake(loop, ev) -> None:
    with _WAKE_LOCK:
        _WAKE_EVENTS.discard((loop, ev))


def notify_outbox_wake() -> None:
    with _WAKE_LOCK:
        targets = list(_WAKE_EVENTS)
    for loop, ev in targets:
        try:
            loop.call_soon_threadsafe(ev.set)
        except Exception as exc:
            log.warning("[outbox] wake notify failed: %r", exc)
            dedup_metrics.outbox_poll_inc("wake_failed")


def enqueue(*, out_track_id: str, installation_id: str, channel_type: str,
            channel_chat_id: str, payload: dict, expires_at: str,
            status: str = "pending", last_error: str = "",
            replace: bool = False, chat_type: str = "p2p") -> bool:
    now = _now_str()
    verb = "INSERT OR REPLACE INTO" if replace else "INSERT OR IGNORE INTO"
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
        ok = (getattr(cur, "rowcount", 0) or 0) > 0
    finally:
        conn.close()
    if ok:
        notify_outbox_wake()
    return ok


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


def claim_batch(instance_id: str, *, now: Optional[str] = None, limit: int = BATCH_LIMIT,
                expired_out: Optional[list[dict]] = None,
                owned: Optional[list] = None) -> list[dict]:
    now = now or _now_str()
    if owned is None:
        owned = owned_installations(instance_id)
    if not owned:
        return []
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
                if expired_out is not None:
                    expired_out.append(row)
                continue
            cur = conn.execute(
                f"UPDATE {_TABLE} SET status='sending', updated_at=? "
                "WHERE out_track_id=? AND status='pending'",
                (now, row["out_track_id"]))
            if (getattr(cur, "rowcount", 0) or 0) == 0:
                continue
            out.append(row)
            if len(out) >= limit:
                break
        conn.commit()
    finally:
        conn.close()
    return out


def _pending_rows(now: str, limit: int, owned: Optional[list] = None) -> list[dict]:
    conn = _conn()
    try:
        params: list = [now]
        own_sql = ""
        if owned:
            pairs = owned[:50]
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
        cur = conn.execute(
            f"DELETE FROM {_TABLE} WHERE out_track_id IN ({q}) "
            "AND status IN ('sent','failed','expired')", ids)
        conn.commit()
        return int(getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def expire_overdue(now: Optional[str] = None, *,
                   expired_out: Optional[list[dict]] = None) -> int:
    now = now or _now_str()
    conn = _conn()
    try:
        if expired_out is not None:
            rows = conn.execute(
                f"SELECT {_COLS} FROM {_TABLE} "
                "WHERE status IN ('pending','sending') AND expires_at<>'' AND expires_at<=?",
                (now,)).fetchall()
            expired_out.extend(_row_to_dict(r) for r in rows or [])
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='expired', updated_at=? "
            "WHERE status IN ('pending','sending') AND expires_at<>'' AND expires_at<=?",
            (now, now))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()


def mark_failed_no_attempt(out_track_id: str, reason: str) -> bool:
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


def mark_dropped_many(out_track_ids, reason: str = "pref_off") -> int:
    tracks = [str(t) for t in out_track_ids if t]
    if not tracks:
        return 0
    conn = _conn()
    try:
        marks = ",".join("?" for _ in tracks)
        cur = conn.execute(
            f"UPDATE {_TABLE} SET status='failed', last_error=?, updated_at=? "
            f"WHERE out_track_id IN ({marks}) AND status IN ('pending','sending')",
            (str(reason or "pref_off")[:_ERROR_LEN], _now_str(), *tracks))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0)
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
    return _get(out_track_id)


def release_sending(out_track_id: str, retry_after: float = 0.0) -> bool:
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



def paused_retry_after(engine, rows: list[dict]) -> float:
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
        except Exception as e:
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
    idx = min(max(int(fail_streak), 1) - 1, len(CONSUMER_BACKOFF_STEPS) - 1)
    return poll_interval * CONSUMER_BACKOFF_STEPS[idx]


def _record_terminal_degradation(row: dict) -> None:
    """awaiting 通知终态未送达（重试耗尽/过期）时落降级事实，其他 kind 不记录。"""
    payload = row.get("payload") or {}
    if not isinstance(payload, dict):
        return
    from src.domains.runtime.im.notify import NOTIFY_KIND_AWAITING
    if str(payload.get("kind") or "") != NOTIFY_KIND_AWAITING:
        return
    repo_key = str(payload.get("repo_key") or "")
    if not repo_key:
        return
    from src.domains.insight.observability.notify_degraded import (
        NOTIFY_DEGRADED_KIND_AWAITING_INPUT, REASON_SEND_FAILED, record_notify_degraded)
    record_notify_degraded(
        repo_key=repo_key,
        issue_number=payload.get("issue_number") or 0,
        user_id=payload.get("user_id") or 0,
        reason=REASON_SEND_FAILED,
        kind=NOTIFY_DEGRADED_KIND_AWAITING_INPUT)


class OutboxConsumer:

    def __init__(self, engine, instance_id: str = "", *, poll_interval: float = POLL_INTERVAL):
        self._engine = engine
        self.instance_id = instance_id or getattr(engine, "instance_id", "") or ""
        self._poll_interval = poll_interval
        self._fail_streak = 0
        self._idle_streak = 0
        self._owned_cache: list = []
        self._owned_at = 0.0
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._stopped = asyncio.Event()
        self._paused_logged_count = 0
        self._paused_logged_at = 0.0

    def set_engine(self, engine) -> None:
        self._engine = engine
        self.instance_id = getattr(engine, "instance_id", "") or self.instance_id

    def _owned_snapshot(self) -> list:
        now = time.time()
        if not self._owned_cache or now - self._owned_at >= OWNED_CACHE_TTL_SECONDS:
            self._owned_cache = owned_installations(self.instance_id)
            self._owned_at = now
        return list(self._owned_cache)

    def _log_paused(self, count: int, retry_after: float) -> None:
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
        loop = asyncio.get_running_loop()
        _register_wake(loop, self._wake)
        try:
            while not self._stopped.is_set():
                self._wake.clear()
                wait = self._poll_interval
                try:
                    n = await self.run_once()
                    self._fail_streak = 0
                    if n:
                        self._idle_streak = 0
                    else:
                        self._idle_streak += 1
                        factor = 2 ** min(self._idle_streak - 1, 4)
                        wait = min(self._poll_interval * factor,
                                   MAX_IDLE_POLL_INTERVAL)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    dedup_metrics.outbox_poll_inc("error")
                    if getattr(e, "_db_open_logged", False):
                        log.debug("[outbox] consumer round skipped (db open failure already reported): %s", e)
                    else:
                        log.warning("[outbox] consumer round failed: %s", e)
                    self._fail_streak += 1
                    wait = consumer_backoff_seconds(self._poll_interval,
                                                     self._fail_streak)
                stop_wait = asyncio.create_task(self._stopped.wait())
                wake_wait = asyncio.create_task(self._wake.wait())
                try:
                    await asyncio.wait(
                        {stop_wait, wake_wait},
                        timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (stop_wait, wake_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(stop_wait, wake_wait,
                                         return_exceptions=True)
                if self._wake.is_set():
                    self._idle_streak = 0
                    self._wake.clear()
        finally:
            _unregister_wake(loop, self._wake)
        log.info("[outbox] consumer stopped")

    async def run_once(self) -> int:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("im.outbox.run_once", {
                "instance_id": self.instance_id or "unknown",
        }), feature_profile({"feature": "im.outbox", "operation": "run_once"}):
            return await self._run_once_impl()

    async def _run_once_impl(self) -> int:
        self._round = getattr(self, "_round", 0) + 1
        if (EXPIRE_EVERY_ROUNDS > 0
                and (self._round - 1) % EXPIRE_EVERY_ROUNDS == 0):
            expired_rows: list[dict] = []
            await asyncio.to_thread(expire_overdue, expired_out=expired_rows)
            for row in expired_rows:
                try:
                    await asyncio.to_thread(_record_terminal_degradation, row)
                except Exception as e:
                    log.warning("[outbox] record expired degradation failed: %s", e)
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
            engine = _resolve_engine_lazy()
            if engine is None:
                return 0
            self._engine = engine
            self.instance_id = getattr(engine, "instance_id", "") or self.instance_id
        instance_id = self.instance_id or getattr(engine, "instance_id", "")
        if not instance_id:
            return 0
        claim_expired: list[dict] = []
        owned = await asyncio.to_thread(self._owned_snapshot)
        rows = await asyncio.to_thread(claim_batch, instance_id,
                                       expired_out=claim_expired, owned=owned)
        for row in claim_expired:
            try:
                await asyncio.to_thread(_record_terminal_degradation, row)
            except Exception as e:
                log.warning("[outbox] record expired degradation failed: %s", e)
        if not rows:
            dedup_metrics.outbox_poll_inc("idle")
            return 0
        dedup_metrics.outbox_poll_inc("claimed")
        from src.domains.runtime.im.notify import (_deliver, build_cards_from_payload,
                                                 pref_denied_many)
        sent: list[str] = []
        failed: list[tuple[str, str]] = []
        paused_skips: list[dict] = []
        degraded_marks: list[dict] = []
        pref_dropped: list[str] = []
        _locks: dict[tuple, "asyncio.Lock"] = {}
        _pref_entries: list[tuple] = []
        _pref_row_ids: list[int] = []
        for _row in rows:
            _payload = _row.get("payload") or {}
            _uid = norm_uid(_payload.get("user_id") or 0)
            if _uid:
                _pref_entries.append((
                    _uid,
                    str(_payload.get("repo_key") or ""),
                    str(_payload.get("kind") or "task"),
                ))
                _pref_row_ids.append(id(_row))
        _pref_denied_by_row: dict[int, bool] = {}
        if _pref_entries:
            try:
                _flags = await asyncio.to_thread(pref_denied_many, _pref_entries)
                _pref_denied_by_row = dict(zip(_pref_row_ids, _flags))
            except Exception as _e:
                log.debug("[outbox] pref batch check skipped: %s", _e)

        async def _deliver_one(_row):
            _payload = _row.get("payload") or {}
            _chat = _row.get("channel_chat_id") or ""
            if _pref_denied_by_row.get(id(_row)):
                return _row, _payload, _chat, False, False, "pref_off"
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
            if reason == "pref_off":
                pref_dropped.append(row["out_track_id"])
            elif ok:
                sent.append(row["out_track_id"])
                if degraded:
                    degraded_marks.append({"chat_id": chat_id,
                                           "conv": payload.get("conv_id") or "",
                                           "repo_key": payload.get("repo_key", ""),
                                           "issue_number": native_issue_number(payload.get("issue_number") or 0)})
            elif reason == "channel_paused":
                paused_skips.append(row)
            else:
                failed.append((row["out_track_id"], reason or "send_failed"))

        if sent:
            await asyncio.to_thread(mark_sent_many, sent)
        if pref_dropped:
            try:
                await asyncio.to_thread(mark_dropped_many, pref_dropped, "pref_off")
            except Exception as e:
                log.warning("[outbox] mark dropped rows failed (%s tracks): %s",
                            len(pref_dropped), e)
        if paused_skips:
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
            row_by_track = {row["out_track_id"]: row for row, *_ in results}
            for track, reason in failed:
                status = statuses.get(track, "")
                log.info("[outbox] deliver failed track=%s reason=%s -> %s",
                         track, reason, status)
                if status == "failed" and track in row_by_track:
                    try:
                        await asyncio.to_thread(_record_terminal_degradation,
                                                row_by_track[track])
                    except Exception as e:
                        log.warning("[outbox] record terminal degradation failed track=%s: %s",
                                    track, e)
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
                pass
            except Exception as _e:
                log.debug(f"src/domains/runtime/im/outbox.py best-effort skipped: {_e}")
        self._task = None

    def spawn(self) -> asyncio.Task:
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
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    consumer = OutboxConsumer(engine)
    consumer.spawn()
    return consumer


def attach_outbox_consumer(app, engine) -> Optional[OutboxConsumer]:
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
    "mark_failed_no_attempt", "mark_dropped_many", "requeue_for_retry",
    "expire_overdue", "counts", "recent_undelivered", "list_rows", "get_row",
    "out_track_id", "lease_owner_of",
    "POLL_INTERVAL", "BATCH_LIMIT", "MAX_ATTEMPTS", "TTL_SECONDS",
]
