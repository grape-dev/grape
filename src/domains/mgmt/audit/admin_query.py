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
    keyword_condition,
    map_row,
    normalize_time,
)

_SELECT_COLUMNS = (
    "id, seq, event_uid, event_type, domain, actor_id, actor_type,"
    " operator_id, subject_id, op_type, target_type, target_id, repo_key, ip,"
    " method, route, operation_id, status, result, duration_ms, error_code,"
    " source, user_agent, trace_id, span_id, request_id, ts_utc, created_at,"
    " hash_version, detail"
)
_ADMIN_FIELDS = {
    "id": "id",
    "seq": "seq",
    "eventUid": "event_uid",
    "eventType": "event_type",
    "domain": "domain",
    "opType": "op_type",
    "actorId": "actor_id",
    "actorType": "actor_type",
    "operatorId": "operator_id",
    "subjectId": "subject_id",
    "targetType": "target_type",
    "targetId": "target_id",
    "repoKey": "repo_key",
    "ip": "ip",
    "method": "method",
    "route": "route",
    "operationId": "operation_id",
    "status": "status",
    "result": "result",
    "durationMs": "duration_ms",
    "errorCode": "error_code",
    "source": "source",
    "userAgent": "user_agent",
    "traceId": "trace_id",
    "spanId": "span_id",
    "requestId": "request_id",
    "tsUtc": "ts_utc",
    "createdAt": "created_at",
    "hashVersion": "hash_version",
    "detail": "detail",
    "prevHash": "prev_hash",
    "currHash": "curr_hash",
}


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
    plain = map_row(raw, _ADMIN_FIELDS)
    item: dict[str, Any] = {
        "id": as_int(plain.get("id")),
        "seq": as_int(plain.get("seq")),
        "eventUid": plain.get("eventUid"),
        "eventType": plain.get("eventType"),
        "domain": plain.get("domain"),
        "opType": plain.get("opType"),
        "actorId": plain.get("actorId"),
        "actorUsername": None,
        "actorType": plain.get("actorType"),
        "operatorId": plain.get("operatorId"),
        "subjectId": plain.get("subjectId"),
        "subjectUsername": None,
        "targetType": plain.get("targetType"),
        "targetId": plain.get("targetId"),
        "repoKey": plain.get("repoKey"),
        "ip": mask_ip(plain.get("ip")),
        "method": plain.get("method"),
        "route": plain.get("route"),
        "operationId": plain.get("operationId"),
        "status": as_int(plain.get("status")),
        "result": plain.get("result"),
        "durationMs": as_int(plain.get("durationMs")),
        "errorCode": plain.get("errorCode"),
        "source": plain.get("source"),
        "userAgent": plain.get("userAgent"),
        "traceId": plain.get("traceId"),
        "spanId": plain.get("spanId"),
        "requestId": plain.get("requestId"),
        "tsUtc": plain.get("tsUtc"),
        "createdAt": plain.get("createdAt"),
        "hashVersion": as_int(plain.get("hashVersion")),
        "detail": plain.get("detail"),
    }
    if include_hashes:
        item["prevHash"] = plain.get("prevHash")
        item["currHash"] = plain.get("currHash")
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


def query(conn: Any, *, size: int = QUERY_DEFAULT_LIMIT, after_id: Any = None,
          domain: str = "", event_type: str = "", actor: str = "",
          actor_scope: str = "", result: str = "", op_type: str = "",
          target_type: str = "", target_id: str = "", trace_id: str = "",
          keyword: str = "", since: str = "", until: str = "") -> dict[str, Any]:
    n = max(1, min(as_int(size) or QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT))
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
        list_params = list(params)
        list_params.append(n + 1)
        cur.execute(
            f"SELECT {_SELECT_COLUMNS} FROM audit_logs" + where_sql
            + " ORDER BY id DESC LIMIT ?",
            tuple(list_params),
        )
        columns = [desc[0] for desc in (cur.description or [])]
        rows = cur.fetchall()
    finally:
        cur.close()
    has_more = len(rows) > n
    rows = rows[:n]
    items = [_row_to_item(dict(zip(columns, row))) for row in rows]
    _usernames(conn, items)
    return {
        "items": items,
        "limit": n,
        "size": n,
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
