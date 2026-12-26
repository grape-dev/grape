import re
import threading
import time
from datetime import datetime, timezone

APP_IDS = frozenset({"grape-kit", "grape-cli"})
KINDS = frozenset({"complaint", "wish", "error_report"})
ALLOWED_FIELDS = frozenset({"app_id", "kind", "text", "install_id", "repo_ref"})
MAX_TEXT_CODEPOINTS = 2000
MAX_INSTALL_ID = 128
MAX_REPO_REF = 256
REDACTED = "[REDACTED]"
DAILY_LIMIT = 10
_MAX_KEYS = 50000

_CTRL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_REDACT_PATTERNS = (
    re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:grape|tk|tko|rta)_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|access_token)"
        r"\b\s*[:=]\s*[\"']?[^\s\"'&,;]+[\"']?"
    ),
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
        r"(?:/(?:root|home|etc|opt|var|srv|data|tmp|app|workspace|config|srv|deploy|grape))"
        r"[^\s\"',;)`]*"
    ),
    re.compile(r"[A-Za-z]:\\[^\s\"',;)`]*"),
)

_daily: dict[tuple[str, str], list] = {}
_lock = threading.Lock()


class VoiceValidationError(ValueError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def sanitize_text(text: str) -> str:
    normalized = str(text or "").replace("\r\n", "\n")
    cleaned = _CTRL_RE.sub("", normalized)
    for pattern in _REDACT_PATTERNS:
        cleaned = pattern.sub(REDACTED, cleaned)
    return cleaned


def validate_voice(payload) -> dict:
    if not isinstance(payload, dict):
        raise VoiceValidationError("BAD_REQUEST", "请求体必须是 JSON 对象")
    unknown = sorted(set(payload) - ALLOWED_FIELDS)
    if unknown:
        raise VoiceValidationError(
            "UNKNOWN_FIELD", f"不支持的字段: {', '.join(unknown)}", field=unknown[0]
        )

    app_id = payload.get("app_id")
    if not isinstance(app_id, str) or not app_id:
        raise VoiceValidationError("APP_REQUIRED", "app_id 不能为空")
    if app_id not in APP_IDS:
        raise VoiceValidationError(
            "INVALID_APP_ID", "app_id 仅支持 grape-kit / grape-cli"
        )

    kind = payload.get("kind")
    if not isinstance(kind, str) or not kind:
        raise VoiceValidationError("KIND_REQUIRED", "kind 不能为空")
    if kind not in KINDS:
        raise VoiceValidationError(
            "INVALID_KIND", "kind 仅支持 complaint / wish / error_report"
        )

    text = payload.get("text")
    if not isinstance(text, str) or not text:
        raise VoiceValidationError("TEXT_REQUIRED", "text 不能为空")
    if len(text) > MAX_TEXT_CODEPOINTS:
        raise VoiceValidationError(
            "TEXT_TOO_LONG", "text 超过 2000 字符上限", limit=MAX_TEXT_CODEPOINTS
        )

    install_id = payload.get("install_id")
    if install_id is None:
        install_id = ""
    if not isinstance(install_id, str):
        raise VoiceValidationError("INVALID_INSTALL_ID", "install_id 必须是字符串")
    if len(install_id) > MAX_INSTALL_ID:
        raise VoiceValidationError(
            "INSTALL_ID_TOO_LONG", "install_id 超过 128 字符上限", limit=MAX_INSTALL_ID
        )

    repo_ref = payload.get("repo_ref")
    if repo_ref is None:
        repo_ref = ""
    if not isinstance(repo_ref, str):
        raise VoiceValidationError("INVALID_REPO_REF", "repo_ref 必须是字符串")
    if len(repo_ref) > MAX_REPO_REF:
        raise VoiceValidationError(
            "REPO_REF_TOO_LONG", "repo_ref 超过 256 字符上限", limit=MAX_REPO_REF
        )

    return {
        "app_id": app_id,
        "kind": kind,
        "text": sanitize_text(text),
        "install_id": install_id,
        "repo_ref": repo_ref,
    }


def utc_day(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def _purge_stale_days_locked(day: str) -> None:
    stale = [k for k, rec in _daily.items() if rec[0] != day]
    for k in stale:
        _daily.pop(k, None)


def reserve_folded(app_id: str, install_ref: str, now_ms: int | None = None) -> tuple[bool, bool]:
    if not install_ref:
        return False, False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    day = utc_day(int(now_ms))
    key = (app_id, install_ref)
    with _lock:
        record = _daily.get(key)
        if record is None:
            if len(_daily) >= _MAX_KEYS:
                _purge_stale_days_locked(day)
                if len(_daily) >= _MAX_KEYS:
                    _daily.pop(next(iter(_daily)), None)
            record = [day, 0]
            _daily[key] = record
        else:
            _daily.pop(key)
            _daily[key] = record
            if record[0] != day:
                record[0] = day
                record[1] = 0
        if record[1] >= DAILY_LIMIT:
            return True, False
        record[1] += 1
        return False, True


def release_folded(app_id: str, install_ref: str, now_ms: int | None = None) -> None:
    if not install_ref:
        return
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    day = utc_day(int(now_ms))
    key = (app_id, install_ref)
    with _lock:
        record = _daily.get(key)
        if record is not None and record[0] == day and record[1] > 0:
            record[1] -= 1