import re

from src.domains.insight.observability.logs import redact as _logs_redact

_IP_RE = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::\d+)?(?![0-9])")
_UNIX_PATH_RE = re.compile(
    r"(?:/(?:root|home|etc|opt|var|srv|data|tmp|app|workspace|config|srv|deploy|grape))"
    r"[^\s\"',;)`]*"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"',;)`]*")


def _redact_once(text: str) -> str:
    s = _logs_redact(text)
    s = _IP_RE.sub("<redacted>", s)
    s = _UNIX_PATH_RE.sub("<redacted>", s)
    s = _WIN_PATH_RE.sub("<redacted>", s)
    return s


def redact_issue_text(text: str | None, max_len: int = 2000) -> str:
    if not text:
        return ""
    t = str(text)
    prev = None
    while prev != t:
        prev = t
        t = _redact_once(t)
    return t[:max_len]
