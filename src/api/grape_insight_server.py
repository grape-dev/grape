import sys, os

from src.api.version_check import ensure_python_version
ensure_python_version()
os.environ.setdefault("GRAPE_PROCESS_ROLE", "insight")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import server_common, server_tasks
from src.api.contract_versioning import CONTRACT_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.kernel.config import log

    try:
        from src.api.diagnostics import install as _diag_install
        _diag_install(log)
    except Exception as _diag_err:
        log.warning(f"[diag] install failed: {_diag_err}")

    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("insight")
    warn_domain_table_residency("insight")

    try:
        from src.api import contracts_wiring as _cw
        _cw.bind_all()
    except Exception as _bw_e:
        log.warning(f"kernel ports bind failed（GSB 注册可能失败）: {_bw_e}")


    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        await _gsb.startup()

    _insight_h = await server_tasks.start_insight_tasks(app)

    from src.domains.insight import track as _track_domain
    _track_domain.bootstrap()

    log.info("Grape Insight Server lifespan started")

    yield

    if _gsb is not None:
        await _gsb.shutdown()
    await server_tasks.stop_insight_tasks(app, _insight_h)
    log.info("Grape Insight Server lifespan stopped")


app = server_common.build_app(
    title="Grape Insight Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
)

from src.api.middleware import install_request_middleware
install_request_middleware(app)

from src.domains.insight.routes import dashboard, dashboards, observability, search, latency, health
app.include_router(dashboard.router)
app.include_router(observability.router)
app.include_router(dashboards.router)
app.include_router(search.router)
app.include_router(latency.router)
app.include_router(health.router)
from src.domains.insight import track as track_domain
app.include_router(track_domain.router)

server_common.init_process_db()

server_common.attach_internal_routes(app, "insight")

from src.kernel.gsb.router import init_gsb
init_gsb(app, "insight")

server_common.attach_health(app, service_name="insight-server", readiness=False)