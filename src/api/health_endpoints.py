import asyncio
import os
import time
from datetime import datetime, timezone
from functools import lru_cache

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.api.contract_versioning import CONTRACT_VERSION
from src.api.startup_selfcheck import readiness_install_fields as _observability_readiness_fields

_PROCESS_STARTED_AT = datetime.now(timezone.utc).isoformat()

_SKILL_CONSISTENCY_CACHE: dict = {}
_SKILL_CONSISTENCY_TTL = float(os.environ.get("GRAPE_SKILL_CONSISTENCY_TTL", "60") or 60)


def _skill_consistency_agg_cached(days: int = 7) -> dict:
    _ck = int(days)
    _hit = _SKILL_CONSISTENCY_CACHE.get(_ck)
    if _SKILL_CONSISTENCY_TTL > 0 and _hit and _hit[0] > time.time():
        return _hit[1]
    from src.domains.runtime.engine.health import aggregate_skill_consistency
    out = aggregate_skill_consistency(days)
    if _SKILL_CONSISTENCY_TTL > 0 and isinstance(out, dict) and out.get("status") != "unknown":
        _SKILL_CONSISTENCY_CACHE[_ck] = (time.time() + _SKILL_CONSISTENCY_TTL, out)
    return out


def _is_loopback(request: Request) -> bool:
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


def _health_get(app: FastAPI, path: str, **kwargs):
    def deco(fn):
        from src.api.server_common import has_route
        if not has_route(app, path, "GET"):
            app.add_api_route(path, fn, methods=["GET"], **kwargs)
        return fn
    return deco


def install_health_endpoints(app: FastAPI, service_name: str = "server") -> None:

    @_health_get(app, "/health")
    async def health(request: Request):
        if not _is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        try:
            from src.kernel.db_registry import describe_connection
            _db = describe_connection()
        except Exception as _e:
            _db = {"error": str(_e)}
        return {
            "status": "ok",
            "service": service_name,
            "version": CONTRACT_VERSION,
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT,
            "database": _db,
        }

    _readiness_cache = {"result": None, "expires_at": 0}
    _READINESS_CACHE_TTL = 3

    @_health_get(app, "/healthz")
    @_health_get(app, "/readyz")
    async def readiness(request: Request):
        if not _is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        now = time.time()
        cached = _readiness_cache["result"]
        if cached and now < _readiness_cache["expires_at"]:
            return cached

        from src.kernel.bulk_read import reader
        checks = {"db": "ok", "tables": "ok"}
        status = "ok"
        http_status = 200

        def _probe_db():
            with reader() as c:
                c.execute("SELECT 1")
                c.fetchone()

        try:
            await asyncio.to_thread(_probe_db)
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
        try:
            from src.domains.runtime.routes.chat_files import chat_file_enc_status
            checks["chat_file_enc"] = chat_file_enc_status()
            if checks["chat_file_enc"] in ("missing", "invalid") and status == "ok":
                status = "degraded"
        except Exception as _cfe:
            checks["chat_file_enc"] = f"unknown: {_cfe}"
        try:
            _sk_agg = _skill_consistency_agg_cached()
            checks["skill_consistency"] = _sk_agg.get("status", "unknown")
            if _sk_agg.get("status") == "warn":
                checks["skill_consistency"] = f"warn: {_sk_agg.get('detail', '')}"
                if status == "ok":
                    status = "degraded"
        except Exception as _ske:
            checks["skill_consistency"] = f"error: {_ske}"
        try:
            from src.api.db_setup import index_create_failures as _idx_failures
            _failed_idx = _idx_failures()
            if _failed_idx:
                checks["indexes"] = (
                    f"degraded: {len(_failed_idx)} failed ({', '.join(_failed_idx)})")
                if status == "ok":
                    status = "degraded"
            else:
                checks["indexes"] = "ok"
        except Exception as _ixe:
            checks["indexes"] = f"unknown: {_ixe}"
        try:
            from src.kernel.db_health import db_health as _db_health_sig
            _dh = _db_health_sig()
            checks["db_status"] = _dh.get("db_status", "unknown")
            checks["wal_valid"] = bool(_dh.get("wal_valid", True))
        except Exception as _dhe:
            checks["db_status"] = "unknown"
            checks["wal_valid"] = True
        status, _observability_fields = _observability_readiness_fields(
            app, checks, status)
        resp = JSONResponse(
            status_code=http_status,
            content={"status": status, "checks": checks, "service": service_name,
                     "observability_install": _observability_fields},
        )
        _readiness_cache["result"] = resp
        _readiness_cache["expires_at"] = now + _READINESS_CACHE_TTL
        return resp

    @_health_get(app, "/health/realtime")
    async def health_realtime(request: Request):
        if not _is_loopback(request):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        from src.domains.runtime.engine.health import derive_runtime_health

        now_ts = time.time()
        result = {
            "status": "ok",
            "service": service_name,
            "pid": os.getpid(),
        }

        im_engine = getattr(app.state, "im_engine", None)
        if im_engine is not None:
            try:
                result["im"] = im_engine.health()
            except Exception as e:
                result["im"] = {"error": str(e)}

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

    @_health_get(app, "/api/ping", include_in_schema=False)
    async def api_ping():
        return {"ok": True, "ts": datetime.now(timezone.utc).isoformat()}
