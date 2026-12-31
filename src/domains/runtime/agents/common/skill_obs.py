from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SKILL_OBS_ERROR_TEXT_LIMIT = 200
# 来源（B2）：Issue #8612 Spec「错误文本前 200 字」，materializer/cloud_worker/upload 三处共用

_QUERY_RE = re.compile(r"(?i)(https?://[^\s?#]+)\?[^\s]*")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|signature|sig|access_key|secret_key|"
    r"authorization|api[_-]?key|x-amz-[a-z-]+)"
    r"(\s*[=:]\s*)(?!\*\*\*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"'<>]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+\S+")
_HTTP_CODE_RE = re.compile(r"http_code=(\d{3})")
_EXIT_CODE_RE = re.compile(r"(?:curl_rc|exit)=(\d+)")
_PERMANENT_MARKERS = (
    "not_a_zip",
    "empty_archive",
    "invalid_zip",
    "unsafe_zip_path",
    "unzip_failed",
)
_PERMANENT_CURL_RCS = frozenset({
    1, 3, 22, 23, 26, 27, 33, 36, 45, 47, 48, 51, 53, 54,
    58, 59, 60, 61, 63, 64, 66, 77, 90,
})


def obs_url_display(url) -> str:
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if host:
            port = f":{parsed.port}" if parsed.port else ""
            scheme = f"{parsed.scheme}://" if parsed.scheme else ""
            return f"{scheme}{host}{port}{parsed.path or ''}"
    except Exception:
        pass
    return "<url>"


def obs_url_origin(url) -> tuple:
    try:
        parsed = urlsplit(str(url or "").strip())
        scheme = (parsed.scheme or "").lower()
        port = parsed.port
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        return ("", 0, "")
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, port, host)


def is_allowed_primary_obs_url(url) -> bool:
    scheme, _port, host = obs_url_origin(url)
    return bool(host) and scheme in ("https", "http")


def is_allowed_obs_candidate(url, primary) -> bool:
    scheme, port, host = obs_url_origin(url)
    if not host:
        return False
    if scheme == "https":
        return True
    if scheme == "http":
        p_scheme, p_port, p_host = obs_url_origin(primary)
        return p_scheme == "http" and p_host == host and p_port == port
    return False


def is_retryable_obs_upload_error(exc) -> bool:
    text = str(exc or "")
    low = text.lower()
    if any(marker in low for marker in _PERMANENT_MARKERS):
        return False
    match = _HTTP_CODE_RE.search(text)
    if match:
        code = int(match.group(1))
        if 400 <= code < 500:
            return code in (408, 425, 429)
        if 500 <= code < 600:
            return True
        if code != 0:
            return False
        # code == 0（curl 的 http_code=000）表示网络层失败、未拿到响应，
        # 继续按 curl_rc/exit 分类，不能直接判成不可重试。
    match = _EXIT_CODE_RE.search(text)
    if match:
        return int(match.group(1)) not in _PERMANENT_CURL_RCS
    return True


def sanitize_obs_error_text(text, url="", *, limit: int = SKILL_OBS_ERROR_TEXT_LIMIT) -> str:
    from src.domains.runtime.storage import sanitize_error_text

    raw = str(text or "")
    if url:
        raw = raw.replace(str(url), obs_url_display(url))
    raw = _QUERY_RE.sub(r"\1", raw)
    raw = _BEARER_RE.sub(r"\1 ***", raw)
    raw = _SECRET_KV_RE.sub(r"\1\2***", raw)
    try:
        from src.domains.runtime.engine.payload_guard import redact
        raw = redact(raw)
    except Exception as e:
        log.warning(f"skill OBS error redact unavailable, using local fallback: {e}")
    return sanitize_error_text(raw, limit=limit)