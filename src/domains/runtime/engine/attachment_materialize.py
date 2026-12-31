from __future__ import annotations

import json
import os
import re
import tempfile

from src.kernel.attachment_refs import safe_filename as _safe_filename
from src.kernel.attachment_refs import url_fallback_text as _url_fallback_text
from src.kernel.bounded_download import BoundedDownloadError, fetch_bounded_url
from src.kernel.config import log
from src.kernel.endpoint_guard import (
    open_pinned_connection,
    parse_allowed_hosts,
    resolve_pinned_target,
)
from src.kernel.env_values import env_flag_on
from src.kernel.profiling import feature_profile

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_ALLOW_PRIVATE_ENV = "ATTACHMENT_ALLOW_PRIVATE_ENDPOINT"
_ALLOWED_HOSTS_ENV = "ATTACHMENT_ALLOWED_HOSTS"


class _AttachmentTooLarge(ValueError):
    pass


def _max_bytes() -> int:
    raw = os.environ.get("ATTACHMENT_MATERIALIZE_MAX_MB", "20")
    try:
        return int(raw) * 1024 * 1024
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES


def parse_attachments(raw) -> list:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _read_storage_bytes(storage_key: str):
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage is None or not storage_key:
            return None
        return storage.read_bytes(storage_key)
    except Exception as e:
        log.debug(f"attachment materialize: storage read failed key={storage_key}: {e}")
        return None


DEFAULT_DOWNLOAD_TIMEOUT = 10.0


def _download_timeout() -> float:
    raw = os.environ.get("ATTACHMENT_DOWNLOAD_TIMEOUT_SECONDS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DOWNLOAD_TIMEOUT
    return value if value > 0 else DEFAULT_DOWNLOAD_TIMEOUT


def _allow_private_endpoints() -> bool:
    return env_flag_on(os.environ.get(_ALLOW_PRIVATE_ENV))


def _allowed_hosts() -> tuple[str, ...]:
    return parse_allowed_hosts(os.environ.get(_ALLOWED_HOSTS_ENV, ""))


def _download_url(url: str, *, max_bytes: int | None = None):
    limit = _max_bytes() if max_bytes is None else int(max_bytes)
    with feature_profile({"feature": "attachment_materialize", "operation": "download"}):
        try:
            return fetch_bounded_url(
                url,
                feature="attachment_materialize",
                max_bytes=limit,
                timeout=_download_timeout(),
                user_agent="grape-attachment-materialize/1.0",
                resolve_pinned_target=resolve_pinned_target,
                open_pinned_connection=open_pinned_connection,
                resolve_kwargs={
                    "allow_private": _allow_private_endpoints(),
                    "allowed_hosts": _allowed_hosts(),
                },
                log_prefix="attachment materialize",
                allowed_log="interface call allowed",
            )
        except BoundedDownloadError as e:
            if e.reason == "too_large":
                raise _AttachmentTooLarge(e.detail) from None
            return None


def materialize_attachments(attachments, dest_dir: str, *,
                            max_bytes: int | None = None) -> dict:
    result = {"dir": dest_dir, "materialized": [], "degraded": []}
    if not attachments:
        return result
    limit = max_bytes if max_bytes is not None else _max_bytes()
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except Exception as e:
        for att in attachments:
            result["degraded"].append({
                "filename": _safe_filename((att or {}).get("filename")),
                "reason": f"attachments dir unavailable: {e}",
                "url": (att or {}).get("url") or "",
                "expires_at": (att or {}).get("expires_at") or "",
            })
        log.warning(f"attachment materialize: dest dir unavailable {dest_dir}: {e}")
        return result

    for att in attachments:
        if not isinstance(att, dict):
            continue
        fname = _safe_filename(att.get("filename"))
        if not fname:
            continue
        url = str(att.get("url") or "")
        expires_at = str(att.get("expires_at") or "")

        def _degrade(reason: str, _fname=fname, _url=url, _exp=expires_at):
            result["degraded"].append({
                "filename": _fname, "reason": reason,
                "url": _url, "expires_at": _exp,
            })
            log.warning(f"attachment materialize degraded: file={_fname} reason={reason}")

        size_hint = att.get("size") or 0
        try:
            if size_hint and int(size_hint) > limit:
                _degrade(f"exceeds size limit ({size_hint}>{limit} bytes)")
                continue
        except (TypeError, ValueError):
            pass

        data = None
        storage_key = str(att.get("storage_key") or "")
        if storage_key:
            data = _read_storage_bytes(storage_key)
        if data is None:
            local_path = str(att.get("local_path") or "")
            if local_path and os.path.isfile(local_path):
                try:
                    with open(local_path, "rb") as f:
                        data = f.read()
                except Exception as e:
                    log.debug(f"attachment materialize: local copy failed {local_path}: {e}")
                    data = None
        if data is None and url:
            try:
                data = _download_url(url, max_bytes=limit)
            except _AttachmentTooLarge as e:
                _degrade(str(e))
                continue
        if data is None:
            _degrade("download failed (storage/local/url all unavailable)")
            continue
        if len(data) > limit:
            _degrade(f"exceeds size limit ({len(data)}>{limit} bytes)")
            continue

        dest = os.path.join(dest_dir, fname)
        tmp = None
        fd = -1
        try:
            fd, tmp = tempfile.mkstemp(prefix=f".{fname}.", dir=dest_dir)
            with os.fdopen(fd, "wb") as f:
                fd = -1
                f.write(data)
            os.replace(tmp, dest)
            result["materialized"].append(fname)
        except Exception as e:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            _degrade(f"atomic write failed: {e}")

    if result["degraded"]:
        log.warning(
            f"attachment materialize: {len(result['materialized'])} ok, "
            f"{len(result['degraded'])} degraded dir={dest_dir}")
    return result


def rewrite_unresolved_attachments_placeholder(prompt: str, dest_dir: str,
                                               attachments) -> str:
    if not prompt:
        return prompt
    by_name = {}
    for att in attachments or []:
        if isinstance(att, dict):
            fname = _safe_filename(att.get("filename"))
            if fname:
                by_name[fname] = att
    marker = "{{ATTACHMENTS_DIR}}/"
    for fname, att in by_name.items():
        ref = os.path.join(dest_dir, fname)
        if os.path.isfile(ref):
            prompt = prompt.replace(marker + fname, ref)
        else:
            prompt = prompt.replace(marker + fname, _url_fallback_text(att))
    prompt = re.sub(r"\{\{ATTACHMENTS_DIR\}\}(?!/)", dest_dir, prompt)
    leftover = []

    def _downgrade(m):
        leftover.append(m.group(1))
        return f"[attachment unavailable: {m.group(0)}]"

    prompt = re.sub(r"\{\{ATTACHMENTS_DIR\}\}/([^\s)\]>,;\"']+)", _downgrade, prompt)
    if leftover:
        log.warning("attachment placeholder unresolved (list stale/unknown): "
                    f"{sorted(set(leftover))}")
    return prompt


def rewrite_prompt_attachment_refs(prompt: str, dest_dir: str,
                                   attachments, *, log_prefix: str = "") -> tuple:
    if not prompt or not attachments:
        return prompt, []
    prompt = rewrite_unresolved_attachments_placeholder(prompt, dest_dir, attachments)
    missing = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        fname = _safe_filename(att.get("filename"))
        if not fname:
            continue
        ref = os.path.join(dest_dir, fname)
        if not os.path.isfile(ref):
            missing.append(fname)
            prompt = prompt.replace(ref, _url_fallback_text(att))
    if missing:
        log.warning(f"{log_prefix or 'attachment prompt self-check'}: "
                    f"missing local refs rewritten to signed URL: {missing}")
    return prompt, missing


def apply_attachment_prompt(prompt: str, dest_dir: str, attachments, *,
                            log_prefix: str = "") -> tuple:
    return rewrite_prompt_attachment_refs(
        prompt, dest_dir, attachments, log_prefix=log_prefix)
