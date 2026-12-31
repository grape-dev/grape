import sys, os

from src.api.version_check import ensure_python_version
ensure_python_version()
os.environ.setdefault("GRAPE_PROCESS_ROLE", "runtime")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.api import drain_state, server_common, server_tasks
from src.api.contract_versioning import CONTRACT_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.kernel.config import log
    from src.domains.runtime.storage.worker_package_obs import validate_startup_config
    validate_startup_config()

    try:
        from src.api.diagnostics import install as _diag_install
        _diag_install(log)
    except Exception as _diag_err:
        log.warning(f"[diag] install failed: {_diag_err}")

    drain_state.clear_drain()

    try:
        from src.kernel.rlimit import raise_nofile_to_hard
        raise_nofile_to_hard()
    except Exception as _nofile_err:
        log.warning(f"[rlimit] nofile selfcheck skipped: {_nofile_err}")

    try:
        import asyncio
        from src.domains.insight.observability.accept_guard import install_accept_guard
        install_accept_guard(asyncio.get_running_loop())
    except Exception as _accept_guard_err:
        log.warning(f"[accept-guard] install skipped: {_accept_guard_err}")

    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-worker")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")

    try:
        from src.domains.insight.observability import log_effective_memory_limit
        log_effective_memory_limit()
    except Exception as _mem_selfcheck_err:
        log.warning(f"[memory-limit] selfcheck skipped: {_mem_selfcheck_err}")

    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("worker")
    warn_domain_table_residency("worker")

    try:
        from src.domains.runtime.routes.runtime import trace_relay_selfcheck
        trace_relay_selfcheck()
    except Exception as _relay_selfcheck_err:
        log.warning(f"[trace-relay] startup selfcheck skipped: {_relay_selfcheck_err}")

    from src.domains.runtime.routes.chat_files import chat_file_enc_selfcheck
    chat_file_enc_selfcheck()


    try:
        from src.api import contracts_wiring as _cw
        _cw.bind_all()
    except Exception as _bw_e:
        log.warning(f"kernel ports bind failed（GSB 注册可能失败）: {_bw_e}")

    # Issue #7649：启动预检分支互斥守卫依赖（distributed_locks 表可读 + kernel 端口
    # 装配）。缺失不阻断启动，但由 branch_guard 输出含依赖名的 WARNING 并标记守卫
    # 不可用；状态挂到 app.state，供 /health 与 /health/realtime 观测。
    try:
        from src.domains.runtime.engine import branch_guard
        app.state.branch_guard_dependency = branch_guard.dependency_preflight()
    except Exception as _guard_preflight_err:  # noqa: BLE001 - 预检失败不阻断启动
        log.warning(f"[branch-guard] startup dependency preflight skipped: "
                    f"{_guard_preflight_err}")


    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        await _gsb.startup()

    try:
        import threading
        from src.kernel.prompt_builder import startup_sample_business_probe
        threading.Thread(
            target=startup_sample_business_probe,
            name="business-api-probe-sample",
            daemon=True,
        ).start()
    except Exception as _probe_sample_err:
        log.warning(f"[business-api-probe] startup sample skipped: {_probe_sample_err}")

    _worker_h = await server_tasks.start_worker_tasks(app)
    log.info("Grape Worker Server lifespan started")

    yield

    if _gsb is not None:
        await _gsb.shutdown()
    await server_tasks.stop_worker_tasks(app, _worker_h)
    log.info("Grape Worker Server lifespan stopped")


app = server_common.build_app(
    title="Grape Worker Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
)

from src.api.middleware import install_request_middleware
install_request_middleware(app)

from src.domains.runtime.routes import runtime, tasks, chat, runs
from src.domains.runtime.routes import llm_proxy
app.include_router(runtime.router)
app.include_router(llm_proxy.router)
from src.domains.runtime.routes import llm_broker_control
app.include_router(llm_broker_control.control_router)

app.include_router(runs.router)

app.include_router(tasks.router)

from src.domains.runtime.routes import commit_binding as commit_binding_routes
app.include_router(commit_binding_routes.router)

from src.domains.runtime.routes import webhook as webhook_routes
server_common.include_selected(
    app, webhook_routes.router, paths=("/api/a2a/base-sha",))

server_common.include_selected(app, chat.router, methods={"POST"})

server_common.init_process_db()

server_common.attach_internal_routes(app, "runtime")

from src.kernel.gsb.router import init_gsb
init_gsb(app, "worker")

@app.post("/internal/drain")
async def internal_drain(request: Request):
    if not server_common.is_direct_loopback(request):
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    drain_state.begin_drain()
    return {"status": "draining", "drain_seconds": drain_state.drain_seconds()}


server_common.attach_health(
    app, service_name="worker-server", readiness=True,
    drain_file=drain_state.drain_file_path() if drain_state.is_configured() else None,
)
