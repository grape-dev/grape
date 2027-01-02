import asyncio
import json as _json_mod
import logging
import os
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from src.api.admin_page import serve_admin_page
from src.api.frontend_flags import apply_feature_flags, apply_faro_toggle, faro_enabled
from src.api.frontend_rum import app_version, apply_rum_env


def _grape_version_script() -> str:
    from src.api.openapi import _source_commit
    sha = _source_commit()
    return f"window.GRAPE_VERSION={sha!r};"


def _brand_links_script() -> str:
    """品牌外链首帧注入；取不到配置也不能拖垮页面渲染。"""
    try:
        from src.api.brand_links import brand_links_script
        return brand_links_script()
    except Exception as e:
        log.warning(f"brand links injection skipped: {e}")
        return ""


log = logging.getLogger(__name__)

_FARO_UPSTREAM = os.environ.get("GRAPE_FARO_UPSTREAM", "").strip()
_FARO_MAX_BODY = int(os.environ.get("GRAPE_FARO_MAX_BODY", str(256 * 1024)))
_FARO_RETRY_AFTER_DISABLED = "3600"
_FARO_RETRY_AFTER_DEGRADED = "60"



_FARO_STRICT_ORIGIN = os.environ.get("GRAPE_FARO_STRICT_ORIGIN", "1").strip() not in ("0", "false", "no")


def _registered(app: FastAPI, path: str, method: str = "GET") -> bool:
    from src.api.server_common import has_route
    return has_route(app, path, method)


def _spa_post(app: FastAPI, path: str, *, include_in_schema: bool = True):
    def deco(fn):
        if not _registered(app, path, "POST"):
            app.add_api_route(path, fn, methods=["POST"], include_in_schema=include_in_schema)
        return fn
    return deco


def _spa_get(app: FastAPI, path: str, *, include_in_schema: bool = True):
    def deco(fn):
        if not _registered(app, path):
            app.add_api_route(path, fn, methods=["GET"], include_in_schema=include_in_schema)
        return fn
    return deco


def install_spa_routes(app: FastAPI) -> None:
    from src.kernel.config import WORKSPACE_DIR as _WS_DIR

    _mounted = {getattr(r, "name", None) for r in app.routes}

    _ISSUE_ATTACH_DIR = os.path.join(_WS_DIR, "..", "data", "issue_attachments")
    os.makedirs(_ISSUE_ATTACH_DIR, exist_ok=True)
    if "issue_attachments" not in _mounted:
        from src.api.server_common import IssueAttachmentStaticFiles
        app.mount("/static/issue_attachments", IssueAttachmentStaticFiles(directory=_ISSUE_ATTACH_DIR), name="issue_attachments")

    _api_dir = os.path.dirname(os.path.abspath(__file__))
    _COMMUNITY_UPLOAD_DIR = os.path.join(_api_dir, "data", "community_uploads")
    os.makedirs(_COMMUNITY_UPLOAD_DIR, exist_ok=True)
    if "community_uploads" not in _mounted:
        from src.api.server_common import SafeUploadStaticFiles
        app.mount("/static/community_uploads", SafeUploadStaticFiles(directory=_COMMUNITY_UPLOAD_DIR), name="community_uploads")

    _UPLOADS_DIR = os.path.join(_api_dir, "frontend", "shell", "uploads")
    os.makedirs(_UPLOADS_DIR, exist_ok=True)
    if "uploads_static" not in _mounted:
        from src.api.server_common import SafeUploadStaticFiles
        app.mount("/static/uploads", SafeUploadStaticFiles(directory=_UPLOADS_DIR), name="uploads_static")

    from src.api.frontend_assets import (
        resolve_frontend_static_dirs,
        vue_dist_dir,
        warn_missing_vue_dist,
    )
    STATIC_DIR, STATIC_JS_DIR = resolve_frontend_static_dirs(_api_dir)
    if not os.path.isdir(STATIC_DIR):
        return

    if STATIC_JS_DIR and "static_js" not in _mounted:
        app.mount("/static/js", StaticFiles(directory=STATIC_JS_DIR), name="static_js")

    if "static" not in _mounted:
        from src.api.server_common import ProtectedFrontendStaticFiles
        app.mount("/static", ProtectedFrontendStaticFiles(directory=STATIC_DIR), name="static")

    _VUE_DIST_DIR = vue_dist_dir(_api_dir)
    if not os.path.isdir(_VUE_DIST_DIR):
        warn_missing_vue_dist(app, _VUE_DIST_DIR, log)
    elif "static_vue" not in _mounted:
        class _VueSPAStaticFiles(StaticFiles):
            async def get_response(self, path, scope):
                from starlette.exceptions import HTTPException as _HTTPExc
                from starlette.responses import FileResponse as _FR
                try:
                    return await super().get_response(path, scope)
                except _HTTPExc as exc:
                    if exc.status_code != 404:
                        raise
                    resp = _FR(os.path.join(_VUE_DIST_DIR, "index.html"))
                    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
                    return resp
        app.mount("/static-vue", _VueSPAStaticFiles(directory=_VUE_DIST_DIR, html=True), name="static_vue")

    class NoCacheStaticMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            resp = await call_next(request)
            if request.url.path.startswith("/static/"):
                resp.headers["Cache-Control"] = "no-cache, must-revalidate"
            return resp

    app.add_middleware(NoCacheStaticMiddleware)

    from src.domains.mgmt.auth.email_service import is_email_configured as _is_email_configured

    _I18N_BOOST_CACHE = None

    def _get_i18n_boost():
        nonlocal _I18N_BOOST_CACHE
        if _I18N_BOOST_CACHE is not None:
            return _I18N_BOOST_CACHE

        try:
            import re as _re
            boost = {'en': {'app': {}}, 'zh': {'app': {}}}

            auth_keys = set()
            for fname in ('register.html', 'forgot.html', 'index.html'):
                fpath = os.path.join(STATIC_DIR, fname)
                if os.path.isfile(fpath):
                    with open(fpath, 'r', encoding='utf-8') as f:
                        html = f.read()
                    for m in _re.finditer(r'data-i18n(?:-placeholder)?="([^"]+)"', html):
                        auth_keys.add(m.group(1))

            for lang in ('en', 'zh'):
                app_path = os.path.join(STATIC_DIR, 'locales', lang, 'app.json')
                if os.path.isfile(app_path):
                    with open(app_path, 'r', encoding='utf-8') as f:
                        app_data = _json_mod.load(f)
                    org_path = os.path.join(STATIC_DIR, 'locales', lang, 'organizations.json')
                    org_data = {}
                    if os.path.isfile(org_path):
                        with open(org_path, 'r', encoding='utf-8') as of:
                            org_data = _json_mod.load(of)
                    for k in auth_keys:
                        parts = k.split('.')
                        if parts[0] == 'app' and len(parts) >= 2:
                            section, leaf = parts[1], parts[-1]
                            if section not in app_data:
                                continue
                            if isinstance(app_data[section], dict):
                                if leaf in app_data[section]:
                                    boost[lang]['app'].setdefault(section, {})[leaf] = app_data[section][leaf]
                            elif parts[1] == leaf:
                                boost[lang]['app'][leaf] = app_data[section]
                        elif parts[0] == 'organizations' and len(parts) >= 2:
                            leaf = parts[-1]
                            if leaf in org_data:
                                boost[lang].setdefault('organizations', {})[leaf] = org_data[leaf]

                common_path = os.path.join(STATIC_DIR, 'locales', lang, 'common.json')
                if os.path.isfile(common_path):
                    with open(common_path, 'r', encoding='utf-8') as f:
                        common_data = _json_mod.load(f)
                    for ck in ('server_error', 'request_failed', 'session_expired', 'network_upload_error'):
                        if ck in common_data:
                            boost[lang].setdefault('common', {})[ck] = common_data[ck]

            _I18N_BOOST_CACHE = _json_mod.dumps(boost, ensure_ascii=False, separators=(',', ':'))
        except Exception as _e:
            import sys
            print(f"[WARNING] Failed to build i18n boost pack: {_e}", file=sys.stderr)
            _I18N_BOOST_CACHE = '{}'
        return _I18N_BOOST_CACHE

    _EARLY_TRANSLATE_SCRIPT = '''<script>
(function(){if(!window.__I18N_BOOST__)return;var lang=localStorage.getItem('grapeLang')||((location.pathname.indexOf('/en')===0)?'en':'zh');if(lang==='zh'){document.documentElement.classList.remove('i18n-loading');return;}
var P=window.__I18N_BOOST__[lang];if(!P)return;
function L(k){var p=k.split('.'),c=P;for(var i=0;i<p.length;i++){if(c==null||typeof c!=='object')return;c=c[p[i]];}return c;}
var els=document.querySelectorAll('[data-i18n]');for(var i=0;i<els.length;i++){var k=els[i].getAttribute('data-i18n');if(k){var v=L(k);if(v&&v!==k)els[i].textContent=v;}}
var phs=document.querySelectorAll('[data-i18n-placeholder]');for(var i=0;i<phs.length;i++){var k=phs[i].getAttribute('data-i18n-placeholder');if(k){var v=L(k);if(v&&v!==k)phs[i].setAttribute('placeholder',v);}}
document.documentElement.classList.remove('i18n-loading');})();
</script>'''

    _EARLY_EXCHANGE_SCRIPT = '''<script>
(function(){
  try {
    var m = location.search.match(/[?&]exchange_code=([0-9a-f]{16,})/);
    if (!m) return;
    var code = m[1];
    sessionStorage.setItem('__oauth_inline_pending__', '1');
    if (window.history.replaceState) window.history.replaceState(null, '', location.pathname);
    fetch('/api/auth/exchange', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: code}),
    }).then(function(r){
      if (!r.ok) {
        return r.json().catch(function(){ return null; }).then(function(b){
          var d = (b && b.detail) || {};
          throw {msg: d.message || d.error_code || ''};
        });
      }
      return r.json();
    }).then(function(d){
      try {
        localStorage.setItem('token', d.token);
        localStorage.setItem('app_cache_ver', '49');
        localStorage.removeItem('repo_member_cache');
        localStorage.removeItem('currentRepo');
        localStorage.removeItem('current_org_id');
        sessionStorage.removeItem('currentRepo');
        sessionStorage.setItem('__oauth_inline_login__', '1');
        if (d.first_login) sessionStorage.setItem('__oauth_inline_first_login__', '1');
      } catch (e) {}
      try { sessionStorage.removeItem('__oauth_inline_pending__'); } catch (e) {}
    }).catch(function(e){
      try {
        sessionStorage.setItem('__oauth_exchange_failed__', '1');
        var _em = (e && e.msg) || '';
        if (_em) sessionStorage.setItem('__oauth_exchange_failed_msg__', String(_em));
      } catch (e2) {}
      try { sessionStorage.removeItem('__oauth_inline_pending__'); } catch (e2) {}
    });
  } catch (e) {}
})();
</script>'''

    def _inject_email_configured(html: str, request_host: str = "") -> str:
        from src.domains.mgmt.auth.providers import get_provider, list_providers
        from src.domains.mgmt.user.db import get_meta_value
        configured = _is_email_configured()
        val = 'true' if configured else 'false'
        cls = 'email-configured' if configured else 'email-not-configured'
        boost_json = _get_i18n_boost()
        try:
            from src.domains.mgmt.auth.providers import providers_catalog
            catalog = providers_catalog()
        except Exception:
            catalog = []
        oauth_map = {p["provider"]: bool(p["configured"]) for p in catalog}
        if not oauth_map:
            for key in list_providers():
                client_id = get_meta_value(f"oauth_{key}_client_id") or ""
                oauth_map[key] = bool(client_id)
        oauth_classes = ' '.join(
            f'oauth-{key}-not-configured' for key, ok in oauth_map.items() if not ok
        )
        oauth_json = _json_mod.dumps(oauth_map)
        faro_flag = 'true' if faro_enabled() else 'false'
        try:
            from src.domains.mgmt.auth.signup_policy import get_signup_mode
            signup_mode = get_signup_mode()
        except Exception as e:
            log.warning(f"signup mode injection failed: {type(e).__name__}: {e}")
            signup_mode = 'unknown'
        signup_mode_json = _json_mod.dumps(signup_mode)
        signup_class = f'signup-mode-{signup_mode}'
        head_inject = (
            f'<script>window.__EMAIL_CONFIGURED__={val};document.documentElement.className+=" {cls} {oauth_classes} {signup_class}";'
            f'window.__OAUTH_CONFIGURED__={oauth_json};'
            f'window.__OAUTH_PROVIDERS__={_json_mod.dumps(catalog)};'
            f'window.__SIGNUP_MODE__={signup_mode_json};'
            f'window.__FARO_ENABLED__={faro_flag};'
            f'window.__I18N_BOOST__={boost_json};'
            + _brand_links_script()
            + _grape_version_script()
            + '</script>'
        )
        html = html.replace('</head>', head_inject + '</head>', 1)
        html = html.replace('</body>', _EARLY_TRANSLATE_SCRIPT + '</body>', 1)
        html = html.replace('</head>', _EARLY_EXCHANGE_SCRIPT + '</head>', 1)
        html = apply_feature_flags(html)
        html = apply_faro_toggle(html)
        html = apply_rum_env(html, request_host)
        return html

    def _serve_auth_page(filename: str, request_host: str = "") -> HTMLResponse:
        with open(os.path.join(STATIC_DIR, filename), 'r', encoding='utf-8') as f:
            html = f.read()
        html = _inject_email_configured(html, request_host)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    _LANDING_DIR = os.environ.get("GRAPE_LANDING_DIR", "")

    _DOCS_DIR = os.environ.get("GRAPE_DOCS_DIR", "")

    def _landing_file(rel: str):
        if rel == "docs" or rel.startswith("docs/"):
            if not _DOCS_DIR or not os.path.isdir(_DOCS_DIR):
                return None
            droot = os.path.realpath(_DOCS_DIR)
            dfull = os.path.realpath(os.path.join(droot, rel[5:] or "index.html"))
            if dfull != droot and not dfull.startswith(droot + os.sep):
                return None
            if os.path.isdir(dfull):
                dfull = os.path.join(dfull, "index.html")
            return dfull if os.path.isfile(dfull) else None
        if not _LANDING_DIR or not os.path.isdir(_LANDING_DIR):
            return None
        root = os.path.realpath(_LANDING_DIR)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            return None
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        return full if os.path.isfile(full) else None

    def _spa_response(request_host: str = ""):
        with open(os.path.join(STATIC_DIR, "index.html"), 'r', encoding='utf-8') as f:
            html = f.read()
        html = _inject_email_configured(html, request_host)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})

    @_spa_post(app, "/faro/collect")
    @_spa_post(app, "/api/faro/collect")
    async def faro_collect_proxy(request: Request):
        if not _FARO_UPSTREAM:
            return Response(content='{"error":"faro relay disabled"}', status_code=503,
                            media_type="application/json")
        if _FARO_STRICT_ORIGIN:
            _origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if _origin:
                from urllib.parse import urlparse
                _ohost = (urlparse(_origin).hostname or "").lower()
                _rhost = (request.headers.get("host") or request.url.hostname or "").lower()
                _rhost = _rhost.split(":")[0]
                if _ohost and _rhost and _ohost != _rhost:
                    return Response(content='{"error":"cross-origin denied"}', status_code=403,
                                    media_type="application/json")
        if int(request.headers.get("content-length") or 0) > _FARO_MAX_BODY:
            return Response(content='{"error":"payload too large"}', status_code=413,
                            media_type="application/json")
        import httpx
        try:
            body = await request.body()
        except (ClientDisconnect, asyncio.CancelledError):
            log.debug("faro collect: client disconnected while reading request body")
            return Response(content='{"error":"client disconnected"}', status_code=499,
                            media_type="application/json")
        if len(body) > _FARO_MAX_BODY:
            return Response(content='{"error":"payload too large"}', status_code=413,
                            media_type="application/json")
        headers = {"Content-Type": request.headers.get("content-type", "application/json")}
        if request.headers.get("content-encoding"):
            headers["Content-Encoding"] = request.headers["content-encoding"]
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                upstream = await client.post(
                    _FARO_UPSTREAM, content=body, headers=headers)
            if upstream.status_code >= 500:
                log.warning(
                    "faro collect upstream unavailable: status=%s reason=upstream_unavailable",
                    upstream.status_code)
                return Response(status_code=204, headers={
                    "X-Grape-Faro": "degraded",
                    "X-Grape-Faro-Reason": "upstream_unavailable",
                    "Retry-After": _FARO_RETRY_AFTER_DEGRADED,
                })
            return Response(content=upstream.content, status_code=upstream.status_code,
                            media_type="application/json")
        except Exception as e:
            log.warning(
                f"faro collect proxy error: {type(e).__name__}: {e} reason=upstream_unavailable")
            return Response(status_code=204, headers={
                "X-Grape-Faro": "degraded",
                "X-Grape-Faro-Reason": "upstream_unavailable",
                "Retry-After": _FARO_RETRY_AFTER_DEGRADED,
            })

    @_spa_get(app, "/")
    async def serve_spa(request: Request):
        _lf = _landing_file("index.html")
        if _lf:
            from fastapi.responses import FileResponse as _LFR
            return _LFR(_lf)
        return _spa_response(request.url.hostname or "")

    @_spa_get(app, "/register")
    async def serve_register(request: Request):
        return _serve_auth_page("register.html", request.url.hostname or "")

    @_spa_get(app, "/forgot")
    async def serve_forgot(request: Request):
        return _serve_auth_page("forgot.html", request.url.hostname or "")

    @_spa_get(app, "/en")
    @_spa_get(app, "/en/{path:path}")
    async def serve_spa_en(request: Request, path: str = ""):
        from fastapi import HTTPException
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        _lf = _landing_file(os.path.join("en", path, "index.html") if not path else os.path.join("en", path))
        if _lf:
            from fastapi.responses import FileResponse as _LFR
            return _LFR(_lf)
        if path == "register":
            return _serve_auth_page("register.html", request.url.hostname or "")
        if path == "forgot":
            return _serve_auth_page("forgot.html", request.url.hostname or "")
        if path == "admin" or path.startswith("admin/"):
            _admin_page = serve_admin_page(STATIC_DIR)
            if _admin_page is not None:
                return _admin_page
        return _spa_response(request.url.hostname or "")

    @_spa_get(app, "/admin", include_in_schema=False)
    @_spa_get(app, "/admin/{path:path}", include_in_schema=False)
    async def serve_admin(path: str = ""):
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        _admin_page = serve_admin_page(STATIC_DIR)
        if _admin_page is not None:
            return _admin_page
        raise HTTPException(status_code=404, detail="admin.html not found")

    @_spa_get(app, "/account", include_in_schema=False)
    @_spa_get(app, "/account/{path:path}", include_in_schema=False)
    async def serve_account_redirect():
        return RedirectResponse(url="/#account", status_code=302)

    @_spa_get(app, "/oauth-popup-callback.html", include_in_schema=False)
    async def serve_oauth_popup_callback():
        resp = FileResponse(os.path.join(STATIC_DIR, "oauth-popup-callback.html"))
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @_spa_get(app, "/favicon.ico", include_in_schema=False)
    async def serve_favicon():
        _fav = os.path.join(STATIC_DIR, "favicon.ico")
        if not os.path.isfile(_fav):
            raise HTTPException(status_code=404)
        resp = FileResponse(_fav, media_type="image/x-icon")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @_spa_get(app, "/{path:path}")
    async def spa_catch_all(request: Request, path: str):
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        return _spa_response(request.url.hostname or "")
