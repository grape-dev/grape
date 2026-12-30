
import sys, os, asyncio

from src.kernel.host_identity import engine_host
from src.api.version_check import ensure_python_version

ensure_python_version()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import drain_state, server_common
from src.domains.mgmt.routes import auth, grape_auth, repos, agents, settings, skills, scenes, templates, feishu_onboard, feishu_card, devstage, feedback, autopilot, orgs, org_repos, org_dispatches, community, org_context_store, org_knowledge, org_audit, org_analysis, engines
from src.domains.mgmt.routes import categories as categories_routes
from src.domains.runtime.routes import events, chat, pipeline, webhook, tasks, runtime, task_logs, issues
from src.domains.runtime.routes import runs as runs_routes
from src.domains.runtime.routes import commit_binding as commit_binding_routes

from src.domains.insight.routes import dashboard, dashboards, search, health, latency, observability

from src.domains.mgmt.routes import knowledge

from src.domains.mgmt.routes import patrol

bot_manager = None


def _startup_category_slug_check(scenes_dir: str | None = None):
    from src.kernel.config import log
    from src.kernel.category import validate_local_scenes_categories

    if scenes_dir is None:
        from src.domains.runtime.storage.scene_sync import _repo_root
        scenes_dir = os.path.join(_repo_root(__file__), "scenes")

    if not os.path.isdir(scenes_dir):
        log.info("[CONFIG] scenes/ not shipped locally, scene category slug check skipped (Issue #3796)")
        return

    dict_map = None
    dict_source = "seed"
    try:
        from src.domains.mgmt import public as _mgmt_public
        dict_map = _mgmt_public.category_dict_active_map("scene") or None
        if dict_map:
            dict_source = "runtime-db"
    except Exception as dict_err:
        log.info(f"[CONFIG] runtime category dict unavailable ({dict_err}), "
                 f"scene category slug check falls back to seed dict")

    unknown = validate_local_scenes_categories(scenes_dir, dict_map=dict_map)
    if not unknown:
        log.info(f"[CONFIG] scene category slugs validated OK "
                 f"(dict={dict_source}, Issue #3796)")
        return
    detail = "; ".join(f"{scene}: {', '.join(slugs)}" for scene, slugs in sorted(unknown.items()))
    if os.environ.get("CATEGORY_SLUG_STRICT") == "1":
        log.error(f"[CONFIG] scene category slugs unresolved (CATEGORY_SLUG_STRICT=1): {detail} "
                  f"— validated against {dict_source} dict; unset CATEGORY_SLUG_STRICT, "
                  f"migrate scene.json to converged slugs, or add a LEGACY_CATEGORY_ALIASES alias")
        raise SystemExit(2)
    log.warning(f"[CONFIG] scene category slugs unresolved "
                f"(dict={dict_source}; aliased or migrate scenes/*/scene.json, Issue #3796): {detail}")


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

    from src.kernel.crypto import key_status as _key_status, crypto_config_path as _crypto_path
    _ks = _key_status()
    if not _ks.get("configured"):
        _key_hint = (
            "数据库加密密钥未配置（沙箱平台 api_key / 用户 LLM 凭据的加密密钥）。"
            "配置方式二选一："
            f"① 写 {_crypto_path()}，内容 "
            '{"encryption_key": "<32字节base64url>"}，权限必须 0600（chmod 600）；'
            "② 或设环境变量 GRAPE_DB_ENCRYPTION_KEY=<32字节base64url>（systemd 部署写在 "
            "/etc/grape/grape.env，改完 daemon-reload 后重启 grape 相关服务）。"
            "生成密钥：python3 -c \"import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())\"。"
            "多主控实例必须使用同一把密钥。"
            f"当前探测错误：{_ks.get('error')}"
        )
        if is_production():
            errors.append(_key_hint)
        else:
            log.warning(f"[SECURITY] {_key_hint}")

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
    except Exception:
        pass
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


def _bootstrap_legacy_database_and_gates():
    _startup_security_check(include_admin_password_policy=False)
    init_database()
    _load_accounts()


def _start_server_metrics_task():
    from datetime import datetime, timezone
    from src.kernel.config import log

    async def _server_metrics_loop():
        import socket as _sock, hashlib as _hl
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
                    except Exception:
                        pass
                except Exception:
                    pass
                _now = datetime.now(timezone.utc).isoformat()
                from src.domains.runtime import public as _rt_public_met
                _rt_public_met.touch_device_credential_any(
                    _hostname, _now, _local_ip, _cpu, _mem, _disk, _tmp,
                    _bw_pct, _bw_mbps, _load)
            except Exception as e:
                log.warning(f"Server metrics: upload failed: {e}")
            await asyncio.sleep(15)

    _t = asyncio.create_task(_server_metrics_loop())
    log.info("Server metrics loop started (15s)")
    return _t

def _start_obs_alert_task():
    from src.kernel.config import log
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

    _t = asyncio.create_task(_obs_alert_loop())
    log.info(f"Observability alert evaluator started (30s, seeded={_obs_seeded});"
             f" SLO eval interval {_obs_slo.eval_interval_sec()}s (decoupled, Issue #437)")
    return _t

def _start_obs_rollup_task():
    from src.kernel.config import log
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
                        try:
                            from src.domains.runtime import llm_broker_tokens as _bt
                            _n = await asyncio.to_thread(_bt.purge_expired)
                            if _n:
                                log.info(f"llm-broker tokens purged rows={_n}")
                        except Exception as _pe3:
                            log.warning(f"broker tokens purge failed: {_pe3}")
                    _obs_loops.beat("obs_rollup")
                except Exception as e:
                    _obs_loops.fail("obs_rollup", e)
                    log.warning(f"Observability metric rollup failed: {e}")
        finally:
            await lease.close()

    _t = asyncio.create_task(_obs_rollup_loop())
    log.info("Observability metric rollup started (60s, minute 7d / hour 30d)")
    return _t

def _start_obs_sample_task():
    from src.kernel.config import log
    from src.domains.insight.observability import rollup as _obs_rollup
    from src.domains.insight.observability import logs as _obs_logs
    from src.domains.insight.observability import loops as _obs_loops

    async def _obs_sample_loop():
        while True:
            await asyncio.sleep(60)
            try:
                r = await asyncio.to_thread(_obs_rollup.snapshot_runtimes)
                if r.get("inserted"):
                    log.debug(f"Observability runtime samples: {r}")
                _nc = await asyncio.to_thread(_obs_logs.maybe_cleanup)
                if _nc:
                    log.info(f"Observability logs cleaned: {_nc} rows")
                    _obs_loops.beat("obs_log_cleanup")
                    from src.domains.insight.observability import plugin_audit as _plugin_audit_mod
                    _npc = await asyncio.to_thread(_plugin_audit_mod.maybe_cleanup)
                    if _npc:
                        log.info(f"Plugin call logs cleaned: {_npc} rows")
                        _obs_loops.beat("plugin_audit_cleanup")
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
                _obs_loops.beat("obs_sample")
            except Exception as e:
                _obs_loops.fail("obs_sample", e)
                log.warning(f"Observability runtime sampling failed: {e}")

    _t = asyncio.create_task(_obs_sample_loop())
    log.info("Observability runtime sampler started (60s)")
    return _t

def _start_active_user_tracker_task():
    from src.kernel.config import log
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
                    )
                    await asyncio.to_thread(purge_stale_event_guards)
                    await asyncio.to_thread(purge_stale_comment_dispatch_guards)
            except Exception as e:
                log.warning(f"Session token purge failed: {e}")

    _t = asyncio.create_task(_active_user_tracker())
    log.info("Active user tracker started (30s flush)")
    return _t

@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_manager, im_engine
    from src.kernel.config import log
    from src.kernel.security_audit import (
        KEYRING_LOCAL_ADMIN_ENV,
        KEYRING_LOCAL_ADMIN_VALUE,
        set_local_admin_process,
    )
    os.environ.setdefault(KEYRING_LOCAL_ADMIN_ENV, KEYRING_LOCAL_ADMIN_VALUE)
    set_local_admin_process(True)

    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-mgmt")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")
    try:
        from src.domains.authz.observability import install as _install_authz_obs
        _install_authz_obs()
    except Exception as _oe:
        log.warning(f"authz observability setup skipped: {_oe}")

    try:
        import src.domains.mgmt.auth.audit
    except Exception as _ae:
        log.warning(f"security audit bridge setup skipped: {_ae}")
    try:
        from src.api.diagnostics import install as _diag_install
        _diag_install(log)
    except Exception as _diag_err:
        log.warning(f"[diag] install failed: {_diag_err}")

    try:
        _startup_admin_password_check()
    except SystemExit:
        raise

    from src.domains.mgmt.auth.credential_crypto import startup_audit
    startup_audit()

    try:
        from src.domains.insight.track import bootstrap as _track_bootstrap
        _track_bootstrap()
    except Exception as _track_err:
        log.warning(f"obs-track bootstrap failed: {_track_err}")

    try:
        from src.domains.runtime.routes.runtime import trace_relay_selfcheck
        trace_relay_selfcheck()
    except Exception as _relay_selfcheck_err:
        log.warning(f"[trace-relay] startup selfcheck skipped: {_relay_selfcheck_err}")

    from src.domains.runtime.routes.chat_files import chat_file_enc_selfcheck
    chat_file_enc_selfcheck()

    try:
        _startup_category_slug_check()
    except Exception as _cat_err:
        log.warning(f"scene category slug startup check skipped (non-fatal): {_cat_err}")

    from src.api import server_tasks

    _mgmt_h = await server_tasks.start_mgmt_tasks(app)
    bot_manager = _mgmt_h.get("bot_manager")

    try:
        from src.domains.runtime.im import outbox as _outbox_mod
        _outbox_mod.attach_outbox_consumer(app, getattr(app.state, "im_engine", None))
    except Exception as _oe:
        log.warning(f"IM outbox consumer start failed: {_oe}")
    _event_h = await server_tasks.start_event_tasks(app, include_sweep_events=False)
    _worker_h = await server_tasks.start_worker_tasks(app, include_sweep_tasks=False, include_table_maintenance=False)
    _insight_h = await server_tasks.start_insight_tasks(app, include_table_maintenance=False)

    try:
        from src.domains.mgmt.auth.grape_account_db import backfill_pat_identity_tokens
        backfill_pat_identity_tokens()
    except Exception as _e:
        from src.kernel.config import log as _log
        _log.warning(f"pat identity backfill skipped (non-fatal): {_e}")

    try:
        from src.api.d109_startup import d109_platform_object_startup

        d109_platform_object_startup(log)
    except Exception as _d109_err:
        log.warning(f"D109 platform-object startup skipped (non-fatal, 回落旧存储): {_d109_err}")

    try:
        from src.domains.runtime.im import engine_wiring as _im_wiring

        if _im_wiring.engine_mode() == "on":
            _im_engine = await _im_wiring.start_im_engine()
            if _im_engine is not None:
                im_engine = _im_engine
                app.state.im_engine = _im_engine
                log.info("IM engine started (mode=on, instance=%s)",
                         getattr(_im_engine, "instance_id", ""))
            else:
                log.warning("IM engine: start failed (legacy fallback retired)")
        else:
            log.info("IM engine mode=off: IM 总开关关闭，不启动任何 IM 链路")
    except Exception as _im_err:
        log.warning(f"IM engine startup failed: {_im_err}")

    try:
        from src.domains.mgmt.user.db import get_server_base_url_warning
        _base_warn = get_server_base_url_warning()
        if _base_warn:
            log.warning(f"[CONFIG] {_base_warn}")
        else:
            log.info("[CONFIG] server_base_url configured OK")
    except Exception as _bw:
        log.warning(f"[CONFIG] server_base_url check failed: {_bw}")

    _sweep_task = None
    try:
        from src.domains.runtime.engine.cleanup import sweep_loop
        _sweep_task = asyncio.create_task(sweep_loop())
        log.info("Sweeper loop started")
    except Exception as e:
        log.warning(f"Sweeper loop start failed: {e}")

    try:
        from src.api.patrol import patrol_loop
        _patrol_task = asyncio.create_task(patrol_loop())
        log.info("Patrol loop started")
    except Exception as e:
        log.warning(f"Patrol loop start failed: {e}")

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
        from src.domains.runtime.storage.plugin_sync import start_plugin_sync_scheduler
        start_plugin_sync_scheduler()
    except Exception as e:
        log.warning(f"Plugin sync scheduler start failed: {e}")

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
        from src.kernel.security_rotation import start_rotation_scheduler
        start_rotation_scheduler()
    except Exception as e:
        log.warning(f"Security key rotation scheduler start failed: {e}")


    try:
        from src.domains.runtime.engine.task_lock import run_with_distributed_lock

        async def _table_maintenance_worker():
            await asyncio.sleep(600)
            while True:
                try:
                    async with run_with_distributed_lock("table_maintenance", ttl=3600) as acquired:
                        if acquired:
                            from src.domains.runtime.engine.table_maintenance import (
                                cleanup_old_agent_tasks_fields,
                                delete_old_agent_tasks,
                            )
                            cleanup_old_agent_tasks_fields()
                            delete_old_agent_tasks()
                        else:
                            log.debug("table maintenance: lock held by another worker, "
                                      "skipping agent_tasks cleanup")
                    async with run_with_distributed_lock("table_maintenance_messages", ttl=3600) as acquired:
                        if acquired:
                            from src.domains.runtime.engine.table_maintenance import cleanup_old_task_messages
                            cleanup_old_task_messages()
                        else:
                            log.debug("table maintenance: lock held by another worker, "
                                      "skipping task_messages cleanup")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("table maintenance run failed")
                await asyncio.sleep(6 * 3600)

        asyncio.create_task(_table_maintenance_worker(), name="table-maintenance")
    except Exception as e:
        log.warning(f"Table maintenance scheduler start failed: {e}")

    yield

    log.info("Process tasks: stopping...")
    try:
        from src.domains.runtime.im import outbox as _outbox_mod
        if getattr(app.state, "outbox_consumer", None) is not None:
            await app.state.outbox_consumer.stop()
        _outbox_mod.stop_outbox_consumer(app)
    except Exception as _oe:
        log.warning(f"IM outbox consumer stop failed: {_oe}")
    try:
        from src.domains.runtime.storage.plugin_sync import stop_plugin_sync_scheduler
        await stop_plugin_sync_scheduler()
    except Exception:
        pass
    try:
        from src.kernel.security_rotation import stop_rotation_scheduler
        stop_rotation_scheduler()
    except Exception as _sr:
        log.warning(f"Security key rotation scheduler stop failed: {_sr}")

    await server_tasks.stop_insight_tasks(app, _insight_h)
    await server_tasks.stop_worker_tasks(app, _worker_h)
    await server_tasks.stop_event_tasks(app, _event_h)
    await server_tasks.stop_mgmt_tasks(app, _mgmt_h)
    if _sweep_task:
        _sweep_task.cancel()
    try:
        _im = getattr(app.state, "im_engine", None)
        if _im is not None:
            await _im.stop()
            log.info("IM engine stopped")
    except Exception as _e:
        log.warning(f"IM engine stop failed: {_e}")
    log.info("Process tasks stopped")


from src.api.json_safe import SafeJSONResponse
from src.api.contract_versioning import CONTRACT_VERSION

app = server_common.build_app(
    title="Agentic DevOps API",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
    default_response_class=SafeJSONResponse,
)

app.include_router(grape_auth.router)

app.include_router(auth.router)

app.include_router(repos.router)

from src.domains.mgmt.admin.routes import router as admin_router
from src.domains.mgmt.routes.install import router as install_router

app.include_router(install_router)
app.include_router(admin_router)

from src.api import authz_config
from src.domains.mgmt.routes import authz_admin

app.include_router(authz_config.router)
app.include_router(authz_admin.router)

from src.api.git_repo_api import router as git_repo_router
from src.api.git_repo_api import reopen_approval_router as git_repo_approval_router
from src.api.git_proxy import router as git_proxy_router

app.include_router(git_repo_router)
app.include_router(git_repo_approval_router)
app.include_router(git_proxy_router)

app.include_router(dashboard.router)

app.include_router(agents.router)

app.include_router(events.router)

app.include_router(chat.router)

from src.domains.mgmt.routes.plugin_exec import router as plugin_exec_router
app.include_router(settings.router)
app.include_router(engines.router)

app.include_router(plugin_exec_router)

from src.domains.mgmt.routes.plugins import router as plugins_router
from src.domains.mgmt.routes.plugins_agent import router as plugins_agent_router
from src.domains.mgmt.routes.plugin_market import router as plugin_market_router
app.include_router(plugins_router)
app.include_router(plugins_agent_router)
app.include_router(plugin_market_router)


app.include_router(skills.router)

app.include_router(search.router)

app.include_router(pipeline.router)

app.include_router(webhook.router)

app.include_router(scenes.router)

app.include_router(categories_routes.router)

app.include_router(templates.router)

app.include_router(tasks.router)

app.include_router(commit_binding_routes.router)

app.include_router(issues.router)

app.include_router(runtime.router)

from src.domains.runtime.routes import llm_proxy, llm_broker_control
app.include_router(llm_proxy.router)
app.include_router(llm_broker_control.control_router)

app.include_router(runs_routes.router)

from src.domains.mgmt.routes import takeover as takeover_api
app.include_router(takeover_api.router)

app.include_router(feishu_onboard.router)

app.include_router(feishu_card.router)

app.include_router(task_logs.router)

app.include_router(knowledge.router)
from src.domains.context import routes as context_routes

app.include_router(context_routes.router)

app.include_router(health.router)

app.include_router(devstage.router)

app.include_router(latency.router)

app.include_router(feedback.router)

app.include_router(autopilot.router)
from src.domains.mgmt.routes import sandbox_admin
app.include_router(sandbox_admin.router)
from src.domains.mgmt.routes import llm_broker_admin
app.include_router(llm_broker_admin.router)
app.include_router(orgs.router)
app.include_router(org_repos.router)
app.include_router(org_dispatches.router)
app.include_router(org_context_store.router)
app.include_router(org_knowledge.router)
app.include_router(org_audit.router)
app.include_router(org_analysis.router)
app.include_router(community.router)

app.include_router(observability.router)
app.include_router(dashboards.router)

app.include_router(patrol.router)

from src.api.openapi import custom_openapi

app.openapi = lambda: custom_openapi(app)

server_common.init_process_db()

server_common.attach_health(
    app, service_name="server", readiness=True,
    drain_file=drain_state.main_drain_file_path() if drain_state.is_main_configured() else None,
)

from src.domains.mgmt.routes import im as im_api
app.include_router(im_api.router)

from src.domains.insight.track import router as track_api
from src.domains.mgmt.routes import version_gate as version_gate_api
app.include_router(track_api)
app.include_router(version_gate_api.router)

server_common.attach_frontend(app)

from src.api.json_safe import SafeJSONResponse

from src.domains.mgmt.routes import auth, grape_auth, repos, agents, settings, skills, scenes, templates, feishu_onboard, feishu_card, knowledge, devstage, feedback, autopilot, orgs, community, patrol

from src.domains.insight.routes import dashboard, search, health, latency, observability

from src.domains.runtime.routes import events, chat, pipeline, webhook, tasks, runtime, task_logs, issues


from src.api.middleware import install_request_middleware

from src.api.health_endpoints import install_health_endpoints

from src.api.spa import install_spa_routes

from src.api.db_setup import init_database

from src.kernel.config import _load_accounts

from src.api.exception_handlers import install_exception_handlers

if not server_common.has_route(app, "/metrics"):
    @app.get("/metrics")
    async def metrics():
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": "metrics endpoint disabled"}, status_code=404)

def _check_and_sync_templates() -> bool:
    from src.api.server_common import check_and_sync_templates
    return check_and_sync_templates()


def _start_vcs_exists_backfill_task():
    from src.kernel.config import log

    async def _worker():
        await asyncio.sleep(60)
        try:
            from src.api.issue_vcs_index import backfill_vcs_exists
            summary = await asyncio.to_thread(backfill_vcs_exists)
            log.info(f"VCS existence backfill: {summary}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"VCS existence backfill failed: {e}")

    return asyncio.create_task(_worker(), name="vcs-exists-backfill")

im_engine = None

install_request_middleware(app)

install_health_endpoints(app, service_name="server")



from src.api.website_mount import install_website_routes
install_website_routes(app)

install_spa_routes(app)

_bootstrap_legacy_database_and_gates()

install_exception_handlers(app)
