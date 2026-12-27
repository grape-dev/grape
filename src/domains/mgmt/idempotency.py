from __future__ import annotations

import hashlib
import json
import time
from typing import NamedTuple

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse, Response

from src.kernel.config import log

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

STATUS_IN_FLIGHT = "in_flight"
STATUS_DONE = "done"

MSG_IDEMPOTENCY_IN_FLIGHT = (
    "同键请求正在执行中：请等待本次完成，或按 504 uncertain 回读指引先核对落地状态"
    "（禁止盲重试；接管窗口外的 in_flight 记录可带原键重试）")
MSG_IDEMPOTENCY_KEY_CONFLICT = (
    "Idempotency-Key 已被不同请求体使用：同一键只能绑定同一逻辑操作"
    "（同 body 重试请保持请求体一致，或换新键）")


class IdemScope(NamedTuple):
    repo_key: str
    method: str
    path: str
    key: str

_TTL_SECONDS = 24 * 3600
_IN_FLIGHT_STALE_SECONDS = 120

_TABLE_READY_CONN = None
_last_cleanup_day = ""


def _ensure_table():
    global _TABLE_READY_CONN
    from src.kernel.session_manager import db, db_lock
    if _TABLE_READY_CONN is db:
        return
    with db_lock:
        db.execute("""
            CREATE TABLE IF NOT EXISTS grape_t_idempotency_keys (
                repo_key TEXT NOT NULL,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                idem_key TEXT NOT NULL,
                request_fingerprint TEXT DEFAULT '',
                status TEXT DEFAULT 'in_flight',
                response_status INTEGER DEFAULT 0,
                response_body TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                PRIMARY KEY (repo_key, method, path, idem_key)
            )
        """)
        db.commit()
        _TABLE_READY_CONN = db


ensure_table = _ensure_table


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(s: str) -> float:
    from datetime import datetime
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return 0.0


def _cleanup_expired():
    global _last_cleanup_day
    _today = time.strftime("%Y-%m-%d")
    if _today == _last_cleanup_day:
        return
    _last_cleanup_day = _today
    try:
        from datetime import datetime, timedelta
        from src.kernel.session_manager import db, db_lock
        _cutoff = (datetime.now() - timedelta(seconds=_TTL_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            db.execute("DELETE FROM grape_t_idempotency_keys WHERE created_at < ?", (_cutoff,))
            db.commit()
    except Exception as e:
        log.warning(f"idempotency cleanup failed: {e}")


def fingerprint_request_body(raw: bytes) -> str:
    return hashlib.sha256(raw or b"").hexdigest()


def begin_write(scope: IdemScope, fingerprint: str) -> tuple[str, dict | None]:
    _ensure_table()
    _cleanup_expired()
    from src.kernel.session_manager import db, db_lock
    now = time.time()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT request_fingerprint, status, response_status, response_body, created_at "
            "FROM grape_t_idempotency_keys WHERE repo_key=? AND method=? AND path=? AND idem_key=?",
            scope)
        row = c.fetchone()
        if row:
            row_fp, row_status, row_rs, row_rb, row_created = row
            created_ts = _parse_ts(row_created or "")
            if (row_fp or "") != fingerprint:
                return "conflict", None
            if row_status == STATUS_DONE:
                if now - created_ts <= _TTL_SECONDS:
                    return "replay", {"status": int(row_rs or 200), "body": row_rb or ""}
                c.execute("DELETE FROM grape_t_idempotency_keys "
                          "WHERE repo_key=? AND method=? AND path=? AND idem_key=?",
                          scope)
            else:
                if now - created_ts <= _IN_FLIGHT_STALE_SECONDS:
                    return STATUS_IN_FLIGHT, None
                c.execute("UPDATE grape_t_idempotency_keys SET created_at=?, updated_at=? "
                          "WHERE repo_key=? AND method=? AND path=? AND idem_key=?",
                          (_now_str(), _now_str(), *scope))
                db.commit()
                return "new", None
        c.execute(
            "INSERT INTO grape_t_idempotency_keys "
            "(repo_key, method, path, idem_key, request_fingerprint, status, "
            " response_status, response_body, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'in_flight',0,'',?,?)",
            (*scope, fingerprint, _now_str(), _now_str()))
        db.commit()
        return "new", None


def complete_write(scope: IdemScope, status_code: int, body_text: str):
    try:
        _ensure_table()
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.execute(
                "UPDATE grape_t_idempotency_keys SET status='done', response_status=?, response_body=?, "
                "updated_at=? WHERE repo_key=? AND method=? AND path=? AND idem_key=?",
                (int(status_code), body_text or "", _now_str(), *scope))
            db.commit()
    except Exception as e:
        log.warning(f"idempotency complete failed (repo={scope.repo_key} "
                    f"key={scope.key[:16]}): {e}")


def release_write(scope: IdemScope):
    try:
        _ensure_table()
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.execute("DELETE FROM grape_t_idempotency_keys "
                       "WHERE repo_key=? AND method=? AND path=? AND idem_key=?",
                       scope)
            db.commit()
    except Exception as e:
        log.warning(f"idempotency release failed (repo={scope.repo_key} "
                    f"key={scope.key[:16]}): {e}")


def _peek_repo_key(request: Request) -> str:
    try:
        from src.api.deps import extract_api_token
        token = extract_api_token(request)
        if not token.startswith("tk_"):
            return ""
        from src.kernel.auth_sdk.auth_token import verify_session_token
        info = verify_session_token(token) or {}
        return info.get("repo_key") or ""
    except Exception:
        return ""


def _replay_response(stored: dict) -> Response:
    body_text = stored.get("body") or ""
    try:
        content = json.loads(body_text) if body_text else {}
    except Exception:
        content = None
    headers = {"X-Idempotency-Replayed": "true"}
    if content is None:
        return Response(content=body_text.encode(), status_code=int(stored.get("status") or 200),
                        media_type="application/json", headers=headers)
    return JSONResponse(content=content, status_code=int(stored.get("status") or 200),
                        headers=headers)


class IdempotentAPIRoute(APIRoute):

    def get_route_handler(self):
        original = super().get_route_handler()

        async def idempotent_handler(request: Request) -> Response:
            try:
                key = (request.headers.get(IDEMPOTENCY_KEY_HEADER) or "").strip()
            except Exception:
                key = ""
            if (request.method not in WRITE_METHODS) or not key:
                return await original(request)
            repo_key = _peek_repo_key(request)
            if not repo_key:
                return await original(request)
            try:
                from src.kernel.config import request_id_var
                raw = await request.body()
                fp = fingerprint_request_body(raw)
                scope = IdemScope(repo_key, request.method, request.url.path, key)
                state, stored = begin_write(scope, fp)
                if state == "replay":
                    log.info(f"idempotency replay: {request.method} {request.url.path} "
                             f"key={key[:24]} (repo={repo_key})")
                    return _replay_response(stored)
                if state == STATUS_IN_FLIGHT:
                    raise HTTPException(status_code=409, detail={
                        "code": 409,
                        "reason": "idempotency_in_flight",
                        "request_id": request_id_var.get(),
                        "message": MSG_IDEMPOTENCY_IN_FLIGHT})
                if state == "conflict":
                    raise HTTPException(status_code=422, detail={
                        "code": 422,
                        "reason": "idempotency_key_conflict",
                        "request_id": request_id_var.get(),
                        "message": MSG_IDEMPOTENCY_KEY_CONFLICT})
                try:
                    response = await original(request)
                except RequestValidationError:
                    release_write(scope)
                    raise
                except HTTPException as e:
                    if e.status_code < 500:
                        release_write(scope)
                    raise
                except Exception:
                    raise
                if response.status_code < 300:
                    try:
                        body_bytes = getattr(response, "body", b"") or b""
                        complete_write(scope, response.status_code,
                                       body_bytes.decode("utf-8", "replace"))
                    except Exception as e:
                        log.warning(f"idempotency capture failed: {e}")
                elif response.status_code < 500:
                    release_write(scope)
                return response
            except HTTPException:
                raise
            except RequestValidationError:
                raise
            except Exception as e:
                log.warning(f"idempotency layer failed (fail-open): {e}")
                return await original(request)

        return idempotent_handler
