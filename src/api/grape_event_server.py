"""Event 进程（grape_event_server :38081）——Git 仓库事件处理。

Issue #699 Phase 4 四进程拆分：Webhook 接收（/webhook/gitcode、/webhook/github）、
A2A 交接（/api/a2a、/api/a2a/status）、事件操作端点（terminate/redispatch）、
Issue 事件入队（POST /api/issues/{owner}/{repo}）；启动 Event 进程定时任务
（sweep_events_loop / bot_token_health，设计 §5.2 / §5.5 / §10）。
"""
import sys, os

# Issue #455：主服务要求 Python >= 3.10。
from src.api.version_check import ensure_python_version
ensure_python_version()
# 进程角色默认值（2026-11-16 实弹）：表归属守卫按角色判定 owner，缺角色会把本域 DDL
# 整批当「别家域」跳过（平台四表 / meta 因此不建，PAT 关系写不进）。入口写死默认值，
# 自定义启动方式未设 env 时也不会静默丢表。
os.environ.setdefault("GRAPE_PROCESS_ROLE", "runtime")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import server_common, server_tasks
# Issue #2784：契约版本号单一来源（勿再写死字面量）
from src.api.contract_versioning import CONTRACT_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.kernel.config import log
    # Issue #4458 A 组：启动记录（boot_id 与 kernel ports bound 行配对）；
    # 信号钩子由入口 main() 安装，这里只兜底 lifespan / atexit 路径。
    from src.kernel.service_lifecycle import emit_exit, mark_service
    mark_service("event")

    # 启动自检：连错库就拒绝启动 —— 带着错库对外返回 200 时，症状是
    # 「凭据全 401、引擎全失联」，现场只能翻 /proc 才看得出来。
    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("event")
    # Issue #3732：域表 ↔ DSN 归属抽样自检（错配只告警不阻断，单库 no-op）
    warn_domain_table_residency("event")

    # kernel 端口绑定：GSB 注册/心跳经 pipeline 端口调契约域原语，未绑定会抛
    # PortNotBound（现象：GSB register failed: service=xxx err=PortNotBound）。
    # mgmt 在 db_setup.init_database() 里绑；本 server 不走那条路径，必须自己绑，
    # 且要在 GSB startup 之前。
    try:
        from src.api import contracts_wiring as _cw
        _cw.bind_all()
    except Exception as _bw_e:
        log.warning(f"kernel ports bind failed（GSB 注册可能失败）: {_bw_e}")


    # GSB：注册本进程 + 起 30s 心跳（失败只告警，不影响 event 启动）
    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        await _gsb.startup()

    # Event 进程定时任务（设计 §5.2）
    _event_h = await server_tasks.start_event_tasks(app)
    log.info("Grape Event Server lifespan started")

    yield

    # Issue #4458 A 组：先登记退出记录，再停后台任务（记录里带最后请求/最后持锁）。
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

# Webhook + A2A 交接路由（无 prefix：/webhook/gitcode、/webhook/github、/api/a2a、/api/a2a/status）
from src.domains.runtime.routes import webhook, events, issues
app.include_router(webhook.router)

# 事件操作端点（POST terminate/redispatch，设计 §5.5：Event 独占操作）
server_common.include_selected(app, events.router, methods={"POST"}, paths=("/terminate", "/redispatch"))

# Issue 事件入队（POST /api/issues/{owner}/{repo}，设计 §5.5）
server_common.include_selected(app, issues.router, methods={"POST"}, paths=(
    "/api/issues/{owner}/{repo}", "/api/issues/{owner:path}/{repo}"))

server_common.init_process_db()

# GSB 服务注册表端点（/internal/gsb/*；event 进程同样参与服务发现）
from src.kernel.gsb.router import init_gsb
init_gsb(app, "event")

server_common.attach_health(app, service_name="event-server", readiness=False)
