from src.kernel.audit.decorators import audited
import os
from datetime import datetime as _dt, timezone as _tz

import asyncio as _asyncio

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.routing import APIRoute

from src.api.version_check import ensure_python_version
from src.api.exception_handlers import install_exception_handlers
from src.api.startup_selfcheck import (
    git_proxy_readiness_check,
    readiness_install_fields as _observability_readiness_fields,
)
from src.api.middleware import (
    _issue_seq_from_request,
    _normalize_issue,
    _trace_ids_from_traceparent,
)
from src.api.frontend_flags import apply_feature_flags, apply_faro_toggle, faro_enabled
from src.api.frontend_rum import app_version, apply_rum_env
from src.api.contract_versioning import CONTRACT_VERSION
from src.kernel.config import log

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

__all__ = [
    "ensure_python_version",
    "build_app",
    "attach_health",
    "attach_frontend",
    "init_process_db",
    "is_loopback",
    "is_direct_loopback",
    "include_selected",
    "check_and_sync_templates",
    "templates_integrity",
    "attach_internal_routes",
    "has_route",
    "assert_route_registry_unique",
    "route_registry_conflicts",
    "RouteRegistryConflict",
]


class SafeUploadStaticFiles(StaticFiles):

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        from src.domains.runtime.storage.upload_guard import (
            apply_upload_security_headers)
        return apply_upload_security_headers(response, path)


class ProtectedFrontendStaticFiles(StaticFiles):

    def lookup_path(self, path):
        full_path, stat_result = super().lookup_path(path)
        if full_path:
            from src.domains.runtime.storage.upload_guard import (
                is_protected_upload_path)
            if is_protected_upload_path(full_path):
                return "", None
        return full_path, stat_result


class IssueAttachmentStaticFiles(SafeUploadStaticFiles):

    async def get_response(self, path, scope):
        parts = str(path or "").strip("/").split("/")
        if len(parts) == 4 and parts[2] == "pending":
            owner, repo, filename = parts[0], parts[1], parts[3]
            try:
                from src.domains.runtime.issues_center import (
                    resolve_pending_attachment_redirect)
                target = await _asyncio.to_thread(
                    resolve_pending_attachment_redirect, owner, repo, filename)
            except Exception as e:
                log.warning(f"issue attachment pending redirect failed "
                            f"{owner}/{repo}/{filename}: {e}")
                target = None
            if target:
                from src.domains.runtime.storage.upload_guard import (
                    apply_upload_security_headers)
                return apply_upload_security_headers(
                    RedirectResponse(target, status_code=302), path)
        return await super().get_response(path, scope)


_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def _forwarded(request: Request) -> bool:
    return bool(
        request.headers.get("x-forwarded-for")
        or request.headers.get("x-real-ip")
    )


def is_loopback(request: Request) -> bool:
    client = request.client
    if not client or client.host not in _LOOPBACK_HOSTS:
        return False
    return not _forwarded(request)


def is_direct_loopback(request: Request) -> bool:
    client = request.client
    if not client or client.host not in _LOOPBACK_HOSTS:
        return False
    return not _forwarded(request)


def build_app(
    title: str,
    version: str,
    lifespan=None,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    default_response_class=None,
):
    from src.kernel.cli_paths import ensure_user_bin_dirs

    ensure_user_bin_dirs()

    _kw = dict(
        title=title,
        version=version,
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )
    if default_response_class is not None:
        _kw["default_response_class"] = default_response_class
    app = FastAPI(**_kw)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from src.domains.insight.observability import metrics_middleware, metrics_enabled, start_metrics_server
    metrics_middleware(app)
    if metrics_enabled():
        start_metrics_server()

    try:
        from src.kernel.config import log as _guard_log
        from src.kernel.db_pool_guard import install_guard
        _guard_log.info(f"db-pool-guard: {install_guard(app)}")
    except Exception as _ge:
        from src.kernel.config import log as _guard_log
        _guard_log.warning(f"db-pool-guard 装载失败: {_ge}")

    try:
        from src.kernel.otel import otel_enabled as _kernel_otel_enabled
        from src.kernel.otel import instrument_fastapi as _kernel_instrument
        _role = title.lower().split(" ")[0]
        if _kernel_otel_enabled():
            _kernel_instrument(app, f"grape-{_role}")
        else:
            from src.domains.insight.observability.tracing import setup_tracing, instrument_fastapi_app
            setup_tracing(service_default=f"grape-{_role}")
            instrument_fastapi_app(app)
    except Exception as e:
        log.warning(f"tracing setup skipped: {e}")

    @app.get("/api/ping", include_in_schema=False)
    async def api_ping():
        return {"ok": True, "ts": _dt.now(_tz.utc).isoformat()}

    install_exception_handlers(app)

    return app


_WEBHOOK_PREFIX = "/webhook/"
def _attach_request_log(app: FastAPI) -> None:
    from src.api.middleware import install_request_middleware

    install_request_middleware(app)


def _run_assembly_selfcheck() -> None:
    try:
        from src.kernel.assembly_selfcheck import check_assembly, enforce
        from src.kernel.config import log as _log
        enforce(check_assembly(), log=_log)
    except SystemExit:
        raise
    except Exception as _e:
        try:
            from src.kernel.config import log as _log
            _log.warning(f"assembly selfcheck skipped: {_e}")
        except Exception:
            pass


def init_process_db() -> None:
    import os as _os
    if _os.environ.get("GRAPE_DOMAIN_LIB") == "1":
        from src.kernel.config import log as _log
        _log.info("three-database mode: skip full bootstrap (schema provisioned by P4)")
        from src.kernel.domain_topology import assert_cross_domain_wiring as _assert_wiring
        _assert_wiring()
        try:
            from src.kernel.domain_views import reconcile_on_startup as _reconcile_views
            _reconcile_views()
        except SystemExit:
            raise
        except Exception as _view_err:
            _log.error(f"three-database mode: view freshness check failed: {_view_err}")
        try:
            from src.api import contracts_wiring as _contracts_wiring
            _contracts_wiring.bind_all(replace=True)
        except Exception as _cw:
            _log.warning(f"three-database mode: kernel port binding failed ({_cw})")
        try:
            from src.api.db_setup import run_domain_migrations as _run_domain_migrations
            _run_domain_migrations()
        except Exception as _mig_err:
            _log.warning(f"three-database mode: domain migrations skipped ({_mig_err})")
        try:
            from src.kernel.config import _load_accounts
            _load_accounts()
        except Exception as _e:
            _log.debug(f"three-database mode: account cache skipped: {_e}")
        _run_assembly_selfcheck()
        return
    from src.api.db_setup import init_database
    init_database()
    from src.kernel.config import _load_accounts
    _load_accounts()
    _run_assembly_selfcheck()


def _gsb_selftest_snapshot() -> dict:
    try:
        from src.kernel.gsb.selftest import selftest_snapshot
        return selftest_snapshot()
    except Exception as _e:
        return {"error": str(_e)}


def _gsb_selftest_strict_ready() -> bool:
    return os.environ.get("GRAPE_GSB_SELFTEST_STRICT_READY", "").strip().lower() in (
        "1", "true", "on", "yes")


def _gsb_selftest_failing() -> "list[str]":
    try:
        from src.kernel.gsb.selftest import failing_services
        return failing_services()
    except Exception:
        return []


def attach_health(app: FastAPI, service_name: str = "server", readiness: bool = False,
                  drain_file: "str | None" = None) -> None:
    _PROCESS_STARTED_AT = _dt.now(_tz.utc).isoformat()

    @app.get("/health")
    async def health(request: Request):
        if not is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        try:
            from src.kernel.db_registry import describe_connection
            _db = describe_connection()
        except Exception as _e:
            _db = {"error": str(_e)}
        try:
            from src.kernel.mysql_compat import pool_stats_all
            _pools = pool_stats_all()
        except Exception as _e:
            _pools = [{"error": str(_e)}]
        _resp = {
            "status": "ok",
            "service": service_name,
            "version": CONTRACT_VERSION,
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT,
            "database": _db,
            "db_pool": _pools,
            "gsb_selftest": _gsb_selftest_snapshot(),
        }
        # Issue #7649：启动预检发现守卫依赖缺失时把不可用状态透到健康面，避免
        # 「依赖缺失只表现为一次 fail-open」无从观测。未预检的进程不注入该字段。
        _guard = getattr(getattr(request.app, "state", None),
                         "branch_guard_dependency", None)
        if _guard is not None:
            _resp["branch_guard"] = _guard
        return _resp

    if not readiness:
        return

    _readiness_cache = {"result": None, "expires_at": 0}
    _READINESS_CACHE_TTL = 3

    @app.get("/healthz")
    @app.get("/readyz")
    async def readiness(request: Request):
        if not is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        import time as _t
        now = _t.time()
        cached = _readiness_cache["result"]
        if cached and now < _readiness_cache["expires_at"]:
            return cached

        if drain_file and os.path.exists(drain_file):
            resp = JSONResponse(
                status_code=503,
                content={"status": "not_ready", "checks": {"draining": "draining"}},
            )
            _readiness_cache["result"] = resp
            _readiness_cache["expires_at"] = now + _READINESS_CACHE_TTL
            return resp

        from src.kernel.bulk_read import reader
        checks = {"db": "ok", "tables": "ok"}
        if drain_file:
            checks["draining"] = "false"
        status = "ok"
        http_status = 200

        def _probe_db():
            with reader() as c:
                c.execute("SELECT 1")
                c.fetchone()

        try:
            await _asyncio.to_thread(_probe_db)
        except Exception as e:
            checks["db"] = f"error: {e}"
            checks["tables"] = "unknown"
            status = "not_ready"
            http_status = 503
        else:
            try:
                from src.domains.runtime import public as _runtime_health
                _runtime_health.health_task_rows_total()
            except Exception:
                checks["tables"] = "error: agent_tasks missing"
                status = "not_ready"
                http_status = 503
        from src.domains.runtime.routes.chat_files import chat_file_enc_status
        checks["chat_file_enc"] = chat_file_enc_status()
        if checks["chat_file_enc"] in ("missing", "invalid") and status == "ok":
            status = "degraded"
        try:
            from src.domains.runtime.schema_probe import distributed_locks_present
            _dl = await _asyncio.to_thread(distributed_locks_present)
            if _dl is None:
                checks["distributed_locks"] = "unknown"
            elif _dl:
                checks["distributed_locks"] = "ok"
            else:
                checks["distributed_locks"] = "missing: distributed_locks"
                if status == "ok":
                    status = "degraded"
        except Exception as _dle:
            checks["distributed_locks"] = f"unknown: {_dle}"
        _templates_ok, _templates_status, _templates_recovery = templates_integrity()
        checks["templates"] = _templates_status
        if not _templates_ok:
            checks["templates_recovery"] = _templates_recovery
            if status == "ok":
                status = "degraded"
        _d32_failed = getattr(app, "state", None)
        if _d32_failed and getattr(_d32_failed, "d32_migration_failed", False):
            checks["migration"] = "error: D32 migration failed"
            status = "not_ready"
            http_status = 503
        else:
            checks["migration"] = "ok"
        try:
            from src.domains.runtime.im import engine_wiring as _im_wiring
            _im_engine = _im_wiring.get_current_engine()
            _mig_014_error = getattr(_im_engine, "migration_014_error", None) if _im_engine else None
            if _mig_014_error:
                checks["migration_014"] = f"error: {_mig_014_error}"
                if status == "ok":
                    status = "degraded"
        except Exception as _im_err:
            checks["migration_014"] = f"unknown: {_im_err}"
        status = git_proxy_readiness_check(checks, status)
        status, _observability_fields = _observability_readiness_fields(
            app, checks, status)
        if _gsb_selftest_strict_ready():
            _failing = _gsb_selftest_failing()
            if _failing:
                checks["gsb_selftest"] = "error: " + ",".join(_failing)
                if status == "ok":
                    status = "not_ready"
                http_status = 503
        resp = JSONResponse(
            status_code=http_status,
            content={"status": status, "checks": checks,
                     "observability_install": _observability_fields},
        )
        _readiness_cache["result"] = resp
        _readiness_cache["expires_at"] = now + _READINESS_CACHE_TTL
        return resp

    @app.get("/health/realtime")
    async def health_realtime(request: Request):
        if not is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        from src.domains.runtime.engine.health import derive_runtime_health
        import time as _time2, os as _os2

        now_ts = _time2.time()
        result = {
            "status": "ok",
            "version": CONTRACT_VERSION,
            "pid": _os2.getpid(),
        }
        try:
            import sys as _sys
            _main_mod = _sys.modules.get("src.api.main")
            _bm = getattr(_main_mod, "bot_manager", None) if _main_mod is not None else None
            if not _bm:
                _gs_mod = _sys.modules.get("src.api.grape_server")
                _bm = getattr(_gs_mod, "bot_manager", None) if _gs_mod is not None else None
            if _bm:
                result["im"] = _bm.health_check()
        except Exception:
            pass
        try:
            from src.domains.runtime import public as _runtime_health
            result["tasks"] = {r[0]: r[1] for r in _runtime_health.health_task_status_counts()}
            result["in_progress"] = _runtime_health.health_task_inflight_count()
            online = 0
            total = 0
            for r in _runtime_health.health_runtime_rows():
                total += 1
                h = derive_runtime_health(r[0] or "offline", r[1], now_ts)
                if h == "online":
                    online += 1
            result["runtimes"] = {"total": total, "online": online}
        except Exception as e:
            result["db_error"] = str(e)

        try:
            from src.domains.mgmt.knowledge import knowledge_cache_stats
            result["knowledge_cache"] = knowledge_cache_stats()
        except Exception as e:
            result["knowledge_cache"] = {"error": str(e)}
        try:
            from src.kernel.ttl_cache import all_stats as _ttl_cache_stats
            result["ttl_caches"] = _ttl_cache_stats()
        except Exception as e:
            result["ttl_caches"] = {"error": str(e)}
        # Issue #7649：守卫依赖预检结果的诊断视图（未预检的进程不注入）。
        _guard = getattr(getattr(request.app, "state", None),
                         "branch_guard_dependency", None)
        if _guard is not None:
            result["branch_guard"] = _guard
        return result

    @app.get("/metrics")
    async def metrics():
        return JSONResponse({"error": "metrics endpoint disabled"}, status_code=404)


TEMPLATES_RECOVERY_COMMAND = "python scripts/sync_templates.py"


def templates_integrity(repo_root: str | None = None) -> tuple[bool, str, str]:
    import json as _json_mod

    root = repo_root or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    json_path = os.path.join(root, "configs", "project-templates.json")
    examples_dir = os.path.join(root, "examples")
    missing = []
    data = None
    if not os.path.isfile(json_path):
        missing.append("configs/project-templates.json")
        local_ids = []
    else:
        try:
            with open(json_path, "r", encoding="utf-8-sig") as f:
                data = _json_mod.load(f)
        except Exception as e:
            return False, f"invalid: {e}", TEMPLATES_RECOVERY_COMMAND
        try:
            from src.kernel.template_registry import extract_local_template_ids as _extract_local_ids
            local_ids = _extract_local_ids(data)
        except ValueError as e:
            return False, f"invalid: {e}", TEMPLATES_RECOVERY_COMMAND

    for template_id in local_ids:
        if not os.path.isdir(os.path.join(examples_dir, template_id)):
            missing.append(f"examples/{template_id}")
    if missing:
        return False, "missing: " + ", ".join(missing), TEMPLATES_RECOVERY_COMMAND
    return True, "ok", ""


def check_and_sync_templates() -> bool:
    from src.kernel.config import log as _log

    _repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _ok, _status, _recovery = templates_integrity(_repo_root)
    if _ok:
        return True
    _log.warning(f"Templates: {_status}; recovery: {_recovery}")

    _sync_script = os.path.join(_repo_root, "scripts", "sync_templates.py")
    if not os.path.isfile(_sync_script):
        _log.error(f"Templates: sync script not found at {_sync_script}; recovery: {_recovery}")
        return False

    import subprocess as _sp
    import sys
    from src.kernel.security_audit import strip_keyring_local_admin_env

    try:
        _result = _sp.run(
            [sys.executable, _sync_script],
            env=strip_keyring_local_admin_env(),
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if _result.returncode == 0:
            _log.info(f"Templates: auto-sync OK\n{_result.stdout}")
        else:
            _detail = (_result.stderr or _result.stdout or "").strip()
            _log.error(
                f"Templates: auto-sync failed (exit={_result.returncode}): {_detail}; "
                f"recovery: {_recovery}")
            _ok, _status, _recovery = templates_integrity(_repo_root)
            if not _ok:
                _log.error(f"Templates: still incomplete: {_status}; recovery: {_recovery}")
            return False
    except Exception as e:
        _log.error(f"Templates: auto-sync exception: {e}; recovery: {_recovery}")
        return False

    _ok, _status, _recovery = templates_integrity(_repo_root)
    if not _ok:
        _log.error(f"Templates: incomplete after auto-sync: {_status}; recovery: {_recovery}")
    return _ok


def attach_internal_guard(app: FastAPI) -> None:
    from fastapi import HTTPException

    @app.api_route("/internal/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    @audited
    async def _internal_not_found(rest: str):
        raise HTTPException(status_code=404,
                            detail={"code": 404, "message": "internal endpoint not found"})


def attach_frontend(app: FastAPI) -> None:
    from src.kernel.config import WORKSPACE_DIR as _WS_DIR

    _ISSUE_ATTACH_DIR = os.path.join(_WS_DIR, "..", "data", "issue_attachments")
    os.makedirs(_ISSUE_ATTACH_DIR, exist_ok=True)
    app.mount("/static/issue_attachments", IssueAttachmentStaticFiles(directory=_ISSUE_ATTACH_DIR), name="issue_attachments")

    _api_dir = os.path.dirname(os.path.abspath(__file__))
    _COMMUNITY_UPLOAD_DIR = os.path.join(_api_dir, "data", "community_uploads")
    os.makedirs(_COMMUNITY_UPLOAD_DIR, exist_ok=True)
    app.mount("/static/community_uploads", SafeUploadStaticFiles(directory=_COMMUNITY_UPLOAD_DIR), name="community_uploads")

    _UPLOADS_DIR = os.path.join(_api_dir, "frontend", "shell", "uploads")
    os.makedirs(_UPLOADS_DIR, exist_ok=True)
    app.mount("/static/uploads", SafeUploadStaticFiles(directory=_UPLOADS_DIR), name="uploads_static")
    from src.api.admin_page import serve_admin_page
    from src.api.frontend_assets import (
        resolve_frontend_static_dirs,
        vue_dist_dir,
        warn_missing_vue_dist,
    )
    STATIC_DIR, STATIC_JS_DIR = resolve_frontend_static_dirs(_api_dir)
    if os.path.isdir(STATIC_DIR):
        if STATIC_JS_DIR and not any(getattr(r, "name", None) == "static_js" for r in app.routes):
            app.mount("/static/js", StaticFiles(directory=STATIC_JS_DIR), name="static_js")
        app.mount("/static", ProtectedFrontendStaticFiles(directory=STATIC_DIR), name="static")

    _VUE_DIST_DIR = vue_dist_dir(_api_dir)
    if not os.path.isdir(_VUE_DIST_DIR):
        warn_missing_vue_dist(app, _VUE_DIST_DIR, log)
    else:
        class _VueSPAStaticFiles(StaticFiles):
            async def get_response(self, path, scope):
                from starlette.exceptions import HTTPException as _HTTPExc

                try:
                    return await super().get_response(path, scope)
                except _HTTPExc as e:
                    if e.status_code == 404:
                        return await super().get_response("index.html", scope)
                    raise
        app.mount("/static-vue", _VueSPAStaticFiles(directory=_VUE_DIST_DIR, html=True), name="static_vue")

    if os.path.isdir(STATIC_DIR):
        from starlette.middleware.base import BaseHTTPMiddleware

        class NoCacheStaticMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                resp = await call_next(request)
                if request.url.path.startswith("/static/"):
                    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
                return resp

        app.add_middleware(NoCacheStaticMiddleware)

        from fastapi.responses import FileResponse, HTMLResponse
        from src.domains.mgmt.auth.email_service import is_email_configured as _is_email_configured
        import json as _json_mod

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
                f'window.__I18N_BOOST__={boost_json};'
                f'window.__FARO_ENABLED__={faro_flag};'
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

        @app.get("/")
        async def serve_spa(request: Request):
            _lf = _landing_file("index.html")
            if _lf:
                from fastapi.responses import FileResponse as _LFR
                return _LFR(_lf)
            return _spa_response(request.url.hostname or "")

        @app.get("/register")
        async def serve_register(request: Request):
            return _serve_auth_page("register.html", request.url.hostname or "")

        @app.get("/forgot")
        async def serve_forgot(request: Request):
            return _serve_auth_page("forgot.html", request.url.hostname or "")

        @app.get("/en")
        @app.get("/en/{path:path}")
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

    from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
    from fastapi import HTTPException

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/{path:path}", include_in_schema=False)
    async def serve_admin(path: str = ""):
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        _admin_page = serve_admin_page(STATIC_DIR)
        if _admin_page is not None:
            return _admin_page
        raise HTTPException(status_code=404, detail="admin.html not found")

    @app.get("/account", include_in_schema=False)
    @app.get("/account/{path:path}", include_in_schema=False)
    async def serve_account_redirect():
        return RedirectResponse(url="/#account", status_code=302)

    @app.get("/oauth-popup-callback.html", include_in_schema=False)
    async def serve_oauth_popup_callback():
        resp = FileResponse(os.path.join(STATIC_DIR, "oauth-popup-callback.html"))
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.get("/favicon.ico", include_in_schema=False)
    async def serve_favicon():
        _fav = os.path.join(STATIC_DIR, "favicon.ico")
        if not os.path.isfile(_fav):
            raise HTTPException(status_code=404)
        resp = FileResponse(_fav, media_type="image/x-icon")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    _LANDING_DIR = os.environ.get("GRAPE_LANDING_DIR", "/root/grape-website-preview")

    def _landing_candidate(path: str):
        _df = _landing_file(path if not path.endswith("/") else path + "index.html")
        if _df:
            return _df
        if not os.path.isdir(_LANDING_DIR):
            return None
        rel = os.path.join(path, "index.html") if (not path or path.endswith("/")) else path
        root = os.path.realpath(_LANDING_DIR)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            return None
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        return full if os.path.isfile(full) else None

    @app.get("/{path:path}")
    async def spa_catch_all(request: Request, path: str):
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        _lf = _landing_candidate(path)
        if _lf:
            from fastapi.responses import FileResponse as _LandingFR
            return _LandingFR(_lf)
        if not os.path.isdir(STATIC_DIR):
            raise HTTPException(status_code=404)
        with open(os.path.join(STATIC_DIR, "index.html"), 'r', encoding='utf-8') as f:
            html = f.read()
        html = _inject_email_configured(html, request.url.hostname or "")
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})


def include_selected(
    app: FastAPI,
    router,
    methods=None,
    paths=None,
    exclude_ops=None,
) -> None:
    _excluded = {(str(m).upper(), p) for m, p in (exclude_ops or set())}
    routes = []
    for r in router.routes:
        if not isinstance(r, APIRoute):
            continue
        if methods is not None and not (r.methods & set(methods)):
            continue
        if paths is not None and not any(p in r.path for p in paths):
            continue
        if _excluded and any((str(m).upper(), r.path) in _excluded for m in (r.methods or set())):
            continue
        routes.append(r)
    if routes:
        from fastapi import APIRouter
        sub = APIRouter(routes=routes)
        app.include_router(sub)


def has_route(app: FastAPI, path: str, method: str = None) -> bool:
    _m = str(method).upper() if method else None
    for route in getattr(app, "routes", []) or []:
        if getattr(route, "path", None) != path:
            continue
        if _m is None:
            return True
        methods = {str(m).upper() for m in (getattr(route, "methods", None) or set())}
        if _m in methods:
            return True
    return False


class RouteRegistryConflict(RuntimeError):
    pass


def _contract_surface_ops(app: FastAPI) -> list:
    from src.api.openapi import _iter_routes

    ops = []
    for route in getattr(app, "routes", []) or []:
        for r in _iter_routes(route):
            if getattr(r, "include_in_schema", True) is False:
                continue
            path = getattr(r, "path", None)
            if not path or not str(path).startswith("/api/"):
                continue
            for m in (getattr(r, "methods", None) or set()):
                ops.append((str(m).upper(), path, getattr(r, "operation_id", None)))
    return ops


def route_registry_conflicts(app: FastAPI) -> list:
    from collections import Counter

    ops = _contract_surface_ops(app)
    errors = []
    seen_ops = {}
    seen_ids = {}
    for method, path, operation_id in ops:
        key = (method, path)
        if key in seen_ops:
            errors.append(f"duplicate route registration: {method} {path}")
        else:
            seen_ops[key] = method
        if not operation_id:
            continue
        if operation_id in seen_ids:
            errors.append(
                f"duplicate operationId '{operation_id}' at "
                f"{seen_ids[operation_id]} and {method} {path}")
        else:
            seen_ids[operation_id] = f"{method} {path}"
    if errors:
        _dupe = Counter(e.split(":")[0] for e in errors)
        errors.append(f"contract surface: {len(ops)} operations, "
                      f"{len(set((m, p) for m, p, _ in ops))} distinct (method,path), "
                      f"{len(set(i for _, _, i in ops if i))} distinct operationId "
                      f"({dict(_dupe)})")
    return errors


def assert_route_registry_unique(app: FastAPI) -> None:
    conflicts = route_registry_conflicts(app)
    if not conflicts:
        return
    raise RouteRegistryConflict(
        f"route registry violates contract uniqueness ({len(conflicts)} conflict line(s)): "
        + " | ".join(conflicts))


def attach_internal_routes(app: FastAPI, domain: str) -> None:
    from src.kernel.auth_sdk.internal_middleware import InternalAuthMiddleware
    app.add_middleware(InternalAuthMiddleware)

    if domain == "mgmt":
        from src.domains.mgmt.routes.internal import readonly_router, xwrite_router

        app.include_router(readonly_router)
        app.include_router(xwrite_router)
        log.info("attach_internal_routes: mgmt 挂载只读白名单 %d 条 + xwrite/apply",
                 len(readonly_router.routes))
        return

    if domain == "runtime":
        from src.domains.runtime.routes.internal import router as internal_router
    elif domain == "insight":
        from src.domains.insight.routes.internal import router as internal_router
    else:
        return
    app.include_router(internal_router)
