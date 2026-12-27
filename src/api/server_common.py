from src.kernel.audit.decorators import audited
import os
import time as _time
import uuid as _uuid
import re as _re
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
    mark_request_log_installed as _mark_request_log_installed,
)
from src.api.frontend_flags import apply_feature_flags, apply_faro_toggle, faro_enabled
from src.api.frontend_rum import app_version, apply_rum_env
from src.api.contract_versioning import CONTRACT_VERSION
from src.kernel.config import log
from src.kernel.config import (issue_var, path_var, request_id_var, repo_var, seq_var,
                               span_id_var, trace_id_var, user_var)

def _grape_version_script() -> str:
    from src.api.openapi import _source_commit
    sha = _source_commit()
    return f"window.GRAPE_VERSION={sha!r};"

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
    "attach_internal_routes",
    "has_route",
    "assert_route_registry_unique",
    "route_registry_conflicts",
    "RouteRegistryConflict",
]


class IssueAttachmentStaticFiles(StaticFiles):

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
                return RedirectResponse(target, status_code=302)
        return await super().get_response(path, scope)


def is_loopback(request: Request) -> bool:
    client = request.client
    if client and client.host in ("127.0.0.1", "::1", "localhost"):
        return True
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",")[0].strip()
        if first in ("127.0.0.1", "::1"):
            return True
    xri = request.headers.get("x-real-ip", "")
    if xri in ("127.0.0.1", "::1"):
        return True
    return False


def is_direct_loopback(request: Request) -> bool:
    client = request.client
    return bool(client and client.host in ("127.0.0.1", "::1", "localhost"))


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

    _attach_request_log(app)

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


def _redact_path(path: str) -> str:
    if not path.startswith(_WEBHOOK_PREFIX):
        return path
    rest = path[len(_WEBHOOK_PREFIX):]
    if "/" in rest:
        return _WEBHOOK_PREFIX + "[redacted]" + rest[rest.index("/"):]
    return _WEBHOOK_PREFIX + "[redacted]"


_LOG_SKIP_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})
_LOG_SKIP_PREFIXES = ("/api/runtime/runtimes/", "/api/runtime/heartbeat", "/api/runtime/tasks/", "/api/ping")

_RELAY_DISABLED_HEADER = "x-grape-trace-relay"


def _is_relay_disabled_503(status: int, headers) -> bool:
    return status == 503 and (headers.get(_RELAY_DISABLED_HEADER) or "") == "disabled"


_ISSUE_PATH_RE = _re.compile(r"^/api/issues/([^/]+)")
_EVENT_PATH_RE = _re.compile(r"^/api/events/(\d+)")


def _normalize_issue(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if v.startswith("#"):
        return v
    if v.isdigit():
        return f"#{v}"
    return v


def _issue_seq_from_request(path: str, params) -> tuple:
    issue = ""
    seq = ""
    m = _ISSUE_PATH_RE.match(path or "")
    if m:
        issue = _normalize_issue(m.group(1))
    if not issue and params is not None:
        for key in ("issue", "issue_number", "issue_id"):
            value = params.get(key) if hasattr(params, "get") else ""
            if value:
                issue = _normalize_issue(value)
                break
    m = _EVENT_PATH_RE.match(path or "")
    if m:
        seq = m.group(1)
    if not seq and params is not None:
        seq = (params.get("seq") if hasattr(params, "get") else "") or ""
    return issue, str(seq)


def _trace_ids_from_traceparent(value: str) -> tuple[str, str]:
    parts = (value or "").strip().split("-")
    if len(parts) != 4 or parts[0] != "00":
        return "", ""
    tid, sid = parts[1].strip(), parts[2].strip()
    if len(tid) != 32 or len(sid) != 16:
        return "", ""
    try:
        int(tid, 16)
        int(sid, 16)
    except ValueError:
        return "", ""
    return tid.lower(), sid.lower()


def _attach_request_log(app: FastAPI) -> None:
    from src.kernel.config import log as _log

    @app.middleware("http")
    async def request_id_and_log_middleware(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or _uuid.uuid4().hex[:12]
        request.scope["request_id"] = rid

        try:
            from src.api.middleware import _git_repo_identity_guard as _repo_guard
            _bad_identity = _repo_guard(path=request.url.path)
        except Exception:
            _bad_identity = None
        if _bad_identity is not None:
            _log.warning(f"{request.method} {request.url.path} status=400 "
                         f"[invalid repo identity] request_id={rid}")
            return JSONResponse(status_code=400, content={"detail": _bad_identity},
                                headers={"X-Request-ID": rid})

        token_rid = request_id_var.set(rid)

        _tid, _sid = _trace_ids_from_traceparent(request.headers.get("traceparent", ""))
        token_tid = trace_id_var.set(_tid)
        token_sid = span_id_var.set(_sid)

        path = request.url.path
        token_path = path_var.set(path)
        _repo = ""
        _path_parts = path.strip("/").split("/")
        if len(_path_parts) >= 4 and _path_parts[0] == "api":
            _module = _path_parts[1]
            if _module == "agents" and len(_path_parts) >= 5:
                _owner = _path_parts[3]
                _repo_name = _path_parts[4]
                if "/" not in _owner and "." not in _owner:
                    _repo = f"gitcode:{_owner}/{_repo_name}"
            elif _module in {"dashboard", "pipeline"} and len(_path_parts) >= 4:
                _owner = _path_parts[2]
                _repo_name = _path_parts[3]
                if "/" not in _owner and "." not in _owner:
                    _repo = f"gitcode:{_owner}/{_repo_name}"
        if not _repo:
            _qp = request.query_params.get("repo", "")
            if _qp:
                from src.kernel.repo_key import to_repo_key
                _repo = _qp if ":" in _qp else to_repo_key(_qp)
        token_repo = repo_var.set(_repo)

        from src.kernel.repo_key import set_request_repo_key, reset_request_repo_key
        token_req_rk = set_request_repo_key(request.headers.get("X-Repo-Key") or "")

        _uid = ""
        _auth = request.headers.get("Authorization", "")
        if _auth.startswith("Bearer "):
            try:
                from src.kernel.auth_sdk.jwt_utils import verify_access_token
                _payload = verify_access_token(_auth[7:])
                if _payload and _payload.get("sub"):
                    _uid = str(_payload["sub"])
                else:
                    from src.domains.mgmt.user.db import validate_token
                    _uid_val = validate_token(_auth[7:])
                    if _uid_val:
                        _uid = str(_uid_val)
            except Exception:
                pass
        token_uid = user_var.set(_uid)

        _issue, _seq = _issue_seq_from_request(path, request.query_params)
        token_issue = issue_var.set(_issue)
        token_seq = seq_var.set(_seq)

        if _uid:
            try:
                from src.domains.mgmt.user.db import get_meta_value, set_meta_value, detect_webhook_from_host
                _host = request.headers.get("host", "")
                _fwd_host = request.headers.get("x-forwarded-host", "")
                _fwd_proto = request.headers.get("x-forwarded-proto", "")

                def _is_local_base(base: str) -> bool:
                    b = (base or "").lower().rstrip("/")
                    return (not b) or b.startswith(("http://localhost", "https://localhost",
                                                    "http://127.", "https://127.",
                                                    "http://0.0.0.0", "https://0.0.0.0",
                                                    "http://[::1]", "https://[::1]"))

                if not get_meta_value("webhook_url"):
                    _candidate = detect_webhook_from_host(_host, _fwd_host, _fwd_proto)
                    if _candidate:
                        set_meta_value("webhook_url", _candidate)
                        if get_meta_value("webhook_url_detect_failed"):
                            set_meta_value("webhook_url_detect_failed", "")
                        _log.info(f"webhook_url auto-detected from Host header: {_candidate}")

                if _is_local_base(get_meta_value("server_base_url")):
                    _base_candidate = detect_webhook_from_host(_host, _fwd_host, _fwd_proto)
                    if _base_candidate:
                        _base = _base_candidate[: -len("/webhook/gitcode")]
                        set_meta_value("server_base_url", _base)
                        _log.info(f"server_base_url auto-detected from Host header: {_base}")
            except Exception:
                pass

        skip_log = path in _LOG_SKIP_PATHS or path.startswith(_LOG_SKIP_PREFIXES)
        start = _time.time()
        status = 500
        relay_disabled = False
        try:
            response = await call_next(request)
            status = response.status_code
            relay_disabled = _is_relay_disabled_503(status, response.headers)
            response.headers["X-Request-ID"] = rid
            if path.startswith("/api/context/"):
                from src.domains.context.aci import ACI_VERSION
                response.headers["X-ACI-Version"] = ACI_VERSION
            return response
        except Exception:
            raise
        finally:
            try:
                from src.kernel.service_lifecycle import record_request
                record_request(request.method, _redact_path(path), status)
            except Exception:
                pass
            if not skip_log:
                duration = (_time.time() - start) * 1000
                redacted_path = _redact_path(path)
                extra = {
                    "method": request.method,
                    "path": redacted_path,
                    "status": status,
                    "duration_ms": round(duration),
                }
                msg = f"{request.method} {redacted_path} status={status} duration={duration:.0f}ms"
                if redacted_path in ("/faro/collect", "/api/faro/collect") and status == 503:
                    _log.debug(msg, extra=extra)
                elif status >= 500:
                    if relay_disabled:
                        _log.debug(msg, extra=extra)
                    else:
                        _log.error(msg, extra=extra)
                elif status == 401:
                    if path.startswith("/api/runtime/"):
                        _log.warning(msg, extra=extra)
                    else:
                        _log.debug(msg, extra=extra)
                elif status in (403, 404):
                    _log.debug(msg, extra=extra)
                elif status < 400 and path.startswith("/api/llm-proxy/"):
                    _log.debug(msg, extra=extra)
                elif status >= 400:
                    _log.warning(msg, extra=extra)
                else:
                    _log.info(msg, extra=extra)
                from src.kernel.config import SLOW_REQUEST_THRESHOLD_MS
                if duration >= SLOW_REQUEST_THRESHOLD_MS:
                    try:
                        from src.domains.insight import public as _insight_metrics
                        _insight_metrics.record_api_latency_any(
                            rid, request.method, redacted_path, status,
                            round(duration), _repo, _uid)
                    except Exception as _exc:
                        log.debug(f"api_latency_log insert skipped: {_exc}")
            request_id_var.reset(token_rid)
            path_var.reset(token_path)
            repo_var.reset(token_repo)
            reset_request_repo_key(token_req_rk)
            user_var.reset(token_uid)
            issue_var.reset(token_issue)
            seq_var.reset(token_seq)
            trace_id_var.reset(token_tid)
            span_id_var.reset(token_sid)

    _mark_request_log_installed(app)
    from src.api.audit_boot import maybe_install_audit

    maybe_install_audit(app)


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
        return {
            "status": "ok",
            "service": service_name,
            "version": CONTRACT_VERSION,
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT,
            "database": _db,
            "db_pool": _pools,
            "gsb_selftest": _gsb_selftest_snapshot(),
        }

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
        import os as _os_mod2
        _json_path = _os_mod2.path.join(
            _os_mod2.path.dirname(_os_mod2.path.dirname(_os_mod2.path.dirname(_os_mod2.path.abspath(__file__)))),
            "configs", "project-templates.json")
        if _os_mod2.path.isfile(_json_path) and _os_mod2.path.getsize(_json_path) > 100:
            checks["templates"] = "ok"
        else:
            checks["templates"] = "missing: project-templates.json"
            if status == "ok":
                status = "degraded"
        _d32_failed = getattr(app, "state", None)
        if _d32_failed and getattr(_d32_failed, "d32_migration_failed", False):
            checks["migration"] = "error: D32 migration failed"
            status = "not_ready"
            http_status = 503
        else:
            checks["migration"] = "ok"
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
            from src.api import main as _main_mod
            _bm = getattr(_main_mod, "bot_manager", None)
            if not _bm:
                try:
                    from src.api import grape_server as _gs_mod
                    _bm = getattr(_gs_mod, "bot_manager", None)
                except Exception:
                    _bm = None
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
        return result

    @app.get("/metrics")
    async def metrics():
        return JSONResponse({"error": "metrics endpoint disabled"}, status_code=404)


def check_and_sync_templates() -> bool:
    from src.kernel.config import log as _log

    _repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _json_path = os.path.join(_repo_root, "configs", "project-templates.json")
    _examples_dir = os.path.join(_repo_root, "examples")

    json_ok = os.path.isfile(_json_path) and os.path.getsize(_json_path) > 100
    examples_ok = os.path.isdir(_examples_dir) and \
        any(os.path.isdir(os.path.join(_examples_dir, d)) for d in os.listdir(_examples_dir) if not d.startswith('.'))

    if json_ok and examples_ok:
        return True

    missing = []
    if not json_ok:
        missing.append("configs/project-templates.json")
    if not examples_ok:
        missing.append("examples/")
    _log.warning(f"Templates: missing {missing}, auto-syncing from grape-template repo...")

    _sync_script = os.path.join(_repo_root, "scripts", "sync_templates.py")
    if not os.path.isfile(_sync_script):
        _log.error(f"Templates: sync script not found at {_sync_script}")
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
            _log.error(f"Templates: auto-sync failed (exit={_result.returncode})\n{_result.stderr}")
            return False
    except Exception as e:
        _log.error(f"Templates: auto-sync exception: {e}")
        return False

    json_ok = os.path.isfile(_json_path) and os.path.getsize(_json_path) > 100
    examples_ok = os.path.isdir(_examples_dir) and \
        any(os.path.isdir(os.path.join(_examples_dir, d)) for d in os.listdir(_examples_dir) if not d.startswith('.'))
    return json_ok and examples_ok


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

    _COMMUNITY_UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "community_uploads")
    os.makedirs(_COMMUNITY_UPLOAD_DIR, exist_ok=True)
    app.mount("/static/community_uploads", StaticFiles(directory=_COMMUNITY_UPLOAD_DIR), name="community_uploads")

    _api_dir = os.path.dirname(os.path.abspath(__file__))
    from src.api.frontend_assets import (
        resolve_frontend_static_dirs,
        vue_dist_dir,
        warn_missing_vue_dist,
    )
    STATIC_DIR, STATIC_JS_DIR = resolve_frontend_static_dirs(_api_dir)
    if os.path.isdir(STATIC_DIR):
        if STATIC_JS_DIR and not any(getattr(r, "name", None) == "static_js" for r in app.routes):
            app.mount("/static/js", StaticFiles(directory=STATIC_JS_DIR), name="static_js")
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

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
            head_inject = (
                f'<script>window.__EMAIL_CONFIGURED__={val};document.documentElement.className+=" {cls} {oauth_classes}";'
                f'window.__OAUTH_CONFIGURED__={oauth_json};'
                f'window.__OAUTH_PROVIDERS__={_json_mod.dumps(catalog)};'
                f'window.__I18N_BOOST__={boost_json};'
                f'window.__FARO_ENABLED__={"true" if faro_enabled() else "false"};'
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
                _admin_html = os.path.join(STATIC_DIR, "admin.html")
                if os.path.isfile(_admin_html):
                    return FileResponse(_admin_html,
                                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
            return _spa_response(request.url.hostname or "")

    from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
    from fastapi import HTTPException

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/{path:path}", include_in_schema=False)
    async def serve_admin(path: str = ""):
        if path.startswith("api/") or path.startswith("static/"):
            raise HTTPException(status_code=404)
        _admin_html = os.path.join(STATIC_DIR, "admin.html")
        if os.path.isfile(_admin_html):
            resp = FileResponse(_admin_html)
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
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
