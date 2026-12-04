"""Insight 进程（grape_insight_server :38083）——可观测性、看板、SLO、告警。

Issue #699 Phase 4 四进程拆分：原合并在 Mgmt 进程中的可观测性定时任务独立到本进程，
解决可观测性计算与用户请求争抢资源的核心痛点（设计 §5.4 / §10）。
注册数据域路由（dashboard / observability / search / latency / health），
启动 Insight 进程定时任务（obs_rollup / obs_sample / obs_alert+SLO / server_metrics /
install_master_logging / trace stamp / table_maintenance task_messages 部分）。
"""
import sys, os

# Issue #455：主服务要求 Python >= 3.10。
from src.api.version_check import ensure_python_version
ensure_python_version()
# 进程角色默认值（2026-11-16 实弹）：表归属守卫按角色判定 owner，缺角色会把本域 DDL
# 整批当「别家域」跳过（平台四表 / meta 因此不建，PAT 关系写不进）。入口写死默认值，
# 自定义启动方式未设 env 时也不会静默丢表。
os.environ.setdefault("GRAPE_PROCESS_ROLE", "insight")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import server_common, server_tasks
# Issue #2784：契约版本号单一来源（勿再写死字面量）
from src.api.contract_versioning import CONTRACT_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.kernel.config import log

    # 启动自检：连错库就拒绝启动 —— 带着错库对外返回 200 时，症状是
    # 「凭据全 401、引擎全失联」，现场只能翻 /proc 才看得出来。
    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("insight")
    # Issue #3732：域表 ↔ DSN 归属抽样自检（错配只告警不阻断，单库 no-op）
    warn_domain_table_residency("insight")

    # kernel 端口绑定：GSB 注册/心跳经 pipeline 端口调契约域原语，未绑定会抛
    # PortNotBound（现象：GSB register failed: service=xxx err=PortNotBound）。
    # mgmt 在 db_setup.init_database() 里绑；本 server 不走那条路径，必须自己绑，
    # 且要在 GSB startup 之前。
    try:
        from src.api import contracts_wiring as _cw
        _cw.bind_all()
    except Exception as _bw_e:
        log.warning(f"kernel ports bind failed（GSB 注册可能失败）: {_bw_e}")


    # GSB：注册本进程 + 起 30s 心跳（失败只告警，不影响 insight 启动）
    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        await _gsb.startup()

    # Insight 进程定时任务（设计 §5.4）
    _insight_h = await server_tasks.start_insight_tasks(app)

    # 埋点域：播种事件目录 + 启动后台写入线程。放在 lifespan 而不是 import 期——
    # import 期写库会让「只 import 一下模块」的门禁/冒烟脚本也落库（A11 复审）。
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

# 数据域路由（设计 §5.4）
from src.domains.insight.routes import dashboard, observability, search, latency, health
app.include_router(dashboard.router)
app.include_router(observability.router)
app.include_router(search.router)
app.include_router(latency.router)
app.include_router(health.router)
from src.domains.insight import track as track_domain
app.include_router(track_domain.router)

server_common.init_process_db()

# /internal/* 端点——供集群模式 RemoteProvider 调用（Phase 5）
server_common.attach_internal_routes(app, "insight")

# GSB 服务注册表端点（/internal/gsb/*）
from src.kernel.gsb.router import init_gsb
init_gsb(app, "insight")

server_common.attach_health(app, service_name="insight-server", readiness=False)