import sys, os

from src.api.version_check import ensure_python_version
ensure_python_version()
os.environ.setdefault("GRAPE_PROCESS_ROLE", "runtime")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import server_common, server_tasks
from src.api.contract_versioning import CONTRACT_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.kernel.config import log
    from src.kernel.service_lifecycle import emit_exit, mark_service

    try:
        from src.api.diagnostics import install as _diag_install
        _diag_install(log)
    except Exception as _diag_err:
        log.warning(f"[diag] install failed: {_diag_err}")

    mark_service("event")

    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("event")
    warn_domain_table_residency("event")

    try:
        from src.api import contracts_wiring as _cw
        _cw.bind_all()
    except Exception as _bw_e:
        log.warning(f"kernel ports bind failed（GSB 注册可能失败）: {_bw_e}")


    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        await _gsb.startup()

    _event_h = await server_tasks.start_event_tasks(app)
    log.info("Grape Event Server lifespan started")

    yield

    emit_exit("lifespan_shutdown")
    if _gsb is not None:
        await _gsb.shutdown()
    await server_tasks.stop_event_tasks(app, _event_h)
    log.info("Grape Event Server lifespan stopped")


app = server_common.build_app(
    title="Grape Event Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
)

from src.api.middleware import install_request_middleware
install_request_middleware(app)

from src.domains.runtime.routes import webhook, events, issues
app.include_router(webhook.router)

server_common.include_selected(app, events.router, methods={"POST"}, paths=("/terminate", "/redispatch"))

server_common.include_selected(app, issues.router, methods={"POST"}, paths=(
    "/api/issues/{owner}/{repo}", "/api/issues/{owner:path}/{repo}"))

server_common.init_process_db()

from src.kernel.gsb.router import init_gsb
init_gsb(app, "event")

server_common.attach_health(app, service_name="event-server", readiness=False)
