from __future__ import annotations

import os


def safe_filename(name) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/"))
    if base in (".", ".."):
        return ""
    return base


def attachment_local_ref(filename) -> str:
    return "{{ATTACHMENTS_DIR}}/" + safe_filename(filename)


def url_fallback_suffix(att) -> str:
    expires_at = str((att or {}).get("expires_at") or "")
    if expires_at:
        return (f" (signed URL, expires_at: {expires_at}; "
                f"refresh via the issue attachment API if expired)")
    return " (permanent URL)"


def url_fallback_text(att) -> str:
    url = str((att or {}).get("url") or "")
    return url + url_fallback_suffix(att)
