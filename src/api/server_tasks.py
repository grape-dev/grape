import asyncio
import contextlib
import io
import os
from typing import TYPE_CHECKING

from fastapi import HTTPException

from src.kernel.host_identity import engine_host
from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

if TYPE_CHECKING:
    from src.api.openapi_merge import ContractDumpResult


def _contract_dump_retry_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS") or 3))
    except (TypeError, ValueError):
        return 3


def _contract_dump_retry_delay_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS") or 20))
    except (TypeError, ValueError):
        return 20.0


async def dump_contract_with_retry(
    app, *, attempts: int | None = None, delay: float | None = None
) -> "ContractDumpResult | None":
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

    _WARN_HINTS = ("COLLISION", "ORPHAN", "SCAN", "WARN", "失败", "异常", "撞号")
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

    def write(self, chunk: str) -> int:
        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit(line)
        return len(chunk)

    def flush(self) -> None:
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



async def start_mgmt_tasks(app) -> dict:
    h = {}
    _start_http_5xx_report_task(h)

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

        try:
            import psutil as _ps_init
            _ps_init.cpu_percent(interval=None)
        except Exception:
            pass

        try:
            from src.domains.insight.observability.engine_probe import start_probe
            start_probe()
        except Exception as e:
            log.warning(f"Engine probe start failed: {e}")

        try:
            from src.api import server_common
            _templates_ok = server_common.check_and_sync_templates()
            if _templates_ok:
                log.info("Templates: project-templates.json + examples/ verified OK")
            else:
                log.warning("Templates: auto-sync attempted but issues remain, check logs")
        except Exception as e:
            log.warning(f"Templates: startup check failed: {e}")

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
            log.info("Help: skip startup regeneration in test environment")

        async def _dump_contract_bg():
            try:
                await dump_contract_with_retry(app)
            except Exception as e:
                log.warning(f"OpenAPI: contract dump retry loop failed: {e}")
        if _should_refresh_artifacts():
            asyncio.create_task(_dump_contract_bg())
        else:
            log.info("OpenAPI: skip contract dump in test environment")

        from src.kernel.config import BOT_LEASE_DISABLED
        lease_store = None
        if not BOT_LEASE_DISABLED:
            from src.domains.runtime.im.bot_lease import BotLeaseStore, generate_instance_id
            instance_id = generate_instance_id()
            lease_store = BotLeaseStore(instance_id=instance_id)
            log.info(f"IM WS: lease enabled, instance_id={instance_id}")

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

    _lease_sweep_task = None
    if bot_manager and bot_manager._lease_store:
        _lease_sweep_task = asyncio.create_task(bot_manager.lease_sweep_loop())
        log.info("Lease sweep loop started")
    h["lease_sweep_task"] = _lease_sweep_task

    try:
        async def _knowledge_sync_wrapper():
            from src.domains.runtime.storage import get_storage
            if not get_storage():
                return
            from src.domains.mgmt.knowledge import knowledge_sync_loop
            await knowledge_sync_loop()
        h["knowledge_sync_task"] = asyncio.create_task(_knowledge_sync_wrapper())
        log.info("Knowledge sync loop started")
    except Exception as e:
        log.warning(f"Knowledge sync loop start failed: {e}")

    try:
        from src.domains.mgmt.knowledge import knowledge_write_worker
        h["knowledge_write_task"] = asyncio.create_task(knowledge_write_worker())
        log.info("Knowledge write worker started")
    except Exception as e:
        log.warning(f"Knowledge write worker start failed: {e}")

    try:
        from src.domains.runtime.storage.skill_sync import start_skill_sync_scheduler
        start_skill_sync_scheduler()
    except Exception as e:
        log.warning(f"Skill sync scheduler start failed: {e}")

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

    _org_dispatch_sweep_task = None
    try:
        from src.domains.mgmt.org_dispatch import org_dispatch_sweep_loop
        _org_dispatch_sweep_task = asyncio.create_task(org_dispatch_sweep_loop())
        log.info("Org dispatch sweeper started (Mgmt)")
    except Exception as e:
        log.warning(f"Org dispatch sweeper start failed: {e}")
    h["org_dispatch_sweep_task"] = _org_dispatch_sweep_task

    _org_dispatch_comment_task = None
    try:
        from src.domains.mgmt.org_dispatch_outbox import org_dispatch_comment_loop
        _org_dispatch_comment_task = asyncio.create_task(org_dispatch_comment_loop())
        log.info("Org dispatch comment outbox started (Mgmt)")
    except Exception as e:
        log.warning(f"Org dispatch comment outbox start failed: {e}")
    h["org_dispatch_comment_task"] = _org_dispatch_comment_task

    try:
        from src.api.feedback_issue_converter import start_feedback_reconcile_scheduler
        start_feedback_reconcile_scheduler()
    except Exception as e:
        log.warning(f"Feedback reconcile scheduler start failed: {e}")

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
    try:
        from src.domains.mgmt.user.webhook_secret_rotation import start_webhook_rotation_scheduler
        h["webhook_rotation_started"] = bool(start_webhook_rotation_scheduler())
    except Exception as e:
        log.warning(f"Webhook rotation scheduler start failed: {e}")
    try:
        from src.domains.authz.vcs_role_sync import start_vcs_role_sync_scheduler
        h["vcs_role_sync_started"] = bool(start_vcs_role_sync_scheduler())
    except Exception as e:
        log.warning(f"VCS role sync scheduler start failed: {e}")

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
        from scripts.migrate_user_accounts_to_grape import run_migration

        def _run_d32_migration() -> None:
            with contextlib.redirect_stdout(_StructuredScriptOutput()):
                run_migration(False)

        await asyncio.to_thread(_run_d32_migration)
        log.info("D32 migration completed (sync, pre-yield)")
    except Exception as e:
        log.error(f"D32 migration failed: {e}", exc_info=e)
        app.state.d32_migration_failed = True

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

    try:
        from src.kernel.gsb.selftest import gsb_selftest_loop, selftest_enabled

        if selftest_enabled():
            h["gsb_selftest_task"] = asyncio.create_task(gsb_selftest_loop())
    except Exception as e:
        log.warning(f"GSB selftest start failed: {e}")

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
                            schedule_sandbox_template_probe_jobs,
                        )
                        from src.domains.runtime.engine.task_lock import run_with_distributed_lock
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
                                    # 兜底扫描：worker 不再上报模板时，已发布且 pending/stale
                                    # 的模板仍按同一个 probe 排程函数补建 job（容量/失败上限
                                    # 沿用既有门禁，终态失败不重复排）。
                                    try:
                                        _pjob = await asyncio.to_thread(
                                            schedule_sandbox_template_probe_jobs, _pid)
                                        if (_pjob or {}).get("scheduled"):
                                            log.info(
                                                "Template probe sweep provider=%s scheduled=%s"
                                                % (_pid, _pjob.get("scheduled")))
                                    except (HTTPException, *DB_ERRORS) as _pje:
                                        log.warning(
                                            "Template probe sweep provider=%s failed: %s"
                                            % (_pid, _pje))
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

    try:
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
        async def _context_loop():
            try:
                interval = float(os.environ.get("GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS", "60") or 60)
            except ValueError:
                interval = 60.0
            from src.domains.context.scheduler import ContextScheduler
            scheduler = ContextScheduler()
            while True:
                try:
                    await asyncio.to_thread(scheduler.run_once)
                except Exception as exc:
                    log.warning(f"context due scan failed: {exc}")
                await asyncio.sleep(max(1.0, interval))

        h["context_task"] = asyncio.create_task(_context_loop())
    except Exception as e:
        log.warning(f"context scheduler start failed: {e}")

    return h


async def stop_mgmt_tasks(app, h: dict) -> None:
    _gsb_selftest = h.get("gsb_selftest_task")
    if _gsb_selftest:
        _gsb_selftest.cancel()
        try:
            await _gsb_selftest
        except (asyncio.CancelledError, Exception):
            pass
    _context_task = h.get("context_task")
    if _context_task:
        _context_task.cancel()
        try:
            await asyncio.wait_for(_context_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        try:
            from src.domains.context.wiring import get_service
            queue = get_service().queue
            flush = getattr(queue, "flush_access", None)
            if callable(flush):
                flush()
        except Exception as exc:
            log.warning(f"context access ledger shutdown flush failed: {exc}")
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
        except (asyncio.CancelledError, asyncio.TimeoutError) as _te:
            log.debug(f"template_source_reconcile cancelled on shutdown: {type(_te).__name__}")

    _probe_cleanup_task = h.get("probe_sandbox_cleanup_task")
    if _probe_cleanup_task:
        _probe_cleanup_task.cancel()
        try:
            await asyncio.wait_for(_probe_cleanup_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError) as _pce:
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
            await asyncio.wait_for(_authz_retention_task, timeout=5)

    _knowledge_write_task = h.get("knowledge_write_task")
    if _knowledge_write_task:
        _knowledge_write_task.cancel()
        try:
            await asyncio.wait_for(_knowledge_write_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    _migrate_task = getattr(app.state, "knowledge_migrate_task", None)
    if _migrate_task and not _migrate_task.done():
        try:
            await asyncio.wait_for(_migrate_task, timeout=10)
        except asyncio.TimeoutError:
            log.warning("knowledge_migrate shutdown wait timeout, task continues in background")
        except Exception:
            pass

    try:
        from src.domains.runtime.storage.skill_sync import stop_skill_sync_scheduler
        await stop_skill_sync_scheduler()
    except Exception:
        pass
    try:
        from src.api.feedback_issue_converter import stop_feedback_reconcile_scheduler
        await stop_feedback_reconcile_scheduler()
    except Exception:
        pass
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
    try:
        from src.domains.authz.vcs_role_sync import stop_vcs_role_sync_scheduler
        await stop_vcs_role_sync_scheduler()
    except Exception as _vs:
        log.warning(f"VCS role sync scheduler stop failed: {_vs}")

    _h5 = h.get("http_5xx_report_task")
    if _h5:
        _h5.cancel()
        try:
            await asyncio.wait_for(_h5, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass



class _LegacyIMRetired(Exception):
    pass


def _start_http_5xx_report_task(h: dict) -> None:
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
    h = {}
    _start_http_5xx_report_task(h)
    if include_sweep_events:
        try:
            from src.domains.runtime.engine.cleanup import sweep_events_loop
            h["sweep_events_task"] = asyncio.create_task(sweep_events_loop())
            log.info("Event sweeper loop started (15min)")
        except Exception as e:
            log.warning(f"Event sweeper loop start failed: {e}")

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

    try:
        from src.domains.runtime.webhook_inbox import webhook_inbox_loop, ensure_webhook_inbox_table
        ensure_webhook_inbox_table()
        h["webhook_inbox_task"] = asyncio.create_task(webhook_inbox_loop())
        log.info("Webhook inbox worker started (1s poll)")
    except Exception as e:
        log.warning(f"Webhook inbox worker start failed: {e}")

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



def probe_local_runtimes_once() -> int:
    from src.domains.mgmt.user.local_runtimes import probe_and_persist_local_runtimes

    return len(probe_and_persist_local_runtimes()["installed"])


async def start_worker_tasks(app, include_sweep_tasks: bool = True,
                             include_table_maintenance: bool = True) -> dict:
    h = {}
    _start_http_5xx_report_task(h)

    try:
        from src.domains.runtime.engine.local_claimer import start_local_claimer
        start_local_claimer()
    except Exception as e:
        log.warning(f"Local claimer start failed: {e}")

    try:
        from src.domains.runtime.engine.scheduler import start_scheduler
        start_scheduler()
    except Exception as e:
        log.warning(f"Autopilot scheduler start failed: {e}")

    try:
        from src.domains.runtime.engine.health_scorer import start_health_refresh_scheduler
        start_health_refresh_scheduler()
    except Exception as e:
        log.warning(f"Health refresh scheduler start failed: {e}")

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

    try:
        def _reap_stale_runtimes_sync():
            from src.domains.runtime.engine.service import reap_stale_runtimes
            return reap_stale_runtimes()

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

    if include_sweep_tasks:
        try:
            from src.domains.runtime.engine.cleanup import sweep_tasks_loop
            h["sweep_tasks_task"] = asyncio.create_task(sweep_tasks_loop())
            log.info("Task sweeper loop started (15min)")
        except Exception as e:
            log.warning(f"Task sweeper loop start failed: {e}")

    if include_table_maintenance:
        try:
            from src.domains.runtime.engine.table_maintenance import table_maintenance_tasks_loop
            h["table_maintenance_task"] = asyncio.create_task(table_maintenance_tasks_loop())
            log.info("Table maintenance (agent_tasks) loop started (6h)")
        except Exception as e:
            log.warning(f"Table maintenance (agent_tasks) loop start failed: {e}")

    return h


async def stop_worker_tasks(app, h: dict) -> None:
    for _k in ("probe_task", "pipeline_advance_task", "reap_task",
               "sweep_tasks_task", "table_maintenance_task", "http_5xx_report_task"):
        _t = h.get(_k)
        if _t:
            _t.cancel()
            try:
                await asyncio.wait_for(_t, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
    try:
        from src.domains.runtime.engine.health_scorer import stop_health_refresh_scheduler
        stop_health_refresh_scheduler()
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.scheduler import stop_scheduler
        await stop_scheduler()
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.executor import terminate_active_agents
        terminate_active_agents(grace_seconds=5)
    except Exception as e:
        log.warning(f"terminate_active_agents failed: {e}")



async def start_insight_tasks(app, include_table_maintenance: bool = True) -> dict:
    h = {}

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
                        except Exception as _bw_err:
                            log.debug(f"server metrics bandwidth probe failed: {_bw_err}")
                    except Exception as _bw_err:
                        log.debug(f"server metrics bandwidth collection failed: {_bw_err}")
                    _now = datetime.now(timezone.utc).isoformat()
                    from src.domains.runtime import public as _rt_public_met
                    _rt_public_met.touch_device_credential_any(
                        _hostname, _now, _local_ip, _cpu, _mem, _disk, _tmp,
                        _bw_pct, _bw_mbps, _load)
                except Exception as e:
                    log.warning(f"Server metrics: upload failed: {e}")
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

    try:
        from src.domains.insight.observability import alerts as _obs_alerts
        from src.domains.insight.observability import slo as _obs_slo
        from src.domains.insight.observability import loops as _obs_loops
        from src.domains.insight.observability.loop_leader import (
            LeaderLease,
            OBS_ALERT_LOCK_KEY,
            OBS_ALERT_LOCK_TTL,
            obs_alert_enabled,
        )

        _obs_enabled = obs_alert_enabled()
        _obs_seeded = _obs_alerts.seed_rules() if _obs_enabled else 0
        _obs_slo_seeded = _obs_slo.seed_defaults() if _obs_enabled else 0

        async def _obs_alert_loop():
            if not obs_alert_enabled():
                log.info("Observability alert evaluator disabled by kill switch")
                return
            lease = LeaderLease(OBS_ALERT_LOCK_KEY, OBS_ALERT_LOCK_TTL)
            lease.start_renewer()
            _tick = 0
            _slo_next = 0.0
            _loop = asyncio.get_running_loop()
            try:
                while True:
                    await asyncio.sleep(30)
                    if not obs_alert_enabled():
                        log.info("Observability alert evaluator stopped by kill switch")
                        return
                    _tick += 1
                    try:
                        if not await lease.acquire_or_renew():
                            continue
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
            finally:
                await lease.close()

        h["obs_alert_loop_task"] = asyncio.create_task(_obs_alert_loop())
        log.info(f"Observability alert evaluator started (30s, seeded={_obs_seeded});"
                 f" SLO eval interval {_obs_slo.eval_interval_sec()}s (decoupled, Issue #437)")
    except Exception as e:
        log.warning(f"Observability alert evaluator start failed: {e}")

    try:
        from src.domains.insight.observability import metric_rollup as _obs_mrollup
        from src.domains.insight.observability import broker_ctrl_audit as _broker_audit
        from src.domains.runtime import llm_broker_revocations as _revocations
        from src.domains.insight.observability import llm_usage as _obs_llm_usage
        from src.domains.insight.observability import loops as _obs_loops
        from src.domains.insight.observability.loop_leader import (
            LeaderLease,
            OBS_ROLLUP_LOCK_KEY,
            OBS_ROLLUP_LOCK_TTL,
            obs_rollup_enabled,
        )

        async def _obs_rollup_loop():
            if not obs_rollup_enabled():
                log.info("Observability metric rollup disabled by kill switch")
                return
            lease = LeaderLease(OBS_ROLLUP_LOCK_KEY, OBS_ROLLUP_LOCK_TTL)
            lease.start_renewer()
            _tick = 0
            try:
                while True:
                    await asyncio.sleep(60)
                    if not obs_rollup_enabled():
                        log.info("Observability metric rollup stopped by kill switch")
                        return
                    _tick += 1
                    try:
                        if not await lease.acquire_or_renew():
                            continue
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

                            try:
                                await asyncio.to_thread(_broker_audit.purge_old_rows)
                            except Exception as _pe:
                                log.warning(f"broker ctrl audit purge failed: {_pe}")
                            try:
                                await asyncio.to_thread(_revocations.purge_old_rows)
                            except Exception as _pe2:
                                log.warning(f"broker revocations purge failed: {_pe2}")
                        _obs_loops.beat("obs_rollup")
                    except Exception as e:
                        _obs_loops.fail("obs_rollup", e)
                        log.warning(f"Observability metric rollup failed: {e}")
            finally:
                await lease.close()

        h["obs_rollup_task"] = asyncio.create_task(_obs_rollup_loop())
        log.info("Observability metric rollup started (60s, minute 7d / hour 30d)")
    except Exception as e:
        log.warning(f"Observability metric rollup start failed: {e}")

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
                    from src.domains.insight.observability import webhook_rejects as _obs_rejects
                    _nrc = await asyncio.to_thread(_obs_rejects.maybe_cleanup)
                    if _nrc:
                        log.info(f"Observability webhook rejects cleaned: {_nrc} rows")
                    from src.domains.insight.observability import (
                        runtime_credential_rejects as _cred_rejects,
                    )
                    _ncc = await asyncio.to_thread(_cred_rejects.maybe_cleanup)
                    if _ncc:
                        log.info(f"Observability runtime credential rejects cleaned: {_ncc} rows")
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

    try:
        from src.domains.insight.observability import logs as _obs_logs_install
        _st = _obs_logs_install.install_master_logging()
        log.info(f"Observability log sink: {_st}")
    except Exception as e:
        log.warning(f"Observability log sink start failed: {e}")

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

    try:
        from src.domains.insight.observability import repo_pipeline as _obs_repo_pipeline
        from src.domains.insight.observability import loops as _obs_loops_rp

        _rp_tick_sec = _obs_repo_pipeline.loop_tick_sec()
        if _rp_tick_sec is not None and _obs_repo_pipeline.claim_loop_guard():
            _rp_key = _obs_repo_pipeline.loop_lease_key()
            _rp_ttl = _obs_repo_pipeline.loop_lease_ttl(_rp_tick_sec)
            _rp_holder = _obs_repo_pipeline.new_loop_lease_holder()

            async def _obs_repo_pipeline_loop():
                from src.kernel.lock import acquire_lock, release_lock, renew_lock

                _held = False

                async def _lease_heartbeat(lost, stop):
                    interval = max(0.2, _rp_ttl / 3.0)
                    while not stop.is_set():
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=interval)
                            break
                        except asyncio.TimeoutError:
                            pass
                        if stop.is_set():
                            break
                        try:
                            ok = await asyncio.to_thread(
                                renew_lock, _rp_key, _rp_ttl, _rp_holder)
                        except Exception as e:
                            ok = False
                            log.warning(f"Observability repo pipeline lease renew error: {e}")
                        if not ok:
                            lost.set()
                            log.warning("Observability repo pipeline lease lost")
                            break

                try:
                    while True:
                        if not _held:
                            _held = await asyncio.to_thread(
                                acquire_lock, _rp_key, _rp_ttl, _rp_holder)
                        if _held:
                            _lost = asyncio.Event()
                            _stop = asyncio.Event()
                            _hb = asyncio.create_task(_lease_heartbeat(_lost, _stop))
                            try:
                                n = await _obs_repo_pipeline.active_refresh_tick(
                                    lock_lost=_lost.is_set)
                                if n:
                                    log.info(f"Observability repo pipeline refreshed: {n} repo(s)")
                                if _lost.is_set():
                                    raise RuntimeError("repo pipeline loop lease lost during tick")
                                _obs_loops_rp.beat("obs_repo_pipeline")
                                _held = await asyncio.to_thread(
                                    renew_lock, _rp_key, _rp_ttl, _rp_holder)
                            except Exception as e:
                                _obs_loops_rp.fail("obs_repo_pipeline", e)
                                log.warning(f"Observability repo pipeline loop failed: {e}")
                                if _lost.is_set():
                                    _held = False
                            finally:
                                _stop.set()
                                _hb.cancel()
                                try:
                                    await _hb
                                except (asyncio.CancelledError, Exception):
                                    pass
                        await asyncio.sleep(_rp_tick_sec)
                finally:
                    if _held:
                        try:
                            await asyncio.to_thread(release_lock, _rp_key, _rp_holder)
                        except Exception:
                            pass
                    _obs_repo_pipeline.reset_loop_guard()

            h["obs_repo_pipeline_task"] = asyncio.create_task(_obs_repo_pipeline_loop())
            log.info(f"Observability repo pipeline loop started (tick {_rp_tick_sec}s)")
        elif _rp_tick_sec is None:
            log.info("Observability repo pipeline loop disabled (OBS_REPO_PIPELINE_LOOP_TICK_SEC)")
    except Exception as e:
        log.warning(f"Observability repo pipeline loop start failed: {e}")

    if include_table_maintenance:
        try:
            from src.domains.runtime.engine.table_maintenance import table_maintenance_messages_loop
            h["table_maintenance_task"] = asyncio.create_task(table_maintenance_messages_loop())
            log.info("Table maintenance (task_messages) loop started (6h)")
        except Exception as e:
            log.warning(f"Table maintenance (task_messages) loop start failed: {e}")

    return h


async def stop_insight_tasks(app, h: dict) -> None:
    for _k in ("obs_alert_loop_task", "obs_rollup_task", "obs_sample_task",
               "obs_trace_stamp_task", "obs_log_patrol_task",
               "obs_repo_pipeline_task",
               "server_metrics_task", "table_maintenance_task"):
        _t = h.get(_k)
        if _t:
            _t.cancel()
            try:
                await asyncio.wait_for(_t, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
