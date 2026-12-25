from __future__ import annotations

import hashlib
import secrets
import time

from src.kernel.auth_sdk.auth_token import GIT_CREDENTIAL_SESSION_PREFIX
from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

GIT_CREDENTIAL_PREFIX = "gcred_"
GIT_CREDENTIAL_KIND = "git_credential"
GIT_CREDENTIAL_TTL = 600
GIT_CREDENTIAL_MAX_TTL = 15 * 60

_MISSING = "missing"
_NOT_GRANT = "not_grant"
_UNKNOWN = "unknown"
_EXPIRED = "expired"
_VALID = "valid"


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def issue_git_credential(*, session_key: str, repo_key: str,
                         agent_type: str = "worker", user_id=None,
                         ttl: int = GIT_CREDENTIAL_TTL) -> str:
    if not repo_key:
        raise ValueError("git credential grant requires repo_key")
    token = GIT_CREDENTIAL_PREFIX + secrets.token_urlsafe(32)
    ns_key = (f"{GIT_CREDENTIAL_SESSION_PREFIX}{session_key or '-'}:"
              f"{secrets.token_urlsafe(6)}")
    effective_ttl = min(max(1, int(ttl)), GIT_CREDENTIAL_MAX_TTL)
    _tokens.session_token_insert(
        ns_key, repo_key, agent_type or "worker", user_id or 0,
        _sha256(token), _now() + effective_ttl, kind=GIT_CREDENTIAL_KIND,
    )
    return token


def inspect_git_credential(token: str, *, now: int | None = None) -> dict:
    if not token:
        return {"status": _MISSING}
    if not token.startswith(GIT_CREDENTIAL_PREFIX):
        return {"status": _NOT_GRANT}
    try:
        row = _tokens.session_token_by_sha(_sha256(token), kind=GIT_CREDENTIAL_KIND)
    except Exception as e:
        log.warning(f"git_credential_grant inspect failed: {e}")
        return {"status": _UNKNOWN}
    if not row:
        return {"status": _UNKNOWN}
    _ns = str(row[1] or "")
    _orig = _ns
    if _ns.startswith(GIT_CREDENTIAL_SESSION_PREFIX):
        _orig = _ns[len(GIT_CREDENTIAL_SESSION_PREFIX):].rsplit(":", 1)[0] or _ns
    info = {
        "grant_id": row[0],
        "session_key": row[1],
        "task_session_key": _orig,
        "repo_key": str(row[2] or ""),
        "agent_type": str(row[3] or ""),
        "user_id": row[4],
        "expires_at": int(row[5] or 0),
    }
    if info["expires_at"] <= int(_now() if now is None else now):
        return {"status": _EXPIRED, "info": info}
    return {"status": _VALID, "info": info}


def session_repo_for_grant(session_key: str) -> str:
    key = str(session_key or "").strip()
    if not key:
        return ""
    return _tokens.session_token_repo_by_session(key) or ""


def verify_git_credential_for_repo(token: str, repo_key: str) -> dict:
    state = inspect_git_credential(token)
    if state.get("status") != _VALID:
        return state
    from src.kernel.repo_key import same_repo_key

    if not repo_key or not same_repo_key(state["info"]["repo_key"], repo_key):
        return {"status": "repo_mismatch", "info": state.get("info") or {}}
    return state
