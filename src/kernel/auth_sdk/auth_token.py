import hashlib
import os
import secrets
import time
from datetime import datetime, timezone

from src.kernel.config import env_int, log
from src.kernel.ports import tokens as _tokens

SESSION_TOKEN_PREFIX = "tk_"
API_KEY_PREFIX = "grape_"
TAKEOVER_TOKEN_PREFIX = "tko_"
TAKEOVER_SESSION_KEY_PREFIX = "takeover:"
def _env_ttl_seconds(default: int = 6 * 3600) -> int:
    return env_int("GRAPE_SESSION_TOKEN_TTL_SECONDS", default,
                   why="会话 token 默认 TTL")


SESSION_TOKEN_TTL = _env_ttl_seconds()
TAKEOVER_TOKEN_TTL = 3600
TAKEOVER_TOKEN_MAX_TTL = 4 * 3600
TAKEOVER_RENEW_WINDOW = 15 * 60

GIT_CREDENTIAL_SESSION_PREFIX = "gitcredential:"

_API_KEY_SCOPES = '["public"]'


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def is_takeover_session(user: dict | None) -> bool:
    if not user:
        return False
    kind = str(user.get("session_kind") or "").strip().lower()
    if kind:
        return kind == "takeover"
    if str(user.get("token_type") or "").strip().lower() == "takeover":
        return True
    return str(user.get("session_key") or "").startswith(TAKEOVER_SESSION_KEY_PREFIX)



def issue_session_token(*, session_key: str, repo_key: str, agent_type: str,
                        user_id: str = "", ttl: int = SESSION_TOKEN_TTL) -> str:
    token = SESSION_TOKEN_PREFIX + secrets.token_urlsafe(32)
    try:
        _digest = _sha256(token)
        _tokens.session_token_insert(session_key, repo_key, agent_type, user_id,
                                     _digest, _now() + ttl, kind="session")
        try:
            from src.kernel.auth_sdk.audit import audit_session_token_event
            audit_session_token_event("issue", session_key,
                                      token_sha_prefix=_digest[:16],
                                      actor=agent_type,
                                      detail=f"ttl={ttl} repo={repo_key}")
        except Exception:
            pass
        return token
    except Exception as e:
        log.warning(f"Issue session token failed: {e}")
        raise


def extend_session_token(session_key: str, *, ttl: int | None = None) -> int:
    if not session_key:
        return 0
    _ttl = SESSION_TOKEN_TTL if ttl is None else int(ttl)
    try:
        _n = int(_tokens.session_token_extend_active(
            session_key, _now() + int(_ttl), now=_now()) or 0)
        if _n:
            try:
                from src.kernel.auth_sdk.audit import audit_session_token_event
                audit_session_token_event("extend", session_key,
                                          detail=f"ttl={int(_ttl)} rows={_n}")
            except Exception:
                pass
        return _n
    except Exception as e:
        log.warning(f"extend_session_token failed for session_key={session_key}: {e}")
        return 0


def verify_session_token(token: str) -> dict | None:
    if not token or not token.startswith(SESSION_TOKEN_PREFIX):
        return None
    state = inspect_session_token(token)
    if state.get("status") == "valid":
        return state.get("info")
    return None


def verify_session_token_for_repo(token: str, repo_key: str) -> dict | None:
    info = verify_session_token(token)
    if not info or not repo_key:
        return None
    if not info.get("repo_key"):
        return None
    from src.kernel.repo_key import same_repo_key
    if same_repo_key(info["repo_key"], repo_key):
        return info
    return None


def session_token_matches_task(info: dict | None, task_id: str,
                               repo_key: str, agent_type: str) -> bool:
    if not info:
        return False
    if info.get("session_key") != task_id:
        return False
    if not info.get("repo_key") or not repo_key:
        return False
    from src.kernel.repo_key import same_repo_key
    if not same_repo_key(info.get("repo_key"), repo_key):
        return False
    return info.get("agent_type") == agent_type


SESSION_TOKEN_REVOKE_GRACE = 180

TOKEN_REVOKED_OR_TASK_FINISHED = "TOKEN_REVOKED_OR_TASK_FINISHED"
SNAPSHOT_EXPIRED = "SNAPSHOT_EXPIRED"
MISSING_TOKEN = "MISSING_TOKEN"

SESSION_TOKEN_FAILURE_ACTIONS = {
    TOKEN_REVOKED_OR_TASK_FINISHED: "stop_task_no_recovery",
    SNAPSHOT_EXPIRED: "reload_runtime_env",
    MISSING_TOKEN: "report_missing_injection",
}

SESSION_TOKEN_FAILURE_HINTS = {
    TOKEN_REVOKED_OR_TASK_FINISHED: (
        "Session token was revoked because the task has already finished; "
        "terminate the task and do not retry or restore it"
    ),
    SNAPSHOT_EXPIRED: (
        "Invalid or expired session token; the shell environment snapshot is stale, "
        "re-fetch the platform-delivered task env (GET /api/runtime/tasks/{id}/env, "
        "sync_task_session_token) for a fresh GRAPE_SESSION_TOKEN and retry"
    ),
    MISSING_TOKEN: (
        "Missing session token; GRAPE_SESSION_TOKEN was not injected by the dispatcher, "
        "report the missing injection to the scheduling layer"
    ),
}

def _finished_task_statuses() -> tuple:
    from src.kernel.task_states import TERMINAL_TASK_STATUSES
    return tuple(TERMINAL_TASK_STATUSES)

_NOT_SESSION_TOKEN = "not_session_token"


def inspect_session_token(token: str) -> dict:
    if not token:
        return {"status": "missing"}
    if not token.startswith(SESSION_TOKEN_PREFIX):
        return {"status": _NOT_SESSION_TOKEN}
    try:
        row = _tokens.session_token_by_sha(_sha256(token))
    except Exception as e:
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        if isinstance(e, LockAcquireTimeout):
            raise
        log.warning(f"Inspect session token failed: {e}")
        return {"status": "unknown"}
    if not row:
        return {"status": "unknown"}
    info = {
        "session_token_id": row[0],
        "session_key": row[1],
        "repo_key": row[2],
        "agent_type": row[3],
        "user_id": row[4],
    }
    try:
        _expires_at = int(row[5])
        expired = _expires_at <= _now()
    except (TypeError, ValueError):
        _expires_at = 0
        expired = True
    try:
        _revoked_at = int(row[6] or 0)
    except (TypeError, ValueError):
        _revoked_at = 0
    revoked = _revoked_at > 0
    if expired:
        return {"status": "expired", "info": info, "session_key": row[1],
                "expires_at": _expires_at, "revoked": revoked,
                "revoked_at": _revoked_at}
    return {"status": "valid", "info": info, "session_key": row[1],
            "expires_at": _expires_at, "revoked": revoked,
            "revoked_at": _revoked_at}


def _is_task_finished(task_status: str) -> bool:
    return str(task_status or "").strip() in _finished_task_statuses()


def classify_session_token_failure(token: str, task_status: str = "") -> str:
    state = inspect_session_token(token)
    status = state.get("status")
    if status == "missing":
        return MISSING_TOKEN
    if status == "valid":
        return ""
    if state.get("revoked"):
        return TOKEN_REVOKED_OR_TASK_FINISHED
    if _is_task_finished(task_status):
        return TOKEN_REVOKED_OR_TASK_FINISHED
    return SNAPSHOT_EXPIRED


def revoke_session_token(session_key: str) -> bool:
    now = _now()
    ok = False
    _n_grant = 0
    try:
        _tokens.session_token_mark_revoked(session_key, now)
    except Exception as e:
        log.warning(f"Mark session token revoked failed (fallback to shrink only): {e}")
    try:
        ok = _tokens.session_token_set_expiry(
            session_key, now + SESSION_TOKEN_REVOKE_GRACE) > 0
    except Exception as e:
        log.warning(f"Revoke session token failed: {e}")
    try:
        _n_grant = _tokens.session_token_set_expiry_by_prefix(
            f"{GIT_CREDENTIAL_SESSION_PREFIX}{session_key}:", now)
        if _n_grant:
            log.debug(f"Revoked {_n_grant} git credential grant(s) for {session_key}")
    except Exception as e:
        log.warning(f"Revoke git credential grants failed for {session_key}: {e}")
    if ok:
        try:
            from src.kernel.auth_sdk.audit import audit_session_token_event
            audit_session_token_event(
                "revoke", session_key, actor="service",
                detail=f"grace={SESSION_TOKEN_REVOKE_GRACE}s git_grants={_n_grant}")
        except Exception:
            pass
    return ok


def revoke_session_token_immediate(session_key: str) -> bool:
    try:
        ok = _tokens.session_token_delete_by_session(session_key) > 0
    except Exception as e:
        log.warning(f"Revoke session token (immediate) failed: {e}")
        return False
    return ok


def purge_expired_session_tokens() -> int:
    try:
        return _tokens.session_token_delete_expired(_now())
    except Exception as e:
        log.warning(f"Purge expired session tokens failed: {e}")
        return 0


SESSION_TOKEN_RECOVERY_HINT = (
    "Invalid or expired session token; if the shell environment snapshot is stale, "
    "re-fetch the platform-delivered task env (GET /api/runtime/tasks/{id}/env, "
    "sync_task_session_token) for a fresh GRAPE_SESSION_TOKEN and retry"
)


def _utc_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def rotate_session_token(*, session_key: str, repo_key: str, agent_type: str,
                         user_id: int = 0, ttl: int = SESSION_TOKEN_TTL,
                         commit: bool = True) -> str:
    token = SESSION_TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    try:
        _tokens.session_token_rotate(session_key, repo_key, agent_type, user_id,
                                     _sha256(token), now + ttl, now)
    except Exception as e:
        log.warning(f"Rotate session token failed for {session_key}: {e}")
        raise
    _ = commit
    try:
        from src.kernel.auth_sdk.audit import audit_session_token_event
        audit_session_token_event("rotate", session_key, token_sha_prefix=_sha256(token)[:16],
                                  actor=agent_type, detail=f"ttl={ttl} repo={repo_key}")
    except Exception:
        pass
    return token



def takeover_session_key(task_id: str) -> str:
    tid = str(task_id or "")
    if tid.startswith(TAKEOVER_SESSION_KEY_PREFIX):
        return tid
    return f"{TAKEOVER_SESSION_KEY_PREFIX}{tid}"


def issue_takeover_token(*, task_id: str, repo_key: str, agent_type: str,
                         user_id: int = 0, ttl: int = TAKEOVER_TOKEN_TTL) -> dict | None:
    token = TAKEOVER_TOKEN_PREFIX + secrets.token_urlsafe(32)
    key = takeover_session_key(task_id)
    expires_at = _now() + int(ttl)
    try:
        _tokens.session_token_insert(key, repo_key or "", agent_type or "", str(user_id or 0),
                                     _sha256(token), expires_at, kind="session")
        return {"token": token, "token_sha256": _sha256(token),
                "session_key": key, "expires_at": expires_at}
    except Exception as e:
        log.warning(f"Issue takeover token failed (task={task_id}): {e}")
        return None


def verify_takeover_token(token: str) -> dict | None:
    if not token.startswith(TAKEOVER_TOKEN_PREFIX):
        return None
    try:
        row = _tokens.session_token_by_sha(_sha256(token))
        if not row or int(row[5] or 0) <= _now():
            return None
        return {
            "session_token_id": row[0],
            "session_key": row[1],
            "repo_key": row[2],
            "agent_type": row[3],
            "user_id": row[4],
            "kind": "takeover",
        }
    except Exception as e:
        log.warning(f"Verify takeover token failed: {e}")
        return None


def revoke_takeover_token(task_id_or_key: str) -> bool:
    key = takeover_session_key(task_id_or_key)
    try:
        return _tokens.session_token_delete_by_session(key) > 0
    except Exception as e:
        log.warning(f"Revoke takeover token failed (key={key}): {e}")
        return False


def renew_takeover_token(task_id_or_key: str, new_expires_at: int) -> bool:
    key = takeover_session_key(task_id_or_key)
    try:
        return _tokens.session_token_renew(key, "session", int(new_expires_at)) > 0
    except Exception as e:
        log.warning(f"Renew takeover token failed (key={key}): {e}")
        return False



def api_key_expired(valid_until: str | None) -> bool:
    raw = str(valid_until or "").strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt <= datetime.now(timezone.utc)


def generate_api_token(user_id: int, name: str = "", valid_until: str | None = None) -> dict | None:
    token = API_KEY_PREFIX + secrets.token_urlsafe(40)
    name = (name or "").strip()
    try:
        _new_id = _tokens.api_token_insert(user_id, _sha256(token), name, _utc_iso(),
                                           valid_until=valid_until)
        return {"token": token, "id": _new_id}
    except Exception as e:
        log.warning(f"Generate api token failed: {e}")
        return None


def verify_api_token(token: str) -> dict | None:
    if not token.startswith(API_KEY_PREFIX):
        return None
    try:
        row = _tokens.api_token_by_sha(_sha256(token))
        if not row or row[4] != 0:
            return None
        if api_key_expired(row[5]):
            return {"error": "API_KEY_EXPIRED"}
        try:
            _tokens.api_token_touch(row[0], _utc_iso())
        except Exception:
            pass
        return {"api_token_id": row[0], "user_id": row[1], "name": row[2],
                "scopes": row[3], "valid_until": row[5]}
    except Exception as e:
        log.warning(f"Verify api token failed: {e}")
        return None


def revoke_api_token(user_id: int, token_id: int) -> bool:
    try:
        return _tokens.api_token_revoke(token_id, user_id) > 0
    except Exception as e:
        log.warning(f"Revoke api token failed: {e}")
        return False


def list_api_tokens(user_id: int) -> list[dict]:
    try:
        rows = _tokens.api_token_list(user_id)
        return [
            {
                "id": r[0],
                "name": r[1],
                "scopes": r[2],
                "created_at": r[3],
                "last_used_at": r[4],
                "valid_until": r[5],
            }
            for r in rows
        ]
    except Exception as e:
        log.warning(f"List api tokens failed: {e}")
        return []
