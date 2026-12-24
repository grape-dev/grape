from __future__ import annotations

import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

from src.kernel.config import log

_POLICY_TTL_SECONDS = int(os.environ.get("UPSTREAM_POLICY_TTL_SECONDS", "60"))
_POLICY_CACHE: "dict[str, tuple[float, str, bool]]" = {}

_REDIRECT_CODES = (301, 302, 303, 307, 308)
_CREDENTIAL_HEADERS = ("authorization", "private-token", "cookie")


class _NoRedirect(urllib.request.HTTPRedirectHandler):

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    scheme = parts.scheme.lower()
    port = parts.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{parts.hostname.lower()}"
    return f"{scheme}://{parts.hostname.lower()}:{port}"


def same_origin(left: str, right: str) -> bool:
    o = _origin(left)
    return bool(o) and o == _origin(right)


def strip_credentials(headers: dict, *, cross_origin: bool) -> dict:
    if not cross_origin:
        return dict(headers or {})
    return {k: v for k, v in (headers or {}).items()
            if str(k).strip().lower() not in _CREDENTIAL_HEADERS}


def is_redirect_code(code) -> bool:
    try:
        return int(code) in _REDIRECT_CODES
    except (TypeError, ValueError):
        return False


def location_of(headers) -> str:
    for key, value in (headers or {}).items() if hasattr(headers or {}, "items") else []:
        if str(key).strip().lower() == "location":
            return str(value or "").strip()
    try:
        return str((headers or {}).get("Location") or "").strip()
    except Exception:
        return ""


class _FollowOnceRedirect(urllib.request.HTTPRedirectHandler):

    max_repeats = 1
    max_redirections = 1

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_redirect_code(code):
            return None
        if int(code) == 303:
            _method = str(req.get_method() or "GET").upper()
            if _method not in ("GET", "HEAD"):
                log.warning("upstream_http: 303 on %s not replayed "
                            "(request already processed upstream)", _method)
                return None
        if int(getattr(req, "_grape_redirect_hops", 0) or 0) >= 1:
            return None
        old_url = str(getattr(req, "full_url", "") or "")
        if not same_origin(old_url, newurl):
            log.warning("upstream_http: cross-origin redirect refused "
                        f"({_origin(old_url)} -> {_origin(newurl)})")
            return None
        new_headers = strip_credentials(dict(getattr(req, "headers", None) or {}),
                                        cross_origin=False)
        new_req = urllib.request.Request(
            newurl, data=getattr(req, "data", None), headers=new_headers,
            method=req.get_method())
        new_req._grape_redirect_hops = int(getattr(req, "_grape_redirect_hops", 0) or 0) + 1
        new_req._grape_redirect_from = old_url
        return new_req


def _api_base_key(url: str) -> str:
    import urllib.parse as _up
    try:
        parts = _up.urlsplit(url)
    except Exception:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def policy_for(url: str) -> "tuple[str, bool]":
    key = _api_base_key(url)
    if not key:
        return "", True
    import time as _time

    cached = _POLICY_CACHE.get(key)
    if cached is not None and (_time.time() - cached[0]) < _POLICY_TTL_SECONDS:
        return cached[1], cached[2]
    ca_bundle, allow_redirects = "", True
    try:
        from src.kernel.ports import vcs_cards as _vcs_cards

        for provider in _vcs_cards.list_vcs_platforms():
            card = _vcs_cards.get_platform_card(provider)
            api_base = str(getattr(card, "api_base", "") or "").rstrip("/")
            if not api_base or not (url == api_base or url.startswith(api_base + "/")):
                continue
            ca_bundle = str(getattr(card, "ca_bundle", "") or "")
            allow_redirects = str(getattr(card, "dialect", "") or "") != "gitlab"
            break
    except Exception as e:
        log.debug(f"upstream_http: card policy lookup skipped: {e}")
        return "", True
    _POLICY_CACHE[key] = (_time.time(), ca_bundle, allow_redirects)
    return ca_bundle, allow_redirects


def reset_cache() -> None:
    _POLICY_CACHE.clear()


def ssl_context(ca_bundle: str) -> "ssl.SSLContext | None":
    if not ca_bundle:
        return None
    try:
        return ssl.create_default_context(cafile=ca_bundle)
    except Exception as e:
        log.warning(f"upstream_http: ca_bundle 加载失败，回落系统 CA: {ca_bundle}: {e}")
        return None


def open_with_policy(req, *, timeout: float = 30.0, ca_bundle: str = "",
                     allow_redirects: "bool | None" = None):
    _url = getattr(req, "full_url", None)
    if _url is None:
        return urllib.request.urlopen(req, timeout=timeout)
    ca, policy_redirects = policy_for(_url)
    ca = ca_bundle or ca
    follow = policy_redirects if allow_redirects is None else allow_redirects
    handlers: list = []
    ctx = ssl_context(ca)
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    handlers.append(_FollowOnceRedirect() if follow else _NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)
