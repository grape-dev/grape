from __future__ import annotations

from typing import Any

from src.kernel.audit.config import QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT
from src.kernel.config import log
from src.kernel.audit.privacy import encrypt_field, mask_ip, unprotect_row

from .query import _normalize_time

_KEYWORD_FIELDS = (
    "event_type", "event_uid", "operation_id", "route", "method",
    "target_type", "target_id", "repo_key", "actor_id", "subject_id",
    "ip", "trace_id", "request_id", "domain", "result", "op_type", "source",
)
_SELECT_COLUMNS = (
    "id, seq, event_uid, event_type, domain, actor_id, actor_type,"
    " operator_id, subject_id, op_type, target_type, target_id, repo_key, ip,"
    " method, route, operation_id, status, result, duration_ms, error_code,"
    " source, user_agent, trace_id, span_id, request_id, ts_utc, created_at,"
    " hash_version, detail"
)


def _add_in(where: list[str], params: list[Any], column: str, value: str) -> None:
    if not value:
        return
    values = [item.strip() for item in str(value).split(",") if item.strip()]
    if not values:
        return
    where.append(f"{column} IN ({','.join('?' for _ in values)})")
    params.extend(values)


def _add_eq(where: list[str], params: list[Any], column: str, value: str) -> None:
    if value and str(value).strip():
        where.append(f"{column} = ?")
        params.append(str(value).strip())


def _add_eq_encrypted(where: list[str], params: list[Any], column: str, value: str) -> None:
    if not value or not str(value).strip():
        return
    raw = str(value).strip()
    encrypted = encrypt_field(raw)
    if encrypted and encrypted != raw:
        where.append(f"({column} = ? OR {column} = ?)")
        params.extend([raw, encrypted])
    else:
        where.append(f"{column} = ?")
        params.append(raw)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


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
    raw = unprotect_row(raw)
    item: dict[str, Any] = {
        "id": _int(raw.get("id")),
        "seq": _int(raw.get("seq")),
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
        "status": _int(raw.get("status")),
        "result": raw.get("result"),
        "durationMs": _int(raw.get("duration_ms")),
        "errorCode": raw.get("error_code"),
        "source": raw.get("source"),
        "userAgent": raw.get("user_agent"),
        "traceId": raw.get("trace_id"),
        "spanId": raw.get("span_id"),
        "requestId": raw.get("request_id"),
        "tsUtc": raw.get("ts_utc"),
        "createdAt": raw.get("created_at"),
        "hashVersion": _int(raw.get("hash_version")),
        "detail": raw.get("detail"),
    }
    if include_hashes:
        item["prevHash"] = raw.get("prev_hash")
        item["currHash"] = raw.get("curr_hash")
    return item


def _add_actor_filter(conn: Any, where: list[str], params: list[Any], actor: str) -> None:
    like = f"%{actor.strip()}%"
    clause = (
        "(actor_id LIKE ? OR operator_id LIKE ?"
        " OR EXISTS (SELECT 1 FROM grape_accounts g"
        " WHERE g.id = audit_logs.actor_id AND g.username LIKE ?)"
    )
    params.extend([like, like, like])
    encrypted_ids: list[str] = []
    exact = encrypt_field(actor.strip())
    if exact:
        encrypted_ids.append(exact)
    try:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT id FROM grape_accounts WHERE username LIKE ? OR id LIKE ?",
                (like, like),
            )
            account_ids = [str(row[0]) for row in cur.fetchall()]
        finally:
            cur.close()
    except Exception as exc:
        log.warning(f"audit admin query actor lookup failed: {exc}")
        account_ids = []
    for account_id in account_ids:
        encrypted = encrypt_field(account_id)
        if encrypted and encrypted not in encrypted_ids:
            encrypted_ids.append(encrypted)
    if encrypted_ids:
        placeholders = ",".join("?" for _ in encrypted_ids)
        clause += (
            f" OR actor_id IN ({placeholders})"
            f" OR operator_id IN ({placeholders})"
            f" OR subject_id IN ({placeholders})"
        )
        params.extend(encrypted_ids * 3)
    where.append(clause + ")")


def _keyword_condition(term: str) -> tuple[str, list[str]]:
    like = f"%{term}%"
    clauses = [f"{field} LIKE ?" for field in _KEYWORD_FIELDS]
    clauses.append(
        "EXISTS (SELECT 1 FROM grape_accounts g"
        " WHERE (g.id = audit_logs.actor_id OR g.id = audit_logs.subject_id)"
        " AND g.username LIKE ?)"
    )
    return "(" + " OR ".join(clauses) + ")", [like] * len(clauses)


def _build_where(conn: Any, *, domain: str, event_type: str, actor: str,
                 actor_scope: str, result: str, op_type: str, target_type: str,
                 target_id: str, trace_id: str, keyword: str, since: str,
                 until: str) -> tuple[list[str], list[Any]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []
    _add_in(where, params, "domain", domain)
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
        _add_actor_filter(conn, where, params, actor)
    _add_in(where, params, "result", result)
    _add_in(where, params, "op_type", op_type)
    _add_eq(where, params, "target_type", target_type)
    _add_eq_encrypted(where, params, "target_id", target_id)
    if trace_id and trace_id.strip():
        where.append("trace_id LIKE ?")
        params.append(f"%{trace_id.strip()}%")
    if since:
        where.append("created_at >= ?")
        params.append(_normalize_time(since))
    if until:
        where.append("created_at <= ?")
        params.append(_normalize_time(until, end=True))
    if keyword and keyword.strip():
        for term in keyword.strip().split():
            clause, term_params = _keyword_condition(term)
            where.append(clause)
            params.extend(term_params)
    return where, params


def query(conn: Any, *, page: int = 0, size: int = QUERY_DEFAULT_LIMIT,
          after_id: Any = None, domain: str = "", event_type: str = "", actor: str = "",
          actor_scope: str = "", result: str = "", op_type: str = "",
          target_type: str = "", target_id: str = "", trace_id: str = "",
          keyword: str = "", since: str = "", until: str = "") -> dict[str, Any]:
    n = max(1, min(_int(size) or QUERY_DEFAULT_LIMIT, QUERY_MAX_LIMIT))
    p = max(0, _int(page))
    where, params = _build_where(
        conn, domain=domain, event_type=event_type, actor=actor,
        actor_scope=actor_scope, result=result, op_type=op_type,
        target_type=target_type, target_id=target_id, trace_id=trace_id,
        keyword=keyword, since=since, until=until,
    )
    cursor = _int(after_id)
    if cursor > 0:
        where.append("id < ?")
        params.append(cursor)
    where_sql = " WHERE " + " AND ".join(where)
    cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM audit_logs" + where_sql, tuple(params))
        total = int(cur.fetchone()[0] or 0)
        list_params = list(params)
        list_params.extend([n, 0 if cursor > 0 else p * n])
        cur.execute(
            f"SELECT {_SELECT_COLUMNS} FROM audit_logs" + where_sql
            + " ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(list_params),
        )
        columns = [desc[0] for desc in (cur.description or [])]
        rows = cur.fetchall()
    finally:
        cur.close()
    items = [_row_to_item(dict(zip(columns, row))) for row in rows]
    _usernames(conn, items)
    has_more = (p + 1) * n < total if cursor <= 0 else False
    return {
        "items": items,
        "limit": n,
        "size": n,
        "page": p,
        "total": total,
        "totalPages": 0 if total == 0 else (total + n - 1) // n,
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
