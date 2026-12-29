
import json
import os
import re
import threading

from fastapi import HTTPException

from src.api.oauth_token import sanitize_upstream_error
from src.kernel.config import log

from src.domains.mgmt.user.upstream_error import (
    RESULT_CREDENTIAL_REJECTED,
    RESULT_HOST_STATUS as _RESULT_HOST_STATUS,
    RESULT_MESSAGES as _RESULT_MESSAGES,
    RESULT_NO_ADMIN,
    RESULT_REPO_DELETED,
    RESULT_REPO_MOVED,
    UPSTREAM_FAILED_CODE_RE as _UPSTREAM_FAILED_CODE_RE,
    UPSTREAM_HTTP_CODE_RE as _UPSTREAM_HTTP_CODE_RE,
    as_int as _as_int,
    classify_repo_failure,
    upstream_status_code,
)

_MESSAGE_REPO_NOT_FOUND = "仓库不存在或无权访问"
_MESSAGE_PERMISSION = "Token 权限不足或已过期，请更新后重试或改用 OAuth"
_MESSAGE_UPSTREAM_502 = "托管服务暂时不可用，请稍后重试"

_RETRY_HINT_HOST = ("可稍后重试；若 webhook 已创建但托管未完成，可使用「修复托管」自愈"
                    "（POST /repos/{owner}/{repo}/repair-host）")

_RETRY_HINT_HOST_PERMISSION = ("权限类错误不会因重试自行恢复：请使用仓库所有者凭据，"
                               "或将机器人提升为仓库管理员后再试")

_SECONDS_PER_MINUTE = 60
_RATE_LIMIT_DEFAULT_SECONDS = _SECONDS_PER_MINUTE


def default_retry_after_seconds() -> int:
    return _RATE_LIMIT_DEFAULT_SECONDS


_RATE_LIMIT_MIN_ENV = "GRAPE_HOST_RATE_LIMIT_MIN_SECONDS"
_RATE_LIMIT_MAX_ENV = "GRAPE_HOST_RATE_LIMIT_MAX_SECONDS"
_RATE_LIMIT_ENV_WARNED = set()
_RATE_LIMIT_ENV_LOCK = threading.Lock()
_RATE_LIMIT_WARN_CAP = 64
_RETRY_HINT_RATE_LIMITED = ("上游平台对当前账号限流：请按提示等待后再试；"
                            "连续重试会继续消耗该账号配额")

_MESSAGE_CLIENT_ERROR = "请求参数有误，请检查输入后重试"
_RETRY_HINT_CLIENT = "请按提示修正输入后重试；此类错误重试无效"

_RETRYABLE_CLIENT_CODES = (408, 429)
_RETRY_HINT_TRANSIENT = "请求暂时无法处理，请稍后重试"

_MESSAGE_KEYS = ("error_message", "message", "msg", "detail",
                 "error_description", "reason", "error")

_SECRET_RE = re.compile(
    r"(?i)\b(access_token|private_token|refresh_token|token|authorization)\b"
    r"(\s*\"?\s*[=:]\s*)(\"?)((?:bearer\s+)?)([^\s&\"',;}]+)")
_SECRET_MASK = "***"
_SECRET_PLACEHOLDERS = frozenset({
    "required", "missing", "invalid", "expired", "absent", "none", "null",
    "true", "false", "empty", "unknown",
})


def _mask_secret(match: "re.Match") -> str:
    value = match.group(5)
    if value.lower() in _SECRET_PLACEHOLDERS:
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{match.group(3)}{match.group(4)}{_SECRET_MASK}"

_BARE_STATUS_RE = re.compile(r"(?i)HTTP\s+\d{3}")

_MAX_MESSAGE_DEPTH = 3


def _message_from_text(value, depth: int = 0) -> str:
    text = str(value).strip()
    if not text:
        return ""
    if text[0] in "{[":
        try:
            return _pick_message(json.loads(text), depth + 1)
        except (ValueError, TypeError):
            return ""
    match = _UPSTREAM_FAILED_CODE_RE.search(text)
    if match:
        tail = text[match.end():].lstrip(": ").strip()
        if tail and tail != text:
            return _pick_message(tail, depth + 1)
    return text


def _pick_message(value, depth: int = 0) -> str:
    if value is None or depth > _MAX_MESSAGE_DEPTH:
        return ""
    if isinstance(value, dict):
        for key in _MESSAGE_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return _message_from_text(candidate, depth + 1)
        for key in _MESSAGE_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, (dict, list)):
                nested = _pick_message(candidate, depth + 1)
                if nested:
                    return nested
        return ""
    return _message_from_text(value, depth)


def upstream_error_message(detail) -> str:
    message = sanitize_upstream_error(_pick_message(detail))
    if _BARE_STATUS_RE.fullmatch(message):
        return ""
    message = _SECRET_RE.sub(_mask_secret, message)
    return message.strip()[:300]


def _error_text(err_or_data) -> str:
    if isinstance(err_or_data, dict):
        return " ".join(
            str(err_or_data.get(k) or "") for k in ("error", "detail"))
    return str(err_or_data or "")


def host_permission_detail(stage: str, message: str = "", upstream_status: int = 0,
                           host_status: str = "partial", missing: list | None = None,
                           step: str = "", retry_hint: str = "") -> dict:
    return {
        "code": 403,
        "error_code": "PERMISSION_DENIED",
        "message": message or _MESSAGE_PERMISSION,
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": upstream_status or None,
                     "retryable": False},
        "retryable": False,
        "retry_hint": retry_hint or _RETRY_HINT_HOST_PERMISSION,
    }


def host_502_detail(stage: str, err_or_data, message: str = "",
                    host_status: str = "partial", missing: list | None = None,
                    step: str = "", retry_hint: str = "") -> dict:
    code = upstream_status_code(err_or_data)
    retryable = code not in (401, 403, 404)
    return {
        "code": 502,
        "error_code": f"UPSTREAM_{stage.upper()}" + (f"_{code}" if code else ""),
        "message": message or _MESSAGE_UPSTREAM_502,
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": code or None, "retryable": retryable},
        "retryable": retryable,
        "retry_hint": retry_hint or _RETRY_HINT_HOST,
    }


def _warn_once(key, message: str) -> None:
    with _RATE_LIMIT_ENV_LOCK:
        if key in _RATE_LIMIT_ENV_WARNED:
            return
        if len(_RATE_LIMIT_ENV_WARNED) > _RATE_LIMIT_WARN_CAP:
            _RATE_LIMIT_ENV_WARNED.clear()
        _RATE_LIMIT_ENV_WARNED.add(key)
    log.warning(message)


def _rate_limit_bound(env_name: str):
    raw = os.environ.get(env_name)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        _warn_once((env_name, str(raw)),
                   f"{env_name}={raw!r} 非整数，忽略该边界（按上游 Retry-After 原值）")
        return None
    if value <= 0:
        _warn_once((env_name, str(raw)),
                   f"{env_name}={value} 非正值，忽略该边界（按上游 Retry-After 原值）")
        return None
    return value


def _rate_limit_bounds() -> tuple:
    low = _rate_limit_bound(_RATE_LIMIT_MIN_ENV)
    high = _rate_limit_bound(_RATE_LIMIT_MAX_ENV)
    if low is not None and high is not None and low > high:
        _warn_once(("bounds", low, high),
                   f"限流边界配置矛盾（min={low}s > max={high}s），忽略两个边界（按上游原值）")
        return None, None
    return low, high


def _clamp_retry_after(seconds) -> int:
    value = _as_int(seconds) or 0
    low, high = _rate_limit_bounds()
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _retry_after_header_value(headers):
    if not headers:
        return None
    try:
        items = headers.items()
    except (AttributeError, TypeError):
        return None
    for key, value in items:
        if str(key).strip().lower() == "retry-after":
            return value
    return None


def upstream_retry_after(err_or_data, default: int = _RATE_LIMIT_DEFAULT_SECONDS) -> int:
    precomputed = None
    if isinstance(err_or_data, dict):
        precomputed = err_or_data.get("retry_after")
    else:
        precomputed = getattr(err_or_data, "retry_after", None)
    if _as_int(precomputed) or 0:
        return _clamp_retry_after(precomputed)
    raw = _retry_after_header_value(getattr(err_or_data, "headers", None))
    if raw is None and isinstance(err_or_data, dict):
        raw = _retry_after_header_value(err_or_data.get("headers"))
    if raw is None:
        match = re.search(r"(?i)retry-after\s*[:=]\s*([0-9]+)", str(err_or_data or ""))
        if match:
            raw = match.group(1)
    seconds = _as_int(raw) if raw is not None else 0
    if seconds <= 0:
        seconds = _as_int(default) or _RATE_LIMIT_DEFAULT_SECONDS
    return _clamp_retry_after(seconds)


def rate_limited_message(retry_after: int = _RATE_LIMIT_DEFAULT_SECONDS) -> str:
    seconds = _clamp_retry_after(_as_int(retry_after) or _RATE_LIMIT_DEFAULT_SECONDS)
    minutes = max(1, (seconds + _SECONDS_PER_MINUTE - 1) // _SECONDS_PER_MINUTE)
    return f"操作过于频繁，请 {minutes} 分钟后重试"


def host_rate_limited_detail(stage: str, err_or_data=None, message: str = "",
                             retry_after: int = _RATE_LIMIT_DEFAULT_SECONDS,
                             step: str = "precheck_permission",
                             host_status: str = "partial",
                             missing: list | None = None,
                             retry_hint: str = "") -> dict:
    seconds = _clamp_retry_after(_as_int(retry_after) or _RATE_LIMIT_DEFAULT_SECONDS)
    return {
        "code": 429,
        "error_code": "RATE_LIMITED",
        "message": message or rate_limited_message(seconds),
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": 429, "retryable": True},
        "retryable": True,
        "retry_after": seconds,
        "retry_hint": retry_hint or _RETRY_HINT_RATE_LIMITED,
    }


def map_vcs_error(err_or_data, *, conflict_on: tuple = (), conflict_markers: tuple = (),
                  stage: str = "vcs", message: str = "",
                  conflict_message: str = "分支已存在",
                  permission_message: str = "",
                  log_prefix: str = "", host_status: str = "partial",
                  missing: list | None = None, step: str = "",
                  retry_hint: str = "") -> HTTPException:
    code = upstream_status_code(err_or_data)
    log.warning(f"{log_prefix or 'vcs upstream'} failed (status={code or 'unknown'}): {err_or_data}")
    if code == 404:
        return HTTPException(status_code=404, detail={"code": 404, "message": _MESSAGE_REPO_NOT_FOUND})
    if code in (401, 403):
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
            "message": permission_message or _MESSAGE_PERMISSION,
        })
    if code in tuple(conflict_on):
        return HTTPException(status_code=409, detail={"code": 409, "message": conflict_message})
    if conflict_markers:
        text = _error_text(err_or_data)
        if any(marker and marker in text for marker in conflict_markers):
            return HTTPException(status_code=409, detail={"code": 409, "message": conflict_message})
    return HTTPException(status_code=502, detail=host_502_detail(
        stage, err_or_data, message=message, host_status=host_status,
        missing=missing, step=step, retry_hint=retry_hint))


def _detail_with_status(code: int, detail):
    if not code or upstream_status_code(detail) == code:
        return detail
    return {"error": f"HTTP {code}", "status_code": code, "detail": detail}


def map_upstream_error(status_code, detail="", *, stage: str = "vcs", message: str = "",
                       permission_message: str = "",
                       conflict_on: tuple = (), conflict_markers: tuple = (),
                       conflict_message: str = "分支已存在",
                       retry_hint: str = "", log_prefix: str = "",
                       host_status: str = "partial", missing: list | None = None,
                       step: str = "") -> HTTPException:
    code = _as_int(status_code)
    log.warning(f"{log_prefix or 'vcs upstream'} failed (status={code or 'unknown'}): {detail}")
    if conflict_markers:
        text = _error_text(detail)
        if any(marker and marker in text for marker in conflict_markers):
            return HTTPException(status_code=409,
                                 detail={"code": 409, "message": conflict_message})
    if code in tuple(conflict_on):
        return HTTPException(status_code=409,
                             detail={"code": 409, "message": conflict_message})
    if code == 404:
        return HTTPException(status_code=404,
                             detail={"code": 404, "message": _MESSAGE_REPO_NOT_FOUND})
    if code in (401, 403):
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
            "message": permission_message or _MESSAGE_PERMISSION,
        })
    if 400 <= code < 500:
        retryable = code in _RETRYABLE_CLIENT_CODES
        return HTTPException(status_code=code, detail={
            "code": code,
            "error_code": f"UPSTREAM_{stage.upper()}_{code}",
            "message": upstream_error_message(detail) or message or _MESSAGE_CLIENT_ERROR,
            "upstream": {"stage": stage, "status": code, "retryable": retryable},
            "retryable": retryable,
            "retry_hint": retry_hint or (
                _RETRY_HINT_TRANSIENT if retryable else _RETRY_HINT_CLIENT),
        })
    return HTTPException(status_code=502, detail=host_502_detail(
        stage, _detail_with_status(code, detail), message=message,
        host_status=host_status, missing=missing, step=step, retry_hint=retry_hint))

