"""错误日志问题签名指纹库（`grape_t_obs_log_signatures`）。

巡检每轮把日志消息归一化成稳定 signature，按 signature 聚合计数：已映射到 issue 的
signature 只累计复发次数，未映射的才作为新建候选；本窗计数超过近窗基线阈值时告警。
本模块只做「归一化 / 指纹读写 / 单轮判定」，建单与历史 issue 检索由调用方执行。

归一化保留错误码、模块/组件前缀与常量文本，只把随实例变化的部分（trace/uuid/runtime_id、
URL、时间戳、数字）替换为占位符，使同族不同实例的多条消息落到同一 signature。
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.kernel.config import log

TABLE = "grape_t_obs_log_signatures"
MAX_SIGNATURE_LEN = 191  # vendor limit: MySQL utf8mb4 single-column index key width 767 bytes / 4
_LEVELS = ("WARNING", "ERROR", "CRITICAL")
SPIKE_MULTIPLIER: Any = os.environ.get("OBS_LOG_SPIKE_MULTIPLIER") or "<undecided: 需要各窗族计数分布与误报/漏报率测量>"
BASELINE_WINDOW: Any = os.environ.get("OBS_LOG_BASELINE_WINDOW") or "<undecided: 需要巡检窗口基线与复发周期测量>"
MIN_BASELINE_WINDOWS: Any = os.environ.get("OBS_LOG_MIN_BASELINE_WINDOWS") or "<undecided: 需要首窗噪声分布与最小成熟窗数测量>"
_SQL_PARAM_CHUNK = 500  # vendor limit: SQLite default SQLITE_MAX_VARIABLE_NUMBER=999

_METRICS: Optional[Dict[str, Any]] = None


def _metrics() -> Dict[str, Any]:
    global _METRICS
    if _METRICS is None:
        try:
            from prometheus_client import Counter, Gauge, Histogram
            from src.domains.insight.observability import registry
            _METRICS = {
                "runs": Counter(
                    "grape_obs_log_signature_patrol_runs_total",
                    "Log signature patrol runs by result", ["result"], registry=registry),
                "duration": Histogram(
                    "grape_obs_log_signature_patrol_duration_seconds",
                    "Log signature patrol run duration in seconds", registry=registry),
                "families": Counter(
                    "grape_obs_log_signature_families_total",
                    "Log signature families classified by kind", ["kind"], registry=registry),
                "last_ok": Gauge(
                    "grape_obs_log_signature_patrol_last_success_unixtime",
                    "Last successful log signature patrol unix timestamp", registry=registry),
            }
        except Exception as e:
            log.debug(f"obs log signatures metrics wiring skipped: {e}")
            _METRICS = {}
    return _METRICS

_COLUMNS = ("signature", "issue_number", "first_seen", "last_seen", "recur_count",
            "baseline_rate", "windows_seen", "last_count", "last_window",
            "source", "updated_by", "updated_at")

_URL_RE = re.compile(r"(?i)\b(?:https?|wss?|ftp)://[^\s'\"<>)\]}]+")
_QUERY_RE = re.compile(r"(?i)\?[^\s'\"<>)\]}]*")
_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.%~:+-]+/)*[\w.%~:+-]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_DATE_RE = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b")
_ID_KV_RE = re.compile(
    r"(?i)\b(trace[_-]?id|span[_-]?id|request[_-]?id|runtime[_-]?id|task[_-]?id|"
    r"session[_-]?id|user[_-]?id|correlation[_-]?id)\s*[=:]\s*[^\s,;\"']+")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])")
_WS_RE = re.compile(r"\s+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_message(message: str) -> str:
    """把一条日志消息归一化为稳定 signature。

    只保留错误码/组件前缀/常量文本；实例相关值替换为占位符。空消息归为 `unknown`。
    超长结果截断并附内容哈希，避免不同长消息在同一前缀处碰撞成同一签名。
    """
    text = str(message or "")
    text = _URL_RE.sub("<url>", text)
    text = _QUERY_RE.sub("<query>", text)
    text = _PATH_RE.sub("<path>", text)
    text = _UUID_RE.sub("<uuid>", text)
    text = _ISO_TS_RE.sub("<ts>", text)
    text = _DATE_RE.sub("<date>", text)
    text = _ID_KV_RE.sub(lambda m: f"{m.group(1).lower()}=<id>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("<n>", text)
    text = _WS_RE.sub(" ", text).strip()
    if not text:
        return "unknown"
    if len(text) > MAX_SIGNATURE_LEN:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        keep = MAX_SIGNATURE_LEN - len(digest) - 1
        text = f"{text[:keep]}~{digest}"
    return text


def signature_for(component: str, message: str) -> str:
    """组件前缀 + 归一化消息。组件是模块归属，保留它避免不同模块同文案被合并。"""
    comp = str(component or "").strip()
    sig = normalize_message(message)
    if comp:
        sig = f"{comp}|{sig}"
        if len(sig) > MAX_SIGNATURE_LEN:
            digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:8]
            sig = f"{sig[:MAX_SIGNATURE_LEN - len(digest) - 1]}~{digest}"
    return sig


def _migration_conn():
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    """建表（缺失才建，幂等）。返回 True=本次新建。"""
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_LOG_SIGNATURES_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if ds._table_present(c, TABLE):
        return False
    c.execute(_OBS_LOG_SIGNATURES_DDL)
    target.commit()
    return True


def verify_table(conn: Any = None) -> None:
    """后置校验：表在位才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"obs-log-signatures post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"obs-log-signatures post_check 通过：{TABLE} 在位")


def _row_dict(row: Any) -> Dict[str, Any]:
    return {
        "signature": str(row[0] or ""),
        "issue_number": int(row[1] or 0),
        "first_seen": str(row[2] or ""),
        "last_seen": str(row[3] or ""),
        "recur_count": int(row[4] or 0),
        "baseline_rate": float(row[5] or 0.0),
        "windows_seen": int(row[6] or 0),
        "last_count": int(row[7] or 0),
        "last_window": str(row[8] or ""),
        "source": str(row[9] or ""),
        "updated_by": str(row[10] or ""),
        "updated_at": str(row[11] or ""),
    }


_SELECT_COLS = ",".join(_COLUMNS)


def lookup(signature: str) -> Optional[Dict[str, Any]]:
    """取一条指纹映射；不存在返回 None。"""
    from src.kernel.db_registry import cursor_for

    with cursor_for("insight") as c:
        c.execute(f"SELECT {_SELECT_COLS} FROM {TABLE} WHERE signature=?", (signature,))
        row = c.fetchone()
    return _row_dict(row) if row else None


def bind_issue(signature: str, issue_number: int, *, source: str = "",
               updated_by: str = "") -> Dict[str, Any]:
    """把 signature 映射到 issue（人工/agent 回写入口）。

    已存在则更新映射，保留 first_seen 与历史计数；不存在则新建一条已映射记录。
    返回写入后的行。
    """
    from src.kernel.db_registry import cursor_for

    sig = str(signature or "").strip()
    if not sig:
        raise ValueError("signature 不能为空")
    issue = int(issue_number or 0)
    if issue <= 0:
        raise ValueError("issue_number 必须为正整数")
    now = _now_iso()
    with cursor_for("insight", write=True) as c:
        c.execute(f"SELECT {_SELECT_COLS} FROM {TABLE} WHERE signature=?", (sig,))
        row = c.fetchone()
        if row:
            c.execute(
                f"UPDATE {TABLE} SET issue_number=?, source=?, updated_by=?, updated_at=? "
                f"WHERE signature=?", (issue, source, updated_by, now, sig))
        else:
            c.execute(
                f"INSERT INTO {TABLE} ({_SELECT_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (sig, issue, now, now, 0, 0.0, 0, 0, "", source, updated_by, now))
        c.execute(f"SELECT {_SELECT_COLS} FROM {TABLE} WHERE signature=?", (sig,))
        saved = c.fetchone()
    return _row_dict(saved)


def list_signatures(*, limit: int = 100, offset: int = 0,
                    only_mapped: bool = False) -> List[Dict[str, Any]]:
    """按最近出现时间倒序列出指纹；`only_mapped=True` 只给已映射项。"""
    from src.kernel.db_registry import cursor_for

    where = "WHERE issue_number > 0 " if only_mapped else ""
    with cursor_for("insight") as c:
        c.execute(
            f"SELECT {_SELECT_COLS} FROM {TABLE} {where}"
            f"ORDER BY last_seen DESC LIMIT ? OFFSET ?",
            (max(1, int(limit)), max(0, int(offset))))
        return [_row_dict(r) for r in c.fetchall() or []]


def _config_float(raw: Any) -> Optional[float]:
    try:
        value = float(str(raw).strip())
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _config_int(raw: Any) -> Optional[int]:
    try:
        value = int(float(str(raw).strip()))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _rolling_baseline(prev_baseline: float, prev_windows: int, count: int) -> float:
    cap = _config_int(BASELINE_WINDOW)
    n = min(prev_windows + 1, cap) if cap else prev_windows + 1
    if n <= 1:
        return float(count)
    return float(prev_baseline) + (float(count) - float(prev_baseline)) / n


def _is_spike(count: int, prev: Dict[str, Any]) -> bool:
    min_windows = _config_int(MIN_BASELINE_WINDOWS)
    multiplier = _config_float(SPIKE_MULTIPLIER)
    if min_windows is None or multiplier is None:
        return False
    if prev["windows_seen"] < min_windows:
        return False
    base = float(prev["baseline_rate"])
    return float(count) > multiplier * base


def record_window(counts: Dict[str, int], *, window_key: str,
                  source: str = "patrol", updated_by: str = "",
                  now: Optional[str] = None) -> Dict[str, Any]:
    """落一窗聚合结果并给出处置分类。

    `counts` 是 `{signature: 本窗消息条数}`，`window_key` 标识窗口（同 key 重复调用
    不重复累计复发/基线，用于巡检循环重启后的幂等重放）。返回：
    - `skipped`：已映射 signature，本窗只累计复发（附 issue_number / recur_count）
    - `created`：本轮首次出现、尚未映射的新 signature（同窗重放仍归入此处）
    - `pending`：此前已出现但仍未映射的 signature（不重复告警）
    - `spikes`：已有记录的族本窗计数 > 基线阈值
    - `stats` / `summary`：每轮自证统计
    """
    from src.kernel.db_registry import cursor_for

    stamp = now or _now_iso()
    key = str(window_key or stamp)
    skipped: List[Dict[str, Any]] = []
    created: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    spikes: List[Dict[str, Any]] = []
    fetched = 0

    entries: List[Tuple[str, int]] = []
    for sig, raw_count in sorted((counts or {}).items()):
        sig = str(sig or "").strip()
        if not sig:
            continue
        entries.append((sig, max(0, int(raw_count or 0))))

    insert_sql = (
        f"INSERT INTO {TABLE} ({_SELECT_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
    update_sql = (
        f"UPDATE {TABLE} SET issue_number=?, first_seen=?, last_seen=?,"
        f" recur_count=?, baseline_rate=?, windows_seen=?, last_count=?,"
        f" last_window=?, source=?, updated_by=?, updated_at=? WHERE signature=?")

    with cursor_for("insight", write=True) as c:
        for offset in range(0, len(entries), _SQL_PARAM_CHUNK):
            chunk = entries[offset:offset + _SQL_PARAM_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            c.execute(
                f"SELECT {_SELECT_COLS} FROM {TABLE} WHERE signature IN ({placeholders})",
                tuple(sig for sig, _ in chunk))
            existing = {str(r[0] or ""): r for r in c.fetchall() or []}
            inserts: List[Tuple[Any, ...]] = []
            updates: List[Tuple[Any, ...]] = []
            for sig, count in chunk:
                fetched += count
                row = existing.get(sig)
                if not row:
                    baseline = float(count)
                    windows = 1
                    inserts.append(
                        (sig, 0, stamp, stamp, 0, baseline, windows, count, key,
                         source, updated_by, stamp))
                    created.append({"signature": sig, "count": count})
                    continue

                prev = _row_dict(row)
                same_window = prev["last_window"] == key
                new_state = dict(prev)
                new_state["last_seen"] = stamp
                new_state["last_count"] = count
                new_state["source"] = source or prev["source"]
                new_state["updated_by"] = updated_by or prev["updated_by"]
                new_state["updated_at"] = stamp
                if not same_window:
                    new_state["last_window"] = key
                    new_state["windows_seen"] = prev["windows_seen"] + 1
                    new_state["baseline_rate"] = _rolling_baseline(
                        prev["baseline_rate"], prev["windows_seen"], count)
                    if prev["issue_number"] > 0:
                        new_state["recur_count"] = prev["recur_count"] + 1
                updates.append(
                    (new_state["issue_number"], new_state["first_seen"],
                     new_state["last_seen"], new_state["recur_count"],
                     new_state["baseline_rate"], new_state["windows_seen"],
                     new_state["last_count"], new_state["last_window"],
                     new_state["source"], new_state["updated_by"],
                     new_state["updated_at"], sig))

                spike = not same_window and _is_spike(count, prev)
                if spike:
                    spikes.append({"signature": sig,
                                   "count": count,
                                   "baseline": round(float(prev["baseline_rate"]), 3),
                                   "issue_number": prev["issue_number"]})
                item = {"signature": sig, "count": count,
                        "issue_number": new_state["issue_number"],
                        "recur_count": new_state["recur_count"],
                        "windows_seen": new_state["windows_seen"]}
                if prev["issue_number"] > 0:
                    skipped.append(item)
                elif same_window and prev["windows_seen"] <= 1:
                    created.append({"signature": sig, "count": count})
                else:
                    pending.append(item)
            if inserts:
                c.executemany(insert_sql, inserts)
            if updates:
                c.executemany(update_sql, updates)

    stats = {
        "families": len(skipped) + len(created) + len(pending),
        "fetched": fetched,
        "skipped_families": len(skipped),
        "created": len(created),
        "pending": len(pending),
        "alerts": len(spikes),
        "spike_alerts": len(spikes),
        "window_key": key,
    }
    summary = (f"跳过 {stats['skipped_families']} 族 / 新建 {stats['created']} 条 / "
               f"告警 {stats['alerts']} 条")
    result = {"window_key": key, "window_at": stamp,
              "skipped": skipped, "created": created, "pending": pending,
              "spikes": spikes, "stats": stats, "summary": summary}
    if stats["families"]:
        log.info(f"obs log signatures: {summary}（抓取 {fetched} 条, "
                 f"待映射 {len(pending)}, 突增 {len(spikes)}）")
    return result


def aggregate_window(start_iso: str, end_iso: str) -> Dict[str, int]:
    """把 obs_log 在 [start, end) 内的 W/E 消息按 signature 聚合计数。"""
    from src.kernel.db_registry import cursor_for

    placeholders = ",".join("?" for _ in _LEVELS)
    counts: Dict[str, int] = {}
    with cursor_for("insight") as c:
        c.execute(
            f"SELECT component, msg, COUNT(*) FROM obs_log "
            f"WHERE ts >= ? AND ts < ? AND level IN ({placeholders}) "
            f"GROUP BY component, msg",
            (start_iso, end_iso, *_LEVELS))
        while True:
            rows = c.fetchmany(_SQL_PARAM_CHUNK)
            if not rows:
                break
            for comp, msg, n in rows:
                sig = signature_for(comp, msg)
                counts[sig] = counts.get(sig, 0) + int(n or 0)
    return counts


def cleanup(days: Optional[int] = None) -> int:
    """删除超过留存期未再出现的签名记录。"""
    if days is None:
        from src.domains.insight.observability.logs import RETENTION_DAYS
        days = RETENTION_DAYS
    from src.kernel.db_registry import cursor_for

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
    try:
        with cursor_for("insight", write=True) as c:
            c.execute(f"DELETE FROM {TABLE} WHERE last_seen < ?", (cutoff,))
            return int(c.rowcount or 0)
    except Exception as e:
        log.warning(f"obs log signatures cleanup failed: {e}")
        return 0


def patrol_once(interval_sec: int = 3600, *, now: Optional[datetime] = None,
                source: str = "patrol", updated_by: str = "") -> Dict[str, Any]:
    """跑一轮巡检：聚合上一窗 obs_log、落指纹库、返回处置分类与自证统计。

    `window_key` 取窗口结束时间按 `interval_sec` 对齐的桶号，重复调用同一桶不会重复
    累计复发次数与基线。
    """
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    interval = max(1, int(interval_sec))
    started = time.monotonic()
    with feature_span("obs.log_signatures.patrol", {"interval_sec": interval}), \
            feature_profile({"feature": "obs_log_signatures", "operation": "patrol_once"}):
        try:
            moment = now or datetime.now(timezone.utc)
            bucket = int(moment.timestamp()) // interval
            end = datetime.fromtimestamp(bucket * interval, tz=timezone.utc)
            start = end - timedelta(seconds=interval)
            window_key = f"bucket:{bucket}"
            counts = aggregate_window(start.isoformat(), end.isoformat())
            result = record_window(counts, window_key=window_key, source=source,
                                   updated_by=updated_by, now=end.isoformat())
            cleanup()
        except Exception as e:
            log.warning(f"obs log signatures patrol failed: {type(e).__name__}: {e}")
            p = _metrics()
            if p:
                try:
                    p["runs"].labels(result="error").inc()
                    p["duration"].observe(time.monotonic() - started)
                except Exception as me:
                    log.warning(f"obs log signatures error metric update failed: {me}")
            raise
        p = _metrics()
        if p:
            try:
                stats = result.get("stats") or {}
                p["runs"].labels(result="ok").inc()
                p["duration"].observe(time.monotonic() - started)
                p["families"].labels(kind="created").inc(int(stats.get("created") or 0))
                p["families"].labels(kind="pending").inc(int(stats.get("pending") or 0))
                p["families"].labels(kind="spikes").inc(int(stats.get("spike_alerts") or 0))
                p["last_ok"].set(datetime.now(timezone.utc).timestamp())
            except Exception as e:
                log.warning(f"obs log signatures success metric update failed: {e}")
        return result


__all__ = [
    "TABLE", "MAX_SIGNATURE_LEN", "SPIKE_MULTIPLIER", "BASELINE_WINDOW",
    "normalize_message", "signature_for", "ensure_table", "verify_table",
    "lookup", "bind_issue", "list_signatures", "record_window",
    "aggregate_window", "patrol_once", "cleanup",
]
