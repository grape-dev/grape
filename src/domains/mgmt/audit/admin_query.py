from __future__ import annotations

from typing import Any

from src.kernel.audit.config import QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT
from src.kernel.audit.privacy import mask_ip
from src.kernel.config import log

from .common import (
    add_actor_filter,
    add_eq,
    add_eq_encrypted,
    add_in,
    as_int,
    decrypt_row,
    keyword_condition,
    normalize_time,
)

_SELECT_COLUMNS = (
    "id, seq, event_uid, event_type, domain, actor_id, actor_type,"
    " operator_id, subject_id, op_type, target_type, target_id, repo_key, ip,"
    " method, route, operation_id, status, result, duration_ms, error_code,"
    " source, user_agent, trace_id, span_id, request_id, ts_utc, created_at,"
    " hash_version, detail"
)


def _usernames(conn: Any, items: list[dict[str, Any]]) -> None:
    ids = sorted({
        str(value) for item in items
        for value in (item.get("actorId"), item.get("subjectId"))
        if value and str(value) != "0"
    })
    if not ids:
        return
    try:
        cur = conn.cursor()
        try:
            placeholders = ",".join("?" for _ in ids)
            cur.execute(
                f"SELECT id, username FROM grape_accounts WHERE id IN ({placeholders})",
                tuple(ids),
            )
            names = {str(row[0]): row[1] for row in cur.fetchall()}
        finally:
            cur.close()
    except Exception as exc:
        log.warning(f"audit admin query username lookup failed: {exc}")
        names = {}
    for item in items:
        if item.get("actorId"):
            item["actorUsername"] = names.get(str(item["actorId"]))
        if item.get("subjectId"):
            item["subjectUsername"] = names.get(str(item["subjectId"]))


def _row_to_item(raw: dict[str, Any], *, include_hashes: bool = False) -> dict[str, Any]:
    raw = decrypt_row(raw)
    item: dict[str, Any] = {
        "id": as_int(raw.get("id")),
        "seq": as_int(raw.get("seq")),
        "eventUid": raw.get("event_uid"),
        "eventType": raw.get("event_type"),
        "domain": raw.get("domain"),
        "opType": raw.get("op_type"),
        "actorId": raw.get("actor_id"),
        "actorUsername": None,
        "actorType": raw.get("actor_type"),
        "operatorId": raw.get("operator_id"),
        "subjectId": raw.get("subject_id"),
        "subjectUsername": None,
        "targetType": raw.get("target_type"),
        "targetId": raw.get("target_id"),
        "repoKey": raw.get("repo_key"),
        "ip": mask_ip(raw.get("ip")),
        "method": raw.get("method"),
        "route": raw.get("route"),
        "operationId": raw.get("operation_id"),
        "status": as_int(raw.get("status")),
        "result": raw.get("result"),
        "durationMs": as_int(raw.get("duration_ms")),
        "errorCode": raw.get("error_code"),
        "source": raw.get("source"),
        "userAgent": raw.get("user_agent"),
        "traceId": raw.get("trace_id"),
        "spanId": raw.get("span_id"),
        "requestId": raw.get("request_id"),
        "tsUtc": raw.get("ts_utc"),
        "createdAt": raw.get("created_at"),
        "hashVersion": as_int(raw.get("hash_version")),
        "detail": raw.get("detail"),
    }
    if include_hashes:
        item["prevHash"] = raw.get("prev_hash")
        item["currHash"] = raw.get("curr_hash")
    return item


def _build_where(conn: Any, *, domain: str, event_type: str, actor: str,
                 actor_scope: str, result: str, op_type: str, target_type: str,
                 target_id: str, trace_id: str, keyword: str, since: str,
                 until: str) -> tuple[list[str], list[Any]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []
    add_in(where, params, "domain", domain)
    scope = (actor_scope or "").strip().lower()
    if scope == "user":
        where.append("actor_type IN ('user','admin','session')")
    elif scope == "system":
        where.append("(actor_type IN ('system','worker','anonymous')"
                     " OR actor_type IS NULL OR actor_type = '')")
    if event_type and event_type.strip():
        like = f"%{event_type.strip()}%"
        where.append("(event_type LIKE ? OR operation_id LIKE ? OR route LIKE ?)")
        params.extend([like, like, like])
    if actor and actor.strip():
        add_actor_filter(conn, where, params, actor)
    add_in(where, params, "result", result)
    add_in(where, params, "op_type", op_type)
    add_eq(where, params, "target_type", target_type)
    add_eq_encrypted(where, params, "target_id", target_id)
    if trace_id and trace_id.strip():
        where.append("trace_id LIKE ?")
        params.append(f"%{trace_id.strip()}%")
    if since:
        where.append("created_at >= ?")
        params.append(normalize_time(since))
    if until:
        where.append("created_at <= ?")
        params.append(normalize_time(until, end=True))
    if keyword and keyword.strip():
        for term in keyword.strip().split():
            clause, term_params = keyword_condition(conn, term)
            where.append(clause)
            params.extend(term_params)
    return where, params


def query(conn: Any, *, page: int = 0, size: int = QUERY_DEFAULT_LIMIT,
          after_id: Any = None, domain: str = "", event_type: str = "", actor: str = "",
          actor_scope: str = "", result: str = "", op_type: str = "",
          target_type: str = "", target_id: str = "", trace_id: str = "",
          keyword: str = "", since: str = "", until: str = "") -> dict[str, Any]:
    n = max(1, min(as_int(size) or QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT))
    p = max(0, as_int(page))
    where, params = _build_where(
        conn, domain=domain, event_type=event_type, actor=actor,
        actor_scope=actor_scope, result=result, op_type=op_type,
        target_type=target_type, target_id=target_id, trace_id=trace_id,
        keyword=keyword, since=since, until=until,
    )
    cursor = as_int(after_id)
    if cursor > 0:
        where.append("id < ?")
        params.append(cursor)
    where_sql = " WHERE " + " AND ".join(where)
    cur = conn.cursor()
    try:
        if cursor > 0:
            list_params = list(params)
            list_params.append(n + 1)
            cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM audit_logs" + where_sql
                + " ORDER BY id DESC LIMIT ?",
                tuple(list_params),
            )
            columns = [desc[0] for desc in (cur.description or [])]
            rows = cur.fetchall()
            has_more = len(rows) > n
            rows = rows[:n]
            total = None
            total_pages = None
        else:
            cur.execute("SELECT COUNT(*) FROM audit_logs" + where_sql, tuple(params))
            total = int(cur.fetchone()[0] or 0)
            list_params = list(params)
            list_params.extend([n, p * n])
            cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM audit_logs" + where_sql
                + " ORDER BY id DESC LIMIT ? OFFSET ?",
                tuple(list_params),
            )
            columns = [desc[0] for desc in (cur.description or [])]
            rows = cur.fetchall()
            has_more = (p + 1) * n < total
            total_pages = 0 if total == 0 else (total + n - 1) // n
    finally:
        cur.close()
    items = [_row_to_item(dict(zip(columns, row))) for row in rows]
    _usernames(conn, items)
    return {
        "items": items,
        "limit": n,
        "size": n,
        "page": p,
        "total": total,
        "totalPages": total_pages,
        "hasMore": has_more,
        "nextCursor": items[-1]["id"] if has_more and items else None,
    }


def get(conn: Any, log_id: int) -> dict[str, Any] | None:
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM audit_logs WHERE id = ?", (log_id,))
        row = cur.fetchone()
        if not row:
            return None
        columns = [desc[0] for desc in (cur.description or [])]
    finally:
        cur.close()
    item = _row_to_item(dict(zip(columns, row)), include_hashes=True)
    _usernames(conn, [item])
    return item
