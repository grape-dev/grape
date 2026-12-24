from __future__ import annotations

import contextlib
import hashlib
import re
import time
import uuid

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

VALID_CTX_KINDS = ("brief", "policy", "decision")
VALID_LIFECYCLE = ("draft", "active", "deprecated")

_PUBLISH_LOCK_TIMEOUT = 10


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())



_SENSITIVE_PATTERNS = (
    ("private_key_block",
     re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{15,}\b")),
    ("generic_secret",
     re.compile(
         r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?key)\b"
         r"\s*[:=]\s*['\"]?[A-Za-z0-9_\-/+.]{8,}")),
)


def scan_sensitive_content(text: str) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for name, pattern in _SENSITIVE_PATTERNS:
        if pattern.search(text):
            hits.append(name)
    return hits


def content_limit_bytes() -> int:
    from src.domains.mgmt.routes import knowledge as _kr

    return int(getattr(_kr, "MAX_CONTENT_BYTES", 5 * 1024 * 1024))


def enforce_content_limit(content: str) -> None:
    limit = content_limit_bytes()
    if len((content or "").encode("utf-8")) > limit:
        from src.domains.mgmt.routes import knowledge as _kr

        raise HTTPException(
            status_code=400,
            detail={
                "code": 400,
                "error_code": "CONTENT_TOO_LARGE",
                "message": (f"正文不能超过 {_kr._format_content_limit(limit)}"
                            f"{_kr._CONTENT_LIMIT_CONFIG_HINT}"),
            },
        )


def ensure_publishable(*texts: str) -> None:
    hits: list[str] = []
    for text in texts:
        for name in scan_sensitive_content(text or ""):
            if name not in hits:
                hits.append(name)
    if hits:
        raise HTTPException(
            status_code=400,
            detail={
                "code": 400,
                "error_code": "SENSITIVE_CONTENT_REJECTED",
                "message": f"内容疑似包含明显凭据（{', '.join(hits)}），拒绝发布",
            },
        )




_LOCK_TABLE_TAGS = {
    "org_context": "ctx",
    "agent_shared_knowledge": "kn",
}


def _publish_lock_name(table: str, org_id: str, group: str) -> str:
    digest = hashlib.sha1((group or "").encode("utf-8")).hexdigest()[:16]
    tag = _LOCK_TABLE_TAGS.get(table, table[:3])
    return f"gop:{tag}:{str(org_id)}:{digest}"


@contextlib.contextmanager
def publish_guard(table: str, org_id: str, group: str):
    lock_name = _publish_lock_name(table, org_id, group)
    from src.kernel.session_manager import _is_mysql_backend

    dedicated = getattr(db, "dedicated_connection", None) if _is_mysql_backend() else None
    if dedicated is None:
        yield lock_name
        return

    conn = None
    try:
        conn = dedicated()
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, _PUBLISH_LOCK_TIMEOUT))
        row = cur.fetchone()
        if not row or int(row[0] or 0) != 1:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "PUBLISH_BUSY",
                "message": "该组织同类内容正在发布中，请稍后重试"})
        yield lock_name
    finally:
        if conn is not None:
            try:
                cur = conn.cursor()
                cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                cur.fetchone()
            except Exception as e:
                log.warning(f"[org_publish] RELEASE_LOCK failed: {e}")
            conn.close()



_CTX_COLS = (
    "id", "org_id", "kind", "ctx_key", "title", "content", "lifecycle_status",
    "version", "owner_id", "valid_until", "created_by", "updated_by",
    "created_at", "updated_at",
)


def _row_to_dict(row) -> dict:
    if row is None:
        return {}
    return {col: row[i] for i, col in enumerate(_CTX_COLS)}


def normalize_ctx_key(kind: str, ctx_key: str) -> str:
    if kind == "brief":
        return "brief"
    key = (ctx_key or "").strip()
    return key or "default"


def _schedule_repo_sync(org_id: str) -> None:
    try:
        from src.domains.mgmt.org_context_repo import schedule_sync
        schedule_sync(org_id)
    except Exception as e:
        log.warning(f"schedule org-context repo sync failed org={org_id}: {e}")


def upsert_context(org_id: str, kind: str, ctx_key: str, title: str, content: str,
                   *, owner_id: str = "", user_id: str = "") -> dict | None:
    key = normalize_ctx_key(kind, ctx_key)
    rows = find_contexts_by_key(org_id, kind, key)
    row = next((r for r in rows if r.get("ctx_key") == key
                and r.get("lifecycle_status") in ("active", "draft")), None)
    if row is None:
        row = next((r for r in rows if r.get("ctx_key") == key), None)
    if row:
        cid = str(row["id"] or "")
        if (row.get("title") or "") != title or (row.get("content") or "") != content:
            row = update_context(org_id, cid, title=title, content=content, user_id=user_id) or row
        if (row.get("lifecycle_status") or "") != "active":
            row = publish_context(org_id, cid, user_id=user_id) or row
        _schedule_repo_sync(org_id)
        return row
    created = create_context(org_id, kind, key, title, content,
                             owner_id=owner_id, user_id=user_id)
    if created and created.get("id"):
        created = publish_context(org_id, str(created["id"] or ""), user_id=user_id) or created
    _schedule_repo_sync(org_id)
    return created


def _select_sql(where: str) -> str:
    return f"SELECT {', '.join(_CTX_COLS)} FROM grape_t_org_context WHERE {where}"


def list_contexts(org_id: str, kind: str = "", status: str = "",
                  limit: int = 0, offset: int = 0) -> list[dict]:
    clauses = ["org_id=?"]
    params: list = [org_id]
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if status:
        clauses.append("lifecycle_status=?")
        params.append(status)
    sql = _select_sql(" AND ".join(clauses)) + " ORDER BY created_at DESC, version DESC"
    if limit and int(limit) > 0:
        sql += " LIMIT ? OFFSET ?"
        params.extend([max(1, int(limit)), max(0, int(offset or 0))])
    with db_lock:
        rows = db.cursor().execute(sql, params).fetchall()
    return [_row_to_dict(r) for r in rows]


def find_contexts_by_key(org_id: str, kind: str, ctx_key: str) -> list[dict]:
    with db_lock:
        rows = db.cursor().execute(
            _select_sql("org_id=? AND kind=? AND ctx_key=?") + " ORDER BY version DESC, created_at DESC",
            (org_id, kind, ctx_key),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_context(org_id: str, ctx_id: str) -> dict | None:
    with db_lock:
        row = db.cursor().execute(
            _select_sql("org_id=? AND id=?"), (org_id, ctx_id)
        ).fetchone()
    return _row_to_dict(row) if row else None


def create_context(org_id: str, kind: str, ctx_key: str, title: str, content: str,
                   owner_id: str = "", valid_until: str = "", user_id: str = "") -> dict:
    if kind not in VALID_CTX_KINDS:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_CONTEXT_KIND",
            "message": f"kind 必须是 {list(VALID_CTX_KINDS)} 之一"})
    enforce_content_limit(content)
    key = normalize_ctx_key(kind, ctx_key)
    now = _now()
    with db_lock:
        c = db.cursor()
        version = c.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM grape_t_org_context "
            "WHERE org_id=? AND kind=? AND ctx_key=?",
            (org_id, kind, key),
        ).fetchone()[0]
        row_id = uuid.uuid4().hex
        c.execute(
            "INSERT INTO grape_t_org_context "
            "(id, org_id, kind, ctx_key, title, content, lifecycle_status, version, "
            "owner_id, valid_until, created_by, updated_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?, 'draft', ?,?,?,?,?,?,?)",
            (row_id, org_id, kind, key, title or "", content or "", version,
             str(owner_id or ""), valid_until or "", str(user_id or ""),
             str(user_id or ""), now, now),
        )
        cid = str(row_id)
        db.commit()
    return get_context(org_id, cid)


def update_context(org_id: str, ctx_id: str, *, title: str | None = None,
                   content: str | None = None, owner_id: str | None = None,
                   valid_until: str | None = None, user_id: str = "") -> dict | None:
    row = get_context(org_id, ctx_id)
    if not row:
        return None
    if row["lifecycle_status"] == "deprecated":
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "INVALID_STATUS_TRANSITION",
            "message": "已废弃的上下文不可再更新"})
    if content is not None:
        enforce_content_limit(content)
        if row["lifecycle_status"] == "active":
            ensure_publishable(content)
    sets = []
    params: list = []
    if title is not None:
        sets.append("title=?"); params.append(title or "")
    if content is not None:
        sets.append("content=?"); params.append(content or "")
    if owner_id is not None:
        sets.append("owner_id=?"); params.append(str(owner_id or ""))
    if valid_until is not None:
        sets.append("valid_until=?"); params.append(valid_until or "")
    sets.append("updated_by=?"); params.append(str(user_id or ""))
    sets.append("updated_at=?"); params.append(_now())
    params.extend([org_id, ctx_id])
    with db_lock:
        db.cursor().execute(
            f"UPDATE grape_t_org_context SET {', '.join(sets)} WHERE org_id=? AND id=?",
            params,
        )
        db.commit()
    return get_context(org_id, ctx_id)


def _assert_publishable_status(status: str) -> None:
    if status in ("deprecated", "archived"):
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "INVALID_STATUS_TRANSITION",
            "message": f"状态为 {status} 的内容不可再发布"})


def publish_context(org_id: str, ctx_id: str, user_id: str = "") -> dict | None:
    row = get_context(org_id, ctx_id)
    if not row:
        return None
    _assert_publishable_status(row["lifecycle_status"])

    with publish_guard("org_context", org_id, f"{row['kind']}\x00{row['ctx_key']}"):
        with db_lock:
            c = db.cursor()
            current = c.execute(
                _select_sql("org_id=? AND id=?"), (org_id, ctx_id)).fetchone()
            if not current:
                return None
            ctx = _row_to_dict(current)
            _assert_publishable_status(ctx["lifecycle_status"])
            ensure_publishable(ctx.get("title", ""), ctx["content"])
            now = _now()
            c.execute(
                "UPDATE grape_t_org_context SET lifecycle_status='deprecated', updated_at=? "
                "WHERE org_id=? AND kind=? AND ctx_key=? AND lifecycle_status='active' AND id<>?",
                (now, org_id, ctx["kind"], ctx["ctx_key"], ctx_id),
            )
            c.execute(
                "UPDATE grape_t_org_context SET lifecycle_status='active', updated_by=?, updated_at=? "
                "WHERE id=?",
                (str(user_id or ""), now, ctx_id),
            )
            db.commit()
    return get_context(org_id, ctx_id)


def deprecate_context(org_id: str, ctx_id: str, user_id: str = "") -> dict | None:
    row = get_context(org_id, ctx_id)
    if not row:
        return None
    with db_lock:
        db.cursor().execute(
            "UPDATE grape_t_org_context SET lifecycle_status='deprecated', updated_by=?, "
            "updated_at=? WHERE org_id=? AND id=?",
            (str(user_id or ""), _now(), org_id, ctx_id),
        )
        db.commit()
    return get_context(org_id, ctx_id)


def delete_context(org_id: str, ctx_id: str) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_org_context WHERE org_id=? AND id=?", (org_id, ctx_id))
        deleted = c.rowcount > 0
        db.commit()
    return deleted
