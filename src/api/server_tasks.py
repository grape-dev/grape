"""按进程角色启动后台任务（四进程拆分）。

四个进程各跑本角色任务组：mgmt（用户循环/IM WS/知识技能/迁移）、event（sweep_events_loop、
bot_token_health）、worker（local_claimer/autopilot/health_refresh/local_probe/reap_stale/
sweep_tasks_loop 等）、insight（obs_*/server_metrics/install_master_logging/trace 等）。
单进程入口 ``src.api.main`` 同时跑四组（union）；四进程 server 只跑本角色组。
"""
import asyncio
import contextlib
import io
import os
from typing import TYPE_CHECKING

from src.kernel.host_identity import engine_host  # 引擎/设备身份（GRAPE_HOSTNAME 可覆盖）
from src.kernel.config import log

if TYPE_CHECKING:  # 仅类型标注；运行期在函数内 import，避免启动链变重
    from src.api.openapi_merge import ContractDumpResult


def _contract_dump_retry_attempts() -> int:
    """契约 dump 后台重试上限（Issue #4326，默认 3 次）。"""
    try:
        return max(1, int(os.environ.get("GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS") or 3))
    except (TypeError, ValueError):
        return 3


def _contract_dump_retry_delay_seconds() -> float:
    """契约 dump 重试间隔秒数（Issue #4326，默认 20s，给 peer 进程就绪/渲染超时留窗口）。"""
    try:
        return max(0.0, float(os.environ.get("GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS") or 20))
    except (TypeError, ValueError):
        return 20.0


async def dump_contract_with_retry(
    app, *, attempts: int | None = None, delay: float | None = None
) -> "ContractDumpResult | None":
    """落盘对外契约并在降级时有上限重试（Issue #4326）。

    背景：四进程下 peer（worker/event/insight）可能稍晚于 mgmt 就绪，或单次渲染超时；
    `dump_contract` 是 fail-open 的（降级也落盘并标 `x-contract-missing-groups`），
    但「一次失败 = 永久冻结」的根因是本进程内只有启动期一个调用点。这里补上有上限
    的后台重试：`complete=True`（合并结果过门禁且已落盘）立即结束，成功后
    `openapi_merge._DUMPED` 锁存，后续调用幂等短路。

    失败只降级、不抛出（契约落盘不得阻断启动）。
    """
    from src.api.openapi_merge import dump_contract

    attempts = attempts if attempts is not None else _contract_dump_retry_attempts()
    delay = delay if delay is not None else _contract_dump_retry_delay_seconds()
    attempts = max(1, int(attempts))
    result: "ContractDumpResult | None" = None
    for attempt in range(1, attempts + 1):
        try:
            result = await asyncio.to_thread(dump_contract, app)
        except Exception as e:
            log.warning(f"OpenAPI: contract dump failed (attempt {attempt}/{attempts}): {e}")
            result = None
        else:
            if result.complete:
                return result
            log.warning(
                "OpenAPI: contract dump degraded (attempt %d/%d): missing groups=%s "
                "paths=%s/%s — fail-open 落盘，继续重试",
                attempt, attempts, list(result.missing_groups),
                result.endpoint_count, result.baseline_endpoint_count,
            )
        if attempt < attempts and delay > 0:
            await asyncio.sleep(delay)
    log.warning(
        "OpenAPI: contract dump incomplete after %d attempt(s); "
        "/static/openapi.json 保留 fail-open 草稿（%s），下次启动再重试",
        attempts, "x-contract-missing-groups",
    )
    return result


class _StructuredScriptOutput(io.TextIOBase):
    """把脚本 ``print()`` 的 stdout 按行转成结构化日志。

    迁移脚本（scripts.migrate_user_accounts_to_grape）在 mgmt 启动时会往 stdout 打大量
    纯文本（[阶段 3] / [COLLISION] / [ORPHAN] ...）。Alloy 原样采集后 Loki 无法判定级别，
    Grafana 的 grape-mgmt 面板里就出现大片 level=unknown。这里按内容分流到 INFO/WARNING，
    保证每行都是 JSON 且带 level 字段。
    """

    _WARN_HINTS = ("COLLISION", "ORPHAN", "SCAN", "WARN", "失败", "异常", "撞号")
    # 同一类明细行每次迁移最多打 20 条，其余折叠成一条汇总，避免刷屏
    _MAX_PER_TAG = 20

    def __init__(self) -> None:
        self._buf = ""
        self._tag_counts: dict[str, int] = {}

    @staticmethod
    def _tag_of(message: str) -> str:
        bracket = message.lstrip()
        if bracket.startswith("[") and "]" in bracket:
            return bracket[: bracket.index("]") + 1]
        return message.lstrip()[:16]

    def write(self, chunk: str) -> int:  # type: ignore[override]
        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit(line)
        return len(chunk)

    def flush(self) -> None:  # type: ignore[override]
        if self._buf:
            self._emit(self._buf)
            self._buf = ""
        for tag, total in self._tag_counts.items():
            suppressed = total - self._MAX_PER_TAG
            if suppressed > 0:
                log.warning(f"{tag} 其余 {suppressed} 条同类明细已折叠（本次迁移共 {total} 条）")

    def _emit(self, line: str) -> None:
        line = line.rstrip()
        if not line.strip():
            return
        message = line.strip()
        tag = self._tag_of(message)
        self._tag_counts[tag] = self._tag_counts.get(tag, 0) + 1
        if self._tag_counts[tag] > self._MAX_PER_TAG:
            return
        if any(h in message for h in self._WARN_HINTS):
            log.warning(message)
        else:
            log.info(message)

__all__ = [
    "start_mgmt_tasks",
    "stop_mgmt_tasks",
    "start_event_tasks",
    "stop_event_tasks",
    "start_worker_tasks",
    "stop_worker_tasks",
    "start_insight_tasks",
    "stop_insight_tasks",
]


# ===========================================================================
# Mgmt 进程（grape_server :38080）
# ===========================================================================

async def start_mgmt_tasks(app) -> dict:
    """Mgmt 进程定时任务/后台循环（设计 §5.1）。返回关闭句柄字典。"""
    h = {}
    _start_http_5xx_report_task(h)

    # 对外基址未配置告警——OAuth 回调/安装命令依赖 server_base_url
    try:
        from src.domains.mgmt.user.db import get_server_base_url_warning
        _base_warn = get_server_base_url_warning()
        if _base_warn:
            log.warning(f"[CONFIG] {_base_warn}")
        else:
            log.info("[CONFIG] server_base_url configured OK")
    except Exception as _bw:
        log.warning(f"[CONFIG] server_base_url check failed: {_bw}")

    try:
        from src.domains.runtime.im.feishu_async import BotManager
        from src.domains.runtime.im.handler_async import process_chat_async
        from src.domains.runtime.im.vod_handler_async import process_vod_async

        # psutil CPU 基准预热：interval=None 模式需要先调一次建立基准
        try:
            import psutil as _ps_init
            _ps_init.cpu_percent(interval=None)
        except Exception:
            pass

        # 启动引擎健康探测线程（每 10 分钟对引擎发起 CLI 测试对话）
        try:
            from src.domains.insight.observability.engine_probe import start_probe
            start_probe()
        except Exception as e:
            log.warning(f"Engine probe start failed: {e}")

        # 模板自愈：启动时检查 project-templates.json + examples/ 是否存在
        try:
            from src.api import server_common
            _templates_ok = server_common.check_and_sync_templates()
            if _templates_ok:
                log.info("Templates: project-templates.json + examples/ verified OK")
            else:
                log.warning("Templates: auto-sync attempted but issues remain, check logs")
        except Exception as e:
            log.warning(f"Templates: startup check failed: {e}")

        # help.html 生成物：内容由 help/（usage + api）渲染。
        # 它是静态产物、不影响服务可用性，放后台跑——渲染耗时不该计入端口就绪时间。
        async def _regen_help_bg():
            try:
                from src.kernel.help_page_gen import generate as _generate_help_page
                _n_help = await asyncio.to_thread(_generate_help_page)
                log.info(f"Help: help.html regenerated ({_n_help} sources)")
            except Exception as e:
                log.warning(f"Help: help.html generation failed (kept last generated file): {e}")
        from src.kernel.help_page_gen import should_refresh_on_startup as _should_refresh_artifacts
        if _should_refresh_artifacts():
            asyncio.create_task(_regen_help_bg())
        else:
            # 测试期（TestClient(app) 触发 lifespan）不得写回受控生成物。
            log.info("Help: skip startup regeneration in test environment")

        # OpenAPI 契约落盘：help/api/openapi.json（规范副本）+ static/openapi.json
        # 4 进程拆分后由 mgmt 作为契约 owner 合并四进程 spec（tasks/patrol/pipeline-handoff
        # 迁到 worker/insight，不合并会让契约驱动的 `grape` CLI 丢掉整组命令）
        # 契约落盘同理：合并四进程 spec + 写 JSON 只是产出文件，不影响本进程对外服务。
        # 之前它在启动同步路径上，每次启动都让端口晚几秒可用。
        async def _dump_contract_bg():
            # fail-open 落盘 + 有上限后台重试（peer 稍晚就绪/单次超时时再刷新），
            # 不再「一次失败 = /static/openapi.json 永久冻结」。
            try:
                await dump_contract_with_retry(app)
            except Exception as e:  # 兜底：契约落盘不得影响启动
                log.warning(f"OpenAPI: contract dump retry loop failed: {e}")
        if _should_refresh_artifacts():
            asyncio.create_task(_dump_contract_bg())
        else:
            # 测试期不落盘契约，避免把受跟踪的 openapi.json 改成 M。
            log.info("OpenAPI: skip contract dump in test environment")

        # lease 模式：默认开启（方式 A），BOT_LEASE_DISABLED=true 退回旧模式
        from src.kernel.config import BOT_LEASE_DISABLED
        lease_store = None
        if not BOT_LEASE_DISABLED:
            from src.domains.runtime.im.bot_lease import BotLeaseStore, generate_instance_id
            instance_id = generate_instance_id()
            lease_store = BotLeaseStore(instance_id=instance_id)
            log.info(f"IM WS: lease enabled, instance_id={instance_id}")

        # weekly-11 起 legacy BotManager 已退役：引擎模式 on 时由 mgmt 侧 engine_wiring
        # 统一启动新引擎，本进程不再装配 legacy WS（否则每次启动刷 BotManager ImportError 告警）。
        try:
            from src.domains.runtime.im import engine_wiring as _ew
            _engine_on = (_ew.engine_mode() == "on")
        except Exception:
            _engine_on = False
        if _engine_on:
            log.info("IM WS: legacy BotManager retired (engine mode=on), skip")
            bot_manager = None
            raise _LegacyIMRetired()
        bot_manager = BotManager(max_concurrent_per_bot=10, lease_store=lease_store)
        await bot_manager.start()

        async def _on_message(ctx, parsed):
            if ctx.bot_type == "vod_bot":
                await process_vod_async(ctx, bot_manager.api, parsed)
            else:
                await process_chat_async(ctx, bot_manager.api, parsed)

        bot_manager.set_message_handler(_on_message)
        await bot_manager.load_from_db()

        hc = bot_manager.health_check()
        log.info(f"IM WS: {hc['total_bots']} bot(s), {hc['connected']} connected")
    except _LegacyIMRetired:
        bot_manager = None
    except Exception as e:
        log.warning(f"IM WS startup failed: {e}")
        bot_manager = None

    h["bot_manager"] = bot_manager

    # lease sweep 循环（问题 J：变量名 _lease_sweep_task 区分）
    _lease_sweep_task = None
    if bot_manager and bot_manager._lease_store:
        _lease_sweep_task = asyncio.create_task(bot_manager.lease_sweep_loop())
        log.info("Lease sweep loop started")
    h["lease_sweep_task"] = _lease_sweep_task

    # 知识库 OBS 同步：后台定时迁移老数据到 OBS（每小时一次）
    try:
        async def _knowledge_sync_wrapper():
            from src.domains.runtime.storage import get_storage
            if not get_storage():
                return  # OBS 未启用，不需要同步
            from src.domains.mgmt.knowledge import knowledge_sync_loop
            await knowledge_sync_loop()
        h["knowledge_sync_task"] = asyncio.create_task(_knowledge_sync_wrapper())
        log.info("Knowledge sync loop started")
    except Exception as e:
        log.warning(f"Knowledge sync loop start failed: {e}")

    # 知识写入队列消费者——后台兜底处理 pending 任务
    try:
        from src.domains.mgmt.knowledge import knowledge_write_worker
        h["knowledge_write_task"] = asyncio.create_task(knowledge_write_worker())
        log.info("Knowledge write worker started")
    except Exception as e:
        log.warning(f"Knowledge write worker start failed: {e}")

    # 官方技能 OBS 自动同步：定时扫描本地技能变更，上传 OBS（每 30 分钟）
    try:
        from src.domains.runtime.storage.skill_sync import start_skill_sync_scheduler
        start_skill_sync_scheduler()
    except Exception as e:
        log.warning(f"Skill sync scheduler start failed: {e}")

    # 需求巡查（patrol）：周期巡检活跃需求并补偿停滞任务（S53 复审收口：
    # 四进程拆分后由 Mgmt 进程持有；必须是 shutdown 可 cancel 的后台任务，否则
    # 进程退出后循环残留继续写库 → 用例成片假失败）
    _patrol_task = None
    try:
        from src.api.patrol import patrol_loop
        _patrol_task = asyncio.create_task(patrol_loop())
        log.info("Patrol loop started (Mgmt)")
    except Exception as e:
        log.warning(f"Patrol loop start failed: {e}")
    h["patrol_task"] = _patrol_task

    _audit_queue_task = None
    try:
        from src.api.audit_boot import audit_enabled

        if audit_enabled():
            from src.kernel.audit.config import QUEUE_DRAIN_INTERVAL_SECONDS as _audit_queue_interval

            async def _audit_queue_loop():
                from src.domains.mgmt.audit.bridge import drain_pending_queue

                while True:
                    try:
                        result = await asyncio.to_thread(drain_pending_queue)
                        if result.get("applied") or result.get("failed"):
                            log.info(f"audit queue drain: {result}")
                    except Exception as e:
                        log.warning(f"audit queue drain failed: {e}")
                    await asyncio.sleep(_audit_queue_interval)

            _audit_queue_task = asyncio.create_task(_audit_queue_loop())
            log.info("Audit queue drain loop started (Mgmt)")
    except Exception as e:
        log.warning(f"Audit queue drain loop start failed: {e}")
    h["audit_queue_task"] = _audit_queue_task

    # 组织需求跨仓下派汇总 sweeper（60s；仅 Mgmt 进程持有，避免多进程重复推进）
    _org_dispatch_sweep_task = None
    try:
        from src.domains.mgmt.org_dispatch import org_dispatch_sweep_loop
        _org_dispatch_sweep_task = asyncio.create_task(org_dispatch_sweep_loop())
        log.info("Org dispatch sweeper started (Mgmt)")
    except Exception as e:
        log.warning(f"Org dispatch sweeper start failed: {e}")
    h["org_dispatch_sweep_task"] = _org_dispatch_sweep_task

    # 组织下派子任务终态评论 outbox：与收口状态解耦，低延迟重试。
    _org_dispatch_comment_task = None
    try:
        from src.domains.mgmt.org_dispatch_outbox import org_dispatch_comment_loop
        _org_dispatch_comment_task = asyncio.create_task(org_dispatch_comment_loop())
        log.info("Org dispatch comment outbox started (Mgmt)")
    except Exception as e:
        log.warning(f"Org dispatch comment outbox start failed: {e}")
    h["org_dispatch_comment_task"] = _org_dispatch_comment_task

    # 反馈→Issue reconcile：Agent 自动反馈定时转官方技能仓库/所属仓库 Issue（weekly-08）
    try:
        from src.api.feedback_issue_converter import start_feedback_reconcile_scheduler
        start_feedback_reconcile_scheduler()
    except Exception as e:
        log.warning(f"Feedback reconcile scheduler start failed: {e}")

    # 临时上传文件定时清理：每小时清理超过 24 小时的孤儿文件（Issue-54）
    try:
        from src.domains.runtime.storage.upload_cleanup import start_upload_cleanup_scheduler
        start_upload_cleanup_scheduler()
    except Exception as e:
        log.warning(f"Upload cleanup scheduler start failed: {e}")

    # D7: 冷静期定时任务：每天执行一次，匿名化超 30 天的冷静期账号（需求 22）
    try:
        from src.domains.mgmt.admin.cooldown import start_cooldown_scheduler
        start_cooldown_scheduler()
    except Exception as e:
        log.warning(f"Cooldown scheduler start failed: {e}")

    # webhook 存量密钥对齐 + 拒绝台账对账（15min），存量 403 仓自愈。
    # A8/CS7-08：全进程唯一的登记点（main / grape_server 不再各自 start），stop 与之同组
    # 落在 `stop_mgmt_tasks`。
    try:
        from src.domains.mgmt.user.webhook_alignment import start_webhook_alignment_scheduler
        h["webhook_alignment_started"] = bool(start_webhook_alignment_scheduler())
    except Exception as e:
        log.warning(f"Webhook alignment scheduler start failed: {e}")
    try:
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        if disable_recognize_local_engine():
            log.info("Local direct engine recognition disabled (explicit flag or cluster/prod env/config)")
    except Exception as _le:
        log.warning(f"Local engine disable startup probe failed: {_le}")
    # 存量 webhook password 自动轮换（15min，按平台游标小批推进，无人工入口）
    try:
        from src.domains.mgmt.user.webhook_secret_rotation import start_webhook_rotation_scheduler
        h["webhook_rotation_started"] = bool(start_webhook_rotation_scheduler())
    except Exception as e:
        log.warning(f"Webhook rotation scheduler start failed: {e}")

    # 知识库 obs_key/file_path 归一化迁移（异步，不阻塞启动）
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

    
# D32: user_accounts → grape_accounts 数据迁移（: yield 前同步等待完成）
    try:
        from scripts.migrate_user_accounts_to_grape import run_migration

        def _run_d32_migration() -> None:
            # 迁移脚本的 print() 一律走结构化日志，避免 Loki 里出现 level=unknown 的裸文本
            with contextlib.redirect_stdout(_StructuredScriptOutput()):
                run_migration(False)

        await asyncio.to_thread(_run_d32_migration)
        log.info("D32 migration completed (sync, pre-yield)")
    except Exception as e:
        log.error(f"D32 migration failed: {e}", exc_info=e)
        app.state.d32_migration_failed = True

    # 用户活跃状态追踪：每 30 秒批量更新 last_active_at
    try:
        async def _active_user_tracker():
            from src.api.deps import get_pending_active
            from src.domains.mgmt.user import db as user_db
            _purge_i = 0
            while True:
                await asyncio.sleep(30)
                try:
                    uids = get_pending_active()
                    if uids:
                        await asyncio.to_thread(user_db.batch_update_last_active, list(uids))
                except Exception as e:
                    log.warning(f"Active user tracker flush failed: {e}")
                # Issue-45 M2：会话级临时 token TTL 兜底清理（每 5 分钟）
                try:
                    _purge_i += 1
                    if _purge_i >= 10:
                        _purge_i = 0
                        from src.kernel.auth_sdk.auth_token import purge_expired_session_tokens
                        await asyncio.to_thread(purge_expired_session_tokens)
                        from src.domains.runtime.event_store import (
                            purge_stale_comment_dispatch_guards,
                            purge_stale_event_guards,
                            purge_stale_pr_review_dedupe_guards,
                            purge_stale_pr_review_dedupe_keys,
                        )
                        await asyncio.to_thread(purge_stale_event_guards)
                        await asyncio.to_thread(purge_stale_comment_dispatch_guards)
                        await asyncio.to_thread(purge_stale_pr_review_dedupe_guards)
                        await asyncio.to_thread(purge_stale_pr_review_dedupe_keys)
                except Exception as e:
                    log.warning(f"Session token purge failed: {e}")

        h["active_tracker_task"] = asyncio.create_task(_active_user_tracker())
        log.info("Active user tracker started (30s flush)")
    except Exception as e:
        log.warning(f"Active user tracker start failed: {e}")

    # GSB 自检（仅 remote 模式）：周期性跨域读一次，验证总线可用，
    # 同时给 Grafana「模块间流动」面板提供稳定信号（否则业务侧尚未迁移时该面板恒空）。
    try:
        from src.kernel.gsb.selftest import gsb_selftest_loop, selftest_enabled

        if selftest_enabled():
            h["gsb_selftest_task"] = asyncio.create_task(gsb_selftest_loop())
    except Exception as e:
        log.warning(f"GSB selftest start failed: {e}")

    # 模板源周期对账（Worker pull，文档 §10.23）：只入队 scan job，由 Worker 执行并回执；
    # 控制面不直连平台 API、也不再读 WORKER_ONLY_MANAGEMENT（执行面固定 worker-only）。
    # 无在线 Worker 的 Provider 跳过入队（否则留下永不执行的 queued 行）。
    try:
        import os as _os_ts
        _ts_interval = int(_os_ts.environ.get("TEMPLATE_SOURCE_RECONCILE_INTERVAL_S", "900") or "900")
        if _ts_interval > 0:
            async def _template_source_reconcile_loop():
                await asyncio.sleep(max(30, min(300, _ts_interval // 3)))
                while True:
                    try:
                        from src.domains.mgmt.public import (
                            enqueue_sandbox_worker_job,
                            list_active_sandbox_worker_jobs,
                            sandbox_provider_ids_all,
                        )
                        from src.domains.runtime.engine.task_lock import run_with_distributed_lock
                        # Provider 台账归 mgmt：id 列表经公共原语取。
                        _pids = sandbox_provider_ids_all()
                        for _pid in _pids:
                            try:
                                async with run_with_distributed_lock(
                                        f"template_reconcile:{_pid}",
                                        ttl=max(120, _ts_interval * 2)) as _acq:
                                    if not _acq:
                                        continue
                                    if await asyncio.to_thread(
                                            list_active_sandbox_worker_jobs, _pid, "scan"):
                                        continue
                                    from src.domains.mgmt.admin.executor_precheck import (
                                        provider_executor_snapshots,
                                    )
                                    _snap = await asyncio.to_thread(
                                        provider_executor_snapshots, [_pid])
                                    _info = (_snap or {}).get(str(_pid)) or {}
                                    if int(_info.get("executor_count") or 0) <= 0:
                                        continue
                                    await asyncio.to_thread(
                                        enqueue_sandbox_worker_job, _pid, "scan",
                                        "system-template-reconcile")
                            except Exception as _pe:
                                log.warning(f"Template reconcile provider={_pid} failed: {_pe}")
                    except asyncio.CancelledError:
                        raise
                    except Exception as _te:
                        log.warning(f"Template reconcile loop failed: {_te}")
                    await asyncio.sleep(_ts_interval)
            h["template_source_reconcile_task"] = asyncio.create_task(_template_source_reconcile_loop())
            log.info(f"Template source reconcile enqueues scan jobs ({_ts_interval}s)")
        else:
            log.info("Template source reconcile disabled by env")
    except Exception as e:
        log.warning(f"Template source reconcile start failed: {e}")

    # Probe 沙箱周期清理（mgmt 内，无新服务）：默认 300s；无 running job 才清理。
    try:
        import os as _os_pc
        _pc_interval = int(_os_pc.environ.get("PROBE_SANDBOX_CLEANUP_INTERVAL_S", "300") or "300")
        if _pc_interval > 0:
            async def _probe_cleanup_loop():
                await asyncio.sleep(60)
                while True:
                    try:
                        from src.domains.mgmt.admin.global_workers_routes import _cleanup_stale_probe_sandboxes
                        from src.domains.mgmt.public import sandbox_provider_ids_all
                        # 同模板对账：Provider id 经 mgmt.public 原语取，不直查 mgmt 表。
                        _pids = sandbox_provider_ids_all()
                        from src.domains.runtime.engine.task_lock import run_with_distributed_lock
                        try:
                            from src.domains.runtime.public import admin_purge_terminal_sandboxes
                            _days = int(_os_pc.environ.get("SANDBOX_LEDGER_RETENTION_DAYS", "30") or "30")
                            _purged = await asyncio.to_thread(admin_purge_terminal_sandboxes, _days)
                            if _purged:
                                log.info(f"sandbox ledger retention: purged={_purged} days={_days}")
                        except Exception as _purge_e:
                            log.warning(f"sandbox ledger retention failed: {_purge_e}")
                        # worker job 台账保留期清理（评审 2）：与沙箱台账同一周期循环，
                        # 只删终态（succeeded/failed/cancelled）；默认 90 天，dry_run=False
                        # 才会真正删除（该函数默认 dry-run 只统计）。
                        try:
                            from src.domains.mgmt.public import (
                                purge_terminal_sandbox_worker_jobs,
                            )
                            _jdays = int(_os_pc.environ.get(
                                "WORKER_JOB_RETENTION_DAYS", "90") or "90")
                            _jres = await asyncio.to_thread(
                                purge_terminal_sandbox_worker_jobs, _jdays, False)
                            if (_jres or {}).get("deleted"):
                                log.info("worker job ledger retention: "
                                         f"purged={_jres.get('deleted')} days={_jdays}")
                        except Exception as _jpe:
                            log.warning(f"worker job ledger retention failed: {_jpe}")
                        for _pid in _pids:
                            try:
                                async with run_with_distributed_lock(
                                        f"probe_cleanup:{_pid}",
                                        ttl=max(120, _pc_interval * 2)) as _acq:
                                    if not _acq:
                                        continue
                                    await asyncio.to_thread(_cleanup_stale_probe_sandboxes, _pid)
                            except Exception as _pe:
                                log.warning(f"Probe cleanup provider={_pid} failed: {_pe}")
                    except asyncio.CancelledError:
                        raise
                    except Exception as _pce:
                        log.warning(f"Probe cleanup loop failed: {_pce}")
                    await asyncio.sleep(_pc_interval)
            h["probe_sandbox_cleanup_task"] = asyncio.create_task(_probe_cleanup_loop())
            log.info(f"Probe sandbox cleanup started ({_pc_interval}s)")
        else:
            log.info("Probe sandbox cleanup disabled by env")
    except Exception as e:
        log.warning(f"Probe sandbox cleanup start failed: {e}")

    # authz 判定流水留存：全接口 shadow 下每请求一行，按窗口回收避免无界增长（）
    try:
        # docs/issue-6922/spec.md requirement「不变量与拒绝路径」：mgmt 进程小时级回收，仅在配置窗口后生效；
        # 未配置 GRAPE_AUTHZ_DECISION_RETENTION_DAYS 时默认不回收（窗口 0，待业务定案）。
        DECISION_RETENTION_LOOP_SECONDS = 3600

        async def _authz_decision_retention_loop():
            while True:
                await asyncio.sleep(DECISION_RETENTION_LOOP_SECONDS)
                try:
                    from src.domains.authz import service as _authz_service
                    removed = await asyncio.to_thread(_authz_service.prune_decisions)
                    if removed:
                        log.info(f"[AUTHZ] decision log retention removed {removed} rows")
                except Exception as e:
                    log.warning(f"[AUTHZ] decision log retention failed: {e}")

        h["authz_decision_retention_task"] = asyncio.create_task(
            _authz_decision_retention_loop())
        log.info("Authz decision log retention loop started (1h)")
    except Exception as e:
        log.warning(f"Authz decision log retention start failed: {e}")

    try:
        async def _grape_context_loop():
            # Override: GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS.
            # <undecided: due-work latency requirement and idle scan cost measurement>
            try:
                interval = float(os.environ.get("GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS", "60") or 60)
            except ValueError:
                interval = 60.0
            while True:
                try:
                    from src.api.grape_context_wiring import get_service
                    service = get_service()
                    await asyncio.to_thread(service.due_scan)
                except Exception as exc:
                    log.warning(f"grape-context due scan failed: {exc}")
                await asyncio.sleep(max(1.0, interval))

        h["grape_context_task"] = asyncio.create_task(_grape_context_loop())
    except Exception as e:
        log.warning(f"grape-context scheduler start failed: {e}")

    return h


async def stop_mgmt_tasks(app, h: dict) -> None:
    """Mgmt 进程关闭：lease → IM WS → 知识写入 → 活跃追踪 → 迁移等待 → 定时线程。"""
    _gsb_selftest = h.get("gsb_selftest_task")
    if _gsb_selftest:
        _gsb_selftest.cancel()
        try:
            await _gsb_selftest
        except (asyncio.CancelledError, Exception):
            pass
    _grape_context_task = h.get("grape_context_task")
    if _grape_context_task:
        _grape_context_task.cancel()
        try:
            await asyncio.wait_for(_grape_context_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    # 问题 H：先 cancel lease_sweep_task（不再抢新锁）→ 再 stop bot_manager（停 bot + 释放 lease）
    _lease_sweep_task = h.get("lease_sweep_task")
    if _lease_sweep_task:
        _lease_sweep_task.cancel()
        try:
            await asyncio.wait_for(_lease_sweep_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    bot_manager = h.get("bot_manager")
    if bot_manager:
        await bot_manager.stop()

    _patrol_task = h.get("patrol_task")
    if _patrol_task:
        _patrol_task.cancel()
        try:
            await asyncio.wait_for(_patrol_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _audit_queue_task = h.get("audit_queue_task")
    if _audit_queue_task:
        _audit_queue_task.cancel()
        try:
            await asyncio.wait_for(_audit_queue_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _org_dispatch_sweep_task = h.get("org_dispatch_sweep_task")
    if _org_dispatch_sweep_task:
        _org_dispatch_sweep_task.cancel()
        try:
            await asyncio.wait_for(_org_dispatch_sweep_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _org_dispatch_comment_task = h.get("org_dispatch_comment_task")
    if _org_dispatch_comment_task:
        _org_dispatch_comment_task.cancel()
        try:
            await asyncio.wait_for(_org_dispatch_comment_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _template_reconcile_task = h.get("template_source_reconcile_task")
    if _template_reconcile_task:
        _template_reconcile_task.cancel()
        try:
            await asyncio.wait_for(_template_reconcile_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError) as _te:  # 收尾幂等：取消成功/超时即已停
            log.debug(f"template_source_reconcile cancelled on shutdown: {type(_te).__name__}")

    _probe_cleanup_task = h.get("probe_sandbox_cleanup_task")
    if _probe_cleanup_task:
        _probe_cleanup_task.cancel()
        try:
            await asyncio.wait_for(_probe_cleanup_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError) as _pce:  # 收尾幂等：取消成功/超时即已停
            log.debug(f"probe_sandbox_cleanup cancelled on shutdown: {type(_pce).__name__}")

    _active_tracker_task = h.get("active_tracker_task")
    if _active_tracker_task:
        _active_tracker_task.cancel()
        try:
            await asyncio.wait_for(_active_tracker_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _authz_retention_task = h.get("authz_decision_retention_task")
    if _authz_retention_task:
        _authz_retention_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            # rationale: 退出时等待 authz 决策保留任务收尾 5s，避免进程无限阻塞。
            await asyncio.wait_for(_authz_retention_task, timeout=5)

    _knowledge_write_task = h.get("knowledge_write_task")
    if _knowledge_write_task:
        _knowledge_write_task.cancel()
        try:
            await asyncio.wait_for(_knowledge_write_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    # knowledge_migrate：shutdown 时尝试等待完成（不 cancel，迁移中断不如跑完）
    _migrate_task = getattr(app.state, "knowledge_migrate_task", None)
    if _migrate_task and not _migrate_task.done():
        try:
            await asyncio.wait_for(_migrate_task, timeout=10)
        except asyncio.TimeoutError:
            log.warning("knowledge_migrate shutdown wait timeout, task continues in background")
        except Exception:
            pass

    # 官方技能 OBS 同步：优雅关闭定时任务
    try:
        from src.domains.runtime.storage.skill_sync import stop_skill_sync_scheduler
        await stop_skill_sync_scheduler()
    except Exception:
        pass
    # 反馈→Issue reconcile：优雅关闭定时任务（weekly-08）
    try:
        from src.api.feedback_issue_converter import stop_feedback_reconcile_scheduler
        await stop_feedback_reconcile_scheduler()
    except Exception:
        pass
    # R31 / CS7-08：场景同步与 webhook 对齐调度随对应 worker 同组关闭。
    # stop 只在这里登记一次，避免 start/stop 分属不同进程组导致的生命周期错位与重复取消。
    try:
        from src.domains.mgmt.user.webhook_alignment import (
            stop_webhook_alignment_scheduler,
        )
        await stop_webhook_alignment_scheduler()
    except Exception as _ws:
        log.warning(f"Webhook alignment scheduler stop failed: {_ws}")
    try:
        from src.domains.mgmt.user.webhook_secret_rotation import (
            stop_webhook_rotation_scheduler,
        )
        await stop_webhook_rotation_scheduler()
    except Exception as _rs:
        log.warning(f"Webhook rotation scheduler stop failed: {_rs}")

    _h5 = h.get("http_5xx_report_task")
    if _h5:
        _h5.cancel()
        try:
            await asyncio.wait_for(_h5, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass


# ===========================================================================
# Event 进程（grape_event_server :38081）
# ===========================================================================

class _LegacyIMRetired(Exception):
    """legacy IM 装配已退役（引擎模式 on），非错误。"""


def _start_http_5xx_report_task(h: dict) -> None:
    """Issue #6809：把本进程的 5xx 计数与 db_lock 长持有采样周期上报到 insight 事故窗口表。

    每个进程（mgmt / worker / event）只上报**自身**计数：三库拓扑下 insight 的告警轮
    只在 insight 域进程里跑，其它进程若不上报，窗口桶就只剩单进程的 5xx，去重键
    「首个命中上游」随之退化，持锁长持有也完全不入库。

    本循环只做「采样本进程计数器 → 落已闭合桶」，不读台账、不触发告警；同时把
    ``db_lock`` 看门狗采样接到 ``metric_rollup`` 的窗口累加器（注册幂等），使持锁
    采样与本循环同一次 flush 落库。
    """
    try:
        from src.domains.insight.observability import metric_rollup as _mr
        from src.kernel import db_lock_metrics as _dlm

        _dlm.register_sample_sink(_mr.record_lock_hold_sample)

        async def _http_5xx_report_loop():
            while True:
                try:
                    await asyncio.to_thread(_mr.sample_and_flush_http_5xx)
                except Exception as e:
                    log.warning(f"http 5xx report failed: {e}")
                await asyncio.sleep(30)

        h["http_5xx_report_task"] = asyncio.create_task(_http_5xx_report_loop())
        log.info("http 5xx reporter started (30s)")
    except Exception as e:
        log.warning(f"http 5xx reporter start failed: {e}")


async def start_event_tasks(app, include_sweep_events: bool = True,
                            include_lease_sweep: bool = True) -> dict:
    """Event 进程定时任务（设计 §5.2）。返回关闭句柄字典。

    单进程并集模式（main.py）传 include_sweep_events=False：僵尸事件回收由
    单进程的合并 sweep_loop 负责。takeover 租约 sweeper（Issue #4361）是独立
    60s 循环，两种拓扑都由本函数启动（main 与 Event 进程各一份、跨副本单飞）。
    """
    h = {}
    _start_http_5xx_report_task(h)
    if include_sweep_events:
        try:
            from src.domains.runtime.engine.cleanup import sweep_events_loop
            h["sweep_events_task"] = asyncio.create_task(sweep_events_loop())
            log.info("Event sweeper loop started (15min)")
        except Exception as e:
            log.warning(f"Event sweeper loop start failed: {e}")

    # takeover 租约过期回收 → 事件回落 queued → 重派当前节点。
    if include_lease_sweep:
        try:
            from src.domains.runtime.engine.sweep_takeover_lease import (
                takeover_lease_sweep_loop,
            )
            h["takeover_lease_sweep_task"] = asyncio.create_task(
                takeover_lease_sweep_loop())
            log.info("Takeover lease sweeper loop started (60s)")
        except Exception as e:
            log.warning(f"Takeover lease sweeper loop start failed: {e}")

    # /P3：webhook 事件持久收件箱消费 worker（先入队、再消费、可重放）
    try:
        from src.domains.runtime.webhook_inbox import webhook_inbox_loop, ensure_webhook_inbox_table
        # 表归 Event 进程（runtime 库）独占：共享台账是 mgmt 的跨库视图，迁移不会在
        # 本域执行 → 起 worker 前先 IF NOT EXISTS 自建（幂等，缺失时否则入队 1146 → 全量 500）
        ensure_webhook_inbox_table()
        h["webhook_inbox_task"] = asyncio.create_task(webhook_inbox_loop())
        log.info("Webhook inbox worker started (1s poll)")
    except Exception as e:
        log.warning(f"Webhook inbox worker start failed: {e}")

    # 全局 bot token 健康探活——每 5 分钟探活，集群下分布式锁保证单实例执行
    try:
        from src.domains.runtime.engine.bot_token_health import start_bot_token_health
        start_bot_token_health()
    except Exception as e:
        log.warning(f"Bot token health check start failed: {e}")

    try:
        from src.domains.runtime.migrations.chat_conv_index_health import (
            start_chat_conv_index_health,
        )
        h["chat_conv_index_health_task"] = start_chat_conv_index_health()
    except Exception as e:
        log.warning(f"chat_conversations index health check start failed: {e}")
    return h


async def stop_event_tasks(app, h: dict) -> None:
    """Event 进程关闭。"""
    _lt = h.get("takeover_lease_sweep_task")
    if _lt:
        _lt.cancel()
        try:
            await asyncio.wait_for(_lt, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    _t = h.get("sweep_events_task")
    if _t:
        _t.cancel()
        try:
            await asyncio.wait_for(_t, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    _wi = h.get("webhook_inbox_task")
    if _wi:
        _wi.cancel()
        try:
            await asyncio.wait_for(_wi, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError) as _e:
            # 复审：取消/超时不静默（静默 except ratchet）
            log.debug(f"webhook inbox worker shutdown: {type(_e).__name__}")
    _h5 = h.get("http_5xx_report_task")
    if _h5:
        _h5.cancel()
        try:
            await asyncio.wait_for(_h5, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    _ci = h.get("chat_conv_index_health_task")
    if _ci:
        _ci.cancel()
        try:
            await asyncio.wait_for(_ci, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError) as _e:
            log.debug(f"chat conv index health shutdown: {type(_e).__name__}")


# ===========================================================================
# Worker 进程（grape_worker_server :38082）
# ===========================================================================

def probe_local_runtimes_once() -> int:
    """本机引擎探测一轮（10 分钟循环的执行体，供单测直接调用）。

    Issue #4807：「发现 → 探测 → 扫描技能 → 完整快照落库」与手动刷新端点
    （``mgmt/routes/settings.py::refresh_agent_runtimes``）共用
    ``mgmt.user.local_runtimes.probe_and_persist_local_runtimes``，两处不再各写一份
    口径（此前分叉导致已卸载引擎的 installed 不回落 0、本机直连卡片该隐藏却不隐藏）。

    Returns:
        本轮探测到的**已安装**引擎数（日志口径；落库的是完整快照）。
    """
    from src.domains.mgmt.user.local_runtimes import probe_and_persist_local_runtimes

    return len(probe_and_persist_local_runtimes()["installed"])


async def start_worker_tasks(app, include_sweep_tasks: bool = True,
                             include_table_maintenance: bool = True) -> dict:
    """Worker 进程定时任务（设计 §5.3）。返回关闭句柄字典。

    单进程并集模式（main.py）传 include_sweep_tasks=False / include_table_maintenance=False：
    悬空任务回收与表维护由单进程的合并 sweep_loop / 组合表维护负责。
    """
    h = {}
    _start_http_5xx_report_task(h)

    # 本机 direct 引擎一等认领器（local-claimer-first-class-broadcast-design.md）：
    # 让本机引擎与远端 worker 同级参与广播认领（同一条 claim_by_tag 检查链）。
    # GRAPE_LOCAL_CLAIMER=0 可关闭（回退为纯远端认领）。
    try:
        from src.domains.runtime.engine.local_claimer import start_local_claimer
        start_local_claimer()
    except Exception as e:
        log.warning(f"Local claimer start failed: {e}")

    # Autopilot 定时调度器：每分钟扫描到期任务，创建 Issue 触发流水线
    # （start_scheduler 幂等，统一在本组启动）
    try:
        from src.domains.runtime.engine.scheduler import start_scheduler
        start_scheduler()
    except Exception as e:
        log.warning(f"Autopilot scheduler start failed: {e}")

    # 引擎健康度定时刷新——每 5 分钟对所有引擎 force_refresh
    try:
        from src.domains.runtime.engine.health_scorer import start_health_refresh_scheduler
        start_health_refresh_scheduler()
    except Exception as e:
        log.warning(f"Health refresh scheduler start failed: {e}")

    # 本机直连引擎周期重探（方案 C，local-direct-health-probe-design.md）：每 10 分钟探测
    try:
        async def _local_probe_loop():
            while True:
                try:
                    n = await asyncio.to_thread(probe_local_runtimes_once)
                    log.info(f"Local probe loop: refreshed {n} local engine(s)")
                except Exception as e:
                    log.warning(f"Local probe failed: {e}")
                await asyncio.sleep(600)

        h["probe_task"] = asyncio.create_task(_local_probe_loop())
        log.info("Local probe loop started (10min)")
    except Exception as e:
        log.warning(f"Local probe loop start failed: {e}")

    # 流水线推进确定性兜底（runtime 域职责，5min）：任务 completed 但
    # issue.stage 未前进 → 按场景 next/handoff 幂等推进。Worker 进程 = runtime 域，
    # 直接读本域库；Mgmt 只保留手动契约口（POST /api/patrol/pipeline-advance），
    # 不在 Mgmt 的 patrol 循环里执行 runtime 逻辑（四进程职责严格归位）。
    try:
        async def _pipeline_advance_loop():
            from src.domains.runtime.public import (
                reconcile_pipeline_progress,
            )
            await asyncio.sleep(30)
            while True:
                try:
                    stats = await asyncio.to_thread(reconcile_pipeline_progress)
                    try:
                        from src.domains.insight.public import obs_loop_beat
                        obs_loop_beat("pipeline_advance")
                    except Exception as _loop_e:
                        log.debug(f"pipeline_advance loop beat failed: {_loop_e}")
                    if stats.get("advanced") or stats.get("errored"):
                        log.info(f"Pipeline advance loop: advanced={stats['advanced']} "
                                 f"scanned={stats.get('scanned', 0)} "
                                 f"errored={stats.get('errored', 0)}")
                except Exception as e:
                    try:
                        from src.domains.insight.public import obs_loop_fail
                        obs_loop_fail("pipeline_advance", e)
                    except Exception as _loop_e:
                        log.debug(f"pipeline_advance loop fail record failed: {_loop_e}")
                    log.warning(f"Pipeline advance loop failed: {e}")
                await asyncio.sleep(300)

        h["pipeline_advance_task"] = asyncio.create_task(_pipeline_advance_loop())
        log.info("Pipeline advance loop started (5min)")
    except Exception as e:
        log.warning(f"Pipeline advance loop start failed: {e}")

    # 远端 runtime 僵尸清理（每 60 秒）：AI DevSpace 被删后 runtime 行残留 status=online
    try:
        def _reap_stale_runtimes_sync():
            from src.domains.runtime.engine.service import reap_stale_runtimes
            return reap_stale_runtimes()

        # 扫描周期取 kernel 侧单一口径（chat_queue_metrics.STALE_SCAN_INTERVAL_S），
        # 指标覆盖窗口用它推导：改这里而不改常量 → 用例红（见 复审条件 1）。
        from src.kernel.chat_queue_metrics import STALE_SCAN_INTERVAL_S

        async def _reap_stale_loop():
            while True:
                await asyncio.sleep(STALE_SCAN_INTERVAL_S)
                try:
                    result = await asyncio.to_thread(_reap_stale_runtimes_sync)
                    if result.get("reaped"):
                        log.info(f"Reap loop: {result}")
                except Exception as e:
                    log.warning(f"Reap stale runtimes failed: {e}")

        h["reap_task"] = asyncio.create_task(_reap_stale_loop())
        log.info(f"Reap stale runtimes loop started ({STALE_SCAN_INTERVAL_S}s)")
    except Exception as e:
        log.warning(f"Reap stale runtimes loop start failed: {e}")

    # 悬空 agent_tasks 回收（15min）——四进程模式独立 loop
    if include_sweep_tasks:
        try:
            from src.domains.runtime.engine.cleanup import sweep_tasks_loop
            h["sweep_tasks_task"] = asyncio.create_task(sweep_tasks_loop())
            log.info("Task sweeper loop started (15min)")
        except Exception as e:
            log.warning(f"Task sweeper loop start failed: {e}")

    # 表维护 agent_tasks 部分（6h，锁 table_maintenance_tasks）——四进程模式独立 loop
    if include_table_maintenance:
        try:
            from src.domains.runtime.engine.table_maintenance import table_maintenance_tasks_loop
            h["table_maintenance_task"] = asyncio.create_task(table_maintenance_tasks_loop())
            log.info("Table maintenance (agent_tasks) loop started (6h)")
        except Exception as e:
            log.warning(f"Table maintenance (agent_tasks) loop start failed: {e}")

    return h


async def stop_worker_tasks(app, h: dict) -> None:
    """Worker 进程关闭。"""
    for _k in ("probe_task", "pipeline_advance_task", "reap_task",
               "sweep_tasks_task", "table_maintenance_task", "http_5xx_report_task"):
        _t = h.get(_k)
        if _t:
            _t.cancel()
            try:
                await asyncio.wait_for(_t, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
    # 健康度定时刷新线程优雅关闭
    try:
        from src.domains.runtime.engine.health_scorer import stop_health_refresh_scheduler
        stop_health_refresh_scheduler()
    except Exception:
        pass
    # 停止 Autopilot 调度器
    try:
        from src.domains.runtime.engine.scheduler import stop_scheduler
        await stop_scheduler()
    except Exception:
        pass
    # 终止运行中的 agent 子进程（opencode），使 executor 线程尽快结束；否则
    # uvicorn 优雅停机等待超时会被 systemd SIGKILL（即 grape-main 超时重启的根因）。
    try:
        from src.domains.runtime.engine.executor import terminate_active_agents
        terminate_active_agents(grace_seconds=5)
    except Exception as e:
        log.warning(f"terminate_active_agents failed: {e}")


# ===========================================================================
# Insight 进程（grape_insight_server :38083）
# ===========================================================================

async def start_insight_tasks(app, include_table_maintenance: bool = True) -> dict:
    """Insight 进程定时任务（设计 §5.4）。返回关闭句柄字典。

    单进程并集模式（main.py）传 include_table_maintenance=False：task_messages 清理
    由单进程的组合表维护负责。
    """
    h = {}

    # 主控机指标上报：每 15 秒采集本机 CPU/内存/磁盘/负载写入 DB
    try:
        async def _server_metrics_loop():
            import socket as _sock, hashlib as _hl
            from datetime import datetime, timezone
            _hostname = engine_host() or "unknown-server"
            _local_ip = "127.0.0.1"
            try:
                _s = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
                _s.connect(("8.8.8.8", 80))
                _local_ip = _s.getsockname()[0]
                _s.close()
            except Exception:
                pass
            try:
                # P3-5f-3：runtime_credentials 归 runtime 域，走任意拓扑原语
                # （自有 DSN 优先、单库回落进程库）。**同步直连、不入意图队列**——
                # 这是启动注册 + 15s 心跳，落成意图会每天写几千条日志；循环本身就是重试机制。
                from src.domains.runtime import public as _rt_public_dev
                _token_hash = _hl.sha256(_hostname.encode()).hexdigest()
                _dev = _rt_public_dev.register_device_credential_any(
                    _hostname, _token_hash, _local_ip)
                if _dev.get("action") == "inserted":
                    log.info(f"Server metrics: registered {_hostname}")
            except Exception as e:
                log.warning(f"Server metrics: register failed: {e}")
            while True:
                try:
                    _cpu = _mem = _disk = _tmp = 0.0
                    _load = ""
                    try:
                        import psutil as _ps
                        _cpu = _ps.cpu_percent(interval=None)
                        try:
                            with open("/proc/meminfo") as _mf:
                                _mi = {}
                                for _line in _mf:
                                    _p = _line.split(":")
                                    if len(_p) == 2:
                                        _mi[_p[0]] = int(_p[1].strip().split()[0]) * 1024
                            _total = _mi["MemTotal"]
                            _used = _total - _mi.get("MemFree", 0) - _mi.get("Buffers", 0) - _mi.get("Cached", 0)
                            _mem = round(_used / _total * 100, 1) if _total > 0 else _ps.virtual_memory().percent
                        except Exception:
                            _mem = _ps.virtual_memory().percent
                        _disk = _ps.disk_usage("/").percent
                        try:
                            _tmp = _ps.disk_usage("/tmp").percent
                        except Exception:
                            _tmp = 0.0
                        _load = ",".join(f"{x:.2f}" for x in _ps.getloadavg())
                        _bw_mbps = 0.0
                        _bw_pct = 0.0
                        try:
                            import time as _bt
                            _rx = _tx = 0
                            with open("/proc/net/dev") as _bf:
                                for _bl in _bf:
                                    if ":" not in _bl:
                                        continue
                                    _bn, _br = _bl.split(":", 1)
                                    _bn = _bn.strip()
                                    if _bn == "lo":
                                        continue
                                    _bf2 = _br.split()
                                    if len(_bf2) >= 9:
                                        _rx += int(_bf2[0])
                                        _tx += int(_bf2[8])
                            _bw_now = _bt.time()
                            _bw_prev = getattr(_server_metrics_loop, "_bw_prev", None)
                            if _bw_prev:
                                _bpts, _bpbytes = _bw_prev
                                _bdt = _bw_now - _bpts
                                _bdb = (_rx + _tx) - _bpbytes
                                if _bdt > 0 and _bdb >= 0:
                                    _bw_mbps = round(_bdb * 8 / _bdt / 1e6, 1)
                                    _bw_thr = float(os.environ.get("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "10"))
                                    if _bw_thr > 0:
                                        _bw_pct = round(min(_bw_mbps / _bw_thr * 100, 100.0), 1)
                            _server_metrics_loop._bw_prev = (_bw_now, _rx + _tx)
                        except Exception:
                            pass
                    except Exception:
                        pass
                    _now = datetime.now(timezone.utc).isoformat()
                    from src.domains.runtime import public as _rt_public_met
                    # 同步直连：15s 心跳落成意图会淹没日志，循环即重试机制
                    _rt_public_met.touch_device_credential_any(
                        _hostname, _now, _local_ip, _cpu, _mem, _disk, _tmp,
                        _bw_pct, _bw_mbps, _load)
                except Exception as e:
                    log.warning(f"Server metrics: upload failed: {e}")
                # 进程内存 gauge 15s 刷新（无 scrape 时也保持采样节奏，
                # 与 on_metrics_scrape 拉取时采样互补）
                try:
                    from src.domains.insight.observability import collect_process_memory
                    await asyncio.to_thread(collect_process_memory)
                except Exception as e:
                    log.debug(f"process memory sample failed: {e}")
                await asyncio.sleep(15)
        h["server_metrics_task"] = asyncio.create_task(_server_metrics_loop())
        log.info("Server metrics loop started (15s)")
    except Exception as e:
        log.warning(f"Server metrics loop start failed: {e}")

    # 可观测性告警中心：种子规则 + 每 30s 求值（设计文档 §9.2），SLO 独立周期（默认 300s）
    try:
        from src.domains.insight.observability import alerts as _obs_alerts
        from src.domains.insight.observability import slo as _obs_slo
        from src.domains.insight.observability import loops as _obs_loops

        _obs_seeded = _obs_alerts.seed_rules()
        _obs_slo_seeded = _obs_slo.seed_defaults()      # P2-1：三条默认 SLO（幂等）

        async def _obs_alert_loop():
            _tick = 0
            _slo_next = 0.0
            _loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(30)
                _tick += 1
                try:
                    _r = await asyncio.to_thread(_obs_alerts.evaluate_rules)
                    if _r.get("fired") or _r.get("resolved"):
                        log.info(f"Observability alerts: "
                                 f"{ {k: v for k, v in _r.items() if k != 'new_events'} }")
                    _new = _r.get("new_events") or []
                    if _new:
                        _n = await _obs_alerts.notify_fired_events(_new)
                        log.info(f"Observability alert notifications: {_n}")
                    _a = await _obs_alerts.flush_aggregates()
                    if _a.get("summaries"):
                        log.info(f"Observability alert aggregates: {_a}")
                    if _tick % 10 == 0:
                        try:
                            from src.domains.runtime import public as _rt_public
                            await asyncio.to_thread(_rt_public.mark_silent_devices)
                        except Exception as e:
                            _obs_loops.fail("obs_alert", e)
                            log.warning(f"Observability device lifecycle migrate failed: {e}")
                    if _tick % 120 == 0:
                        _n2 = await asyncio.to_thread(_obs_alerts.cleanup_events)
                        if _n2:
                            log.info(f"Observability alert events cleaned: {_n2} rows")
                        # 收口"不可能仍在触发"的 firing 事件（孤儿设备 / 长时间没再评估）
                        _sw = await asyncio.to_thread(_obs_alerts.resolve_stale_events)
                        if _sw.get("total"):
                            log.info(f"Observability alerts stale sweep: {_sw}")
                        _obs_loops.beat("obs_alert_retention")
                    if _loop.time() >= _slo_next:
                        _slo_next = _loop.time() + _obs_slo.eval_interval_sec()
                        try:
                            _s = await asyncio.to_thread(_obs_slo.evaluate_all)
                            if _s.get("firing") or _s.get("resolved"):
                                log.info(f"Observability SLO: {_s}")
                            if _s.get("cleaned"):
                                log.info(f"Observability SLO snapshots cleaned: {_s['cleaned']} rows")
                            _obs_loops.beat("obs_slo")
                        except Exception as e:
                            log.warning(f"Observability SLO loop failed: {e}")
                    _obs_loops.beat("obs_alert")
                except Exception as e:
                    _obs_loops.fail("obs_alert", e)
                    log.warning(f"Observability alert evaluation failed: {e}")

        h["obs_alert_loop_task"] = asyncio.create_task(_obs_alert_loop())
        log.info(f"Observability alert evaluator started (30s, seeded={_obs_seeded});"
                 f" SLO eval interval {_obs_slo.eval_interval_sec()}s (decoupled, Issue #437)")
    except Exception as e:
        log.warning(f"Observability alert evaluator start failed: {e}")

    # 业务指标聚合（P1-2）：60s 追赶式补齐分钟/小时桶；每小时顺带清一次留存
    try:
        from src.domains.insight.observability import metric_rollup as _obs_mrollup
        from src.domains.insight.observability import broker_ctrl_audit as _broker_audit
        from src.domains.runtime import llm_broker_revocations as _revocations
        from src.domains.insight.observability import llm_usage as _obs_llm_usage
        from src.domains.insight.observability import loops as _obs_loops

        async def _obs_rollup_loop():
            _tick = 0
            while True:
                await asyncio.sleep(60)
                _tick += 1
                try:
                    _s = await asyncio.to_thread(_obs_mrollup.catch_up)
                    if _s.get("minute_done") or _s.get("hour_done"):
                        log.info(f"Observability metric rollup: {_s}")
                    if _tick % 60 == 0:
                        await asyncio.to_thread(_obs_mrollup.cleanup)
                    if _tick % 1440 == 0:
                        _ar = await asyncio.to_thread(_obs_llm_usage.archive_old_usage)
                        if _ar.get("archived"):
                            log.info(f"Observability usage archive: {_ar}")
                        _obs_loops.beat("obs_usage_archive")
                        # llm-broker 控制面审计表保留期清理（A7：诊断面非计费，超期直删）

                        try:
                            await asyncio.to_thread(_broker_audit.purge_old_rows)
                        except Exception as _pe:
                            log.warning(f"broker ctrl audit purge failed: {_pe}")
                        # 吊销名单同轮清理（A7）：行龄超票据最长生命周期即无判读意义，
                        # 只防单调增长。runtime 域走 db_pair。
                        try:
                            await asyncio.to_thread(_revocations.purge_old_rows)
                        except Exception as _pe2:
                            log.warning(f"broker revocations purge failed: {_pe2}")
                    _obs_loops.beat("obs_rollup")
                except Exception as e:
                    _obs_loops.fail("obs_rollup", e)
                    log.warning(f"Observability metric rollup failed: {e}")

        h["obs_rollup_task"] = asyncio.create_task(_obs_rollup_loop())
        log.info("Observability metric rollup started (60s, minute 7d / hour 30d)")
    except Exception as e:
        log.warning(f"Observability metric rollup start failed: {e}")

    # 设备资源采样：每 60s 留一份历史（资源曲线用），顺带清理过期采样
    try:
        from src.domains.insight.observability import rollup as _obs_rollup
        from src.domains.insight.observability import logs as _obs_logs_mod
        from src.domains.insight.observability import loops as _obs_loops

        async def _obs_sample_loop():
            while True:
                await asyncio.sleep(60)
                try:
                    r = await asyncio.to_thread(_obs_rollup.snapshot_runtimes)
                    if r.get("inserted"):
                        log.debug(f"Observability runtime samples: {r}")
                    _nc = await asyncio.to_thread(_obs_logs_mod.maybe_cleanup)
                    if _nc:
                        log.info(f"Observability logs cleaned: {_nc} rows")
                        _obs_loops.beat("obs_log_cleanup")
                    # webhook 验签拒绝事实留存（14 天，模块内小时级限流）
                    from src.domains.insight.observability import webhook_rejects as _obs_rejects
                    _nrc = await asyncio.to_thread(_obs_rejects.maybe_cleanup)
                    if _nrc:
                        log.info(f"Observability webhook rejects cleaned: {_nrc} rows")
                    # runtime 凭据拒绝事实留存（14 天，模块内小时级限流）
                    from src.domains.insight.observability import (
                        runtime_credential_rejects as _cred_rejects,
                    )
                    _ncc = await asyncio.to_thread(_cred_rejects.maybe_cleanup)
                    if _ncc:
                        log.info(f"Observability runtime credential rejects cleaned: {_ncc} rows")
                    # 埋点收数保留期（A7）：事件/拒收台账/域内审计按 90 天分批清理，
                    # 模块内 24h 限流（maybe_cleanup），不另起线程。
                    from src.domains.insight.track import store as _track_store
                    _ntc = await asyncio.to_thread(_track_store.maybe_cleanup)
                    if _ntc:
                        log.info(f"obs-track retention cleaned: {_ntc} rows")
                        _obs_loops.beat("obs_track_cleanup")
                    _obs_loops.beat("obs_sample")
                except Exception as e:
                    _obs_loops.fail("obs_sample", e)
                    log.warning(f"Observability runtime sampling failed: {e}")

        h["obs_sample_task"] = asyncio.create_task(_obs_sample_loop())
        log.info("Observability runtime sampler started (60s)")
    except Exception as e:
        log.warning(f"Observability runtime sampler start failed: {e}")

    try:
        from src.domains.insight.observability import log_signatures as _obs_log_sig
        from src.domains.insight.observability import loops as _obs_loops_sig

        _patrol_interval = int(os.environ.get("OBS_LOG_PATROL_INTERVAL_SEC", "3600") or 0)

        async def _obs_log_patrol_loop():
            while True:
                await asyncio.sleep(max(1, _patrol_interval))
                try:
                    r = await asyncio.to_thread(
                        _obs_log_sig.patrol_once, _patrol_interval)
                    if (r.get("stats") or {}).get("families"):
                        log.info(f"Observability log patrol: {r.get('summary')}")
                    _obs_loops_sig.beat("obs_log_patrol")
                except Exception as e:
                    _obs_loops_sig.fail("obs_log_patrol", e)
                    log.warning(f"Observability log patrol failed: {e}")

        if _patrol_interval > 0:
            h["obs_log_patrol_task"] = asyncio.create_task(_obs_log_patrol_loop())
            log.info(f"Observability log patrol started ({_patrol_interval}s)")
    except Exception as e:
        log.warning(f"Observability log patrol start failed: {e}")

    # 可观测性日志落库：主控 WARNING/ERROR → obs_log（有界队列 + 后台批量，env OBS_LOG_DB=0 关闭）
    try:
        from src.domains.insight.observability import logs as _obs_logs_install
        _st = _obs_logs_install.install_master_logging()
        log.info(f"Observability log sink: {_st}")
    except Exception as e:
        log.warning(f"Observability log sink start failed: {e}")

    # 追踪（§6.4）：启动小批量 + 后台周期回填 trace id（GET trace 路径只读）
    try:
        from src.domains.insight.observability import trace as _obs_trace
        from src.domains.insight.observability import loops as _obs_loops

        _nstamped = await asyncio.to_thread(_obs_trace.stamp_missing, trigger="startup")
        log.info(f"Observability trace stamp: {_nstamped} legacy task(s) backfilled")

        _stamp_interval = float(os.environ.get("OBS_TRACE_STAMP_INTERVAL_SEC", "30") or 30)
        if _stamp_interval <= 0:
            _stamp_interval = 30

        async def _obs_trace_stamp_loop():
            while True:
                try:
                    from src.kernel.db_lock_metrics import background_owner
                    with background_owner("obs_trace_stamp"):
                        n = await asyncio.to_thread(
                            _obs_trace.stamp_missing, trigger="background", raise_on_error=True)
                    _obs_loops.beat("obs_trace_stamp")
                    if n:
                        log.info(f"Observability trace background stamp: {n} task(s)")
                except Exception as e:
                    _obs_loops.fail("obs_trace_stamp", e)
                    log.warning(f"Observability trace background stamp failed: {e}")
                await asyncio.sleep(_stamp_interval)

        h["obs_trace_stamp_task"] = asyncio.create_task(_obs_trace_stamp_loop())
        log.info(f"Observability trace background stamp loop started ({_stamp_interval:g}s)")
    except Exception as e:
        log.warning(f"Observability trace stamp failed: {e}")

    # 表维护 task_messages 部分（6h，锁 table_maintenance_messages）——四进程模式独立 loop
    if include_table_maintenance:
        try:
            from src.domains.runtime.engine.table_maintenance import table_maintenance_messages_loop
            h["table_maintenance_task"] = asyncio.create_task(table_maintenance_messages_loop())
            log.info("Table maintenance (task_messages) loop started (6h)")
        except Exception as e:
            log.warning(f"Table maintenance (task_messages) loop start failed: {e}")

    return h


async def stop_insight_tasks(app, h: dict) -> None:
    """Insight 进程关闭。

    可观测性后台循环（告警求值 / 指标聚合 / 设备采样 / 主机指标 / 表维护）**必须收掉**：
    任何在本进程里启动过 app 的场景（含 pytest 里的 TestClient）都会把这些循环留在后台，
    继续对同一个库读写 → 后续用例成片假失败（真实踩到）。
    """
    for _k in ("obs_alert_loop_task", "obs_rollup_task", "obs_sample_task",
               "obs_trace_stamp_task", "obs_log_patrol_task",
               "server_metrics_task", "table_maintenance_task"):
        _t = h.get(_k)
        if _t:
            _t.cancel()
            try:
                await asyncio.wait_for(_t, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
