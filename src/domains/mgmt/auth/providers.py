
import hashlib

import os

import secrets

import time

import urllib.parse

import urllib.request

import json

from typing import Protocol

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.user import db as user_db



from src.domains.mgmt.auth.credential_source import (  
    CredentialDecryptError,
    provider_credentials,
)
from src.domains.mgmt.auth.retry_policy import DEFAULT_TOKEN_RETRY, RetryPolicy  








_AUTH_CHANNELS_FILE_NAME = "oauth-providers.json"




_CHANNEL_CARD_FIELDS = {
    "name", "type", "channel_type",
    "auth_url", "token_url", "user_url",
    "scope", "id_field", "login_field", "name_field", "email_field",
    "avatar_field", "pkce_enabled", "brand_color", "accept_header",
    "emails_endpoint", "claims_map",
    
    
    "redirect_uri",
    
    
    
    "whitelist_column",
    
    
    "pat_create_url",
    
    
    "existence_url",
    
    
    
    "org_existence_url",
    "idp_sso_url", "attribute_map",     
}
_REQUIRED_CHANNEL_CARD_FIELDS = ("auth_url", "token_url", "user_url")

def _repo_root(start: str) -> str:
    cur = os.path.dirname(os.path.abspath(start))
    while cur and cur != "/":
        if os.path.isdir(os.path.join(cur, "configs")):
            return cur
        cur = os.path.dirname(cur)
    return os.path.dirname(os.path.abspath(start))

_AUTH_CHANNELS_FILE = os.path.join(_repo_root(__file__), "configs", _AUTH_CHANNELS_FILE_NAME)


_order_cache_key = None
_order_cache_idx: "list[str] | None" = None

def _builtin_channels_from_file(path: str) -> "dict[str, dict]":
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception as e:
        log.error(f"oauth-providers.json 解析失败 {path}: {e}（无渠道可用）")
        return {}
    if not isinstance(data, dict):
        log.error(f"oauth-providers.json 顶层必须是 {{provider: card}} 对象（实际 {type(data).__name__}）")
        return {}
    raws: dict[str, dict] = {}
    for provider, raw in data.items():
        provider = str(provider or "").strip()
        
        
        if not provider or provider.startswith("_"):
            continue
        if not isinstance(raw, dict):
            log.error(f"oauth-providers.json: {provider!r} 卡不是 JSON 对象（整卡拒绝）")
            continue
        _creds = [k for k in ("client_id", "client_secret") if k in raw]
        card = {k: v for k, v in raw.items()
                if k not in ("client_id", "client_secret") and not str(k).startswith("_")}
        if _creds:
            log.warning(f"oauth-providers.json: {provider} 卡内出现 {_creds} —— 凭据不进配置文件，"
                        f"已剥离；请在管理面「登录渠道」或 meta oauth_{provider}_client_id/secret 配置")
        unknown = set(card) - _CHANNEL_CARD_FIELDS
        if unknown:
            log.error(f"oauth-providers.json: {provider} 含未知键 {sorted(unknown)}"
                      f"（合法键={sorted(_CHANNEL_CARD_FIELDS)}），整卡拒绝")
            continue
        missing = [k for k in _REQUIRED_CHANNEL_CARD_FIELDS if not str(card.get(k) or "").strip()]
        if missing:
            log.error(f"oauth-providers.json: {provider} 缺必填端点 {missing}，整卡拒绝")
            continue
        raws[provider] = card
    return raws

def builtin_channels() -> "dict[str, dict]":
    return _builtin_channels_from_file(_AUTH_CHANNELS_FILE)


_PROVIDERS_CACHE: dict[str, dict] = {}

_loaded: bool = False

_cache_ts: float = 0.0          

_CACHE_TTL: float = 300.0       

_providers_lock = __import__("threading").Lock()

_CHANNEL_TABLE_FIELDS = (
    "name", "type", "auth_url", "token_url", "user_url", "emails_endpoint", "scope",
    "id_field", "login_field", "name_field", "avatar_field", "redirect_uri",
    "brand_color", "accept_header",
)


def _channels_from_table() -> dict:
    try:
        from src.domains.platform.public import is_table_backed

        if not is_table_backed():
            return {}
        import json as _json
        from sqlalchemy.orm import Session
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

        out: dict[str, dict] = {}
        with Session(get_engine()) as s:
            for row in OAuthChannelRepo.list_all(s, enabled_only=True):
                
                
                
                _prov = str(row.provider) if row.provider is not None else ""
                _prov = _prov.strip()
                if not _prov or _prov.startswith("_"):
                    continue
                card = {f: getattr(row, f) or "" for f in _CHANNEL_TABLE_FIELDS}
                card["pkce_enabled"] = bool(row.pkce_enabled)
                try:
                    card["repo_links"] = _json.loads(row.repo_links_json or "[]")
                except Exception:
                    card["repo_links"] = []
                out[row.provider] = card
        return out
    except Exception as e:
        log.warning(f"oauth_channels table read failed, fallback to file+meta: {e}")
        return {}

def _load_providers():
    global _loaded, _cache_ts
    if _loaded and (time.time() - _cache_ts < _CACHE_TTL):
        return
    with _providers_lock:
        
        if _loaded and (time.time() - _cache_ts < _CACHE_TTL):
            return
        
        
        if os.path.isfile(_AUTH_CHANNELS_FILE):
            merged = {p: dict(c) for p, c in _builtin_channels_from_file(_AUTH_CHANNELS_FILE).items()}
        else:
            merged = {}
            log.error(f"oauth-providers.json 缺失 {_AUTH_CHANNELS_FILE} —— 当前无可用登录渠道"
                      f"（该文件是运行必需配置，随仓库发布；解耦后不放回代码兜底卡）")
        raw = user_db.get_meta_value("oauth_providers_config") or ""
        if raw:
            try:
                data = json.loads(raw)
                for provider, card in (data or {}).items():
                    provider = str(provider or "").strip()
                    
                    
                    
                    
                    if not provider or provider.startswith("_"):
                        continue
                    if not isinstance(card, dict):
                        continue
                    _base = dict(merged.get(provider) or {})
                    _base.update(card)
                    merged[provider] = _base
                log.info(f"Loaded {len(merged)} OAuth channels (file cards + meta overrides): {sorted(merged)}")
            except Exception as e:
                log.warning(f"oauth_providers_config 解析失败: {e} —— 仅用文件卡: {sorted(merged)}")
        else:
            log.info(f"Using auth-channel file cards: {sorted(merged)}")

        
        
        _tbl = _channels_from_table()
        if _tbl:
            for _p, _card in _tbl.items():
                merged[_p] = dict(_card)
            log.info(f"oauth channels from table: {sorted(_tbl)}")

        _PROVIDERS_CACHE.clear()
        _PROVIDERS_CACHE.update(merged)
        _loaded = True
        _cache_ts = time.time()

def invalidate_provider_cache():
    global _loaded
    with _providers_lock:
        _loaded = False
    log.info("OAuth provider cache invalidated")

def get_provider(provider: str) -> "dict | None":
    _load_providers()
    return _PROVIDERS_CACHE.get(provider)

def is_channel_enabled(provider: str) -> bool:
    try:
        from src.domains.platform.public import is_table_backed

        if not is_table_backed():
            return True
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

        with Session(get_engine()) as s:
            row = OAuthChannelRepo.get(s, str(provider))
        if row is None:
            return False  
        return bool(getattr(row, "enabled", 1))
    except Exception as e:
        from src.kernel.config import log

        log.warning(f"is_channel_enabled 读取失败，按启用处理（fail-open）: {e}")
        return True


def list_providers() -> list[str]:
    _load_providers()
    return list(_PROVIDERS_CACHE.keys())


def _catalog_order_index() -> "dict[str, int]":
    
    
    
    global _order_cache_key, _order_cache_idx
    order: list[str] = []
    try:
        _st = os.stat(_AUTH_CHANNELS_FILE)
        _key = (_AUTH_CHANNELS_FILE, int(_st.st_mtime), int(_st.st_size))
        if _order_cache_key == _key and _order_cache_idx is not None:
            order = _order_cache_idx
        else:
            with open(_AUTH_CHANNELS_FILE, encoding="utf-8") as f:
                _cfg = json.load(f)
            order = [p for p in (_cfg.get("_ui_order") or []) if isinstance(p, str) and p]
            _order_cache_key = _key
            _order_cache_idx = order
    except Exception:
        order = []
    idx = {p: i for i, p in enumerate(order)}
    for k in list_providers():
        if k not in idx:
            idx[k] = len(idx)
    return idx


def _catalog_from_object() -> "list[dict]":
    try:
        from src.domains.platform.public import is_table_backed

        if not is_table_backed():
            return []
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

        with Session(get_engine()) as s:
            rows = list(OAuthChannelRepo.list_all(s, enabled_only=True))
        if not rows:
            return []
        from src.domains.runtime.public import get_platform_card

        out = []
        for row in rows:
            
            provider = str(row.provider) if row.provider is not None else ""
            provider = provider.strip()
            if not provider or provider.startswith("_"):
                continue
            cfg = get_provider(provider) or {}
            pat_url = str(cfg.get("pat_create_url") or "").strip()
            try:
                card = get_platform_card(provider)
                if not pat_url:
                    pat_url = (getattr(card, "pat_create_url", "") or "") if card else ""
            except Exception:
                pat_url = ""
            from src.domains.mgmt.auth.credential_source import configured_from_row
            out.append({
                "provider": provider,
                "name": str(row.name or cfg.get("name") or provider),
                
                
                "configured": configured_from_row(
                    provider,
                    str(getattr(row, "client_id_enc", "") or ""),
                    str(getattr(row, "client_secret_enc", "") or "")),
                "brand_color": str(row.brand_color or cfg.get("brand_color") or ""),
                "pat_create_url": pat_url,
            })
        _idx = _catalog_order_index()
        out.sort(key=lambda c: (_idx.get(c["provider"], len(_idx)), c["provider"]))
        return out
    except Exception as e:
        log.warning(f"oauth_channels table read failed, fallback to file+meta: {e}")
        return []


def providers_catalog() -> "list[dict]":
    _from_table = _catalog_from_object()
    if _from_table:
        return _from_table

    from src.domains.mgmt.user.db import get_meta_value
    
    _idx = _catalog_order_index()
    keys = sorted(list_providers(), key=lambda k: (_idx.get(k, len(_idx)), k))
    result = []
    
    
    
    from src.domains.runtime.public import get_platform_card

    for key in keys:
        cfg = get_provider(key) or {}
        pat_url = str(cfg.get("pat_create_url") or "").strip()
        try:
            card = get_platform_card(key)
            if not pat_url:
                pat_url = (getattr(card, "pat_create_url", "") or "") if card else ""
        except Exception:
            pat_url = ""
        result.append({
            "provider": key,
            "name": cfg.get("name", key),
            "configured": channel_configured(key),
            "brand_color": cfg.get("brand_color", ""),
            "pat_create_url": pat_url,
        })
    return result

def generate_pkce() -> tuple[str, str]:
    verifier_bytes = secrets.token_bytes(32)
    code_verifier = base64url_encode(verifier_bytes)
    challenge_bytes = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64url_encode(challenge_bytes)
    return code_verifier, code_challenge

def base64url_encode(data: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

def save_oauth_state(state: str, provider: str, data: "dict | None" = None,
                     pkce_verifier: str = "") -> None:
    state_data = data or {}
    if pkce_verifier:
        state_data["pkce_verifier"] = pkce_verifier
    user_db.save_oauth_state(state, provider, state_data)

def validate_oauth_state(state: str, provider: str) -> "dict | None":
    return user_db.validate_oauth_state(state, provider)

def build_auth_url(provider: str, state: str, redirect_uri: str,
                   extra_state_data: "dict | None" = None,
                   prompt: str = "") -> "dict | None":
    cfg = get_provider(provider)
    if not cfg:
        return None

    
    
    _cid = _get_client_id(provider)
    if not _cid:
        log.warning(f"build_auth_url: {provider} client_id 未配置（渠道凭证缺失），拒绝拼 URL")
        return None

    
    code_verifier = ""
    code_challenge = ""
    if cfg.get("pkce_enabled"):
        code_verifier, code_challenge = generate_pkce()

    
    
    
    state_data = dict(extra_state_data or {})
    if code_verifier:
        state_data["pkce_verifier"] = code_verifier
    state_data["redirect_uri"] = redirect_uri
    user_db.save_oauth_state(state, provider, state_data)

    params = {
        "client_id": _cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
    }
    scope = cfg.get("scope", "")
    if scope:
        params["scope"] = scope
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    if prompt:
        params["prompt"] = prompt

    auth_url = f"{cfg['auth_url']}?{urllib.parse.urlencode(params)}"
    return {"redirect_url": auth_url, "code_verifier": code_verifier}

def exchange_token(provider: str, code: str, redirect_uri: str,
                   code_verifier: str = "",
                   policy: "RetryPolicy | None" = None) -> "tuple[dict | None, str]":
    cfg = get_provider(provider)
    if not cfg:
        return None, "not_configured"

    
    try:
        client_id, client_secret = get_client_credentials(provider)
    except CredentialDecryptError as e:
        log.error(f"Exchange token for {provider} blocked by credential failure: {e}")
        return None, CredentialDecryptError.code
    if not client_id:
        return None, "not_configured"

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }
    if code_verifier:
        data["code_verifier"] = code_verifier

    retry = policy or DEFAULT_TOKEN_RETRY
    try:
        import requests as _req
        _proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
        _proxies = {"https": _proxy, "http": _proxy} if _proxy else None
        last_err_type = "token_exchange_failed"
        for _attempt in range(retry.attempts):
            try:
                resp = _req.post(
                    cfg["token_url"],
                    data=data,
                    headers={"Accept": "application/json"},
                    timeout=(5, 10),  
                    proxies=_proxies,
                )
            except Exception as e:
                if not retry.should_retry_exception(e):
                    log.error(f"Exchange token for {provider} non-retryable error: "
                              f"{type(e).__name__}: {e}")
                    return None, "token_exchange_failed"
                last_err_type = "network_timeout" if "Timeout" in {
                    c.__name__ for c in type(e).__mro__} else "token_exchange_failed"
                log.warning(f"Exchange token for {provider} transient failure "
                            f"(attempt {_attempt + 1}/{retry.attempts}): "
                            f"{type(e).__name__}: {e}")
                if not retry.is_last_attempt(_attempt):
                    import time as _t
                    _t.sleep(retry.delay_for(_attempt))
                continue

            status = int(getattr(resp, "status_code", 0) or 0)
            if retry.should_retry_status(status):
                last_err_type = "token_exchange_failed"
                log.warning(f"Exchange token for {provider} provider 5xx (attempt "
                            f"{_attempt + 1}/{retry.attempts}): status={status} "
                            f"body={_resp_body_snippet(resp)}")
                if retry.should_retry_server_error(_attempt):
                    import time as _t
                    _t.sleep(retry.delay_for(_attempt))
                    continue
                
                
                log.error(f"Exchange token for {provider} 5xx: code may already be "
                          f"consumed, not re-presenting it (status={status})")
                return None, "token_exchange_failed"
            if status >= 400:
                
                
                oauth_err, desc = _parse_oauth_error(resp)
                log.error(f"Exchange token for {provider} rejected by provider: "
                          f"status={status} error={oauth_err or '-'} "
                          f"error_description={desc or '-'} "
                          f"body={_resp_body_snippet(resp)}")
                return None, "token_exchange_failed"

            try:
                return resp.json(), ""
            except Exception as e:
                log.error(f"Exchange token for {provider} invalid JSON response: "
                          f"status={status} {type(e).__name__}: {e} "
                          f"body={_resp_body_snippet(resp)}")
                return None, "token_exchange_failed"
        log.warning(f"Exchange token for {provider} failed after {retry.attempts} attempts: "
                    f"{last_err_type}")
        return None, last_err_type
    except Exception as e:
        log.warning(f"Exchange token for {provider} failed: {e}")
        return None, "token_exchange_failed"


def _resp_body_snippet(resp, limit: int = 300) -> str:
    try:
        return str(resp.text or "")[:limit].replace("\n", " ")
    except Exception:
        return ""


def _mask_token_in_url(url: str) -> str:
    import re as _re

    return _re.sub(r"(access_token=)[^&\s]+", r"\1***", str(url or ""), flags=_re.I)





_NAME_FALLBACK_FIELDS = ("displayName", "nickName", "name", "login", "userName")


def _parse_oauth_error(resp) -> "tuple[str, str]":
    try:
        body = resp.json()
        if isinstance(body, dict):
            return str(body.get("error") or ""), str(body.get("error_description") or "")
    except Exception:
        pass
    try:
        import urllib.parse as _up

        parsed = _up.parse_qs(str(resp.text or ""))
        return (parsed.get("error", [""])[0], parsed.get("error_description", [""])[0])
    except Exception:
        return "", ""

def get_user_info(provider: str, access_token: str) -> "dict | None":
    cfg = get_provider(provider)
    if not cfg:
        return None

    try:
        import requests as _req
        
        user_url = cfg["user_url"]
        
        
        _token_in_url = "{access_token}" in user_url
        if _token_in_url:
            user_url = user_url.replace(
                "{access_token}", urllib.parse.quote(access_token, safe=""))
        headers = {
            "Accept": cfg.get("accept_header", "application/json"),
        }
        if not _token_in_url:
            headers["Authorization"] = f"Bearer {access_token}"

        _proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
        _proxies = {"https": _proxy, "http": _proxy} if _proxy else None

        resp = _req.get(user_url, headers=headers, timeout=15, proxies=_proxies)
        # 2026-11-21 华为现场：user_url 指错端点时上游回 500 HTML 页，raise_for_status
        # 抛的异常里只有 URL，定位不到「端点错」还是「token 失效」。这里显式带上状态码、
        # 打码后的端点与响应片段，才看得出是哪一类问题（token 不进日志）。
        _sc = getattr(resp, "status_code", 200)
        if _sc is not None and int(_sc) >= 400:
            log.warning(
                f"Get user info for {provider} failed: HTTP {_sc} "
                f"url={_mask_token_in_url(user_url)} body={_resp_body_snippet(resp)}")
            return None
        user_info = resp.json()
    except Exception as e:
        log.warning(f"Get user info for {provider} failed: {type(e).__name__}: {e}")
        return None

    result = {
        "external_id": str(user_info.get(cfg["id_field"], "")),
        "external_login": user_info.get(cfg["login_field"], ""),
        "external_name": user_info.get(cfg["name_field"], ""),
        
        "external_avatar": user_info.get(cfg.get("avatar_field", "avatar_url"), ""),
        "access_token": access_token,
        "refresh_token": "",
        "email": user_info.get("email", "") or "",
        "email_verified": bool(user_info.get("email_verified", False)),
    }

    
    
    _name = str(result.get("external_name") or "").strip()
    if not _name:
        
        _hit = ""
        for _k in _NAME_FALLBACK_FIELDS:
            _v = str(user_info.get(_k) or "").strip()
            if _v:
                result["external_name"] = _v
                _hit = _k
                break
        if _hit:
            log.warning(
                f"userinfo: provider={provider} 卡 name_field={cfg['name_field']!r} 未命中，"
                f"回落 {_hit!r}（疑似字段名配错，建议改平台卡）")
        else:
            log.warning(
                f"userinfo: provider={provider} 无可用昵称字段 "
                f"（响应键={sorted(str(k) for k in user_info)[:10]}，"
                f"卡 name_field={cfg['name_field']!r}）")
    _emails_ep = _channel_emails_endpoint(provider, cfg)
    if _emails_ep:
        try:
            emails_resp = _req.get(
                _emails_ep,
                headers=headers, timeout=15, proxies=_proxies,
            )
            emails_resp.raise_for_status()
            emails = emails_resp.json()
            if not result["email"]:
                
                for e in emails:
                    if e.get("primary") and e.get("verified"):
                        result["email"] = e.get("email", "")
                        result["email_verified"] = True
                        break
            else:
                
                
                _target = str(result["email"]).strip().lower()
                for e in emails:
                    if (str(e.get("email") or "").strip().lower() == _target
                            and e.get("verified")):
                        result["email_verified"] = True
                        break
        except Exception as e:
            log.warning(f"Get GitHub emails for {result.get('external_login')} failed: {e}")

    return result




def get_client_credentials(provider: str) -> "tuple[str, str]":
    cid, sec = provider_credentials.pair(provider)
    if cid.error or sec.error:
        err = cid.error or sec.error
        raise CredentialDecryptError(provider, (cid.field if cid.error else sec.field), err)
    return cid.value, sec.value


def _get_client_id(provider: str) -> str:
    try:
        return get_client_credentials(provider)[0]
    except CredentialDecryptError as e:
        log.error("get_client_id blocked: %s", e)
        return ""


def _get_client_secret(provider: str) -> str:
    try:
        return get_client_credentials(provider)[1]
    except CredentialDecryptError as e:
        log.error("get_client_secret blocked: %s", e)
        return ""


def channel_configured(provider: str) -> bool:
    return provider_credentials.configured(provider)











from src.domains.mgmt.auth.account_existence import (  
    check_login_exists,
    existence_url,
    mask_login_name,
    whitelist_verify_enabled,
    whitelist_verify_timeout,
)


def get_redirect_uri(request, provider: str = "") -> str:
    
    if provider:
        cfg = get_provider(provider)
        if cfg and cfg.get("redirect_uri"):
            return cfg["redirect_uri"]

    
    
    if not provider:
        raise ValueError("get_redirect_uri requires a non-empty provider after callback route split")
    path = f"/api/auth/callback/{provider}"
    
    try:
        from src.domains.mgmt.user.db import get_browser_callback_url
        base = get_browser_callback_url()
        if base and "localhost" not in base and "127.0.0.1" not in base:
            return f"{base.rstrip('/')}{path}"
    except Exception:
        pass

    
    
    from src.kernel.security_config import is_production
    if is_production():
        scheme = "https"
    else:
        scheme = "https" if request.headers.get("X-Forwarded-Proto") == "https" else "http"
    host = _get_trusted_host(request)
    return f"{scheme}://{host}{path}"

def _get_trusted_host(request) -> str:
    
    trusted_hosts = os.environ.get("TRUSTED_HOSTS", "").strip()
    fwd_host = request.headers.get("X-Forwarded-Host", "").strip() if trusted_hosts else ""
    raw_host = request.headers.get("Host", "")

    
    _local = ("localhost", "127.0.0.1", "0.0.0.0", "::1")
    candidate = ""
    if fwd_host and not any(fwd_host.lower() == lh or fwd_host.lower().startswith(lh + ":") for lh in _local):
        candidate = fwd_host
    elif raw_host and not any(raw_host.lower() == lh or raw_host.lower().startswith(lh + ":") for lh in _local):
        candidate = raw_host
    else:
        candidate = raw_host  

    
    if trusted_hosts:
        hosts = [h.strip().lower() for h in trusted_hosts.split(",") if h.strip()]
        if candidate.lower() in hosts:
            return candidate
        
        safe_host = candidate.replace("\n", "").replace("\r", "")
        log.warning(f"Host '{safe_host}' not in TRUSTED_HOSTS, using fallback '{hosts[0]}'")
        return hosts[0]

    
    return candidate

def is_oidc_channel(cfg: "dict | None") -> bool:
    if not cfg:
        return False
    return str(cfg.get("type") or cfg.get("channel_type") or "").strip().lower() == "oidc"

def _channel_emails_endpoint(provider: str, cfg: "dict | None" = None) -> str:
    try:
        raw = (cfg or {}).get("emails_endpoint")
        if raw is not None:
            return str(raw)
        if provider == "builtin_default_github_only_marker":
            pass
    except Exception:
        pass
    
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
        if card is not None and card.git_tree_family == "github_api":
            return f"https://{card.host.rstrip('/')}/user/emails" if card.host != "github.com" else "https://api.github.com/user/emails"
    except Exception:
        pass
    return ""



