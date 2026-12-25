from __future__ import annotations

import re

from src.kernel.auth_sdk.auth_token import _sha256
from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

_TK_RE = re.compile(r"tk_[A-Za-z0-9_\-]{24,}")


def scan_and_revoke(text: str, *, session_key: str = "", kind: str = "session") -> dict:
    seen: set[str] = set()
    sessions: set[str] = set()
    revoked = 0
    for m in _TK_RE.finditer(text or ""):
        tok = m.group(0)
        sha = _sha256(tok)
        if sha in seen:
            continue
        seen.add(sha)
        try:
            row = _tokens.session_token_by_sha(sha, kind=kind)
        except Exception as e:
            log.warning(f"leak_guard: token lookup failed: {e}")
            continue
        if not row:
            continue
        row_key = str(row[1] or "")
        if session_key and row_key != str(session_key):
            continue
        try:
            _n = int(_tokens.session_token_delete_by_sha(sha) or 0)
            revoked += _n
            sessions.add(row_key)
            if _n:
                try:
                    from src.kernel.auth_sdk.audit import audit_session_token_event
                    audit_session_token_event(
                        "leak", row_key, token_sha_prefix=sha[:16], actor="leak_guard",
                        detail=f"revoked sha_prefix={sha[:12]} kind={kind}")
                except Exception as _ae:
                    log.warning(f"leak_guard: audit failed for session {row_key}: {_ae}")
        except Exception as e:
            log.warning(f"leak_guard: revoke failed for session {row_key}: {e}")
    return {"hits": len(seen), "revoked": revoked, "sessions": sorted(sessions)}


def scan_task_output(result_text: str, *, session_key: str = "", source: str = "",
                     extra_text: str = "") -> dict:
    try:
        out = scan_and_revoke(f"{result_text or ''}\n{extra_text or ''}",
                              session_key=session_key)
    except Exception as exc:
        log.warning(f"leak_guard: scan failed task={session_key} source={source}: {exc}")
        return {"hits": 0, "revoked": 0, "sessions": []}
    if out.get("revoked"):
        log.error(f"leak_guard: session token leaked in {source or 'task output'} "
                  f"task={session_key} → revoked {out}")
    return out
