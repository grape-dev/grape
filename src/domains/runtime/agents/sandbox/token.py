from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone, timedelta

_TOKEN_TTL = 3900

from src.kernel.config import log


class TokenIssueError(Exception):
    pass


class TokenError(Exception):
    pass


class TokenExpiredError(TokenError):
    pass


class TokenManager:

    def __init__(self, db=None, db_lock=None):
        self._db = db
        self._lock = db_lock

    def _get_db(self):
        if self._db is not None and self._lock is not None:
            return self._db, self._lock
        from src.kernel.session_manager import db, db_lock
        return db, db_lock

    def issue(self, task_id: str, backend_name: str) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        _expires_at = (datetime.now(timezone.utc) + timedelta(seconds=_TOKEN_TTL)).isoformat()
        try:
            from src.domains.mgmt import public as _mg_tk
            from src.kernel.sandbox_uid import new_row_uid as _nru
            _mg_tk.upsert_task_proxy_token(_nru(), task_id, token_hash, backend_name, _expires_at)
        except Exception as e:
            log.error(f"issue proxy token failed: {e}")
            raise TokenIssueError(f"failed to issue proxy token: {e}") from e
        return token

    def verify(self, token: str) -> tuple[str, str]:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            from src.domains.mgmt import public as _mg_tk2
            row = _mg_tk2.task_proxy_token_row(token_hash) or None
            if not row:
                raise TokenError("Invalid proxy token")
            task_id, backend_name, expires_at = row[0], row[1], row[2]
            # 过期校验
            # P0-9 修复：NULL expires_at 视为过期（不再跳过）
            if not expires_at:
                raise TokenExpiredError("Proxy token has no expiry (invalid)")
            try:
                exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) > exp:
                    raise TokenExpiredError("Proxy token expired")
            except ValueError:
                raise TokenExpiredError(f"Proxy token has invalid expires_at format")
            return task_id, backend_name
        except (TokenError, TokenExpiredError):
            raise
        except Exception as e:
            log.error(f"proxy token verify failed: {e}")
            raise TokenError("Token verification error")

    def revoke(self, task_id: str) -> None:
        try:
            from src.domains.mgmt import public as _mg_tk3
            _mg_tk3.purge_task_proxy_tokens(task_id)
        except Exception as e:
            log.error(f"revoke proxy token failed: {e}")
            raise


# 全局实例——main.py 构造后注入 app.state。
# 向后兼容：模块级函数保留，内部委托全局 _token_manager。
_token_manager = TokenManager()


def issue_proxy_token(task_id: str, backend_name: str) -> str:
    return _token_manager.issue(task_id, backend_name)


def revoke_proxy_token(task_id: str) -> None:
    _token_manager.revoke(task_id)


def verify_proxy_token(token: str) -> tuple[str, str]:
    return _token_manager.verify(token)
