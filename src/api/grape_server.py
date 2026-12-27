from src.kernel.audit.decorators import audited

import asyncio, sys, os

from src.kernel.config import log

from src.api.version_check import ensure_python_version

ensure_python_version()
os.environ.setdefault("GRAPE_PROCESS_ROLE", "mgmt")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from src.api import server_common, server_tasks
from src.api.contract_versioning import CONTRACT_VERSION

bot_manager = None

def _startup_security_check(*, include_admin_password_policy: bool = True):
    from src.kernel.config import log
    from src.kernel.security_config import (
        is_production, get_jwt_kid_current, get_jwt_secret_keys,
        dev_envelope_forbidden_reasons,
    )

    errors = []
    _prod_reasons = dev_envelope_forbidden_reasons()

    from src.kernel.auth_sdk.jwt_utils import validate_jwt_secret, user_pool_config_error
    _user_pool_err = user_pool_config_error()
    _jwt_ok = validate_jwt_secret()
    if _user_pool_err:
        errors.append(f"JWT 密钥池配置错误：{_user_pool_err}")
    elif not _jwt_ok:
        if _prod_reasons and not (get_jwt_kid_current() or get_jwt_secret_keys()):
            errors.append(
                "生产判据下必须配置用户 JWT 密钥池（security.json jwt.secret_keys + "
                "jwt.kid_current）；无池时不得回退 JWT_SECRET 或开发随机密钥"
                f"（判据：{'; '.join(_prod_reasons)}）")
        else:
            errors.append("JWT_SECRET 不安全：未配置强密钥（生产必须设置 JWT_SECRET 或密钥轮换池）")

    if _prod_reasons:
        if not get_jwt_kid_current():
            errors.append("生产判据下必须配置 JWT 密钥轮换（security.json jwt.kid_current）")
        if not get_jwt_secret_keys():
            errors.append("生产判据下必须配置 JWT 密钥池（security.json jwt.secret_keys，格式 kid:secret,...）")

    from src.kernel.security_config import admin_jwt_startup_error, credential_keys_startup_error
    if _prod_reasons:
        _cred_err = credential_keys_startup_error()
        if _cred_err:
            errors.append(_cred_err)
        _admin_err = admin_jwt_startup_error()
        if _admin_err:
            errors.append(_admin_err)

    if not is_production():
        if errors:
            for e in errors:
                log.error(f"[SECURITY] {e}")
            raise SystemExit(f"安全门禁失败：{'; '.join(errors)}")
        return

    _has_email_env = os.environ.get("SMTP_HOST") or os.environ.get("RESEND_API_KEY")
    _has_email_json = False
    try:
        email_json_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "configs", "email.json")
        if os.path.exists(email_json_path):
            import json as _json
            with open(email_json_path, encoding="utf-8") as _f:
                _email_cfg = _json.load(_f)
            _has_email_json = bool(_email_cfg.get("smtp", {}).get("host") or _email_cfg.get("resend", {}).get("api_key"))
    except Exception as _e:
        log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")
    if not _has_email_env and not _has_email_json:
        errors.append("生产环境必须配置邮件服务（环境变量 SMTP_HOST/RESEND_API_KEY 或 configs/email.json）")

    if os.environ.get("COOKIE_SECURE", "false").lower() not in ("true", "1", "yes"):
        errors.append("生产环境必须设置 COOKIE_SECURE=true（refresh_token cookie 需要 Secure 标志）")

    from src.domains.mgmt.auth.providers import get_provider, list_providers
    missing_redirect = [p for p in list_providers() if not (get_provider(p) or {}).get("redirect_uri")]
    if missing_redirect:
        errors.append(f"生产环境必须配置 redirect_uri，缺少: {', '.join(missing_redirect)}")

    if include_admin_password_policy:
        from src.api.db_setup import append_default_admin_password_error
        append_default_admin_password_error(errors)

    if errors:
        for e in errors:
            log.error(f"[SECURITY] {e}")
        raise SystemExit(f"生产环境安全门禁失败：{'; '.join(errors)}")

def _startup_admin_password_check():
    from src.kernel.config import log
    from src.api.db_setup import append_default_admin_password_error
    errors: list[str] = []
    append_default_admin_password_error(errors)
    if errors:
        for e in errors:
            log.error(f"[SECURITY] {e}")
        raise SystemExit(f"生产环境安全门禁失败：{'; '.join(errors)}")


async def _shield(awaitable, *, timeout: float | None = None, what: str = "") -> None:
    try:
        if timeout is None:
            await awaitable
        else:
            await asyncio.wait_for(awaitable, timeout=timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    except Exception as exc:
        log.debug(f"shutdown wait failed{(' for ' + what) if what else ''}: {exc}")


def _bootstrap_mgmt_database_and_gates():
    _startup_security_check(include_admin_password_policy=False)

    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("mgmt")
    init_database()

    from src.domains.authz import facade as _authz_facade
    _authz = _authz_facade.init()
    log.info(f"authz embedded ready: tables={_authz.get('tables')} schema={_authz.get('schema_version')}")
    try:
        from src.api.authz_plugin_gate import scan_installed_plugins
        _plugin_report = scan_installed_plugins()
        for _bad in _plugin_report.get("errors") or []:
            log.warning(f"authz plugin manifest invalid: {_bad}")
    except Exception as _plugin_exc:
        log.warning(f"authz plugin manifest scan skipped: {_plugin_exc}")

    warn_domain_table_residency("mgmt")
    _load_accounts()
    try:
        from src.domains.mgmt.sandbox_schema import ensure_sandbox_config_tables
        ensure_sandbox_config_tables()
    except Exception as _sse:
        log.warning(f"沙箱配置面建表失败（不阻断启动）: {_sse}")
    _startup_admin_password_check()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global im_engine
    global bot_manager
    from src.kernel.config import log

    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-mgmt")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")

    try:
        import src.domains.mgmt.auth.audit
    except Exception as _ae:
        log.warning(f"security audit bridge setup skipped: {_ae}")
    try:
        from src.domains.authz.observability import install as _install_authz_obs
        _install_authz_obs()
    except Exception as _oe:
        log.warning(f"authz observability setup skipped: {_oe}")
    _bootstrap_mgmt_database_and_gates()

    from src.domains.mgmt.auth.credential_crypto import startup_audit
    startup_audit()

    from src.domains.runtime.routes.chat_files import chat_file_enc_selfcheck
    chat_file_enc_selfcheck()

    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        try:
            await asyncio.wait_for(_gsb.startup(), timeout=3.0)
        except asyncio.TimeoutError:
            log.warning("[GSB] startup 超过 3s，转后台继续注册（不阻塞端口监听）")
            asyncio.create_task(_gsb.startup())
        except Exception as _ge:
            log.warning(f"[GSB] startup failed: {_ge}")

    _mgmt_h = await server_tasks.start_mgmt_tasks(app)
    bot_manager = _mgmt_h.get("bot_manager")
    log.info("Grape Mgmt Server lifespan started")

    try:
        from src.api.d109_startup import d109_platform_object_startup

        d109_platform_object_startup(log)
    except Exception as _d109_err:
        log.warning(f"D109 platform-object startup skipped (non-fatal, 回落旧存储): {_d109_err}")

    try:
        from src.domains.mgmt.user.db import get_server_base_url_warning
        _base_warn = get_server_base_url_warning()
        if _base_warn:
            log.warning(f"[CONFIG] {_base_warn}")
        else:
            log.info("[CONFIG] server_base_url configured OK")
    except Exception as _bw:
        log.warning(f"[CONFIG] server_base_url check failed: {_bw}")

    im_engine = None
    try:
        from src.domains.runtime.im import engine_wiring

        try:
            import psutil as _ps_init
            _ps_init.cpu_percent(interval=None)
        except Exception as _e:
            log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")

        try:
            from src.domains.insight.observability.engine_probe import start_probe
            start_probe()
        except Exception as e:
            log.warning(f"Engine probe start failed: {e}")

        try:
            from src.api.patrol import patrol_loop
            asyncio.create_task(patrol_loop())
            log.info("Patrol loop started")
        except Exception as e:
            log.warning(f"Patrol loop start failed: {e}")

        _im_mode = engine_wiring.engine_mode()
        if _im_mode == "on":
            im_engine = await engine_wiring.start_im_engine()
            if im_engine is not None:
                app.state.im_engine = im_engine
                log.info("IM engine started (mode=on, instance=%s)",
                         getattr(im_engine, "instance_id", ""))
            else:
                log.warning("IM engine: start failed (legacy fallback retired)")
        else:
            log.info("IM engine mode=off: IM 总开关关闭，不启动任何 IM 链路")

        _outbox_consumer = None
        try:
            from src.domains.runtime.im import outbox
            _outbox_consumer = outbox.attach_outbox_consumer(app, im_engine)
        except Exception as e:
            log.warning(f"IM outbox consumer start failed: {e}")
    except Exception as e:
        log.warning(f"IM WS startup failed: {e}")



    _knowledge_sync_task = None
    try:
        async def _knowledge_sync_wrapper():
            from src.domains.runtime.storage import get_storage
            if not get_storage():
                return
            from src.domains.mgmt.knowledge import knowledge_sync_loop
            await knowledge_sync_loop()
        _knowledge_sync_task = asyncio.create_task(_knowledge_sync_wrapper())
        log.info("Knowledge sync loop started")
    except Exception as e:
        log.warning(f"Knowledge sync loop start failed: {e}")

    _knowledge_write_task = None
    try:
        from src.domains.mgmt.knowledge import knowledge_write_worker
        _knowledge_write_task = asyncio.create_task(knowledge_write_worker())
        log.info("Knowledge write worker started")
    except Exception as e:
        log.warning(f"Knowledge write worker start failed: {e}")

    try:
        from src.domains.runtime.storage.skill_sync import start_skill_sync_scheduler
        start_skill_sync_scheduler()
    except Exception as e:
        log.warning(f"Skill sync scheduler start failed: {e}")

    try:
        from src.api.feedback_issue_converter import start_feedback_reconcile_scheduler
        start_feedback_reconcile_scheduler()
    except Exception as e:
        log.warning(f"Feedback reconcile scheduler start failed: {e}")

    try:
        from src.domains.runtime.awaiting_input_sweep import (
            start_awaiting_input_sweep_scheduler,
        )
        start_awaiting_input_sweep_scheduler()
    except Exception as e:  # noqa: BLE001
        log.warning(f"Awaiting-input sweep scheduler start failed: {e}")

    try:
        from src.domains.runtime.storage.upload_cleanup import start_upload_cleanup_scheduler
        start_upload_cleanup_scheduler()
    except Exception as e:
        log.warning(f"Upload cleanup scheduler start failed: {e}")

    try:
        from src.domains.mgmt.admin.cooldown import start_cooldown_scheduler
        start_cooldown_scheduler()
    except Exception as e:
        log.warning(f"Cooldown scheduler start failed: {e}")

    try:
        from src.kernel.security_rotation import start_rotation_scheduler
        start_rotation_scheduler()
    except Exception as e:
        log.warning(f"Security key rotation scheduler start failed: {e}")

    try:
        from src.domains.runtime.pr_subscription_summary import start_pr_summary_maintenance
        start_pr_summary_maintenance()
    except Exception as e:
        log.warning(f"PR summary maintenance start failed: {e}")


    try:
        async def _knowledge_migrate_wrapper():
            from src.api.db_setup import _migrate_knowledge
            await asyncio.to_thread(_migrate_knowledge)
        _migrate_task = asyncio.create_task(_knowledge_migrate_wrapper())

        def _on_migrate_done(task: asyncio.Task):
            if task.exception():
                log.error(f"knowledge_migrate task failed: {task.exception()}", exc_info=task.exception())
        _migrate_task.add_done_callback(_on_migrate_done)
        app.state.knowledge_migrate_task = _migrate_task
        log.info("knowledge_migrate started (async)")
    except Exception as e:
        log.warning(f"knowledge_migrate start failed: {e}")

    try:
        from src.api.main import _start_vcs_exists_backfill_task
        app.state.vcs_exists_backfill_task = _start_vcs_exists_backfill_task()
        log.info("VCS existence backfill started (async)")
    except Exception as e:
        log.warning(f"VCS existence backfill start failed: {e}")

    try:
        from scripts.migrate_user_accounts_to_grape import run_migration
        await asyncio.to_thread(run_migration, False)
        log.info("D32 migration completed (sync, pre-yield)")
    except Exception as e:
        log.error(f"D32 migration failed: {e}", exc_info=e)
        app.state.d32_migration_failed = True

    _server_metrics_task = None
    try:
        from src.api.main import _start_server_metrics_task
        _server_metrics_task = _start_server_metrics_task()
    except Exception as e:
        log.warning(f"Server metrics loop start failed: {e}")

    from src.kernel.table_ownership import db_name_domain as _obs_db_domain
    _obs_owner_ok = _obs_db_domain() in (None, "insight")
    if not _obs_owner_ok:
        log.info(f"observability loops owned by insight, skipped in domain={_obs_db_domain()}")

    _obs_alert_loop_task = None
    if _obs_owner_ok:
        try:
            from src.api.main import _start_obs_alert_task
            _obs_alert_loop_task = _start_obs_alert_task()
        except Exception as e:
            log.warning(f"Observability alert evaluator start failed: {e}")

    _obs_rollup_task = None
    if _obs_owner_ok:
        try:
            from src.api.main import _start_obs_rollup_task
            _obs_rollup_task = _start_obs_rollup_task()
        except Exception as e:
            log.warning(f"Observability metric rollup start failed: {e}")

    _obs_sample_task = None
    if _obs_owner_ok:
        try:
            from src.api.main import _start_obs_sample_task
            _obs_sample_task = _start_obs_sample_task()
        except Exception as e:
            log.warning(f"Observability runtime sampler start failed: {e}")

    try:
        from src.domains.insight.observability import logs as _obs_logs_install
        _st = _obs_logs_install.install_master_logging()
        log.info(f"Observability log sink: {_st}")
    except Exception as e:
        log.warning(f"Observability log sink start failed: {e}")

    _active_tracker_task = None
    try:
        from src.api.main import _start_active_user_tracker_task
        _active_tracker_task = _start_active_user_tracker_task()
    except Exception as e:
        log.warning(f"Active user tracker start failed: {e}")

    try:
        from src.domains.runtime.engine.task_lock import run_with_distributed_lock

        async def _table_maintenance_messages_worker():
            import asyncio as _aio
            await _aio.sleep(600)
            while True:
                try:
                    async with run_with_distributed_lock("table_maintenance_messages", ttl=3600) as acquired:
                        if acquired:
                            from src.domains.runtime.engine.table_maintenance import cleanup_old_task_messages
                            cleanup_old_task_messages()
                        else:
                            log.debug("table maintenance (messages): lock held by another worker, skipping")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("table maintenance (messages) run failed")
                await asyncio.sleep(6 * 3600)

        asyncio.create_task(_table_maintenance_messages_worker(), name="table-maintenance-messages")
    except Exception as e:
        log.warning(f"Table maintenance (messages) scheduler start failed: {e}")

    try:
        _templates_ok = _check_and_sync_templates()
        if _templates_ok:
            log.info("Templates: project-templates.json + examples/ verified OK")
        else:
            log.warning("Templates: auto-sync attempted but issues remain, check logs")
    except Exception as e:
        log.warning(f"Templates: startup check failed: {e}")

    from src.kernel.help_page_gen import should_refresh_on_startup as _should_refresh_artifacts
    if _should_refresh_artifacts():
        try:
            from src.kernel.help_page_gen import generate as _generate_help_page
            _n_help = _generate_help_page()
            log.info(f"Help: help.html regenerated ({_n_help} sources)")
        except Exception as e:
            log.warning(f"Help: help.html generation failed (kept last generated file): {e}")

        try:
            from src.api.openapi_merge import dump_contract
            dump_contract(app)
        except Exception as e:
            log.warning(f"OpenAPI: contract dump failed: {e}")
    else:
        log.info("Artifacts: skip help.html/openapi.json refresh in test environment")

    yield

    log.info("A process (server) stopping...")


    _consumer = getattr(app.state, "outbox_consumer", None)
    if _consumer is not None:
        await _shield(_consumer.stop(), what="outbox consumer")
        try:
            app.state.outbox_consumer = None
        except Exception as _e:
            log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")
    try:
        from src.domains.runtime.im.notify import set_running_app
        set_running_app(None)
    except Exception as _e:
        log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")
    if im_engine is not None:
        await _shield(im_engine.stop(), what="im engine")
        try:
            app.state.im_engine = None
        except Exception as _e:
            log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")
    if _knowledge_write_task:
        _knowledge_write_task.cancel()
        await _shield(_knowledge_write_task, timeout=5, what="knowledge_write")
    for _t in (_obs_alert_loop_task, _obs_rollup_task, _obs_sample_task):
        if _t:
            _t.cancel()
            await _shield(_t, timeout=5, what="obs loop")
    _migrate_task = getattr(app.state, "knowledge_migrate_task", None)
    if _migrate_task and not _migrate_task.done():
        await _shield(_migrate_task, timeout=10, what="knowledge_migrate")
    await _shield(_stop_skill_sync(), what="skill sync scheduler")
    await _shield(_stop_feedback_reconcile(), what="feedback reconcile scheduler")
    await _shield(_stop_awaiting_input_sweep(), what="awaiting-input sweep scheduler")
    try:
        from src.kernel.security_rotation import stop_rotation_scheduler
        stop_rotation_scheduler()
    except Exception as _sr:
        log.warning(f"Security key rotation scheduler stop failed: {_sr}")
    try:
        from src.domains.runtime.pr_subscription_summary import stop_pr_summary_maintenance
        stop_pr_summary_maintenance()
    except Exception as _pr_maint:
        log.warning(f"PR summary maintenance stop failed: {_pr_maint}")
    if _gsb is not None:
        await _shield(_gsb.shutdown(), what="gsb")
    await _shield(server_tasks.stop_mgmt_tasks(app, _mgmt_h), what="stop_mgmt_tasks")
    log.info("Grape Mgmt Server lifespan stopped")
    log.info("A process (server) stopped")


async def _stop_skill_sync() -> None:
    from src.domains.runtime.storage.skill_sync import stop_skill_sync_scheduler
    await stop_skill_sync_scheduler()


async def _stop_feedback_reconcile() -> None:
    from src.api.feedback_issue_converter import stop_feedback_reconcile_scheduler
    await stop_feedback_reconcile_scheduler()


async def _stop_awaiting_input_sweep() -> None:
    from src.domains.runtime.awaiting_input_sweep import (
        stop_awaiting_input_sweep_scheduler,
    )
    await stop_awaiting_input_sweep_scheduler()


app = server_common.build_app(
    title="Grape Mgmt Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
)

from src.api import authz_config
from src.domains.mgmt.routes import (
    auth, grape_auth, repos, agents, settings, skills, scenes, templates,
    feishu_onboard, feishu_card, devstage, devbox, feedback, autopilot, orgs, org_repos, org_dispatches, community,
    patrol, org_context_store, org_knowledge, org_audit, org_analysis, authz_admin,
    categories as categories_routes, engines, install, version_gate,
)
from src.domains.mgmt.routes.plugins import router as plugins_router
from src.domains.mgmt.routes.plugins_agent import router as plugins_agent_router
from src.domains.mgmt.routes.plugin_exec import router as plugin_exec_router
from src.domains.mgmt.routes.plugin_market import router as plugin_market_router

app.include_router(authz_config.router)

app.include_router(grape_auth.router)

app.include_router(auth.router)

app.include_router(repos.router)

app.include_router(agents.router)

app.include_router(settings.router)

app.include_router(skills.router)

app.include_router(scenes.router)

app.include_router(plugins_router)

app.include_router(plugins_agent_router)

app.include_router(plugin_exec_router)

app.include_router(plugin_market_router)

app.include_router(categories_routes.router)

app.include_router(templates.router)

app.include_router(feishu_onboard.router)

app.include_router(feishu_card.router)

app.include_router(devstage.router)

app.include_router(devbox.router)

app.include_router(install.router)

app.include_router(feedback.router)

app.include_router(autopilot.router)

app.include_router(authz_admin.router)
app.include_router(orgs.router)
app.include_router(org_repos.router)
app.include_router(org_dispatches.router)
app.include_router(org_context_store.router)
app.include_router(org_knowledge.router)
app.include_router(org_audit.router)
app.include_router(org_analysis.router)
app.include_router(community.router)

app.include_router(patrol.router)

app.include_router(version_gate.router)

from src.domains.mgmt.routes import im as im_router

app.include_router(im_router.router)

app.include_router(engines.router)

from src.domains.mgmt.admin.routes import router as admin_router

app.include_router(admin_router)

from src.domains.mgmt.routes import sandbox_admin

app.include_router(sandbox_admin.router)

from src.domains.mgmt.routes import llm_broker_admin as _llm_broker_admin

app.include_router(_llm_broker_admin.router)

from src.api.git_repo_api import router as git_repo_router
from src.api.git_proxy import router as git_proxy_router

app.include_router(git_repo_router)
app.include_router(git_proxy_router)

from src.domains.runtime.routes import events, chat, issues, pipeline, task_logs, runtime
from src.domains.runtime.routes.runtime_view import view_router as runtime_view_router

app.include_router(events.router)

app.include_router(issues.router)

app.include_router(chat.router)

app.include_router(pipeline.router)

@app.post("/api/pipeline/handoff", include_in_schema=False)
@audited
async def _pipeline_handoff_mgmt_proxy(request: Request):
    from src.api.pipeline_handoff_proxy import proxy_pipeline_handoff
    return await proxy_pipeline_handoff(request)

app.include_router(task_logs.router)

from src.kernel.runtime_claim_hint import (
    V1_CLAIM_ROUTES as _V1_CLAIM_ROUTES,
    build_mgmt_runtime_claim_redirect as _build_runtime_claim_redirect,
)


def _runtime_claim_hint():
    async def _hint(request: Request):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=405,
                            content=_build_runtime_claim_redirect(request.url.path))
    return _hint


for _claim_path in _V1_CLAIM_ROUTES:
    app.add_api_route(_claim_path, _runtime_claim_hint(),
                      methods=["POST"], include_in_schema=False)
_RUNTIME_VIEW_OPS = {
    (str(m).upper(), r.path)
    for r in runtime_view_router.routes
    for m in (getattr(r, "methods", None) or set())
}
server_common.include_selected(app, runtime.router, methods={"GET"},
                               exclude_ops=_RUNTIME_VIEW_OPS)
app.include_router(runtime_view_router)

from src.domains.mgmt.routes import takeover as takeover_api
app.include_router(takeover_api.router)

from src.domains.insight.routes import dashboard, search, latency, health

app.include_router(dashboard.router)

app.include_router(search.router)

app.include_router(latency.router)

app.include_router(health.router)

from src.domains.mgmt.routes import knowledge

app.include_router(knowledge.router)

from src.domains.insight.routes import observability

app.include_router(observability.router)

from src.domains.context import routes as context_routes

app.include_router(context_routes.router)


from src.api.openapi import custom_openapi

app.openapi = lambda: custom_openapi(app, check_baseline=False)

server_common.init_process_db()

server_common.attach_internal_routes(app, "mgmt")

from src.kernel.gsb.router import init_gsb

init_gsb(app, "mgmt")

server_common.attach_internal_guard(app)

server_common.attach_health(app, service_name="server", readiness=True)

@app.get("/app/permissions/{tab}", include_in_schema=False)
@app.get("/en/app/permissions/{tab}", include_in_schema=False)
def _serve_permissions_shell(tab: str):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    page = os.path.join(os.path.dirname(__file__), "frontend", "shell", "index.html")
    if not os.path.isfile(page):
        raise HTTPException(status_code=404, detail="index.html not found")
    resp = FileResponse(page)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.get("/org-permissions", include_in_schema=False)
def _serve_org_permissions_shell():
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/app/permissions/org", status_code=307)


@app.get("/en/org-permissions", include_in_schema=False)
def _serve_org_permissions_shell_en():
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/en/app/permissions/org", status_code=307)


from src.api import authz_global
authz_global.install(app)
server_common.attach_frontend(app)

from src.api.middleware import install_request_middleware

from src.api.db_setup import init_database

from src.kernel.config import _load_accounts

from src.api.exception_handlers import install_exception_handlers

from src.api.health_endpoints import install_health_endpoints

from src.api.spa import install_spa_routes

def _check_and_sync_templates() -> bool:
    from src.api.main import _check_and_sync_templates as _check
    return _check()


im_engine = None

try:
    from src.domains.insight.observability.otel import instrument_fastapi
    instrument_fastapi(app, "grape-server-a")
except Exception as _e:
    log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")

install_request_middleware(app)


install_exception_handlers(app)

install_health_endpoints(app, service_name="server")

install_spa_routes(app)

server_common.assert_route_registry_unique(app)

if __name__ == "__main__":
    import uvicorn
    _port = int(os.environ.get("GRAPE_PORT", "38080"))
    uvicorn.run("src.api.grape_server:app", host="0.0.0.0", port=_port, workers=1,
                proxy_headers=False)
