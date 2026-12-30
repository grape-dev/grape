"""可观测告警/汇总循环的共享 runner 与 tick 实现。

main.py 与 server_tasks.py 两个入口共用本模块的选主、kill switch、观测包装与 tick 逻辑，
入口只传锁常量与启用开关，避免两份重复实现漂移。
"""
import asyncio

from src.domains.insight.observability import loops as _obs_loops
from src.domains.insight.observability.loop_leader import (
    LeaseLostError,
    LeaderLease,
    record_tick,
    set_kill_switch,
)
from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile


async def run_leader_loop(loop, lock_key, ttl, tick_sec, enabled_fn, tick_fn):
    if not enabled_fn():
        set_kill_switch(loop, False)
        log.info(f"Observability {loop} disabled by kill switch")
        return
    set_kill_switch(loop, True)
    lease = LeaderLease(loop, lock_key, ttl)
    lease.start_renewer()
    state = {"tick": 0, "slo_next": 0.0}
    try:
        while True:
            await asyncio.sleep(tick_sec)
            if not enabled_fn():
                set_kill_switch(loop, False)
                log.info(f"Observability {loop} stopped by kill switch")
                return
            try:
                if not await lease.acquire_or_renew():
                    continue
                state["tick"] = int(state.get("tick") or 0) + 1
                with feature_span(f"obs.{loop}.tick", {"loop": loop}), \
                        feature_profile({"feature": f"obs_{loop}", "operation": "tick"}):
                    await tick_fn(lease, state)
                record_tick(loop)
                _obs_loops.beat(loop)
            except LeaseLostError as e:
                log.warning(f"Observability {loop} tick aborted: {e}")
            except Exception as e:
                _obs_loops.fail(loop, e)
                log.warning(f"Observability {loop} tick failed: {e}")
    finally:
        await lease.close()
        set_kill_switch(loop, False)


def _require_leader(lease, what):
    if not lease.is_leader:
        raise LeaseLostError(f"{what} lost leader lease")


async def obs_alert_tick(lease, state):
    from src.domains.insight.observability import alerts as _obs_alerts
    from src.domains.insight.observability import slo as _obs_slo

    tick = int(state.get("tick") or 0)
    loop = asyncio.get_running_loop()
    _require_leader(lease, "obs alert evaluation")
    _r = await asyncio.to_thread(_obs_alerts.evaluate_rules, lambda: not lease.is_leader)
    if _r.get("fired") or _r.get("resolved"):
        log.info(f"Observability alerts: "
                 f"{ {k: v for k, v in _r.items() if k != 'new_events'} }")
    _new = _r.get("new_events") or []
    try:
        if _new:
            _require_leader(lease, "obs alert notify")
            _n = await _obs_alerts.notify_fired_events(
                _new, lock_lost=lambda: not lease.is_leader)
            log.info(f"Observability alert notifications: {_n}")
        _require_leader(lease, "obs alert aggregate flush")
        _a = await _obs_alerts.flush_aggregates()
        if _a.get("summaries"):
            log.info(f"Observability alert aggregates: {_a}")
        if tick % 10 == 0:
            _require_leader(lease, "obs alert device lifecycle")
            try:
                from src.domains.runtime import public as _rt_public
                await asyncio.to_thread(_rt_public.mark_silent_devices)
            except LeaseLostError:
                raise
            except Exception as e:
                _obs_loops.fail("obs_alert", e)
                log.warning(f"Observability device lifecycle migrate failed: {e}")
        if tick % 120 == 0:
            _require_leader(lease, "obs alert cleanup")
            _n2 = await asyncio.to_thread(_obs_alerts.cleanup_events)
            if _n2:
                log.info(f"Observability alert events cleaned: {_n2} rows")
            _require_leader(lease, "obs alert stale resolve")
            _sw = await asyncio.to_thread(_obs_alerts.resolve_stale_events)
            if _sw.get("total"):
                log.info(f"Observability alerts stale sweep: {_sw}")
            _obs_loops.beat("obs_alert_retention")
        if loop.time() >= float(state.get("slo_next") or 0.0):
            _require_leader(lease, "obs slo evaluation")
            state["slo_next"] = loop.time() + _obs_slo.eval_interval_sec()
            try:
                _s = await asyncio.to_thread(_obs_slo.evaluate_all)
                if _s.get("firing") or _s.get("resolved"):
                    log.info(f"Observability SLO: {_s}")
                if _s.get("cleaned"):
                    log.info(f"Observability SLO snapshots cleaned: {_s['cleaned']} rows")
                _obs_loops.beat("obs_slo")
            except LeaseLostError:
                raise
            except Exception as e:
                log.warning(f"Observability SLO loop failed: {e}")
    except LeaseLostError:
        if _new:
            _obs_alerts.defer_unnotified_events(_new)
        raise


async def obs_rollup_tick(lease, state):
    from src.domains.insight.observability import metric_rollup as _obs_mrollup
    from src.domains.insight.observability import broker_ctrl_audit as _broker_audit
    from src.domains.runtime import llm_broker_revocations as _revocations
    from src.domains.insight.observability import llm_usage as _obs_llm_usage

    tick = int(state.get("tick") or 0)
    _require_leader(lease, "obs metric rollup")
    _s = await asyncio.to_thread(_obs_mrollup.catch_up, lock_lost=lambda: not lease.is_leader)
    if _s.get("minute_done") or _s.get("hour_done"):
        log.info(f"Observability metric rollup: {_s}")
    if tick % 60 == 0:
        _require_leader(lease, "obs metric rollup cleanup")
        await asyncio.to_thread(_obs_mrollup.cleanup)
    if tick % 1440 == 0:
        _require_leader(lease, "obs usage archive")
        _ar = await asyncio.to_thread(_obs_llm_usage.archive_old_usage)
        if _ar.get("archived"):
            log.info(f"Observability usage archive: {_ar}")
        _obs_loops.beat("obs_usage_archive")
        _require_leader(lease, "obs broker audit purge")
        try:
            await asyncio.to_thread(_broker_audit.purge_old_rows)
        except LeaseLostError:
            raise
        except Exception as _pe:
            log.warning(f"broker ctrl audit purge failed: {_pe}")
        _require_leader(lease, "obs revocations purge")
        try:
            await asyncio.to_thread(_revocations.purge_old_rows)
        except LeaseLostError:
            raise
        except Exception as _pe2:
            log.warning(f"broker revocations purge failed: {_pe2}")
        _require_leader(lease, "obs broker tokens purge")
        try:
            from src.domains.runtime import llm_broker_tokens as _bt
            _n = await asyncio.to_thread(_bt.purge_expired)
            if _n:
                log.info(f"llm-broker tokens purged rows={_n}")
        except LeaseLostError:
            raise
        except Exception as _pe3:
            log.warning(f"broker tokens purge failed: {_pe3}")