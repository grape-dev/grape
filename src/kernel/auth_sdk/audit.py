from __future__ import annotations

import re

from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

AUDIT_EVENTS = ("issue", "extend", "revoke", "leak", "rotate")

_TK_PATTERN = re.compile(r"\b(tko?)_[A-Za-z0-9_\-]{8,}")


def redact_token_plaintext(text: str) -> str:
    if not text:
        return ""
    return _TK_PATTERN.sub(lambda m: f"{m.group(1)}_***", str(text))


def audit_session_token_event(event: str, session_key: str = "", *,
                              token_sha_prefix: str = "",
                              actor: str = "",
                              detail: str = "") -> None:
    ev = (event or "").strip().lower()
    if ev not in AUDIT_EVENTS:
        ev = "unknown"
    safe_detail = redact_token_plaintext(detail)[:2000]
    safe_prefix = str(token_sha_prefix or "")[:16]
    try:
        _tokens.session_token_audit_append(
            ev, str(session_key or "")[:191],
            token_sha_prefix=safe_prefix,
            actor=str(actor or "")[:64],
            detail=safe_detail,
        )
    except Exception as e:
        log.warning(f"session token audit failed event={ev} key={session_key}: {e}")
