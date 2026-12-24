"""Mgmt 进程（grape_server :38080）——用户面 API、身份认证、配置管理、IM WS、前端托管。

Issue #699 Phase 4 四进程拆分：本进程把 main.py 的「用户面」职责独立出来，
只注册 Mgmt 域路由 + 跨进程路由的用户面端点（issues/chat/events/runtime 只读），
只启动 Mgmt 进程定时任务（设计 §5.1 / §5.5 / §10）。
"""
from src.kernel.audit.decorators import audited

import asyncio, sys, os

from src.kernel.config import log

# Issue #455：主服务要求 Python >= 3.10。防御直接 `uvicorn src.api.grape_server:app` 的启动方式。
from src.api.version_check import ensure_python_version

ensure_python_version()
# 进程角色默认值（2026-11-16 实弹）：表归属守卫按角色判定 owner，缺角色会把本域 DDL
# 整批当「别家域」跳过（平台四表 / meta 因此不建，PAT 关系写不进）。入口写死默认值，
# 自定义启动方式未设 env 时也不会静默丢表。
os.environ.setdefault("GRAPE_PROCESS_ROLE", "mgmt")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from src.api import server_common, server_tasks
# Issue #2784：契约版本号单一来源——修复前本入口写死 2.2.2，与其它三个进程的
# 2.2.0 互相漂移（相对现网 2.2.0 还属跳版）。
from src.api.contract_versioning import CONTRACT_VERSION

bot_manager = None

def _startup_security_check(*, include_admin_password_policy: bool = True):
    """启动安全门禁（fail-closed），与 legacy main.py 同一实现。

    JWT 密钥校验无条件执行（生产判据命中必须由合法 jwt 池签发；开发/测试在判据未命中
    时允许 env/进程内随机兜底；security.json jwt 池配置非法时任何环境都拒绝启动）；
    其余检查（密钥轮换池、邮件、凭据加密、cookie、redirect_uri）保留生产门禁。
    """
    from src.kernel.config import log
    from src.kernel.security_config import (
        is_production, get_jwt_kid_current, get_jwt_secret_keys,
        dev_envelope_forbidden_reasons,
    )

    errors = []
    _prod_reasons = dev_envelope_forbidden_reasons()

    # 1. JWT 密钥校验——无条件执行
    #    配置了 security.json jwt 池但配置非法（kid_current 缺失/不在池、语法错、短 key）时
    #    优先输出明确的池配置错误；此时 validate_jwt_secret() 为 False 且签发 fail-closed。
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

    # 2. JWT 密钥轮换配置校验——生产判据（is_production 或 DB/主机判据）命中即要求
    if _prod_reasons:
        if not get_jwt_kid_current():
            errors.append("生产判据下必须配置 JWT 密钥轮换（security.json jwt.kid_current）")
        if not get_jwt_secret_keys():
            errors.append("生产判据下必须配置 JWT 密钥池（security.json jwt.secret_keys，格式 kid:secret,...）")

    # 4. 第三方凭据加密密钥校验（D10）——生产判据命中即校验（与 main.py 共用实现）。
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
        return  # 开发环境其余检查跳过

    # 3. 邮件服务配置校验（P2-1: 同时检查 email.json 配置）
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

    # 5. COOKIE_SECURE 校验（BUG-NEW-1: 生产环境必须启用 Secure cookie）
    if os.environ.get("COOKIE_SECURE", "false").lower() not in ("true", "1", "yes"):
        errors.append("生产环境必须设置 COOKIE_SECURE=true（refresh_token cookie 需要 Secure 标志）")

    # 6. OAuth redirect_uri 配置校验（需求 11：每个 provider 必须配置 redirect_uri）
    from src.domains.mgmt.auth.providers import get_provider, list_providers
    missing_redirect = [p for p in list_providers() if not (get_provider(p) or {}).get("redirect_uri")]
    if missing_redirect:
        errors.append(f"生产环境必须配置 redirect_uri，缺少: {', '.join(missing_redirect)}")

    # 7. 默认管理员口令校验（Issue #4224）：四进程/容器部署的 mgmt 入口是本文件，
    #    不能只在 legacy main.py 挂门禁——否则该拓扑下生产保留 admin123 也能启动。
    #    该项依赖 DB 中 admin_accounts/meta 行建立（含首次种子），不能在迁移前做；
    #    启动入口拆成「迁移前配置门禁」+「迁移后默认口令门禁」，避免配置门禁失败时
    #    迁移已经落库。
    if include_admin_password_policy:
        from src.api.db_setup import append_default_admin_password_error
        append_default_admin_password_error(errors)

    if errors:
        for e in errors:
            log.error(f"[SECURITY] {e}")
        raise SystemExit(f"生产环境安全门禁失败：{'; '.join(errors)}")

def _startup_admin_password_check():
    """迁移后 DB 依赖门禁：默认管理员口令仍生效时拒绝启动（fail-closed）。"""
    from src.kernel.config import log
    from src.api.db_setup import append_default_admin_password_error
    errors: list[str] = []
    append_default_admin_password_error(errors)
    if errors:
        for e in errors:
            log.error(f"[SECURITY] {e}")
        raise SystemExit(f"生产环境安全门禁失败：{'; '.join(errors)}")


async def _shield(awaitable, *, timeout: float | None = None, what: str = "") -> None:
    """关闭阶段等待协程/任务：取消与超时都算正常收尾，绝不让异常冒到 lifespan。

    `asyncio.CancelledError` 继承 `BaseException`，`except Exception` 接不住；只要有一处
    漏接，uvicorn 就会打印 "Application shutdown failed" 并以退出码 3 退出，systemd 随即
    重启 → 与尚未释放端口的旧进程抢端口，形成 crash loop（2026-11-15 实测）。
    """
    try:
        if timeout is None:
            await awaitable
        else:
            await asyncio.wait_for(awaitable, timeout=timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    except Exception as exc:  # noqa: BLE001 - 关闭失败只记录，不阻断
        log.debug(f"shutdown wait failed{(' for ' + what) if what else ''}: {exc}")


def _bootstrap_mgmt_database_and_gates():
    """启动库初始化与安全门禁（顺序由行为测试锁定）。

    迁移前配置门禁 fail-closed：失败时不得触发任何 init_database()/迁移写库；
    默认管理员口令检查依赖迁移后种子行，必须在 init_database() 之后执行。
    """
    _startup_security_check(include_admin_password_policy=False)

    from src.kernel.db_registry import assert_role_database, warn_domain_table_residency
    assert_role_database("mgmt")
    init_database()

    # auth 内嵌 mgmt：启动期建表/种子；失败必须阻断启动。
    from src.domains.authz import facade as _authz_facade
    _authz = _authz_facade.init()
    log.info(f"authz embedded ready: tables={_authz.get('tables')} schema={_authz.get('schema_version')}")
    try:
        from src.api.authz_plugin_gate import scan_installed_plugins
        _plugin_report = scan_installed_plugins()
        for _bad in _plugin_report.get("errors") or []:
            log.warning(f"authz plugin manifest invalid: {_bad}")
    except Exception as _plugin_exc:  # noqa: BLE001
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
    """A 进程 lifespan：仅启动 A 归属的定时任务（设计文档 §6 分配表）。

    与 main.py 的差异（拆分原则）：
    - 不启动 webhook/A2A 相关（B 职责——A 不加载 webhook 路由）；
    - 不启动 local_claimer / scheduler / health_refresh / local_probe /
      reap_stale / bot_token_health / sweep_tasks（C 或 B 职责）；
    - sweep_loop 拆分：A 不参与事件/任务回收（B/C 各自跑）；
    - table_maintenance 拆分：A 只清 task_messages，agent_tasks 部分归 C。
    """
    global im_engine
    global bot_manager
    from src.kernel.config import log

    # A13 复审：feature 级 profiling 标签（未设 GRAPE_PYROSCOPE_ENDPOINT 零开销 no-op）
    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-mgmt")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")

    # C3 复审：注册 kernel 安全轮换→mgmt audit 的审计桥（导入即注册）
    try:
        import src.domains.mgmt.auth.audit  # noqa: F401
    except Exception as _ae:
        log.warning(f"security audit bridge setup skipped: {_ae}")
    # A13：authz 专属指标预注册（Tempo/Pyroscope 由进程级配置启用）
    try:
        from src.domains.authz.observability import install as _install_authz_obs
        _install_authz_obs()
    except Exception as _oe:
        log.warning(f"authz observability setup skipped: {_oe}")
    # 迁移前配置门禁、角色库检查、init_database()、账号/沙箱与迁移后 DB 门禁按安全顺序执行。
    _bootstrap_mgmt_database_and_gates()

    # Issue #4368：凭据密钥环启动自检（非法 kid / 缺失历史 kid / 生产含 dev 告警）。
    # 仅提升可见性，不阻断启动；密钥环为空或生产仅 dev 时 _startup_security_check 已拦截。
    from src.domains.mgmt.auth.credential_crypto import startup_audit
    startup_audit()

    # GSB：注册本进程 + 起 30s 心跳（失败只告警，不影响 mgmt 启动）。
    # 注册走 HTTP，注册端慢或不可达时会把端口监听一起拖住；
    # 它不是对外服务的前置条件（进程内调用方拿到 gsb 实例即可），因此给 3s 预算，
    # 超时就把启动转到后台继续，等它自己完成/失败——端口先对外可用。
    _gsb = getattr(app.state, "gsb", None)
    if _gsb is not None:
        try:
            await asyncio.wait_for(_gsb.startup(), timeout=3.0)
        except asyncio.TimeoutError:
            log.warning("[GSB] startup 超过 3s，转后台继续注册（不阻塞端口监听）")
            asyncio.create_task(_gsb.startup())
        except Exception as _ge:
            log.warning(f"[GSB] startup failed: {_ge}")

    # Mgmt 进程定时任务（设计 §5.1）
    _mgmt_h = await server_tasks.start_mgmt_tasks(app)
    bot_manager = _mgmt_h.get("bot_manager")
    log.info("Grape Mgmt Server lifespan started")

    # D109（平台对象模型）：扫描导入 → 一次性凭据迁移/关系回填 → 标记 migrated。
    # A 进程是四进程模式的唯一 mgmt 入口，启动装配必须在这里；main.py 只管单进程模式，
    # 两处调用同一个 src/api/d109_startup.py。失败 fail-open：读路径回落文件+meta。
    try:
        from src.api.d109_startup import d109_platform_object_startup

        d109_platform_object_startup(log)
    except Exception as _d109_err:
        log.warning(f"D109 platform-object startup skipped (non-fatal, 回落旧存储): {_d109_err}")

    # 2026-11-12 结构修复：此处原本残留了一次 yield + 关闭段（合并时把 weekly 的
    # "先 yield 再起 IM" 段落拼了进来），导致后面的启动段（IM 引擎、engine probe、
    # 巡检/知识库/技能同步/反馈/清理/冷静期调度、D32 迁移、OpenAPI 契约落盘）
    # 全部在**关机**时才执行。改为：启动段全部前置 → 单次 yield → 统一关闭。
    # 对外基址未配置告警（与 main.py 同款）
    try:
        from src.domains.mgmt.user.db import get_server_base_url_warning
        _base_warn = get_server_base_url_warning()
        if _base_warn:
            log.warning(f"[CONFIG] {_base_warn}")
        else:
            log.info("[CONFIG] server_base_url configured OK")
    except Exception as _bw:
        log.warning(f"[CONFIG] server_base_url check failed: {_bw}")

    # ===== IM 引擎（§10.7：归 A——用户面聊天依赖 IM 消息处理）=====
    # A2（2026-11-10）：legacy BotManager（飞书 WS + bot lease sweep）已下线，
    # A 进程与单进程入口一致，改起新引擎（Supervisor + 渠道适配器）。
    im_engine = None
    try:
        from src.domains.runtime.im import engine_wiring

        # psutil CPU 基准预热
        try:
            import psutil as _ps_init
            _ps_init.cpu_percent(interval=None)
        except Exception as _e:
            log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")

        # 启动引擎健康探测线程（每 10 分钟，observability——A 职责）
        try:
            from src.domains.insight.observability.engine_probe import start_probe
            start_probe()
        except Exception as e:
            log.warning(f"Engine probe start failed: {e}")

        # A2A 链路巡检器（Phase 1 只读，与 main.py 同款；A 职责——路由已含 patrol.router，
        # 2026-11-03 补：路由与巡检循环在 #596 三进程拆分时双双遗漏，多进程入口 404/空表）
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

        # Issue #2261 B1：通知 outbox 消费者（跨进程投递——持有租约的安装由本实例投）。
        # engine 为 None 时也起：resolve_engine 多源解析兜底（消费者引擎为 None 跳过本轮）。
        # 接线收敛到 outbox.attach_outbox_consumer（QA #1314 S3：双入口不再各写 40 行）。
        _outbox_consumer = None
        try:
            from src.domains.runtime.im import outbox
            _outbox_consumer = outbox.attach_outbox_consumer(app, im_engine)
        except Exception as e:
            log.warning(f"IM outbox consumer start failed: {e}")
    except Exception as e:
        log.warning(f"IM WS startup failed: {e}")

    # ===== A 归属定时任务（设计文档 §6 分配表）=====


    # 知识库 OBS 同步：后台定时迁移老数据到 OBS（每小时）
    _knowledge_sync_task = None
    try:
        async def _knowledge_sync_wrapper():
            from src.domains.runtime.storage import get_storage
            if not get_storage():
                return  # OBS 未启用，不需要同步
            from src.domains.mgmt.knowledge import knowledge_sync_loop
            await knowledge_sync_loop()
        _knowledge_sync_task = asyncio.create_task(_knowledge_sync_wrapper())
        log.info("Knowledge sync loop started")
    except Exception as e:
        log.warning(f"Knowledge sync loop start failed: {e}")

    # 知识写入队列消费者（Issue #103）
    _knowledge_write_task = None
    try:
        from src.domains.mgmt.knowledge import knowledge_write_worker
        _knowledge_write_task = asyncio.create_task(knowledge_write_worker())
        log.info("Knowledge write worker started")
    except Exception as e:
        log.warning(f"Knowledge write worker start failed: {e}")

    # 官方技能 OBS 自动同步（30min）
    try:
        from src.domains.runtime.storage.skill_sync import start_skill_sync_scheduler
        start_skill_sync_scheduler()
    except Exception as e:
        log.warning(f"Skill sync scheduler start failed: {e}")

    # 反馈→Issue reconcile
    try:
        from src.api.feedback_issue_converter import start_feedback_reconcile_scheduler
        start_feedback_reconcile_scheduler()
    except Exception as e:
        log.warning(f"Feedback reconcile scheduler start failed: {e}")

    # 临时上传文件定时清理（每小时）
    try:
        from src.domains.runtime.storage.upload_cleanup import start_upload_cleanup_scheduler
        start_upload_cleanup_scheduler()
    except Exception as e:
        log.warning(f"Upload cleanup scheduler start failed: {e}")

    # D7: 冷静期定时任务（每天）
    try:
        from src.domains.mgmt.admin.cooldown import start_cooldown_scheduler
        start_cooldown_scheduler()
    except Exception as e:
        log.warning(f"Cooldown scheduler start failed: {e}")

    # 安全密钥轮换定时器（jwt/admin_jwt/llm_broker 通用；默认关闭，仅池已配置域自动轮换）
    try:
        from src.kernel.security_rotation import start_rotation_scheduler
        start_rotation_scheduler()
    except Exception as e:
        log.warning(f"Security key rotation scheduler start failed: {e}")

    # PR 订阅汇总后台维护线程：只做有界分批回填/刷脏，不在用户请求里拿写锁
    try:
        from src.domains.runtime.pr_subscription_summary import start_pr_summary_maintenance
        start_pr_summary_maintenance()
    except Exception as e:
        log.warning(f"PR summary maintenance start failed: {e}")

    # Issue #5374：对齐/对账调度由 server_tasks.start_mgmt_tasks 统一启动（A8/CS7-08），
    # 这里不再重复 start（非幂等，双份循环争抢同一分布式锁）。

    # 知识库归一化迁移（一次性，异步）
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

    # Issue #995：存量 VCS 存在性回填（启动后异步执行，不阻塞，幂等可重跑）
    try:
        from src.api.main import _start_vcs_exists_backfill_task
        app.state.vcs_exists_backfill_task = _start_vcs_exists_backfill_task()
        log.info("VCS existence backfill started (async)")
    except Exception as e:
        log.warning(f"VCS existence backfill start failed: {e}")

    # D32: user_accounts → grape_accounts 数据迁移（yield 前同步等待，幂等）
    try:
        from scripts.migrate_user_accounts_to_grape import run_migration
        await asyncio.to_thread(run_migration, False)
        log.info("D32 migration completed (sync, pre-yield)")
    except Exception as e:
        log.error(f"D32 migration failed: {e}", exc_info=e)
        app.state.d32_migration_failed = True

    # 主控机指标上报：每 15 秒采集本机 CPU/内存/磁盘/负载写入 DB（psutil——A）
    _server_metrics_task = None
    try:
        from src.api.main import _start_server_metrics_task
        _server_metrics_task = _start_server_metrics_task()
    except Exception as e:
        log.warning(f"Server metrics loop start failed: {e}")

    # 可观测性告警中心：种子规则 + 每 30s 求值（§6：_obs_alert_loop 归 A）
    # 三库独立（GRAPE_DOMAIN_LIB=1）时 obs_* 表在 insight 域库里，必须由 Insight 进程跑：
    # mgmt 用本域连接跑这些循环只会得到 1146（Table 'grape_stage_mgmt.obs_*' doesn't exist）。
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

    # 业务指标聚合（60s）——A
    _obs_rollup_task = None
    if _obs_owner_ok:
        try:
            from src.api.main import _start_obs_rollup_task
            _obs_rollup_task = _start_obs_rollup_task()
        except Exception as e:
            log.warning(f"Observability metric rollup start failed: {e}")

    # 设备资源采样（60s）——A
    _obs_sample_task = None
    if _obs_owner_ok:
        try:
            from src.api.main import _start_obs_sample_task
            _obs_sample_task = _start_obs_sample_task()
        except Exception as e:
            log.warning(f"Observability runtime sampler start failed: {e}")

    # 可观测性日志落库：主控 WARNING/ERROR → obs_log（OBS_LOG_DB=1 仅 A 落库）
    try:
        from src.domains.insight.observability import logs as _obs_logs_install
        _st = _obs_logs_install.install_master_logging()
        log.info(f"Observability log sink: {_st}")
    except Exception as e:
        log.warning(f"Observability log sink start failed: {e}")

    # 用户活跃状态追踪：每 30 秒批量更新 last_active_at——A
    _active_tracker_task = None
    try:
        from src.api.main import _start_active_user_tracker_task
        _active_tracker_task = _start_active_user_tracker_task()
    except Exception as e:
        log.warning(f"Active user tracker start failed: {e}")

    # table_maintenance（A 部分，§6.2 拆分）：只清 task_messages，
    # 锁 key 独立（与 C 侧 agent_tasks 清理的锁 key 互不影响，
    # A/C 可并行执行各自的清理）。
    try:
        from src.domains.runtime.engine.task_lock import run_with_distributed_lock

        async def _table_maintenance_messages_worker():
            import asyncio as _aio
            # Issue #5434：清理开关单点收敛在 cleanup_old_task_messages 内部，
            # 调度层不再重复判定/重复打日志。
            await _aio.sleep(600)  # 10 min after startup (avoid migration race)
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
                await asyncio.sleep(6 * 3600)  # every 6 hours

        asyncio.create_task(_table_maintenance_messages_worker(), name="table-maintenance-messages")
    except Exception as e:
        log.warning(f"Table maintenance (messages) scheduler start failed: {e}")

    # 模板自愈 + help.html + OpenAPI 契约落盘（A 职责：用户面产物）
    try:
        _templates_ok = _check_and_sync_templates()
        if _templates_ok:
            log.info("Templates: project-templates.json + examples/ verified OK")
        else:
            log.warning("Templates: auto-sync attempted but issues remain, check logs")
    except Exception as e:
        log.warning(f"Templates: startup check failed: {e}")

    # Issue #5179：受控生成物只在显式服务启动/构建时刷新，测试期（pytest 触发
    # lifespan）不得写回，否则 coding/qa worktree 的受跟踪文件会被改成 M。
    from src.kernel.help_page_gen import should_refresh_on_startup as _should_refresh_artifacts
    if _should_refresh_artifacts():
        try:
            from src.kernel.help_page_gen import generate as _generate_help_page
            _n_help = _generate_help_page()
            log.info(f"Help: help.html regenerated ({_n_help} sources)")
        except Exception as e:
            log.warning(f"Help: help.html generation failed (kept last generated file): {e}")

        try:
            # 2026-11-12 修：此处原用 custom_openapi(app)（仅本进程 265 条），会覆盖
            # server_tasks 里 build_contract() 写好的**四进程合并契约**（269 条，含
            # /api/tasks/*、/api/pipeline/handoff 等侧进程端点）——导致契约驱动的
            # `grape` CLI 丢掉 tasks 命令组 / a2a 之外的交办命令。
            # 统一走 build_contract：mgmt 身份下自动合并 event/worker/insight 的 spec。
            from src.api.openapi_merge import dump_contract
            dump_contract(app)
        except Exception as e:
            log.warning(f"OpenAPI: contract dump failed: {e}")
    else:
        log.info("Artifacts: skip help.html/openapi.json refresh in test environment")

    yield

    # ===== 优雅关闭 =====
    log.info("A process (server) stopping...")


    # Issue #2261 B1：先停 outbox 消费者（cancel+await），再停引擎——
    # 反过来会在消费者 await 途中拿到已 stop 的引擎（竞态：发给死渠道）。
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
    # knowledge_migrate：shutdown 时等待完成（不 cancel，迁移中断不如跑完）
    _migrate_task = getattr(app.state, "knowledge_migrate_task", None)
    if _migrate_task and not _migrate_task.done():
        await _shield(_migrate_task, timeout=10, what="knowledge_migrate")
    # 官方技能 OBS 同步 / 反馈 reconcile：优雅关闭
    await _shield(_stop_skill_sync(), what="skill sync scheduler")
    await _shield(_stop_feedback_reconcile(), what="feedback reconcile scheduler")
    # 安全密钥轮换定时器：停线程（幂等；未启动时无操作）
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
    # GSB 注销 + 定时任务收口（原先被误放在第一次 yield 之后，现归还 shutdown 段）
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


app = server_common.build_app(
    title="Grape Mgmt Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
)

# 管理域用户面路由（设计 §5.1 清单）
from src.api import authz_config
from src.domains.mgmt.routes import (
    auth, grape_auth, repos, agents, settings, skills, scenes, templates,
    feishu_onboard, feishu_card, devstage, devbox, feedback, autopilot, orgs, org_repos, org_dispatches, community,
    patrol, org_context_store, org_knowledge, org_audit, org_analysis, authz_admin,
    categories as categories_routes, engines, install, version_gate,
)
from src.domains.mgmt.routes.plugins import router as plugins_router  # Issue #1084: 插件市场货架
from src.domains.mgmt.routes.plugins_agent import router as plugins_agent_router  # Issue #1090: Agent 协商
from src.domains.mgmt.routes.plugin_exec import router as plugin_exec_router  # 插件执行
from src.domains.mgmt.routes.plugin_market import router as plugin_market_router  # Issue #1079: L0 门禁

app.include_router(authz_config.router)

app.include_router(grape_auth.router)

app.include_router(auth.router)

app.include_router(repos.router)

app.include_router(agents.router)

app.include_router(settings.router)

app.include_router(skills.router)

app.include_router(scenes.router)

app.include_router(plugins_router)  # Issue #1084: 插件市场——四进程拆分时遗漏，补挂

app.include_router(plugins_agent_router)  # Issue #1090: Agent 侧协商

app.include_router(plugin_exec_router)  # 插件命令执行

app.include_router(plugin_market_router)  # Issue #1079: 上传 L0 门禁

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
# 组织上下文 + 组织知识库（Issue #2150）
app.include_router(org_context_store.router)
app.include_router(org_knowledge.router)
app.include_router(org_audit.router)  # 组织审计只读查询（Issue #2260）
app.include_router(org_analysis.router)  # 组织仓库 AI 分析
app.include_router(community.router)

# 巡检（Issue: 4 进程拆分时漏挂，导致 /api/patrol/* 404 且契约丢失）
app.include_router(patrol.router)

# 版本更新闸门（只读，门限走 meta：改值即生效、不发版）
app.include_router(version_gate.router)

# IM 渠道路由（/api/im/*）——4 进程拆分时同样漏挂：唯一挂载点曾留在单进程 main.py，
# 四进程部署下整张 IM 渠道页 404（Issue #2261 移植时补挂；引擎/outbox 状态只属 A 进程）。
from src.domains.mgmt.routes import im as im_router

app.include_router(im_router.router)

# 引擎元数据只读路由（P0b B3/B6，arch-4p 缺口修复: 此前只挂单体 main.py，
# 四进程现网 /api/engines/meta 404 → 前端 _ENGINE_META 恒空态。E2E C05 步3 实证）
app.include_router(engines.router)

# Admin 管理后台（/api/admin/*）
from src.domains.mgmt.admin.routes import router as admin_router

app.include_router(admin_router)

# 沙箱管理后台（/admin/sandbox/*，含审计/告警查询）——与单体 main.py 同一 router。
# 必须在 install_spa_routes 之前注册：FastAPI 按注册顺序匹配，本文件末尾的
# /admin/{path:path} SPA 兜底会把这些端点吞成 admin.html 的 HTML 404（Issue #6618）。
from src.domains.mgmt.routes import sandbox_admin

app.include_router(sandbox_admin.router)

# [llm-broker 阶段 1 P4] 形态管理（/api/admin/llm-broker）——四进程只有 mgmt 挂载；
# 只挂单体 main.py 的教训见本文件 im/engines 两处注释（四进程下整块 404）。
from src.domains.mgmt.routes import llm_broker_admin as _llm_broker_admin

app.include_router(_llm_broker_admin.router)

# Issue-45 M3：Git 仓库统一接口（provider 白名单资源端点；prefix=/api/git-repo）
from src.api.git_repo_api import router as git_repo_router
from src.api.git_proxy import router as git_proxy_router

app.include_router(git_repo_router)
# P0-1：Git smart-HTTP 代理（tko_ Basic Auth → 服务端 bot PAT）。
# 四进程只有本进程挂载；此前只挂在单体 main.py，导致 3000 实测 404。
app.include_router(git_proxy_router)

# 运行域用户面路由（设计 §5.5 跨进程分配）
from src.domains.runtime.routes import events, chat, issues, pipeline, task_logs, runtime
# 运行视图端点（A 进程用户面视图）：runtime_view 与 runtime.py 同一实现源，
# 只重新注册视图 GET/PUT 端点，与 runtime.router 的全量挂载互斥（避免 405 歧义）。
from src.domains.runtime.routes.runtime_view import view_router as runtime_view_router

app.include_router(events.router)        # 事件查看/操作（GET 查看 + 用户面操作）

app.include_router(issues.router)        # Issue 生命周期/需求中心（GET/PUT + 用户面操作）

app.include_router(chat.router)          # 聊天对话、SSE 流式发送

app.include_router(pipeline.router)      # 仓库流水线展示

# Issue #4922 / #6438 / #6986：pipeline handoff 的权威实现是 event 进程的
# webhook.router；本进程只有 /api/pipeline 的 GET 展示路由。仅持 mgmt 基址的调用方
# 无法直达 event，这里按 nginx 同源路由把 POST 反代到 event 进程并回传上游状态码；
# 上游不可达时返回带 available_endpoint/retry_hint 的结构化 502，调用方可编程改道。
# event 进程挂载或网关 exact location 到位时，同一入口直接透传。
@app.post("/api/pipeline/handoff", include_in_schema=False)
@audited
async def _pipeline_handoff_mgmt_proxy(request: Request):
    from src.api.pipeline_handoff_proxy import proxy_pipeline_handoff
    return await proxy_pipeline_handoff(request)

app.include_router(task_logs.router)     # 任务日志查看 / SSE 流（TC-4.10）

# runtime 只读端点（runtime_view 语义：Mgmt 查看 install / machine-health / task-status）
# Issue #3757：view_router 已注册的 (method,path) 必须从本子集排除——两者是同一批
# handler 的两次注册，交集会让同一端点同时进 app.routes 两遍（Duplicate Operation ID
# 的一半来源就是这里的 15 条 GET 交集）。
_RUNTIME_VIEW_OPS = {
    (str(m).upper(), r.path)
    for r in runtime_view_router.routes
    for m in (getattr(r, "methods", None) or set())
}
server_common.include_selected(app, runtime.router, methods={"GET"},
                               exclude_ops=_RUNTIME_VIEW_OPS)
app.include_router(runtime_view_router)

# 接管会话（weekly-11）：任务接管是一等资源，路由在管理域，只有 mgmt 进程提供
from src.domains.mgmt.routes import takeover as takeover_api  # noqa: E402
app.include_router(takeover_api.router)

# 数据域用户面路由（设计 §5.1 清单；nginx 主路由到 Insight 进程，此处作直连/内部兜底）
from src.domains.insight.routes import dashboard, search, latency, health

app.include_router(dashboard.router)

app.include_router(search.router)

app.include_router(latency.router)

app.include_router(health.router)

# 知识库 CRUD
from src.domains.mgmt.routes import knowledge

app.include_router(knowledge.router)

# 可观测性面板（/api/obs/*）：Issue #3757 前只由文件末尾的「第二套注册」循环挂载，
# 合并注册清单时并入本清单，否则 observability 路由面整体 404。
from src.domains.insight.routes import observability

app.include_router(observability.router)

from src.domains.grape_context.routes import admin as grape_context_admin

app.include_router(grape_context_admin.router)

# Issue #3757：本文件的路由注册以以上单一清单为唯一事实源（append-only）。
# 禁止再追加第二套 app.include_router(...) 循环/清单——同一 router 挂两次会让
# 契约的 operationId 唯一性与 (method,path) 唯一性双双失守（FastAPI 只打
# UserWarning，schema 里后写覆盖前写）。启动自检见 assert_route_registry_unique 调用。

# ===== Issue-45: OpenAPI 定制渲染 =====
from src.api.openapi import custom_openapi

# Issue #2081 移植注记：cluster 模式下 Mgmt 进程天生不含 tasks 等他进程路由（四进程拆分），
# 基线完整性校验（exact-count pinning）只在门禁脚本（check-openapi-endpoints.py，权威全量渲染）
# 执行；进程内渲染跳过校验防误杀（weekly 单进程语义与 arch 四进程语义的差异适配）。
app.openapi = lambda: custom_openapi(app, check_baseline=False)

server_common.init_process_db()

# mgmt 是管理态服务：只挂 InternalAuthMiddleware（保护 /internal/gsb/*），
# 不挂载业务型 /internal/* 契约——其它域服务不得通过 HTTP 反向调用 mgmt。
server_common.attach_internal_routes(app, "mgmt")

# GSB 服务注册表端点（/internal/gsb/*）
from src.kernel.gsb.router import init_gsb

init_gsb(app, "mgmt")

# 未匹配的 /internal/* 返回 JSON 404（否则会落到下面的 SPA catch-all 变成 200+HTML）
server_common.attach_internal_guard(app)

server_common.attach_health(app, service_name="server", readiness=True)

# 组织权限页：必须注册在 attach_frontend 的 SPA catch-all 之前，
# 否则会被兜底成 index.html（实测踩过）。
@app.get("/app/permissions/{tab}", include_in_schema=False)
@app.get("/en/app/permissions/{tab}", include_in_schema=False)
def _serve_permissions_shell(tab: str):
    """权限页 path 路由：/app/permissions/<org|personal>（无 #）。"""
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
    """旧独立地址跳转到公共壳：/app/permissions/org。"""
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/app/permissions/org", status_code=307)


@app.get("/en/org-permissions", include_in_schema=False)
def _serve_org_permissions_shell_en():
    """英文旧地址跳转到公共壳：/en/app/permissions/org。"""
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/en/app/permissions/org", status_code=307)


# 全接口 PEP：注册表 + shadow/enforce（默认 off，不改变现有守卫）
from src.api import authz_global
authz_global.install(app)
server_common.attach_frontend(app)

# ===== 可观察性中间件 / 请求日志（与 main.py 同款，单一实现源）=====
# Issue #3757：以下 import 块是「第二套路由注册」整段移植进本文件时的残留。
# 与上方注册段重复的 import（sys/os/asyncio、ensure_python_version、FastAPI/Request、
# 各路由模块、admin_router、git_repo_router、runtime_view_router）已删除——正是这些
# 重复 import 让后来者能再写出第二套 include_router 循环，重复注册与重复 import 同源。
from fastapi.middleware.cors import CORSMiddleware

from src.domains.insight.observability import metrics_middleware, start_metrics_server, metrics_enabled

from src.api.middleware import install_request_middleware

from src.api.db_setup import init_database

from src.kernel.config import _load_accounts

from src.api.exception_handlers import install_exception_handlers

from src.api.health_endpoints import install_health_endpoints

from src.api.spa import install_spa_routes

def _check_and_sync_templates() -> bool:
    """模板自愈——复用 main.py 同名实现（单一实现源）。"""
    from src.api.main import _check_and_sync_templates as _check
    return _check()

# A 进程职责（Issue #596 P1 / 设计 docs/weekly-09/grape-three-process-split-design.md §4.1.1）：
# 1. 用户面路由（上方单一注册清单：mgmt + runtime 用户面视图 + insight 数据面
#    + observability + admin + git-repo）；
# 2. A 归属定时任务（server_tasks.start_mgmt_tasks，§6 分配表）；
# 3. IM WebSocket BotManager（飞书长连接，§10.7 归 A）；
# 4. 安全门禁、模板自愈、help.html、OpenAPI 契约落盘；
# 5. SPA / 静态文件服务（与原 main.py 一致）。
# 单进程兼容模式：`uvicorn src.api.main:app` 行为不变；多进程用本入口
# `uvicorn src.api.grape_server:app --host 0.0.0.0 --port 38080 --workers 1`。

im_engine = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===== Issue #3757：路由注册清单唯一性 =====
# 本文件的用户面路由以 526 行起的单一清单为唯一事实源（append-only）；唯一性由装配
# 末尾的 assert_route_registry_unique(app) 在启动期 fail-fast 校验。
# [P0b B3] engines.router 已在上方单一清单内（584 行），此处不再重复挂载。

metrics_middleware(app)

if metrics_enabled():
    start_metrics_server()

# OTel HTTP spans（2026-11-05 MR-1）：LGTM Traces 接入，A 进程入口
try:
    from src.domains.insight.observability.otel import instrument_fastapi
    instrument_fastapi(app, "grape-server-a")
except Exception as _e:
    log.debug(f"src/api/grape_server.py best-effort skipped: {_e}")

install_request_middleware(app)

# 注意：init_database() / _load_accounts() 已移入 lifespan（见该函数开头的说明）。
# 模块级执行会让任何 import 本模块的路径都触发全量迁移，运行期懒加载（im/notify）会把
# 事件循环整段卡死。uvicorn 启动会跑 lifespan，所以启动期语义不变。

install_exception_handlers(app)

# Issue #3757：以下两个装配函数与上方 attach_health / attach_frontend 是同一批端点的
# 两份实现（main.py 尾块移植残留）。幂等由装配函数自己保证——已注册的 (method,path)
# 不再重复挂载（health_endpoints._health_get / spa._spa_get），因此这里仍照原样调用，
# 只补装各自独有的端点（/api/ping、/faro/collect）。
install_health_endpoints(app, service_name="server")

install_spa_routes(app)

# ===== Issue #3757：契约唯一性启动自检（最后一步）=====
# 原「第二套注册」循环（30 个 router，与上方清单交集 28 个）已删除：它就是 456 个
# 重复 operationId 的来源。唯一性由以下 fail-fast 保证，而不是靠 FastAPI 的
# UserWarning（warning 不阻断启动，schema 里后写覆盖前写，CLI 命令映射静默串位）。
# 必须留在装配末尾：任何在其后注册的 /api/ 路由都逃过自检。
server_common.assert_route_registry_unique(app)

if __name__ == "__main__":
    import uvicorn
    _port = int(os.environ.get("GRAPE_PORT", "38080"))
    uvicorn.run("src.api.grape_server:app", host="0.0.0.0", port=_port, workers=1)
