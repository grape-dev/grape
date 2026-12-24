"""L2 只读查询：时间窗 + 域/主体/事件/对象/trace 过滤 + id 键集分页。

刻意不做：全量 COUNT(*)（大表必慢）、detail LIKE 全文检索（无索引）、OFFSET 深分页。
返回前做二次脱敏（写入时已脱敏；这里兜住历史/旁路写入的原文）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from src.kernel.audit.config import QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT
from src.kernel.audit.mask import mask_payload

#: 历史 event_type=admin_config_saved 的查询兼容映射（#7887）：新写入按真实动作
#: 落 event_type，但管理台旧筛选/看板仍按 admin_config_saved 过滤，需一并命中。
ADMIN_CONFIG_LEGACY_EVENT_TYPES = frozenset({
    "admin_config_saved", "admin_config_updated",
    "admin_job_redriven", "admin_job_redrive_failed",
    "admin_template_published", "admin_template_publish_failed",
    "admin_template_disabled", "admin_template_deleted",
    "admin_template_cleanup_missing", "admin_templates_scanned",
    "admin_scan_job_enqueued", "admin_scan_job_wait_failed",
    "admin_probe_job_enqueued",
    "admin_worker_renamed", "admin_worker_disabled", "admin_worker_enabled",
    "admin_worker_device_reset", "admin_worker_reissue_failed",
    "admin_worker_disable_failed", "admin_worker_enable_failed",
    "admin_worker_revoke_credential_delete_failed",
    "admin_worker_revoke_relay_reclaim_failed",
    "admin_provider_created", "admin_provider_updated", "admin_provider_deleted",
    "admin_provider_disabled_on_revoke", "admin_provider_observe_enqueued",
    "admin_sandbox_kill_enqueued", "admin_sandbox_kill_failed",
    "admin_system_llm_created", "admin_system_llm_updated",
    "admin_system_llm_enabled", "admin_system_llm_disabled",
    "admin_system_llm_deleted",
})

_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?$")
MAX_LIMIT = QUERY_MAX_LIMIT
DEFAULT_LIMIT = QUERY_DEFAULT_LIMIT
_EXPORT_COLUMNS = (
    "id", "seq", "event_type", "domain", "actor_id", "actor_type", "subject_id",
    "op_type", "target_type", "target_id", "repo_key", "ip", "method", "route", "operation_id",
    "status", "result", "duration_ms", "error_code", "source", "user_agent",
    "trace_id", "span_id", "request_id", "ts_utc", "created_at", "hash_version",
    "prev_hash", "curr_hash",
)


def _normalize_time(value: str, *, end: bool = False) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if not _SINCE_RE.fullmatch(s):
        raise ValueError("time must be YYYY-MM-DD or YYYY-MM-DD HH:MM:SS")
    s = s.replace("T", " ")
    fmt = "%Y-%m-%d" if len(s) == 10 else "%Y-%m-%d %H:%M:%S"
    try:
        datetime.strptime(s, fmt)
    except ValueError as exc:
        raise ValueError("time must be a real YYYY-MM-DD[ HH:MM:SS]") from exc
    return s + (" 23:59:59" if end else " 00:00:00") if fmt == "%Y-%m-%d" else s


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def query(conn: Any, *, limit: int = DEFAULT_LIMIT, after_id: Any = None,
          since: str = "", until: str = "", domain: str = "", actor: str = "",
          event_type: str = "", operation_id: str = "", result: str = "",
          target_type: str = "", target_id: str = "", trace_id: str = "",
          request_id: str = "", q: str = "", mask: bool = True,
          hmac_secret: bytes | None = None) -> dict:
    """按 id 倒序返回一页；`next_cursor` 传回做下一页（NULL 表示没有更多）。"""
    n = max(1, min(_as_int(limit, DEFAULT_LIMIT), MAX_LIMIT))
    where: list[str] = []
    params: list[Any] = []
    if since:
        where.append("created_at >= ?")
        params.append(_normalize_time(since))
    if until:
        where.append("created_at <= ?")
        params.append(_normalize_time(until, end=True))
    for column, value in (("domain", domain), ("actor_id", actor),
                          ("event_type", event_type), ("operation_id", operation_id),
                          ("result", result), ("target_type", target_type),
                          ("target_id", target_id), ("trace_id", trace_id),
                          ("request_id", request_id)):
        if value:
            if column in ("actor_id", "target_id"):
                from src.kernel.audit.privacy import encrypt_field

                encrypted = encrypt_field(value)
                raw = str(value)
                if encrypted and encrypted != raw:
                    where.append(f"({column} = ? OR {column} = ?)")
                    params.extend([encrypted, raw])
                else:
                    where.append(f"{column} = ?")
                    params.append(raw)
            else:
                if (column == "event_type"
                        and str(value) == "admin_config_saved"):
                    types = sorted(ADMIN_CONFIG_LEGACY_EVENT_TYPES)
                    where.append("event_type IN (" + ",".join("?" * len(types)) + ")")
                    params.extend(types)
                else:
                    where.append(f"{column} = ?")
                    params.append(str(value))
    if q:
        like = f"{str(q).strip()}%"
        where.append(
            "id IN (SELECT id FROM audit_logs WHERE event_type LIKE ? "
            "UNION SELECT id FROM audit_logs WHERE operation_id LIKE ? "
            "UNION SELECT id FROM audit_logs WHERE route LIKE ? "
            "UNION SELECT id FROM audit_logs WHERE target_id LIKE ?)"
        )
        params.extend([like] * 4)
    cursor = _as_int(after_id, 0) if after_id not in (None, "") else 0
    if cursor > 0:
        where.append("id < ?")
        params.append(cursor)
    sql = "SELECT * FROM audit_logs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(n + 1)

    cur = conn.cursor()
    try:
        cur.execute(sql, tuple(params))
        columns = [d[0] for d in (cur.description or [])]
        rows = cur.fetchall()
    finally:
        cur.close()

    has_more = len(rows) > n
    rows = rows[:n]
    items = [_row_to_item(columns, row, mask=mask, hmac_secret=hmac_secret)
             for row in rows]
    return {
        "items": items,
        "next_cursor": items[-1]["id"] if (has_more and items) else None,
        "limit": n,
        "has_more": has_more,
    }


def _row_to_item(columns: list[str], row: Any, *, mask: bool,
                 hmac_secret: bytes | None) -> dict:
    raw = dict(zip(columns, row))
    from src.kernel.audit.privacy import unprotect_row

    raw = unprotect_row(raw)
    item = {name: raw.get(name, "") for name in _EXPORT_COLUMNS}
    detail = raw.get("detail") or "{}"
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = {}
    if not isinstance(detail, dict):
        detail = {}
    item["detail"] = mask_payload(detail, hmac_secret=hmac_secret) if mask else detail
    item["id"] = _as_int(item.get("id"), 0)
    item["status"] = _as_int(item.get("status"), 0)
    item["duration_ms"] = _as_int(item.get("duration_ms"), 0)
    item["seq"] = _as_int(item.get("seq"), 0)
    item["hash_version"] = _as_int(item.get("hash_version"), 1)
    return item
