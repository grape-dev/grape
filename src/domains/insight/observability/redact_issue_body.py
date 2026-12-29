import re

from src.domains.insight.observability.logs import redact as _logs_redact

_IP_RE = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::\d+)?(?![0-9])")
_UNIX_PATH_RE = re.compile(
    r"(?:/(?:root|home|etc|opt|var|srv|data|tmp|app|workspace|config|srv|deploy|grape))"
    r"[^\s\"',;)`]*"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"',;)`]*")
_CTRL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_PLACEHOLDER = "[REDACTED]"
_ANGLE_PLACEHOLDER = "<redacted>"
_PLACEHOLDER_GUARD = "PLACEHOLDERREDACTEDBRACKET"
_ANGLE_GUARD = "PLACEHOLDERREDACTEDANGLE"

_KV_RE = re.compile(
    r"(?i)(\b(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|access_token)"
    r"\b\s*[:=]\s*[\"']?)([^\s\"'&,;]+[\"']?)"
)

_VOICE_PATTERNS = (
    re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:grape|tk|tko|rta)_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
    re.compile(r"(?<!\d)(?:\d{4}[ -]){3}\d{4}(?!\d)"),
    re.compile(
        r"(?<![\d.])(?:25[0-5]|2[0-4]\d|1?\d?\d)"
        r"(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?![\d.])"
    ),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@]+@[^\s]+"),
    re.compile(r"(?i)[?&](?:token|key|secret|password|access_token)=[^&\s#\"']+"),
    re.compile(
        r"(?i)https?://[^\s\"'<>]*/(?:root|home|etc|opt|var|srv|data|tmp|app|workspace)"
        r"[^\s\"'<>]*"
    ),
)


def _protect_placeholders(text: str) -> str:
    return (text.replace(_PLACEHOLDER, _PLACEHOLDER_GUARD)
            .replace(_ANGLE_PLACEHOLDER, _ANGLE_GUARD))


def _restore_placeholders(text: str) -> str:
    return (text.replace(_PLACEHOLDER_GUARD, _PLACEHOLDER)
            .replace(_ANGLE_GUARD, _ANGLE_PLACEHOLDER))


def _redact_once(text: str) -> str:
    s = _logs_redact(text)
    s = _IP_RE.sub(_ANGLE_PLACEHOLDER, s)
    s = _UNIX_PATH_RE.sub(_ANGLE_PLACEHOLDER, s)
    s = _WIN_PATH_RE.sub(_ANGLE_PLACEHOLDER, s)
    for pattern in _VOICE_PATTERNS:
        s = pattern.sub(_PLACEHOLDER, s)
    s = _KV_RE.sub(lambda m: m.group(1) + _PLACEHOLDER, s)
    return s


def redact_issue_text(text: str | None, max_len: int | None = 2000) -> str:
    if not text:
        return ""
    t = str(text).replace("\r\n", "\n")
    t = _CTRL_RE.sub("", t)
    t = _protect_placeholders(t)
    prev = None
    while prev != t:
        prev = t
        t = _redact_once(t)
    t = _restore_placeholders(t)
    if max_len is None:
        return t
    return t[:max_len]