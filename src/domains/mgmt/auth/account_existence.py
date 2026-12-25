
import hashlib
import os
import urllib.parse

from src.kernel.config import log

_EXISTENCE_TIMEOUT_DEFAULT_S = 3.0
_EXISTENCE_TIMEOUT_MAX_S = 3.0
_EXISTENCE_STATUS_FOUND = "found"
_EXISTENCE_STATUS_NOT_FOUND = "not_found"
_EXISTENCE_STATUS_UNKNOWN = "unknown"
_EXISTENCE_NOT_FOUND_STATUS = (404, 410)
_OFF_VALUES = ("0", "false", "no", "off")
_NOT_FOUND_BODY_MARKERS = (
    "not_exist", "notexist", "not found", "notfound", "no such user", "用户不存在",
)
_EXISTENCE_MARKER_KEYS = (
    "message", "error", "code", "error_code_name", "error_message",
)


def _provider_config(provider: str) -> dict:
    from src.domains.mgmt.auth import providers

    return providers.get_provider(provider) or {}


def _builtin_channel(provider: str) -> dict:
    from src.domains.mgmt.auth import providers

    return providers.builtin_channels().get(provider) or {}


def whitelist_verify_enabled() -> bool:
    return str(os.environ.get("GRAPE_WHITELIST_VERIFY", "1")).strip().lower() not in _OFF_VALUES


def whitelist_verify_timeout() -> float:
    try:
        val = float(os.environ.get("GRAPE_WHITELIST_VERIFY_TIMEOUT", ""))
    except (TypeError, ValueError):
        return _EXISTENCE_TIMEOUT_DEFAULT_S
    if val <= 0 or val > _EXISTENCE_TIMEOUT_MAX_S:
        return _EXISTENCE_TIMEOUT_DEFAULT_S
    return val


def _existence_url_for(provider: str, cfg: "dict | None", key: str = "existence_url") -> str:
    url = str((cfg or {}).get(key) or "").strip()
    if url:
        return url
    try:
        return str(_builtin_channel(provider).get(key) or "").strip()
    except Exception as exc:
        log.warning(
            "existence_url(file card) 读取失败，按无端点处理: provider=%s key=%s err=%s",
            provider, key, type(exc).__name__,
        )
        return ""


def existence_url(provider: str, login: str) -> str:
    cfg = _provider_config(provider)
    tpl = _existence_url_for(provider, cfg)
    if "{login}" not in tpl:
        return ""
    return tpl.replace("{login}", urllib.parse.quote(str(login or ""), safe=""))


def mask_login_name(login: str) -> str:
    s = str(login or "")
    if not s:
        return ""
    digest = hashlib.sha256(s.encode("utf-8")).hexdigest()
    if len(s) <= 2:
        return f"**{len(s)}**{digest[-6:]}"
    return f"{s[:2]}**{len(s)}**{digest[-6:]}"


def _existence_result(status: str, *, http_status: int = 0, reason: str = "") -> dict:
    return {
        "status": status,
        "verified": status == _EXISTENCE_STATUS_FOUND,
        "http_status": int(http_status or 0),
        "reason": reason,
    }


def _probe_existence(provider: str, cfg: "dict", template: str,
                     login: str, timeout: "float | None" = None) -> "tuple[int, dict | None, str]":
    url = template.replace("{login}", urllib.parse.quote(login, safe=""))
    _t = timeout if timeout is not None else whitelist_verify_timeout()
    _proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    _proxies = {"https": _proxy, "http": _proxy} if _proxy else None
    try:
        import requests as _req

        resp = _req.get(
            url,
            headers={
                "Accept": cfg.get("accept_header", "application/json"),
                "User-Agent": "grape-account-existence-check",
            },
            timeout=_t,
            proxies=_proxies,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
    except Exception as e:
        reason = "timeout" if "timeout" in type(e).__name__.lower() else "network_error"
        log.warning(f"check_login_exists: provider={provider} login_masked={mask_login_name(login)} "
                    f"probe failed ({type(e).__name__}) -> fail-open")
        return 0, None, reason
    body = None
    if status == 200:
        try:
            body = resp.json()
        except Exception:
            body = None
    return status, body, ""


def check_login_exists(provider: str, login: str, *, timeout: "float | None" = None) -> dict:
    provider = str(provider or "").strip().lower()
    name = str(login or "").strip()
    if not name:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="login_empty")
    if not whitelist_verify_enabled():
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="verify_disabled")
    try:
        cfg = _provider_config(provider)
    except Exception as e:
        log.warning(f"check_login_exists: provider {provider} config read failed: {e}")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="config_error")
    template = _existence_url_for(provider, cfg)
    if not template or "{login}" not in template:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="no_anonymous_lookup")

    status, body, probe_reason = _probe_existence(provider, cfg, template, name, timeout)
    if status in _EXISTENCE_NOT_FOUND_STATUS:
        org_template = _existence_url_for(provider, cfg, "org_existence_url")
        if not org_template:
            return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                     http_status=status, reason=f"http_{status}")
        org_status, _, org_reason = _probe_existence(provider, cfg, org_template, name, timeout)
        if org_status == 200:
            return _existence_result(_EXISTENCE_STATUS_FOUND,
                                     http_status=status, reason="org_namespace")
        if org_status in _EXISTENCE_NOT_FOUND_STATUS:
            return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                     http_status=status, reason=f"http_{status}+org_{org_status}")
        log.info(f"check_login_exists: provider={provider} login_masked={mask_login_name(name)} "
                 f"org probe status={org_status}, fail-open")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=org_status, reason=org_reason or "org_probe_unknown")
    if status == 200:
        if isinstance(body, dict):
            if body.get("id") or body.get("login") or body.get("user_name"):
                return _existence_result(_EXISTENCE_STATUS_FOUND,
                                         http_status=status, reason="ok")
            markers = " ".join(str(body.get(k) or "") for k in _EXISTENCE_MARKER_KEYS).lower()
            if "not_exist" in markers or any(m in markers for m in _NOT_FOUND_BODY_MARKERS):
                return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                         http_status=status, reason="not_exist_body")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=status, reason="unrecognized_body")
    if status == 429:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=status, reason="rate_limited")
    reason = probe_reason or (f"http_{status}" if status else "network_error")
    log.info(f"check_login_exists: provider={provider} login_masked={mask_login_name(name)} "
             f"probe status={status}, fail-open")
    return _existence_result(_EXISTENCE_STATUS_UNKNOWN, http_status=status, reason=reason)
