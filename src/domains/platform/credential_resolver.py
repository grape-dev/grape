from __future__ import annotations

from dataclasses import dataclass

from src.kernel.config import log

NO_PAT = "NO_PAT"
NO_CHANNEL = "NO_CHANNEL"
TOKEN_EXPIRED = "TOKEN_EXPIRED"


@dataclass(frozen=True)
class Credential:

    token: str = ""
    source: str = ""
    reason: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.token)


def _pat_token(user_id: str, repo_provider: str) -> str:
    try:
        from src.domains.mgmt import public as user_db

        cfg = user_db.get_credential(str(user_id), repo_provider, kind="pat") or {}
        return str(cfg.get("token") or "")
    except Exception as e:
        log.warning("credential_resolver: PAT read failed for %s/%s: %s", user_id, repo_provider, e)
        return ""


def _active_channels(user_id: str) -> list[dict]:
    try:
        from src.domains.mgmt.public import get_user_identities

        return list(get_user_identities(str(user_id)) or [])
    except Exception as e:
        log.warning("credential_resolver: identities read failed for %s: %s", user_id, e)
        return []


def _channel_token(session, user_id: str, channel: str) -> str:
    try:
        from sqlalchemy import text

        from src.domains.mgmt.public import decrypt

        from src.domains.mgmt import public as _mg_tok
        _enc_tok = _mg_tok.channel_access_token(str(user_id), channel)
        if _enc_tok:
            return decrypt(_enc_tok)
    except Exception as e:
        log.warning("credential_resolver: channel token read failed %s/%s: %s", user_id, channel, e)
    return ""


def resolve_user_credential(user_id: str, repo_provider: str, need_scope: str = "", *,
                            session=None) -> Credential:
    own_session = session is None
    if own_session:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine

        session = Session(get_engine())
    try:
        pat = _pat_token(user_id, repo_provider)
        if pat:
            return Credential(token=pat, source="pat")

        identities = _active_channels(user_id)
        if not identities:
            return Credential(reason=NO_CHANNEL, detail="用户没有绑定任何登录渠道")
        saw_expired = False
        for ident in identities:
            channel = str(ident.get("provider") or "")
            if not channel:
                continue
            if str(ident.get("status")) == "4":
                saw_expired = True
                continue
            token = _channel_token(session, user_id, channel)
            if token:
                return Credential(token=token, source=f"oauth:{channel}")
            saw_expired = True

        if saw_expired:
            return Credential(reason=TOKEN_EXPIRED, detail="渠道令牌已过期，需重新授权")
        return Credential(reason=NO_CHANNEL, detail="没有可用于该平台的渠道")
    finally:
        if own_session:
            session.close()


def describe(user_id: str, repo_provider: str, need_scope: str = "") -> dict:
    cred = resolve_user_credential(user_id, repo_provider, need_scope)
    return {
        "provider": repo_provider,
        "available": cred.ok,
        "source": cred.source,
        "reason": cred.reason,
        "detail": cred.detail,
    }
