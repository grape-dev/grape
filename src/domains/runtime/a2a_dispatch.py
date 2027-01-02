from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from src.kernel.agent_roles import DEPLOY_TARGET, ENTRY_ROLE, role_to_legacy, to_role
from src.kernel.config import log
from src.kernel.opt_truncate import opt_truncate
from src.kernel.delivery_mode import (
    DELIVERY_MODE_FIELD, DELIVERY_MODE_SOURCE_FIELD,
)
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.db_registry import db_lock_held
from src.kernel.qa_delta_metrics import observe_dispatch as _observe_qa_delta_dispatch
from src.kernel.issue_ident import native_issue_number
from src.domains.runtime.a2a_repo_scope import (
    InvalidRepositoryError,
    normalize_a2a_repository,
)
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.domains.runtime.engine.qa_review_dispatch_guard import ancestor_memo_scope


# dispatch timeout 纯 env 驱动，无硬编默认值。
# GRAPE_A2A_DISPATCH_TIMEOUT 显式设置才生效；未设/None=禁用（不超时，wait_for 等到完成）。
# 数值口径：需 bus.emit(handoff) 端到端 p99 实测后收敛，登记于
# docs/issue-5418/pending-values.md 代登记节。
_DEFAULT_DISPATCH_TIMEOUT_SECONDS = None
_DEFAULT_TARGET_NODE = role_to_legacy(ENTRY_ROLE)


class A2ADispatchTimeout(RuntimeError):
    pass


def _dispatch_timeout_seconds() -> float | None:
    _env = os.environ.get("GRAPE_A2A_DISPATCH_TIMEOUT")
    if not _env:
        return None  # env 未设 = 禁用超时
    try:
        _v = float(_env)
    except Exception:
        return None
    return _v if _v > 0 else None


_HANDOFF_DEFER_EXECUTOR = ThreadPoolExecutor(max_workers=2,
                                             thread_name_prefix="a2a-handoff")


def _requeue_after_deferred_failure(seq: int, err: Exception) -> None:
    try:
        from src.domains.runtime.pipeline.event_pipeline import _requeue_queued_event
        _requeue_queued_event(
            seq, f"A2A deferred handoff emit failed: {str(err)[:150]}")
    except Exception as _re:
        log.warning(f"A2A deferred handoff requeue failed seq={seq}: {_re}")


def _emit_handoff_deferred(bus, handoff_event, seq: int) -> None:
    def _run() -> None:
        import asyncio as _a
        try:
            _a.run(bus.emit(handoff_event))
        except Exception as e:
            log.warning(f"A2A deferred handoff emit failed seq={seq}: {e}")
            _requeue_after_deferred_failure(seq, e)

    try:
        _HANDOFF_DEFER_EXECUTOR.submit(_run)
    except Exception as e:
        log.warning(f"A2A deferred handoff submit failed seq={seq}: {e}")
        _requeue_after_deferred_failure(seq, e)


def _run_handoff_emit_bounded(bus, handoff_event) -> None:
    import asyncio as _a
    _timeout = _dispatch_timeout_seconds()
    loop = _a.new_event_loop()
    try:
        _a.set_event_loop(loop)
        loop.run_until_complete(_a.wait_for(bus.emit(handoff_event), timeout=_timeout))
    except _a.TimeoutError as _te:
        raise A2ADispatchTimeout(
            f"agent/handoff dispatch timed out after {_timeout}s") from _te
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        try:
            _a.set_event_loop(None)
        except Exception:
            pass
        loop.close()


def _scene_strict_dispatch() -> bool:
    return str(os.environ.get("GRAPE_DISPATCH_SCENE_STRICT", "0")).strip().lower() in (
        "1", "true", "yes", "on")


def _resolve_event_payload(event, evt) -> dict:
    dragged = {}
    if isinstance(evt, dict) and isinstance(evt.get("payload"), dict):
        dragged = dict(evt["payload"])
    seq = int(getattr(event, "seq", 0) or 0)
    if not seq:
        return dragged
    try:
        from src.domains.runtime import public as _runtime_public

        loaded = _runtime_public.event_payload(seq)
        if loaded:
            dragged.update(loaded)
    except Exception as exc:
        log.warning(f"agent/handoff listener: load event payload failed seq={seq}: {exc}")
    return dragged


def _advance_auto_advance_stage(event, evt) -> None:
    payload = _resolve_event_payload(event, evt)
    guard = payload.get("stage_guard") if isinstance(payload, dict) else None
    if not isinstance(guard, dict):
        return
    from_stage = str(guard.get("from") or "").strip()
    to_stage = str(guard.get("to") or "").strip()
    repo_key = getattr(event, "repo_key", "") or ""
    issue_id = getattr(event, "issue_id", "") or ""
    if not from_stage or not to_stage or from_stage == to_stage or not repo_key or not issue_id:
        return
    try:
        from src.api.session_store import get_issue_stage, set_issue_stage
        cur = (get_issue_stage(repo_key, issue_id) or {}).get("stage") or ""
        if cur != from_stage:
            log.info(f"agent/handoff listener: auto-advance stage not '{from_stage}' "
                     f"(now='{cur}'), skip advance seq={getattr(event, 'seq', 0)}")
            return
        set_issue_stage(repo_key, issue_id, to_stage, to_stage, a2a_seq=getattr(event, "seq", 0))
        log.info(f"agent/handoff listener: auto-advance stage {from_stage}->{to_stage} "
                 f"issue={issue_id} seq={getattr(event, 'seq', 0)}")
    except Exception as exc:
        log.warning(f"agent/handoff listener: auto-advance stage failed "
                    f"issue={issue_id}: {exc}")


def _record_dispatch_not_confirmed(event, payload: dict, evt, target_agent: str,
                                   node_id: str, reason: str, code: str,
                                   phase: str, attribution: dict | None = None) -> None:
    seq = int(getattr(event, "seq", 0) or 0)
    repo_key = getattr(event, "repo_key", "") or ""
    issue_id = getattr(event, "issue_id", "") or ""
    state = _resolve_event_payload(event, evt)
    if state.get("aggregate_recheck"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                _requeue_or_degrade_aggregate_recheck,
            )
            _requeue_or_degrade_aggregate_recheck(
                seq, repo_key,
                target_agent or getattr(event, "agent_type", "") or "",
                issue_id, state, reason, code,
            )
            return
        except Exception as exc:
            log.warning(f"agent/handoff listener: aggregate recheck requeue failed "
                        f"seq={seq}: {exc}")
    attribution = attribution or {}
    try:
        from src.domains.runtime.pipeline.event_pipeline import _fail_event
        from src.domains.runtime.engine.a2a_dispatch_compensate import (
            compensation_marker, manual_redispatch_hint)
        _ref_seq = ((payload or {}).get("evt") or {}).get("ref_seq") \
            or (payload or {}).get("ref_seq") or 0
        _comp = compensation_marker(seq)
        _comp_attempted = bool(_comp.get("attempts"))
        _comp_outcome = str(_comp.get("outcome") or "")
        _comp_exhausted = _comp_attempted and _comp_outcome in (
            "failed", "exception", "unknown", "blocked", "")
        _comp_error = str(_comp.get("error") or "")
        if _comp_exhausted and _comp_error and _comp_error not in reason:
            reason = f"{reason}；补偿失败：{_comp_error[:200]}"
        _fail_event(
            seq, reason,
            diag={
                "code": code,
                "target_stage": target_agent,
                "target_node": node_id,
                "phase": phase,
                "ref_seq": _ref_seq,
                "retryable": True,
                "suggested_action": (
                    "使用同一 payload 重试；若目标引擎不可达事件将持久排队，"
                    "或按建议命令人工重派"),
                "module": attribution.get("module", ""),
                "port": attribution.get("port", ""),
                "first_frame": attribution.get("first_frame", ""),
                "manual_redispatch_required": True,
                "compensation_attempted": _comp_attempted,
                "compensation_exhausted": _comp_exhausted,
                "suggested_command": manual_redispatch_hint(seq),
                "compensation": _comp,
            },
        )
    except Exception as exc:
        log.warning(f"agent/handoff listener _fail_event failed: {exc}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(seq, "failed")
        except Exception as e:
            log.debug(f"a2a_dispatch: update_event_status({seq}, failed) fallback failed: {e}")


def _attribution_from_message(message: str) -> dict:
    try:
        from src.kernel.assembly_selfcheck import extract_from_message
        return extract_from_message(message)
    except Exception:
        return {}


def _attribution_from_exception(exc: BaseException) -> dict:
    try:
        from src.kernel.assembly_selfcheck import attribution_for_exception
        return attribution_for_exception(exc)
    except Exception:
        return {}


_ENGINE_UNREACHABLE_MARKERS = (
    "no engine available", "no available engine", "engine_unavailable",
    "engines all offline", "all offline", "引擎全部离线", "引擎离线",
    "目标引擎不可用", "engine not online", "unreachable", "connection refused",
    "timed out", "connecterror",
)


def _looks_engine_unreachable(message: str) -> bool:
    text = str(message or "").lower()
    return any(marker in text for marker in _ENGINE_UNREACHABLE_MARKERS)


def _requeue_on_engine_unreachable(queue_requested: bool, queue_explicit: bool,
                                   from_queue_drain: bool = False) -> bool:
    if from_queue_drain:
        return False
    return bool(queue_requested) or not bool(queue_explicit)


def _dispatch_fail_diag(code: str, *, agent_name: str = "", node_id: str = "",
                        phase: str = "dispatch", ref_seq: int = 0,
                        retryable: bool = True,
                        suggested_action: str = "") -> dict:
    return {
        "code": code,
        "target_stage": agent_name,
        "target_node": node_id or agent_name,
        "phase": phase,
        "ref_seq": int(ref_seq or 0),
        "retryable": bool(retryable),
        "suggested_action": suggested_action or "确认目标引擎在线后使用同一 payload 重试",
        "manual_redispatch_required": True,
    }


def _queued_dispatch_response(seq: int, agent_name: str, info: dict, reason: str,
                              message: str, retryable: bool | None = None,
                              retry_after_ms: int | None = None,
                              summary: dict | None = None,
                              items: list | None = None) -> dict:
    resp = {
        "status": "queued", "seq": int(seq or 0), "agent": agent_name,
        "skipped": "queued", "queued": True,
        "queue_seq": int(info.get("queue_seq") or seq or 0),
        "queued_count": 1,
        "handoff_result": "ok",
        "reason": reason,
        "queue_expires_at": info.get("expires_at") or "",
        "message": message,
    }
    if retryable is not None:
        resp["retryable"] = retryable
    if retry_after_ms is not None:
        resp["retry_after_ms"] = retry_after_ms
    if summary is not None:
        resp["summary"] = summary
    if items is not None:
        resp["items"] = items
    return resp


def requeue_a2a_on_engine_unreachable(
        repo_key: str, seq: int, agent_name: str, evt: dict, issue_number="",
        reason: str = "engine_unreachable", runtime_id: int = 0, backend: str = "",
        skill_name: str = "", skill_id: int = 0, skill_path: str = "",
        defer_seconds: float = 0) -> dict | None:
    from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
    info = requeue_a2a_event_engine_unreachable(
        int(seq or 0), reason=reason or "engine_unreachable",
        dispatch_evt=evt if isinstance(evt, dict) else None,
        runtime_id=runtime_id, backend=backend, skill_name=skill_name,
        skill_id=skill_id, skill_path=skill_path, defer_seconds=defer_seconds)
    if not info:
        return None
    return _queued_dispatch_response(
        seq, agent_name, info, reason or "engine_unreachable",
        "目标引擎当前不可达；事件已进入持久排队，引擎恢复后自动续投，无需人工 redispatch")


def _a2a_capacity_busy_response(repo_key: str, seq: int, agent_name: str, evt: dict,
                               issue_number="", reason: str = "engine_capacity_busy",
                               runtime_id: int = 0, backend: str = "",
                               skill_name: str = "", skill_id: int = 0,
                               skill_path: str = "") -> dict:
    q = requeue_a2a_on_engine_unreachable(
        repo_key, seq, agent_name, evt, issue_number, reason,
        runtime_id=runtime_id, backend=backend, skill_name=skill_name,
        skill_id=skill_id, skill_path=skill_path, defer_seconds=30)
    if q:
        return q
    log.warning(f"A2A #4516: capacity busy requeue failed seq={seq}, skip round")
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(
                int(seq), "skipped",
                result=(f"engine_capacity_busy: {reason}")[:500])
        except Exception as _ue:
            log.warning(f"A2A #4516: mark capacity busy skipped failed seq={seq}: {_ue}")
    return {"status": "skipped", "seq": int(seq or 0),
            "agent": agent_name, "skipped": "engine_capacity_busy",
            "reason": reason}


def requeue_a2a_on_rate_limited(
        repo_key: str, seq: int, agent_name: str, evt: dict,
        admission: dict | None = None, runtime_id: int = 0, backend: str = "",
        skill_name: str = "", skill_id: int = 0, skill_path: str = "") -> dict | None:
    from src.domains.runtime.event_store import (
        requeue_a2a_event_engine_unreachable)
    admission = admission or {}
    batch_interval_ms = int(admission.get("batch_interval_ms") or 0)
    retry_after_ms = int(admission.get("retry_after_ms") or batch_interval_ms)
    defer_seconds = max(0.0, retry_after_ms / 1000.0)
    reason = ("rate_limited: "
              f"limit={admission.get('limit') or '-'}/"
              f"{admission.get('window_sec') or '-'}s")
    info = requeue_a2a_event_engine_unreachable(
        int(seq or 0), reason=reason,
        dispatch_evt=evt if isinstance(evt, dict) else None,
        runtime_id=runtime_id, backend=backend, skill_name=skill_name,
        skill_id=skill_id, skill_path=skill_path,
        queue_kind="rate_limited", defer_seconds=defer_seconds)
    if not info:
        return None
    from src.kernel.handoff_metrics import observe_rate_limit
    observe_rate_limit("queued")
    return _queued_dispatch_response(
        seq, agent_name, info, reason,
        "出站派发已达窗口上限，事件已进入持久排队，按批间隔自动续投，无需人工 redispatch",
        retryable=True,
        retry_after_ms=retry_after_ms,
        summary={"dispatched": 0, "queued": 1, "cancelled": 0, "failed": 0},
        items=[{"seq": int(seq or 0), "status": "queued", "reason": reason}])


def _engine_unreachable_reason(repo_key: str, agent_name: str, evt: dict,
                               issue_number="", runtime_id: int = 0,
                               target_scene_id: str = "") -> str:
    try:
        from src.domains.runtime.engine.engine_select import resolve_directive_engine
        _payload = evt.get("payload") if isinstance(evt, dict) else {}
        _payload = _payload if isinstance(_payload, dict) else {}
        _scene_id = target_scene_id
        _scene_uid = 0
        if not _scene_id and issue_number:
            try:
                from src.api.session_store import get_issue_scene
                _sid, _scene_uid = get_issue_scene(repo_key, f"#{issue_number}")
                _scene_id = _sid or ""
            except Exception:
                _scene_id = ""
        _scene_id = _scene_id or "default"
        _directive = resolve_directive_engine(
            _payload.get("engine_config"), repo_key, agent_name,
            user_id=_scene_uid, scene_id=_scene_id)
        if _directive and _directive.get("hit"):
            _rid = int(_directive.get("runtime_id") or 0)
            if _rid:
                try:
                    from src.domains.runtime import public as _rt_public
                    if not _rt_public.runtime_heartbeat_alive_any(_rid):
                        return (f"定向引擎不可达（runtime_id={_rid}，"
                                f"engine={_directive.get('engine_name') or '-'}）")
                except Exception as _he:
                    log.warning(f"A2A #5418: directed engine heartbeat check failed: {_he}")
            return ""
        from src.domains.runtime.pipeline.event_pipeline import _scene_pool_gate
        _mode, _gate_payload, _gate_fail = _scene_pool_gate(
            _scene_id, agent_name, repo_key=repo_key, user_id=_scene_uid)
        if _mode == "pool":
            _pool = (_gate_payload or {}).get("pool_engine_ids")
            if _pool is None:
                return (f"场景绑定的引擎全部离线（scene={_scene_id}，"
                        f"agent={agent_name}）")
    except Exception as exc:
        log.debug(f"A2A #5418: engine unreachable preflight failed: {exc}")
    return ""


async def _on_handoff_dispatch(event):
    from src.api.pipeline_executor import dispatch_node
    from src.domains.runtime.engine.a2a_dispatch_compensate import (
        is_dispatch_cancelled, record_dispatch_cancelled)

    payload = event.payload or {}
    target_agent = payload.get("target_agent", event.agent_type)
    skill_name = payload.get("skill", "")
    skill_id = payload.get("skill_id", 0)
    skill_path = payload.get("skill_path", "")
    runtime_id = payload.get("runtime_id", 0)
    scene_id = payload.get("scene_id", "default")
    scene_user_id = payload.get("scene_user_id", 0)
    node_id = payload.get("node_id", target_agent)
    evt = payload.get("evt", {})
    queue_requested = bool(payload.get("queue"))
    queue_explicit = bool(payload.get("queue_explicit"))

    log.info(f"agent/handoff listener: dispatching {target_agent} (node={node_id}, scene={scene_id}, uid={scene_user_id})")

    async def _run_dispatch():
        return await dispatch_node(
            scene_id=scene_id,
            node_id=node_id,
            repo_key=event.repo_key,
            issue_id=event.issue_id,
            event_seq=event.seq,
            evt=evt,
            skill_name=skill_name,
            skill_id=skill_id,
            skill_path=skill_path,
            runtime_id=runtime_id,
            pool_tag=target_agent,
            user_id=scene_user_id,
        )

    async def _try_compensate():
        from src.domains.runtime.engine.a2a_dispatch_compensate import (
            claim_dispatch_compensation, record_compensation_outcome)
        _state = _resolve_event_payload(event, evt)
        _idem = str(_state.get("idempotency_key")
                    or (evt or {}).get("idempotency_key") or "")
        if not claim_dispatch_compensation(event.seq, _idem):
            return None
        log.info(f"agent/handoff listener: compensating dispatch once "
                 f"seq={event.seq} agent={target_agent} idem={_idem or '-'}")
        try:
            _cres = await _run_dispatch()
        except Exception as _ce:
            record_compensation_outcome(event.seq, "exception", error=str(_ce))
            log.warning(f"agent/handoff listener: compensation raised seq={event.seq}: {_ce}")
            return {"status": "failed", "error": str(_ce)}
        _cstatus = str((_cres or {}).get("status") or "").lower()
        record_compensation_outcome(
            event.seq, _cstatus or "unknown", status=_cstatus,
            error=str((_cres or {}).get("error") or "")[:500])
        log.info(f"agent/handoff listener: compensation result seq={event.seq} "
                 f"status={_cstatus or 'unknown'}")
        return _cres

    try:
        result = await _run_dispatch()
        log.info(f"agent/handoff listener: result={result}")
        status = str((result or {}).get("status") or "").lower()
        if status == "failed":
            _err = result.get("error") or result.get("errors") or "dispatch_node 返回 failed"
            if isinstance(_err, list):
                _err = "; ".join(str(x) for x in _err)
            if is_dispatch_cancelled(status, _err, result.get("reason")):
                record_dispatch_cancelled(
                    event.seq,
                    f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}）：{str(_err)[:200]}",
                    target_agent=target_agent)
                return
            _state = _resolve_event_payload(event, evt)
            if (not _state.get("aggregate_recheck")
                    and _requeue_on_engine_unreachable(queue_requested, queue_explicit)
                    and _looks_engine_unreachable(str(_err))):
                _q_resp = requeue_a2a_on_engine_unreachable(
                    event.repo_key, event.seq, target_agent, evt,
                    str(event.issue_id or "").lstrip("#"),
                    f"A2A 交办派发失败（target={target_agent}, node={node_id}）："
                    f"{str(_err)[:200]}",
                    runtime_id=runtime_id, backend=str(payload.get("backend") or ""),
                    skill_name=str(skill_name or ""), skill_id=int(skill_id or 0),
                    skill_path=str(skill_path or ""))
                if _q_resp:
                    log.info(f"agent/handoff listener: engine unreachable -> "
                             f"queued seq={event.seq} target={target_agent}")
                    return
            _comp = await _try_compensate()
            if _comp and str((_comp or {}).get("status") or "").lower() == "dispatched":
                _advance_auto_advance_stage(event, evt)
                return
            _record_dispatch_not_confirmed(
                event, payload, evt, target_agent, node_id,
                f"A2A 交办派发失败（target={target_agent}, node={node_id}）：{str(_err)[:200]}",
                "a2a_dispatch_failed", "dispatch",
                _attribution_from_message(str(_err)),
            )
        elif status == "dispatched":
            _advance_auto_advance_stage(event, evt)
        else:
            if is_dispatch_cancelled(status, result.get("reason"),
                                     result.get("error")):
                record_dispatch_cancelled(
                    event.seq,
                    f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}, "
                    f"status={status or 'unknown'}）：{str(result)[:200]}",
                    target_agent=target_agent)
                return
            log.warning(f"agent/handoff listener: dispatch not confirmed "
                        f"status={status or 'unknown'} target={target_agent} node={node_id}")
            _record_dispatch_not_confirmed(
                event, payload, evt, target_agent, node_id,
                f"A2A 交办未确认派发（target={target_agent}, node={node_id}, "
                f"status={status or 'unknown'}）：{str(result)[:150]}",
                "a2a_dispatch_blocked", "dispatch",
                _attribution_from_message(str(result)[:300]),
            )
    except Exception as e:
        log.warning(f"agent/handoff listener failed: {e}")
        if is_dispatch_cancelled(str(e)):
            record_dispatch_cancelled(
                event.seq,
                f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}）：{str(e)[:200]}",
                target_agent=target_agent)
            return
        _state = _resolve_event_payload(event, evt)
        if (not _state.get("aggregate_recheck")
                and _requeue_on_engine_unreachable(queue_requested, queue_explicit)
                and _looks_engine_unreachable(str(e))):
            _q_resp = requeue_a2a_on_engine_unreachable(
                event.repo_key, event.seq, target_agent, evt,
                str(event.issue_id or "").lstrip("#"),
                f"A2A 交办派发异常（target={target_agent}, node={node_id}）：{str(e)[:200]}",
                runtime_id=runtime_id, backend=str(payload.get("backend") or ""),
                skill_name=str(skill_name or ""), skill_id=int(skill_id or 0),
                skill_path=str(skill_path or ""))
            if _q_resp:
                log.info(f"agent/handoff listener: exception -> queued "
                         f"seq={event.seq} target={target_agent}")
                return
        _comp = await _try_compensate()
        if _comp and str((_comp or {}).get("status") or "").lower() == "dispatched":
            _advance_auto_advance_stage(event, evt)
            return
        _record_dispatch_not_confirmed(
            event, payload, evt, target_agent, node_id,
            f"A2A 交办派发异常（target={target_agent}, node={node_id}）：{str(e)[:200]}",
            "a2a_dispatch_exception", "exception",
            _attribution_from_exception(e),
        )


def _takeover_binding(repo_key: str, issue_number, agent_name: str) -> tuple[list, list]:
    from src.api.session_store import get_issue_scene
    from src.domains.mgmt.public import get_node_by_tag
    _scene_id, _scene_uid = get_issue_scene(repo_key, f"#{issue_number}")
    _node = get_node_by_tag(_scene_id or "default", agent_name,
                            repo_key=repo_key, user_id=_scene_uid)
    _node_engine_ids = (_node or {}).get("engine_runtime_ids") or []
    if not _node_engine_ids:
        return [], []
    from src.domains.runtime.engine.local_claimer import _local_direct_engine_ids
    return _node_engine_ids, _local_direct_engine_ids()


def _maybe_pre_dispatch_hold(repo_key: str, seq: int, agent_name: str, evt: dict,
                             issue_number, skill_name: str, skill_id: int,
                             skill_path: str, backend: str, allow_queue,
                             force: bool = False, reissue: bool = False) -> dict | None:
    try:
        from src.domains.runtime.engine.takeover_window import (
            HOLD_RUNNING_REASON, WINDOW_PASSED_REASON,
            allow_queue_enabled, hold_response, pre_dispatch_plan,
        )
        if force or reissue:
            return None
        if not allow_queue_enabled(allow_queue):
            return None
        if not repo_key or not seq or not issue_number:
            return None
        _node_engine_ids, _local_ids = _takeover_binding(repo_key, issue_number, agent_name)
        if not _node_engine_ids:
            return None
        plan = pre_dispatch_plan(
            repo_key, seq, f"#{issue_number}", agent_name,
            _node_engine_ids, _local_ids, allow_queue=True)
        action = str((plan or {}).get("action") or "")
        if action == "already_held":
            _record_takeover(repo_key, issue_number, agent_name,
                             "already_held", plan)
            return dict(plan, status="held", seq=int(seq or 0),
                        allow_queue=True)
        if action == HOLD_RUNNING_REASON:
            from src.api.a2a_terminal_guard import hold_running_response
            _record_takeover(repo_key, issue_number, agent_name,
                             HOLD_RUNNING_REASON, plan)
            _resp = hold_running_response(
                agent_name,
                placeholder_task_id=plan.get("placeholder_task_id") or "",
                window_seconds=plan.get("window_seconds") or 0)
            _resp["seq"] = int(seq or 0)
            return _resp
        if action == WINDOW_PASSED_REASON:
            from src.api.a2a_terminal_guard import window_passed_response
            _record_takeover(repo_key, issue_number, agent_name,
                             WINDOW_PASSED_REASON, plan)
            _resp = window_passed_response(
                agent_name, event_status=plan.get("event_status") or "",
                window_seconds=plan.get("window_seconds") or 0,
                detail=plan.get("reason") or "")
            _resp["seq"] = int(seq or 0)
            return _resp
        if action == "needs_hold":
            from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task
            import json as _json
            _rid = int(plan.get("runtime_id") or 0)
            if not _rid:
                return None
            _tid = _enqueue_pipeline_task(
                repo_key, seq, agent_name, backend or "", skill_name, evt,
                skill_id, skill_path or "", _rid,
                f"#{issue_number}" if issue_number else "",
                takeover_placeholder=True,
                placeholder_engine_ids=_json.dumps([_rid]),
            )
            if not _tid:
                log.warning(f"A2A #4360: hold placeholder creation failed seq={seq} "
                            f"agent={agent_name}, fallback to normal dispatch")
                return None
            result = hold_response(
                repo_key, seq, f"#{issue_number}", agent_name, _tid, _rid,
                window_seconds=plan.get("window_seconds") or 0,
                notice="pre-dispatch hold created for local bound engine takeover")
            _record_takeover(repo_key, issue_number, agent_name, "held", result)
            log.info(f"A2A #4360: pre-dispatch hold seq={seq} agent={agent_name} "
                     f"task={_tid} runtime={_rid} window={result.get('window_seconds')}s")
            return result
        return None
    except Exception as _he:
        log.warning(f"A2A #4360: pre-dispatch hold check failed seq={seq}: {_he}")
        return None


def _record_takeover(repo_key: str, issue_number, agent_name: str,
                     reason: str, plan: dict) -> None:
    try:
        from src.api.a2a_dispatch_guard import record_takeover_window
        _detail = (f"target={agent_name} seq={plan.get('event_seq') or ''} "
                   f"active_key={plan.get('active_key') or ''} "
                   f"placeholder={plan.get('placeholder_task_id') or ''} "
                   f"window={plan.get('window_seconds') or 0}s")
        record_takeover_window(repo_key, issue_number, agent_name, reason, detail=_detail)
    except Exception as _ae:
        log.warning(f"A2A #4360: record takeover window failed: {_ae}")


def _target_branch_for_base_sha(repo_key: str, payload: dict,
                                persisted: dict, evt: dict) -> str:
    keys = ("target_base_ref", "target_branch", "base_branch", "work_branch")
    for source in (payload, persisted):
        if not isinstance(source, dict):
            continue
        for key in keys:
            val = str(source.get(key) or "").strip()
            if val:
                return val
    issue_ref = str(payload.get("issue_number")
                    or persisted.get("issue_number")
                    or (evt or {}).get("issue_id") or "").strip()
    try:
        from src.api.session_store import get_scene_work_branch
        scene_id = str(payload.get("target_scene_id")
                       or payload.get("scene_id")
                       or persisted.get("target_scene_id")
                       or "").strip()
        return str(get_scene_work_branch(
            repo_key, scene_id=scene_id, issue_id=issue_ref) or "").strip()
    except Exception as exc:
        log.debug(f"A2A base sha: scene work branch lookup failed "
                  f"repo={repo_key}: {exc}")
        return ""


def _explicit_target_ref(payload: dict, persisted: dict) -> str:
    keys = ("target_base_ref", "target_branch", "base_branch", "work_branch")
    for source in (payload, persisted):
        if not isinstance(source, dict):
            continue
        for key in keys:
            val = str(source.get(key) or "").strip()
            if val:
                return val
    return ""


def _scene_work_branch_for_dispatch(repo_key: str, payload: dict, persisted: dict,
                                    evt: dict) -> str:
    issue_ref = str(payload.get("issue_number")
                    or persisted.get("issue_number")
                    or (evt or {}).get("issue_id") or "").strip()
    scene_id = str(payload.get("target_scene_id")
                   or payload.get("scene_id")
                   or persisted.get("target_scene_id")
                   or "").strip()
    try:
        from src.api.session_store import get_scene_work_branch
        return str(get_scene_work_branch(
            repo_key, scene_id=scene_id, issue_id=issue_ref) or "").strip()
    except Exception as exc:
        log.debug(f"A2A baseline: scene work branch lookup failed "
                  f"repo={repo_key}: {exc}")
        return ""


def _injected_work_branch(payload: dict, persisted: dict, evt: dict) -> str:
    for source in (payload, persisted, (evt or {}).get("_env_extra")):
        if isinstance(source, dict):
            val = str(source.get("GRAPE_WORK_BRANCH") or "").strip()
            if val:
                return val
    return ""


def _write_baseline_annotation(payload: dict, evt: dict, resolution: dict) -> dict:
    if not resolution:
        return {}
    try:
        from src.kernel.baseline_resolution import baseline_annotation
        fields = baseline_annotation(resolution)
    except Exception as exc:
        log.warning(f"A2A baseline: annotate failed: {exc}")
        return {}
    if not fields:
        return {}
    payload.update(fields)
    if isinstance(evt, dict):
        evt_payload = evt.get("payload")
        if isinstance(evt_payload, dict):
            evt_payload.update(fields)
    return fields


def _needs_base_sha_resolution(payload: dict, persisted: dict, evt: dict,
                               target_branch: str, agent_name: str = "") -> bool:
    from src.kernel.sha_snapshot import (
        SNAPSHOT_FIELD, SNAPSHOT_UNRESOLVED_FIELD, is_applicable_card,
    )
    view = {}
    for source in (persisted, payload):
        if isinstance(source, dict):
            view.update(source)
    if not is_applicable_card(agent_name, view):
        return False
    for source in (payload, persisted):
        if not isinstance(source, dict):
            continue
        if source.get(SNAPSHOT_FIELD) or source.get(SNAPSHOT_UNRESOLVED_FIELD):
            return True
    if str(agent_name or "").strip().lower() != "coding":
        return False
    return bool(target_branch
                or payload.get("issue_number") or persisted.get("issue_number")
                or (evt or {}).get("issue_id"))


def _apply_base_snapshot(payload: dict, persisted: dict, fields: dict,
                         *, seq: int, agent_name: str) -> None:
    from src.kernel.sha_snapshot import (
        REDISPATCH_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD,
        SNAPSHOT_NOT_APPLICABLE_FIELD, SNAPSHOT_SOURCE_FIELD,
        SNAPSHOT_UNRESOLVED_FIELD,
        clear_base_sha_mismatch, detect_mismatch, mark_base_sha_mismatch,
    )
    from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc

    if fields.get(SNAPSHOT_NOT_APPLICABLE_FIELD):
        fields[SNAPSHOT_UNRESOLVED_FIELD] = False
        fields[SNAPSHOT_ERROR_FIELD] = ""
        return
    prev_base = str(payload.get(SNAPSHOT_FIELD)
                    or persisted.get(SNAPSHOT_FIELD) or "").strip()
    prev_unresolved = bool(payload.get(SNAPSHOT_UNRESOLVED_FIELD)
                           or persisted.get(SNAPSHOT_UNRESOLVED_FIELD))
    new_base = str(fields.get(SNAPSHOT_FIELD) or "").strip()
    unresolved = bool(fields.get(SNAPSHOT_UNRESOLVED_FIELD))
    if prev_base and new_base:
        mm = detect_mismatch(prev_base, new_base)
        if mm["mismatch"]:
            fields.update(mark_base_sha_mismatch(
                None, prev_base, new_base, redispatch=True))
            fields[SNAPSHOT_FIELD] = new_base
            _metrics_sha_inc("apply", "base_sha_mismatch")
        else:
            cleared = clear_base_sha_mismatch(payload, persisted)
            if cleared:
                fields.update(cleared)
                _metrics_sha_inc("apply", "base_sha_mismatch_cleared")
    elif prev_base and not new_base:
        fields[SNAPSHOT_FIELD] = prev_base
        fields[SNAPSHOT_SOURCE_FIELD] = str(
            persisted.get(SNAPSHOT_SOURCE_FIELD)
            or fields.get(SNAPSHOT_SOURCE_FIELD) or "")
        fields[SNAPSHOT_UNRESOLVED_FIELD] = True
        payload.setdefault(SNAPSHOT_FIELD, prev_base)
        payload[SNAPSHOT_UNRESOLVED_FIELD] = True
        _metrics_sha_inc("apply", "base_sha_unresolved")
    elif not prev_base and unresolved:
        payload[SNAPSHOT_UNRESOLVED_FIELD] = True
        _metrics_sha_inc("apply", "base_sha_unresolved")
    if new_base and prev_unresolved:
        fields[REDISPATCH_FIELD] = True
        fields[SNAPSHOT_UNRESOLVED_FIELD] = False
        fields[SNAPSHOT_ERROR_FIELD] = ""
        _metrics_sha_inc("apply", "base_sha_unresolved_refreshed")


def apply_a2a_sha_authority(repo_key: str, seq: int, agent_name: str,
                            evt: dict, payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    context = str(payload.get("context") or "")
    from src.domains.runtime.engine.a2a_sha_authority import normalize_pr_ref
    pr_number = normalize_pr_ref(payload.get("pr_number"))
    _persisted: dict = {}
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime import public as _rt_public
            _persisted = _rt_public.event_payload(int(seq)) or {}
        except Exception as exc:
            log.debug(f"A2A sha authority: load persisted payload failed seq={seq}: {exc}")
    _target_branch = _target_branch_for_base_sha(repo_key, payload, _persisted, evt)
    _scene_wb = ""
    _injected_wb = ""
    _explicit_ref = ""
    _baseline_resolution = None
    if not str(pr_number or "").strip():
        from src.kernel.baseline_resolution import resolve_dispatch_baseline
        _scene_wb = _scene_work_branch_for_dispatch(repo_key, payload, _persisted, evt)
        _injected_wb = _injected_work_branch(payload, _persisted, evt)
        _explicit_ref = _explicit_target_ref(payload, _persisted)
        try:
            _baseline_resolution = resolve_dispatch_baseline(
                delivery_ref=_scene_wb, work_branch=_injected_wb,
                target_base_ref=_explicit_ref)
        except Exception as exc:
            log.warning(f"A2A baseline: resolve failed seq={seq} "
                        f"agent={agent_name}: {exc}")
            _baseline_resolution = None
        if _baseline_resolution and _baseline_resolution.get("target_base_ref"):
            _target_branch = _baseline_resolution["target_base_ref"]
    if not str(pr_number or "").strip():
        from src.kernel.sha_snapshot import (
            is_applicable_card, not_applicable_snapshot_fields,
        )
        _view = {}
        for _src in (_persisted, payload):
            if isinstance(_src, dict):
                _view.update(_src)
        if not is_applicable_card(agent_name, _view):
            _na_fields = not_applicable_snapshot_fields(_target_branch)
            payload.update(_na_fields)
            if isinstance(evt, dict) and isinstance(evt.get("payload"), dict):
                evt["payload"].update(_na_fields)
            if int(seq or 0) > 0:
                try:
                    from src.domains.runtime.event_store import merge_event_payload
                    merge_event_payload(int(seq), dict(_na_fields))
                except Exception as exc:
                    log.warning(f"A2A base sha not_applicable: merge failed "
                                f"seq={seq}: {exc}")
            from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
            _metrics_sha_inc("apply", "not_applicable")
            return _na_fields
        if not _needs_base_sha_resolution(
                payload, _persisted, evt, _target_branch, agent_name):
            from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
            _metrics_sha_inc("apply", "skipped")
            if str(agent_name or "").strip().lower() == "coding":
                _write_baseline_annotation(payload, evt, _baseline_resolution)
            return {}
    context_generated_at = (str(payload.get("context_generated_at") or "")
                            or str(_persisted.get("context_generated_at") or ""))
    from src.kernel.sha_snapshot import SNAPSHOT_FIELD, SNAPSHOT_REF_FIELD
    _existing_base_sha = str(payload.get(SNAPSHOT_FIELD)
                             or _persisted.get(SNAPSHOT_FIELD) or "").strip()
    _existing_base_ref = str(payload.get(SNAPSHOT_REF_FIELD)
                             or _persisted.get(SNAPSHOT_REF_FIELD) or "").strip()
    _issue_anchor = str(payload.get("issue_number")
                        or _persisted.get("issue_number") or "").strip().lstrip("#")
    if not _issue_anchor:
        _evt_iid = str((evt or {}).get("issue_id") or "").strip()
        if _evt_iid and not _evt_iid.startswith("#pr_"):
            _issue_anchor = _evt_iid.lstrip("#")
    if not _existing_base_sha and _issue_anchor:
        from src.domains.runtime.event_store import reuse_issue_base_snapshot
        _existing_base_sha, _existing_base_ref = reuse_issue_base_snapshot(
            repo_key, _issue_anchor,
            existing_sha=_existing_base_sha, existing_ref=_existing_base_ref,
            exclude_seq=int(seq or 0), target_ref=_target_branch)
    try:
        from src.domains.runtime.engine.repogit import (
            resolve_issue_open_pr_base as _open_pr_base,
            resolve_repo_default_branch as _default_branch,
        )
    except Exception as _rb_e:
        log.warning(f"A2A sha authority: base resolvers unavailable seq={seq}: {_rb_e}")
        _open_pr_base = None
        _default_branch = None
    from src.domains.runtime.pipeline.event_pipeline import PR_REVIEW_ANCHOR_SHA_FIELD
    _delivery_anchor = str((evt or {}).get(PR_REVIEW_ANCHOR_SHA_FIELD) or "").strip()
    try:
        from src.domains.runtime.engine.a2a_sha_authority import (
            build_sha_authority_payload,
        )
        info = build_sha_authority_payload(
            context, pr_number, repo_key, agent_name,
            context_generated_at=context_generated_at,
            capture_base=True,
            target_branch=_target_branch,
            existing_base_sha=_existing_base_sha,
            existing_base_ref=_existing_base_ref,
            issue_number=_issue_anchor,
            open_pr_resolver=_open_pr_base,
            default_branch_resolver=_default_branch,
            delivery_anchor_sha=_delivery_anchor)
    except Exception as exc:
        log.warning(f"A2A sha authority: build failed seq={seq} agent={agent_name}: {exc}")
        from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
        _metrics_sha_inc("apply", "build_failed")
        return {}
    if not info:
        from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
        _metrics_sha_inc("apply", "no_info")
        return {}
    fields = {k: v for k, v in info.items() if k != "context"}
    if _baseline_resolution is not None:
        try:
            from src.kernel.baseline_resolution import (
                baseline_annotation, resolve_dispatch_baseline,
            )
            _baseline_resolution = resolve_dispatch_baseline(
                delivery_ref=_scene_wb, work_branch=_injected_wb,
                target_base_ref=_explicit_ref,
                resolved_sha=fields.get("target_base_sha") or "",
                sha_source=fields.get("target_base_sha_source") or "",
                sha_error=fields.get("target_base_sha_error") or "")
            fields.update(baseline_annotation(_baseline_resolution))
        except Exception as exc:
            log.warning(f"A2A baseline: annotate failed seq={seq} "
                        f"agent={agent_name}: {exc}")
    try:
        _apply_base_snapshot(payload, _persisted, fields, seq=seq,
                             agent_name=agent_name)
    except Exception as exc:
        log.warning(f"A2A base sha snapshot: seq={seq} agent={agent_name}: {exc}")
    from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
    _metrics_sha_inc("apply", "aligned")
    new_context = str(info.get("context") or context)
    payload["context"] = new_context
    payload.update(fields)
    if isinstance(evt, dict):
        evt_payload = evt.get("payload")
        if isinstance(evt_payload, dict):
            evt_payload["context"] = new_context
            evt_payload.update(fields)
        evt["_a2a_context"] = new_context
        ext = evt.get("_env_extra")
        if not isinstance(ext, dict):
            ext = {}
        if fields.get("delivery_sha") or str(pr_number or "").strip():
            ext.pop("GRAPE_DELIVERY_TREE", None)
            ext.pop("GRAPE_DELIVERY_ALIGN", None)
            evt["_env_extra"] = ext
        if fields.get("delivery_sha"):
            ext = evt.get("_env_extra")
            if not isinstance(ext, dict):
                ext = {}
            ext["GRAPE_REVIEW_HEAD_SHA"] = fields["delivery_sha"]
            from src.domains.runtime.engine.a2a_sha_authority import (
                DELIVERY_SHA_SOURCE_API)
            ext["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = (
                fields.get("delivery_sha_source") or DELIVERY_SHA_SOURCE_API)
            if fields.get("delivery_sha_resolved_at"):
                ext["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] = fields["delivery_sha_resolved_at"]
            if fields.get("delivery_ref"):
                ext["GRAPE_REVIEW_HEAD_REF"] = fields["delivery_ref"]
                ext["GRAPE_PR_HEAD_REF"] = fields["delivery_ref"]
                ext["GRAPE_DELIVERY_REF"] = fields["delivery_ref"]
            evt["_env_extra"] = ext
        if fields.get("target_base_sha"):
            ext["GRAPE_TARGET_BASE_SHA"] = fields["target_base_sha"]
        if fields.get("target_base_ref"):
            ext["GRAPE_TARGET_BASE_REF"] = fields["target_base_ref"]
            from src.kernel.sha_snapshot import inject_article_target_branch_env
            inject_article_target_branch_env(ext, base_ref=fields["target_base_ref"])
        if fields.get("target_base_sha") or fields.get("target_base_ref"):
            evt["_env_extra"] = ext
        # always propagate empty_repo state to _env_extra so
        # downstream gates and env injection can read it even when there is
        # no delivery_sha or target_base_sha (empty-repo first dispatch).
        ext = evt.get("_env_extra")
        if not isinstance(ext, dict):
            ext = {}
        ext["GRAPE_TARGET_BASE_EMPTY_REPO"] = "1" if fields.get("empty_repo") else "0"
        evt["_env_extra"] = ext
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime.event_store import merge_event_payload
            _merged = {"context": new_context, **fields}
            if fields.get("delivery_sha"):
                try:
                    from src.domains.runtime.engine.review_anchor import (
                        OBS_KEY_ANCHOR_ENQUEUE, enqueue_observation,
                    )
                    _merged[OBS_KEY_ANCHOR_ENQUEUE] = enqueue_observation(
                        fields, repo_key=repo_key,
                        pr_number=payload.get("pr_number"),
                        issue_number=payload.get("issue_number", ""),
                        agent=agent_name)
                except Exception as _obs_e:
                    log.warning(f"A2A sha authority: enqueue anchor obs failed "
                                f"seq={seq}: {_obs_e}")
            merge_event_payload(int(seq), _merged)
        except Exception as exc:
            log.warning(f"A2A sha authority: merge payload failed seq={seq}: {exc}")
    log.info(f"A2A sha authority: seq={seq} agent={agent_name} "
             f"context_sha={fields.get('context_sha') or '-'} "
             f"delivery_sha={fields.get('delivery_sha') or '-'} "
             f"target_base_sha={fields.get('target_base_sha') or '-'} "
             f"base_sha_mismatch={bool(fields.get('base_sha_mismatch'))} "
             f"context_preserved=True")
    return fields


def _sync_qa_review_delta(seq: int, evt: dict, evt_payload: dict,
                          delta_meta: dict | None) -> None:
    if delta_meta is None:
        evt_payload.pop("_qa_review_delta", None)
    else:
        evt_payload["_qa_review_delta"] = delta_meta
    if isinstance(evt, dict):
        raw_payload = evt.get("payload")
        if isinstance(raw_payload, dict):
            if delta_meta is None:
                raw_payload.pop("_qa_review_delta", None)
            else:
                raw_payload["_qa_review_delta"] = delta_meta
        else:
            evt["payload"] = evt_payload
    try:
        from src.domains.runtime.event_store import merge_event_payload
        if not merge_event_payload(int(seq), {"_qa_review_delta": delta_meta}):
            log.warning(f"A2A patch delta: merge_event_payload returned False seq={seq}")
            _observe_qa_delta_dispatch("persist_failed")
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        log.exception(f"A2A patch delta: persist review delta failed seq={seq}")
        _observe_qa_delta_dispatch("persist_failed")


def _fold_reviewed_head_event(seq: int, agent_name: str, pr_number: str,
                              anchor: str, rd: dict, reason: str) -> dict:
    rd_head = str(rd.get("reviewed_head_sha") or "")
    rd_covered = int(rd.get("covered_by_seq") or 0)
    rd_source = str(rd.get("anchor_source") or "reviewed_event")
    try:
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(
            int(seq), "cancelled", exit_code=0,
            result=(f"{reason}: anchor={anchor[:12]} "
                    f"covered_by_seq={rd_covered} "
                    f"reviewed_head={rd_head[:12]} "
                    f"anchor_source={rd_source}"))
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        log.exception(f"A2A #6675: mark folded event cancelled failed seq={seq}")
    log.info(f"A2A #6675: reviewed-head dedupe folded seq={seq} pr=#{pr_number} "
             f"anchor={anchor[:12]} reviewed_head={rd_head[:12] or '-'} "
             f"covered_by_seq={rd_covered} source={rd_source}")
    rd_anchor_only = rd_covered <= 0
    rd_result = {
        "status": "skipped", "seq": int(seq or 0), "agent": agent_name,
        "skipped": reason,
        "reason": f"{reason}:{rd_covered}",
        "dedup_by_reviewed_head": True,
        "reviewed_head_sha": rd_head,
        "anchor_source": rd_source,
        "covered_by_seq": rd_covered,
        "reuse_event_seq": rd_covered,
        "reuse_conclusion": not rd_anchor_only,
        "handoff_result": "rejected",
    }
    if rd_anchor_only:
        rd_result.update(
            dedupe_kind="platform_anchor",
            action="dedupe_by_platform_anchor",
            message=("the PR head is already recorded in the review "
                     f"anchor (source={rd_source}); dispatch folded "
                     "without a second review. No completed QA event "
                     "conclusion is reused."))
    else:
        rd_result.update(
            dedupe_kind="reviewed_event",
            action="reuse_existing_qa_conclusion",
            message=("the PR head was already reviewed by a completed "
                     "qa event (reviewed_head_sha covers this anchor); "
                     "dispatch folded without a second review"))
    return rd_result


def _finalize_qa_delta_absent(seq: int, evt: dict, evt_payload: dict,
                              should_clear: bool, *,
                              record_metric: bool = True) -> None:
    if should_clear:
        _sync_qa_review_delta(seq, evt, evt_payload, None)
        if record_metric:
            _observe_qa_delta_dispatch("cleared")
    elif record_metric:
        _observe_qa_delta_dispatch("skipped")


def _handle_qa_reviewed_head_and_delta(repo_key: str, seq: int, agent_name: str,
                                       evt: dict, evt_payload: dict, sha_auth, *,
                                       force: bool, manual_replay: bool,
                                       from_queue_drain: bool) -> dict | None:
    if int(seq or 0) <= 0 or str(agent_name or "").strip().lower() != "qa":
        return None
    should_clear = "_qa_review_delta" in evt_payload or from_queue_drain or force or manual_replay
    if manual_replay or force:
        _finalize_qa_delta_absent(int(seq), evt, evt_payload, should_clear)
        return None
    rd_pr = str(evt_payload.get("pr_number") or "").strip().lstrip("#")
    rd_auth = sha_auth if isinstance(sha_auth, dict) else {}
    rd_anchor = str(rd_auth.get("delivery_sha") or "").strip()
    if not rd_anchor and str(evt_payload.get("delivery_sha") or "").strip():
        log.warning(
            f"A2A #6675: apply_a2a_sha_authority returned no delivery_sha; "
            f"skipping reviewed-head dedupe (fail-open) seq={seq} pr=#{rd_pr or '-'}"
        )
    if not (rd_pr and rd_anchor):
        _finalize_qa_delta_absent(int(seq), evt, evt_payload, should_clear)
        return None
    guard_failed = False
    try:
        from src.domains.runtime.engine.qa_review_dispatch_guard import (
            REASON_DEDUP_BY_REVIEWED_HEAD, evaluate_reviewed_head_dedupe,
        )
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            event_round as _qa_event_round,
        )
        from src.domains.runtime.engine.repogit import repo_base_dir
        from src.kernel.sha_snapshot import SNAPSHOT_SOURCE_FIELD, SOURCE_API
        rd_idem = str(evt_payload.get("idempotency_key") or (evt or {}).get("idempotency_key") or "")
        rd_round = _qa_event_round(evt_payload, rd_idem)
        rd_src = str(rd_auth.get(SNAPSHOT_SOURCE_FIELD) or "").strip().lower()
        rd_base = (
            ""
            if (rd_auth.get("target_base_sha_unresolved") or rd_src != SOURCE_API)
            else str(rd_auth.get("target_base_sha") or "").strip()
        )
        rd = evaluate_reviewed_head_dedupe(
            repo_key, rd_pr, rd_anchor, exclude_seq=int(seq),
            repo_dir=repo_base_dir(repo_key) or "", round_number=rd_round,
            target_base_sha=rd_base)
    except Exception:  # noqa: BLE001 - 去重失败 fail-open 派发，但保留堆栈
        log.exception(f"A2A #6675: reviewed-head dedupe failed (fail-open) seq={seq} pr=#{rd_pr}")
        guard_failed = True
        _observe_qa_delta_dispatch("guard_error")
        rd = {}
    if isinstance(rd, dict) and rd.get("fold"):
        _observe_qa_delta_dispatch("folded")
        return _fold_reviewed_head_event(
            int(seq), agent_name, rd_pr, rd_anchor, rd, REASON_DEDUP_BY_REVIEWED_HEAD
        )
    if isinstance(rd, dict) and rd.get("review_delta"):
        from src.domains.runtime.engine.pr_patch_equivalence import compact_review_delta
        delta_meta = {
            "covered_by_seq": int(rd.get("covered_by_seq") or 0),
            "reviewed_head_sha": str(rd.get("reviewed_head_sha") or ""),
            "exact_tree_match": bool(rd.get("exact_tree_match")),
            "review_delta": compact_review_delta(rd["review_delta"]),
        }
        if rd.get("equivalence_kind"):
            delta_meta["equivalence_kind"] = str(rd["equivalence_kind"])
        _sync_qa_review_delta(int(seq), evt, evt_payload, delta_meta)
        _observe_qa_delta_dispatch("attached")
        return None
    _finalize_qa_delta_absent(
        int(seq), evt, evt_payload, should_clear, record_metric=not guard_failed
    )
    return None


def _read_event_status(seq: int) -> str:
    try:
        from src.domains.runtime.event_store import db as _es_db
        from src.domains.runtime.db_read import runtime_read
        with runtime_read(_es_db) as _c:
            _c.execute("SELECT status FROM events WHERE seq=?", (seq,))
            _r = _c.fetchone()
        return str(_r[0] or "") if _r else ""
    except Exception as _e:
        log.warning(f"A2A: read event status failed seq={seq}: {_e}")
        return ""


def _dispatch_result_after_empty_task(seq: int, agent_name: str,
                                      skipped_reason: str = "already_taken_over") -> dict:
    if _read_event_status(seq) == "failed":
        return {"status": "failed", "seq": seq, "agent": agent_name,
                "error": "agent task create/enqueue failed (see event failure_info)"}
    return {"status": "skipped", "seq": seq, "agent": agent_name,
            "reason": skipped_reason}


def _enforce_dispatch_pre_gates(repo_key: str, seq: int, agent_name: str,
                                evt_payload: dict, issue_number,
                                *, force: bool, manual_replay: bool,
                                ref_seq: int = 0) -> dict | None:
    from src.domains.runtime.pipeline import dispatch_closure as _dc

    _base_gate = _dc.evaluate_target_base_sha_gate(
        evt_payload, agent_name=agent_name)
    if _dc.is_blocking(_base_gate):
        _reason = _base_gate.get("reason") or _dc.REASON_TARGET_BASE_SHA_UNRESOLVED
        _gate_diag = _dispatch_fail_diag(
            _dc.REASON_TARGET_BASE_SHA_UNRESOLVED, agent_name=agent_name,
            phase=_base_gate.get("phase") or _dc.PHASE_PRECHECK,
            ref_seq=ref_seq, retryable=True,
            suggested_action="重新解析目标基线 target_base_sha 成功后重派")
        log.warning(f"A2A #7290: base sha unresolved, dispatch blocked seq={seq} "
                    f"agent={agent_name} phase={_base_gate.get('phase')} reason={_reason}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(int(seq or 0), _reason, diag=_gate_diag)
        except Exception as _bfe:
            log.warning(f"A2A #7290: mark base-unresolved failed event seq={seq}: {_bfe}")
        return {"status": "failed", "seq": int(seq or 0), "agent": agent_name,
                "error": _reason,
                "error_code": _dc.REASON_TARGET_BASE_SHA_UNRESOLVED,
                "failure_info": _gate_diag,
                "handoff_result": "rejected",
                "message": ("target base sha is unresolved on the dispatch card; "
                            "dispatch was blocked before any session was created. "
                            "Re-resolve the base and redispatch.")}
    if not (int(seq or 0) > 0 and not manual_replay and not force
            and str(agent_name or "").strip().lower() == "coding" and issue_number):
        return None
    from src.api.a2a_dispatch_guard import (
        claim_issue_dispatch_lease as _claim_lease,
        record_skip as _record_lease_skip,
    )
    from src.domains.runtime.pipeline.dispatch_identity import (
        issue_dispatch_lease_key as _lease_key_fn,
    )
    _lease_key = _lease_key_fn(repo_key, issue_number)
    _holder = _claim_lease(
        repo_key, issue_number, agent_name, current_seq=int(seq))
    _lease_gate = _dc.evaluate_issue_dispatch_lease(_holder, lease_key=_lease_key)
    if not _dc.is_blocking(_lease_gate):
        return None
    _dup_reason = _dc.REASON_DUPLICATE_DISPATCH_INFLIGHT
    _existing = int(_lease_gate.get("existing_seq") or 0)
    _detail = _record_lease_skip(
        repo_key, issue_number, agent_name, _dup_reason,
        detail=(f"target={agent_name} existing_seq={_existing} "
                f"status={(_holder or {}).get('status') or '-'} lease={_lease_key}"))
    try:
        from src.domains.runtime.event_store import update_event_status
        update_event_status(
            int(seq), "skipped",
            result=(f"{_dup_reason}: same issue coding dispatch already "
                    f"in flight at seq={_existing} ({_detail})")[:500],
            exit_code=0,
            failure_info={"code": _dup_reason,
                          "phase": _dc.PHASE_ISSUE_LEASE,
                          "existing_seq": _existing})
    except Exception as _lse:
        log.warning(f"A2A #7290: mark duplicate-inflight skipped failed "
                    f"seq={seq}: {_lse}")
    log.warning(f"A2A #7290: duplicate dispatch in flight, skipped seq={seq} "
                f"agent={agent_name} issue=#{issue_number} existing_seq={_existing}")
    return {"status": "skipped", "seq": int(seq or 0), "agent": agent_name,
            "skipped": _dup_reason,
            "reason": f"{_dup_reason}:{_existing}",
            "dup_of": _existing, "existing_seq": _existing,
            "existing_event": _holder or {},
            "failure_info": {"code": _dup_reason,
                             "phase": _dc.PHASE_ISSUE_LEASE,
                             "existing_seq": _existing},
            "handoff_result": "rejected",
            "message": ("a coding dispatch for the same issue is already in "
                        "flight; this dispatch was skipped to avoid a duplicate "
                        "session. Use force=true or reissue to override manually.")}


@ancestor_memo_scope
def run_a2a_dispatch(repo_key: str, seq: int, agent_name: str, evt: dict,
                     skill_name: str = "", skill_id: int = 0, skill_path: str = "",
                     runtime_id: int = 0, backend: str = "", issue_number="",
                     repository: str = "", ref_seq: int = 0,
                     reissue: bool = False, force: bool = False,
                     guard_state: dict | None = None,
                     allow_queue=None, queue_requested: bool = False,
                     queue_explicit: bool = False, from_queue_drain: bool = False,
                     admit: bool = True) -> dict:
    if issue_number:
        try:
            from src.domains.runtime.pr_issue_auto_close import (
                check_fold_terminal, fold_terminal_skip_result)
            _fold = check_fold_terminal(repo_key, issue_number, agent_name,
                                        detail_prefix="run_a2a_dispatch")
            if _fold:
                _fold_pr = str(_fold.get("carrier_pr") or "")
                if seq:
                    try:
                        from src.domains.runtime.event_store import update_event_status
                        update_event_status(
                            int(seq), "skipped",
                            result=f"folded_terminal: carrier PR #{_fold_pr} merged")
                    except Exception as _ue:
                        log.warning(f"A2A #2075: mark skipped event failed seq={seq}: {_ue}")
                log.info(f"A2A #2075: folded-terminal skip dispatch issue=#{issue_number} "
                         f"agent={agent_name} carrier_pr={_fold_pr}")
                return fold_terminal_skip_result(_fold, agent_name, seq=seq)
        except Exception as _fold_e:
            log.warning(f"A2A #2075: folded-terminal guard failed repo={repo_key} "
                        f"issue=#{issue_number}: {_fold_e}")
    if str(agent_name or "") == "sre" and issue_number:
        _skip_sre = False
        try:
            from src.api.session_store import get_issue_skip_terminal_sre
            _skip_sre = get_issue_skip_terminal_sre(repo_key, issue_number)
        except Exception as _read_e:
            log.warning(f"org_sre_skip: read flag failed repo={repo_key} "
                        f"issue=#{issue_number}: {_read_e}")
        if _skip_sre:
            try:
                from src.domains.runtime.issues_center import confirm_issue_done
                _num = native_issue_number(issue_number)
                confirm_issue_done(
                    repo_key, _num, confirmed_by="org_sre_skipped",
                    extra_statuses=("pending_review", "awaiting_input"),
                    skip_stage_if_no_change=True,
                )
                if int(seq or 0) > 0:
                    try:
                        from src.domains.runtime.event_store import update_event_status
                        update_event_status(
                            int(seq), "skipped",
                            result="terminal SRE skipped by org dispatch deploy_policy=none",
                            exit_code=0,
                        )
                    except Exception as _ue:
                        log.warning(f"org_sre_skip: mark event skipped failed seq={seq}: {_ue}")
                log.info(f"org_sre_skip: terminal SRE skipped repo={repo_key} "
                         f"issue=#{issue_number} seq={seq}")
                from src.kernel import org_metrics
                org_metrics.observe_sre_skip("dispatch", "skipped")
                from src.api.pipeline_constants import HANDOFF_RESULT_OK
                return {
                    "status": "skipped", "seq": int(seq or 0), "agent": "sre",
                    "skipped": "terminal_sre_skipped", "queued": False,
                    "reason": "terminal_sre_skipped:org_deploy_policy_none",
                    "issue_number": _num,
                    "handoff_result": HANDOFF_RESULT_OK,
                    "event": {"seq": int(seq or 0), "status": "skipped",
                              "agent": "sre", "issue_id": _num},
                    "message": "组织下派默认跳过末尾 SRE/部署节点；部署由组织级负责",
                }
            except Exception as _sre_skip_e:
                log.warning(f"org_sre_skip: finalize failed repo={repo_key} "
                            f"issue=#{issue_number}: {_sre_skip_e}")
                from src.kernel import org_metrics
                org_metrics.observe_sre_skip("dispatch", "failed")
                if int(seq or 0) > 0:
                    try:
                        from src.domains.runtime.event_store import update_event_status
                        update_event_status(
                            int(seq), "failed",
                            result=f"terminal SRE skip finalize failed: {_sre_skip_e}"[:500],
                        )
                    except Exception as _fe:
                        log.warning(f"org_sre_skip: mark event failed failed seq={seq}: {_fe}")
                return {
                    "status": "failed", "seq": int(seq or 0), "agent": "sre",
                    "skipped": "terminal_sre_skip_finalize_failed", "queued": False,
                    "reason": "terminal_sre_skip_finalize_failed",
                    "issue_number": native_issue_number(issue_number),
                    "message": "组织下派 SRE 跳过收口失败，需人工处理",
                }

    from src.domains.runtime.event_store import find_terminal_event_replay, is_event_reissue
    from src.api.pipeline_constants import TERMINAL_EVENT_REPLAY_REASON
    _manual_replay = bool(reissue or is_event_reissue(seq))
    _issue_ref = str((evt or {}).get("issue_id") or
                     (f"#{str(issue_number).lstrip('#')}" if issue_number else ""))
    _evt_payload = (evt or {}).get("payload") or (evt or {}).get("payload_raw") or "{}"
    if isinstance(_evt_payload, str):
        import json as _json_2508
        try:
            _evt_payload = _json_2508.loads(_evt_payload)
        except Exception:
            _evt_payload = {}
    if not isinstance(_evt_payload, dict):
        _evt_payload = {}
    if isinstance(evt, dict):
        for _hint_key in ("carrier_pr", "pr_number"):
            if not _evt_payload.get(_hint_key) and evt.get(_hint_key):
                _evt_payload[_hint_key] = evt.get(_hint_key)
    if issue_number and not _manual_replay and not force:
        if guard_state is not None:
            _terminal = guard_state if isinstance(guard_state, dict) else {}
        else:
            try:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _terminal = guard_terminal_dispatch(
                    repo_key, issue_number, agent_name, _evt_payload,
                    exclude_seq=seq)
            except Exception as _te:
                log.warning(f"A2A #2816: terminal guard failed seq={seq}: {_te}")
                _terminal = {}
        if _terminal:
            _t_reason = _terminal.get("reason") or "needs_human_terminal"
            if int(seq or 0) > 0:
                try:
                    from src.domains.runtime.event_store import update_event_status
                    update_event_status(
                        int(seq), "cancelled",
                        result=(f"{_t_reason}: terminal carrier guard skipped "
                                f"dispatch (carrier_pr={_terminal.get('carrier_pr') or 0})"))
                except Exception as _ue:
                    log.warning(f"A2A #2816: mark skipped event terminal failed seq={seq}: {_ue}")
            from src.api.terminal_disposition import available_actions
            log.info(f"A2A terminal guard (dispatch entry): skip seq={seq} "
                     f"agent={agent_name} issue=#{issue_number} reason={_t_reason}")
            return {"status": "skipped", "seq": int(seq or 0), "agent": agent_name,
                    "skipped": _t_reason, "queued": False,
                    "reason": f"{_t_reason}:{_terminal.get('detail') or ''}",
                    "triggers": _terminal.get("triggers") or [],
                    "carrier_pr": _terminal.get("carrier_pr") or 0,
                    "folded": bool(_terminal.get("folded")),
                    "conflict_scope": _terminal.get("conflict_scope") or "",
                    "manual_status": _terminal.get("manual_status") or "",
                    "manual_applied": bool(_terminal.get("manual_applied")),
                    "manual_actions": available_actions(_terminal),
                    "handoff_result": "rejected",
                    "message": ("issue is folded into a terminal carrier PR "
                                "(needs-human/needs-human-terminal); coding dispatch skipped "
                                "and the issue moved to a manual state. Use the terminal "
                                "disposition entry (new_carrier/reassign/close) or force=true "
                                "to override manually.")}
    if not _manual_replay:
        from src.domains.runtime.event_store import _content_key as _content_key_fn
        _replay = find_terminal_event_replay(
            repo_key, event_seq=seq,
            idempotency_key=str((evt or {}).get("idempotency_key") or ""),
            fingerprint=str((evt or {}).get("fingerprint") or ""),
            agent_type=agent_name, issue_id=_issue_ref,
            content_key=_content_key_fn(_evt_payload))
        if _replay:
            from src.api.a2a_dispatch_guard import record_terminal_replay_skip
            _detail = record_terminal_replay_skip(repo_key, issue_number, agent_name, _replay)
            log.info(f"A2A: {TERMINAL_EVENT_REPLAY_REASON} skipped seq={seq} agent={agent_name} {_detail}")
            return {"status": "skipped", "seq": int(seq or 0), "agent": agent_name,
                    "skipped": TERMINAL_EVENT_REPLAY_REASON,
                    "reason": f"{TERMINAL_EVENT_REPLAY_REASON}:{_replay.get('seq', seq)}",
                    "original_event": _replay}
    if int(seq or 0) > 0 and not _manual_replay and not force:
        _src_scene = ""
        for _scene_key in ("target_scene_id", "target_scene", "scene_id"):
            _src_scene = str(_evt_payload.get(_scene_key) or "").strip()
            if _src_scene:
                break
        if not _src_scene and issue_number:
            try:
                from src.api.session_store import get_issue_scene
                _src_scene = str(
                    get_issue_scene(repo_key, f"#{issue_number}")[0] or "").strip()
            except Exception as _sce:
                log.debug(f"A2A #7406: same-source scene fallback failed "
                          f"issue=#{issue_number}: {_sce}")
        try:
            from src.api.a2a_dispatch_idempotency import (
                claim_source_dispatch, record_same_source_skip,
                A2A_SOURCE_DUPLICATE_REASON)
            _src_kind, _src_info = claim_source_dispatch(
                repo_key, issue_number or _issue_ref, agent_name, _evt_payload, int(seq),
                target_scene_id=_src_scene)
        except Exception as _sge:
            log.warning(f"A2A #6227: same-source claim failed (fail-open) seq={seq}: {_sge}")
            _src_kind, _src_info = "degraded", {}
        if _src_kind == "duplicate":
            _dup_seq = int((_src_info or {}).get("seq") or 0)
            _detail = record_same_source_skip(
                repo_key, issue_number or _issue_ref, agent_name, _src_info,
                title=str((evt or {}).get("title") or ""),
                summary=str((evt or {}).get("summary") or ""))
            try:
                from src.domains.runtime.event_store import update_event_status
                update_event_status(
                    int(seq), "skipped",
                    result=(f"{A2A_SOURCE_DUPLICATE_REASON}: same-source event seq="
                            f"{_dup_seq} already running/completed ({_detail})")[:500],
                    exit_code=0)
            except Exception as _sue:
                log.warning(f"A2A #6227: mark same-source skipped failed seq={seq}: {_sue}")
            log.info(f"A2A #6227: same-source dispatch skipped seq={seq} "
                     f"agent={agent_name} existing_seq={_dup_seq} ({_detail})")
            return {"status": "skipped", "seq": int(seq or 0), "agent": agent_name,
                    "skipped": A2A_SOURCE_DUPLICATE_REASON,
                    "reason": f"{A2A_SOURCE_DUPLICATE_REASON}:{_dup_seq}",
                    "dup_of": _dup_seq, "handoff_seq": _dup_seq,
                    "dedup_reason": "same_source",
                    "existing_event": _src_info,
                    "handoff_result": "rejected",
                    "message": ("a same-source a2a_event is already running/completed; "
                                "this dispatch was skipped to avoid a duplicate session. "
                                "Use force=true or reissue to override manually.")}
    if allow_queue is None:
        from src.domains.runtime.engine.takeover_window import request_allow_queue
        allow_queue = request_allow_queue(None, evt)
        if allow_queue is None:
            allow_queue = request_allow_queue(None, _evt_payload)
    _hold = _maybe_pre_dispatch_hold(
        repo_key, seq, agent_name, evt, issue_number, skill_name,
        skill_id, skill_path, backend, allow_queue,
        force=bool(force), reissue=bool(_manual_replay))
    if _hold is not None:
        return _hold
    _sha_fields = apply_a2a_sha_authority(repo_key, seq, agent_name, evt, _evt_payload)
    _gate_block = _enforce_dispatch_pre_gates(
        repo_key, seq, agent_name, _evt_payload, issue_number,
        force=bool(force), manual_replay=bool(_manual_replay), ref_seq=ref_seq)
    if _gate_block is not None:
        return _gate_block
    _qa_fold = _handle_qa_reviewed_head_and_delta(
        repo_key, seq, agent_name, evt, _evt_payload, _sha_fields,
        force=bool(force), manual_replay=bool(_manual_replay),
        from_queue_drain=bool(from_queue_drain),
    )
    if _qa_fold is not None:
        return _qa_fold
    if admit and not force and not _manual_replay:
        from src.api.a2a_dispatch_rate_limit import admit as _admit_dispatch
        _admission = _admit_dispatch(repo_key, _issue_ref, agent_name)
        if not _admission.get("allowed"):
            _rate_q = requeue_a2a_on_rate_limited(
                repo_key, seq, agent_name, evt, _admission,
                runtime_id=runtime_id, backend=backend, skill_name=skill_name,
                skill_id=skill_id, skill_path=skill_path)
            if _rate_q:
                log.info(f"A2A #6407: rate limited -> queued seq={seq} "
                         f"agent={agent_name} "
                         f"count={_admission.get('count')}/{_admission.get('limit')}")
                return _rate_q
        from src.kernel.handoff_metrics import observe_rate_limit
        observe_rate_limit("admitted")
    if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
        _pre_reason = _engine_unreachable_reason(
            repo_key, agent_name, evt, issue_number, runtime_id,
            target_scene_id=str(_evt_payload.get("target_scene_id") or ""))
        if _pre_reason:
            _pre_q = requeue_a2a_on_engine_unreachable(
                repo_key, seq, agent_name, evt, issue_number, _pre_reason,
                runtime_id=runtime_id, backend=backend, skill_name=skill_name,
                skill_id=skill_id, skill_path=skill_path)
            if _pre_q:
                log.info(f"A2A #5418/#6586: engine unreachable preflight -> queued "
                         f"seq={seq} agent={agent_name}: {_pre_reason[:160]}")
                return _pre_q
    _refresh_state = {"done": False}

    def _refresh_dispatch_context() -> None:
        if _refresh_state["done"]:
            return
        _refresh_state["done"] = True
        try:
            from src.domains.runtime.engine.a2a_dispatch_refresh import (
                apply_a2a_dispatch_refresh)
            apply_a2a_dispatch_refresh(
                repo_key, seq, agent_name, evt, _evt_payload,
                live_head=str((_sha_fields or {}).get("delivery_sha") or ""))
        except Exception as _refresh_e:
            log.warning(f"A2A #3964: dispatch refresh failed seq={seq} "
                        f"agent={agent_name}: {_refresh_e}")
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
        if is_plugin_mode() and get_execution_mode() != EXEC_MODE_DIRECT:
            import asyncio as _aio
            from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain
            from src.domains.mgmt.public import get_node_by_tag

            scene_id = "default"
            scene_user_id = 0
            try:
                from src.api.session_store import get_issue_scene
                scene_id, scene_user_id = get_issue_scene(repo_key, f"#{issue_number}") if issue_number else ("default", 0)
                scene_id = scene_id or "default"
            except Exception:
                pass

            node = get_node_by_tag(scene_id, agent_name, repo_key=repo_key, user_id=scene_user_id)
            mode = node.get("mode", "emit") if node else "emit"
            _refresh_dispatch_context()

            handoff_event = GrapeEvent(
                domain=EventDomain.AGENT,
                type="agent/handoff",
                repo_key=repo_key,
                issue_id=evt.get("issue_id") or (f"#{issue_number}" if issue_number else ""),
                agent_type=agent_name,
                seq=seq,
                payload={
                    "target_agent": agent_name,
                    "skill": skill_name,
                    "skill_id": skill_id,
                    "skill_path": skill_path,
                    "runtime_id": runtime_id,
                    "mode": mode,
                    "scene_id": scene_id,
                    "scene_user_id": scene_user_id,
                    "node_id": node["id"] if node else agent_name,
                    "ref_seq": ref_seq,
                    "queue": bool(queue_requested),
                    "queue_explicit": bool(queue_explicit),
                    "evt": dict(evt, ref_seq=ref_seq),
                },
            )

            bus = get_event_bus()
            if not bus.has_listeners("agent/handoff"):
                bus.on_sync("agent/handoff", _on_handoff_dispatch)

            try:
                loop = _aio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                _aio.ensure_future(bus.emit(handoff_event))
            elif db_lock_held():
                log.warning(f"A2A plugin: caller holds db_lock, defer handoff emit "
                            f"agent={agent_name} seq={seq} (Issue #5434)")
                _emit_handoff_deferred(bus, handoff_event, seq)
                return {"status": "ok", "seq": seq, "agent": agent_name,
                        "mode": "event-driven", "async": True, "deferred": "db_lock_held"}
            else:
                _run_handoff_emit_bounded(bus, handoff_event)

            log.info(f"A2A (plugin): agent/handoff emitted for {agent_name}, seq={seq}, mode={mode}")
            return {"status": "ok", "seq": seq, "agent": agent_name,
                    "mode": "event-driven", "async": True}
    except A2ADispatchTimeout:
        raise
    except Exception as e:
        log.warning(f"A2A plugin event-driven path failed: {e}, falling back to legacy dispatch")

    from src.domains.runtime.engine.engine_select import pick_engine, engine_name, get_scene_pool_engine_ids
    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    _a2a_scene, _a2a_scene_uid = "default", 0
    _a2a_scene_resolved = False
    if issue_number:
        try:
            from src.api.session_store import get_issue_scene
            _a2a_scene_raw, _a2a_scene_uid = get_issue_scene(repo_key, f"#{issue_number}")
            _a2a_scene_resolved = bool(str(_a2a_scene_raw or "").strip())
            _a2a_scene = _a2a_scene_raw or "default"
        except Exception as _se653:
            log.warning(f"A2A: get_issue_scene failed for repo={repo_key} "
                        f"issue=#{issue_number}: {_se653}")
    _a2a_soul = str(evt.get("_soul") or "").strip() if isinstance(evt, dict) else ""
    if _a2a_scene and issue_number and not _a2a_soul:
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                resolve_soul_from_pipeline_pair)
            _a2a_soul, _name = resolve_soul_from_pipeline_pair(
                repo_key, agent_name, scene_id=_a2a_scene, user_id=_a2a_scene_uid)
            if _a2a_soul and isinstance(evt, dict):
                evt["_soul"] = _a2a_soul
                evt["_soul_name"] = _name
        except Exception as _soul_e:
            log.warning(f"A2A: resolve scene soul failed seq={seq}: {_soul_e}")
    _a2a_effective_skill = skill_name if (skill_name or _a2a_soul) else agent_name
    _directive = None
    try:
        from src.domains.runtime.engine.engine_select import resolve_directive_engine
        _directive = resolve_directive_engine(
            (evt.get("payload") or {}).get("engine_config"), repo_key, agent_name,
            user_id=_a2a_scene_uid, scene_id=_a2a_scene)
    except Exception as _dir_e:
        log.warning(f"A2A: resolve engine_config directive failed: {_dir_e}")
        _directive = None
    _a2a_pool_sel = ""
    _a2a_pool_eids = ""
    _a2a_pool_src = ""
    _a2a_pool_exp = 0
    _a2a_gate_mode = None
    _a2a_gate_fail = ""
    if not (_directive and _directive.get("hit")):
        try:
            from src.domains.runtime.pipeline.event_pipeline import _scene_pool_gate
            _gm_a2a, _gp_a2a, _gf_a2a = _scene_pool_gate(
                _a2a_scene, agent_name, repo_key=repo_key, user_id=_a2a_scene_uid)
            _a2a_gate_mode = _gm_a2a
            if _gm_a2a == "selector":
                _a2a_pool_sel = _gp_a2a["pool_selector"]
            elif _gm_a2a == "pool":
                _a2a_pool_eids = _gp_a2a["pool_engine_ids"]
                _a2a_pool_src = _gp_a2a.get("pool_engine_source", "") or ""
                _a2a_pool_exp = int(_gp_a2a.get("pool_explicit", 0) or 0)
            elif _gf_a2a:
                _a2a_gate_fail = _gf_a2a
        except Exception as _gate_e:
            log.warning(f"A2A: scene pool gate failed (fail-open): {_gate_e}")
        try:
            from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
            if _a2a_pool_src == POOL_SOURCE_SCENE_MISSING:
                from src.domains.runtime.pipeline.event_pipeline import _land_scene_missing_payload
                _land_scene_missing_payload(seq, repo_key, _a2a_scene, agent_name)
        except Exception as _land_e:
            log.warning(f"A2A: land scene_missing payload failed seq={seq}: {_land_e}")
    if (_a2a_scene_resolved and not (_directive and _directive.get("hit"))
            and _scene_strict_dispatch()):
        try:
            from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
            _is_scene_missing = _a2a_pool_src == POOL_SOURCE_SCENE_MISSING
        except Exception:
            _is_scene_missing = False
        if _is_scene_missing:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _strict_reason = (
                f"A2A 派发失败：issue #{issue_number} 绑定场景 {_a2a_scene!r} 未在仓库 "
                f"{repo_key} 注册（scene_missing），任务未派发。"
                "请先在场景中心把该场景应用到本仓库，或把 issue 改回仓内场景后重试。")
            log.warning(f"A2A scene-gate: strict dispatch rejected seq={seq} "
                        f"scene={_a2a_scene} repo={repo_key}: not registered in repo")
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                from src.kernel.repo_key import A2A_TARGET_SCENE_NOT_IN_REPO as _scene_code
                _fail_event(seq, _strict_reason, diag=_dispatch_fail_diag(
                    _scene_code, agent_name=agent_name, node_id=agent_name,
                    phase="dispatch", ref_seq=ref_seq, retryable=False,
                    suggested_action=(
                        "先在场景中心把该场景应用到目标仓库，或把 issue 改回仓内场景后重试")))
            except Exception as _fe:
                log.warning(f"A2A scene-gate: mark failed event seq={seq} failed: {_fe}")
            from src.kernel.repo_key import A2A_TARGET_SCENE_NOT_IN_REPO
            return {"status": "failed", "seq": seq, "agent": agent_name,
                    "error": _strict_reason,
                    "error_code": A2A_TARGET_SCENE_NOT_IN_REPO}
    if _directive and _directive.get("hit"):
        engine_id = _directive["runtime_id"]
        log.info(f"A2A (directed): engine_config.runtime_id={engine_id} "
                 f"({_directive.get('engine_name') or '-'}) locked, "
                 f"pick_engine/scene pool skipped, seq={seq}")
    else:
        _a2a_pick_out: dict = {}
        engine_id = pick_engine(repo_key, agent_name, fallback_runtime_id=runtime_id or 0,
                                scene_id=_a2a_scene, user_id=_a2a_scene_uid,
                                decision_out=_a2a_pick_out)
        if engine_id is None and _a2a_pick_out.get("capacity_blocked"):
            _busy_reason = (f"所有可用 device 容量超阈值（CPU/负载/内存/槽位，agent={agent_name}），"
                            f"任务保持排队等待下一周期")
            log.info(f"A2A #4558: {_busy_reason}, seq={seq}")
            return _a2a_capacity_busy_response(
                repo_key, seq, agent_name, evt, issue_number, _busy_reason,
                runtime_id=runtime_id, backend=backend,
                skill_name=skill_name, skill_id=skill_id, skill_path=skill_path)
    from src.domains.runtime.pipeline.event_pipeline import (
        _resolve_transient_dispatch_retry_5098 as _resolve_retry_5098)
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM_5098
    engine_id, _a2a_pool_eids = _resolve_retry_5098(
        engine_id, _a2a_pool_eids, _a2a_scene or "", agent_name,
        repo_key, _a2a_scene_uid, _a2a_pool_src == _PSM_5098)
    if engine_id is None:
        log.info(f"A2A: no available engine for repo={repo_key} agent={agent_name}, seq={seq}, skip")
        if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
            _q_reason = (f"无可用引擎（pick_engine=None，agent={agent_name}，repo={repository}）")
            _q_resp = requeue_a2a_on_engine_unreachable(
                repo_key, seq, agent_name, evt, issue_number, _q_reason,
                runtime_id=runtime_id, backend=backend, skill_name=skill_name,
                skill_id=skill_id, skill_path=skill_path)
            if _q_resp:
                log.info(f"A2A #5418/#6586: no-engine -> queued seq={seq} "
                         f"agent={agent_name}")
                return _q_resp
        _fail_reason = (f"A2A 派发失败：无可用引擎（pick_engine=None，agent={agent_name}，"
                        f"repo={repository}）")
        try:
            from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private
            if repo_key and repo_is_private(repo_key):
                from src.domains.runtime.engine.engine_select import private_repo_failure_reason
                _priv_reason = private_repo_failure_reason(
                    _a2a_scene, agent_name, repo_key=repo_key, user_id=_a2a_scene_uid)
                _fail_reason = (
                    f"A2A 派发失败：私有仓库 {repo_key} 未绑定可用的 Loop 专属 workagent，"
                    f"禁止降级公共 worker（reason_code={_priv_reason}, agent={agent_name}）")
        except Exception as _priv_fail_e:
            log.warning(f"A2A: private repo failure reason resolve failed: {_priv_fail_e}")
        try:
            from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
            if _a2a_pool_src == POOL_SOURCE_SCENE_MISSING:
                from src.domains.runtime.pipeline.event_pipeline import _scene_missing_failure_reason
                _fail_reason = _scene_missing_failure_reason(_a2a_scene, agent_name, repo_key)
        except Exception:
            pass
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(seq, _fail_reason, diag=_dispatch_fail_diag(
                "a2a_no_available_engine", agent_name=agent_name, phase="dispatch",
                ref_seq=ref_seq, retryable=True,
                suggested_action=(
                    "确认目标引擎在线后使用同一 payload 重试；事件已带目标节点与失败阶段")))
        except Exception as _swallow_e:
            log.warning(f"run_a2a_dispatch: swallowed exception: {_swallow_e}")
            _record_swallowed("a2a_dispatch.run_a2a_dispatch.no_engine")
        return {"status": "failed", "seq": int(seq or 0), "agent": agent_name, "error": f"no available engine for agent '{agent_name}' (repo={repository}): 目标引擎不可用，任务未派发，请按失败降级流程处理"}
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _is_plugin
    from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
    if engine_id and engine_id != 0:
        # 这里原先 import 的是 `event_pipeline._engine_capacity_ok`，那个符号已经不在
        # （它是 `runtime_device_verdict` 的薄封装）。ImportError 落在整个派发函数的
        # try 里被吞，于是「引擎满载/低内存就跳过本轮派发」这道闸门**从来没生效过**。
        # 直接调底下的公共 API，保持原来的失败即放行（宁可派出去，也别因为探测异常
        # 把整条流水线卡住）。
        try:
            from src.domains.runtime.public import runtime_device_verdict
            _cap_ok, _cap_reason = runtime_device_verdict(int(engine_id))
            _cap_ok = bool(_cap_ok)
        except Exception as _cap_e:
            log.warning(f"A2A #4516: capacity probe failed engine={engine_id}: {_cap_e}")
            _cap_ok, _cap_reason = True, ""
        if not _cap_ok:
            _busy_reason = (f"引擎容量超阈值（满载/低内存，engine={engine_id}, "
                            f"agent={agent_name}，reason={_cap_reason or '-'}），"
                            f"跳过本轮派发等待下一周期")
            log.info(f"A2A #4516: {_busy_reason}, seq={seq}")
            return _a2a_capacity_busy_response(
                repo_key, seq, agent_name, evt, issue_number, _busy_reason,
                runtime_id=runtime_id, backend=backend,
                skill_name=skill_name, skill_id=skill_id, skill_path=skill_path)
    if engine_id == 0 and _is_plugin() and get_execution_mode() != EXEC_MODE_DIRECT:
        from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task
        _be = backend or "opencode"
        _pool_sel_a2a = _a2a_pool_sel
        _pool_src_a2a = _a2a_pool_src
        _pool_eids = _a2a_pool_eids
        _pool_exp_a2a = _a2a_pool_exp
        if _a2a_gate_mode not in ("selector", "pool"):
            if _a2a_gate_fail:
                log.warning(f"A2A: scene={_a2a_scene} agent={agent_name} selector zero-hit, "
                            f"skip enqueue (Issue #1208): {_a2a_gate_fail}")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import _fail_event
                    _fail_event(seq, _a2a_gate_fail, diag=_dispatch_fail_diag(
                        "a2a_scene_selector_zero_hit", agent_name=agent_name,
                        phase="dispatch", ref_seq=ref_seq, retryable=True,
                        suggested_action=(
                            "确认场景节点绑定的 selector 能命中在线引擎，或改用池绑定后重试")))
                except Exception:
                    from src.domains.runtime.event_store import update_event_status
                    update_event_status(seq, "failed")
                return {"status": "failed", "seq": seq, "agent": agent_name, "error": _a2a_gate_fail}
        if _a2a_gate_mode not in ("selector", "pool"):
            _pool_eids = get_scene_pool_engine_ids(
                _a2a_scene, agent_name, repo_key=repo_key, user_id=_a2a_scene_uid)
            try:
                from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_a2a
                _pool_exp_a2a = _rpe_a2a(_pool_eids, "", scene_id=_a2a_scene)
            except Exception as _rpe_exc:
                log.warning(f"resolve_pool_explicit fallback failed, defaulting "
                            f"pool_explicit=0 (broadcast semantics): {_rpe_exc}",
                            exc_info=True)
                _pool_exp_a2a = 0
        if _pool_eids is None:
            if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
                _q_reason = (f"场景绑定的引擎全部离线（scene={_a2a_scene}，"
                             f"agent={agent_name}）")
                _q_resp = requeue_a2a_on_engine_unreachable(
                    repo_key, seq, agent_name, evt, issue_number, _q_reason,
                    runtime_id=runtime_id, backend=backend, skill_name=skill_name,
                    skill_id=skill_id, skill_path=skill_path)
                if _q_resp:
                    log.info(f"A2A #5418/#6586: scene all-offline -> queued "
                             f"seq={seq} agent={agent_name} scene={_a2a_scene}")
                    return _q_resp
            log.warning(f"A2A: scene={_a2a_scene} agent={agent_name} engines all offline, skip (Issue #259)")
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_scene_all_offline
                _fail_scene_all_offline(seq, _a2a_scene, agent_name, "A2A", repo_key=repo_key or "")
            except Exception:
                try:
                    from src.domains.runtime.pipeline.event_pipeline import _fail_event
                    _fail_event(
                        seq,
                        f"A2A 派发失败：场景绑定的引擎全部离线（scene={_a2a_scene}，agent={agent_name}，回写降级）",
                        diag=_dispatch_fail_diag(
                            "a2a_scene_all_offline", agent_name=agent_name,
                            phase="dispatch", ref_seq=ref_seq, retryable=True,
                            suggested_action=(
                                "等待场景绑定引擎上线后重试；未声明 queue 的事件已持久排队")))
                except Exception:
                    from src.domains.runtime.event_store import update_event_status
                    update_event_status(seq, "failed")
            _err541 = "场景绑定的引擎全部离线，任务未派发，请按失败降级流程处理"
            try:
                from src.domains.runtime.engine.engine_select import scene_dispatch_failure_reason
                _err541 = scene_dispatch_failure_reason(
                    _a2a_scene, agent_name, repo_key=repo_key or "", user_id=_a2a_scene_uid) or _err541
            except Exception:
                pass
            return {"status": "failed", "seq": seq, "agent": agent_name, "error": _err541}
        _refresh_dispatch_context()
        _enq_args = (
            repo_key, seq, agent_name, _be, _a2a_effective_skill, evt,
            skill_id, skill_path or "", engine_id,
            _issue_ref,
        )
        try:
            _bcast_task_id = _enqueue_pipeline_task(
                *_enq_args,
                pool_engine_ids=_pool_eids, user_id=_a2a_scene_uid,
                pool_selector=_pool_sel_a2a, pool_engine_source=_pool_src_a2a,
                scene_id=_a2a_scene, pool_explicit=_pool_exp_a2a,
            )
        except TypeError as _te:
            if "pool_selector" not in str(_te) or _pool_sel_a2a:
                raise
            log.warning(
                "A2A: enqueue module does not accept pool_selector; "
                "fallback without selector and pool_explicit marker "
                "(mixed-version process)")
            _bcast_task_id = _enqueue_pipeline_task(
                *_enq_args,
                pool_engine_ids=_pool_eids, user_id=_a2a_scene_uid,
            )
        if not _bcast_task_id:
            _res = _dispatch_result_after_empty_task(seq, agent_name)
            if _res["status"] == "failed":
                log.warning(f"A2A (plugin broadcast): dispatch failed for {agent_name}, "
                            f"seq={seq} (reason=create_task_failed)")
            else:
                log.info(f"A2A (plugin broadcast): skipped {agent_name}, seq={seq} "
                         f"(reason=already_taken_over)")
            return _res
        log.info(f"A2A (plugin broadcast): enqueued pool task for {agent_name}, seq={seq}")
        return {"status": "ok", "seq": seq, "agent": agent_name, "mode": "broadcast"}
    _be = engine_name(engine_id) or backend
    if not engine_id:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_direct_block_reason,
            repo_is_private,
        )
        if repo_key and repo_is_private(repo_key):
            _priv_block = private_repo_direct_block_reason(
                repo_key, scene_id=_a2a_scene, agent_type=agent_name,
                user_id=_a2a_scene_uid, engine_id=0)
            _priv_msg = (
                f"A2A 派发失败：私有仓库 {repo_key} 禁止自动回落到本机引擎，"
                f"仅允许 Loop 绑定的专属 workagent 执行"
                f"（reason_code={_priv_block}, agent={agent_name}）")
            log.warning(f"A2A: {_priv_msg} seq={seq}")
            if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
                _q_resp = requeue_a2a_on_engine_unreachable(
                    repo_key, seq, agent_name, evt, issue_number, _priv_msg,
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path)
                if _q_resp:
                    return _q_resp
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(seq, _priv_msg, diag=_dispatch_fail_diag(
                    "a2a_private_repo_no_dedicated_engine", agent_name=agent_name,
                    phase="dispatch", ref_seq=ref_seq, retryable=True,
                    suggested_action=(
                        "为私有仓库 Loop 绑定可用的专属 workagent 后使用同一 payload 重试")))
            except Exception as _swallow_e:
                log.warning(f"run_a2a_dispatch: swallowed exception: {_swallow_e}")
                _record_swallowed("a2a_dispatch.run_a2a_dispatch")
            return {"status": "failed", "seq": int(seq or 0), "agent": agent_name,
                    "error": _priv_msg, "error_code": _priv_block}
        try:
            from src.domains.runtime import public as _rt_eng
            _erow = _rt_eng.first_online_runtime()
            if _erow:
                engine_id = _erow[0]
                _be = _erow[1] or _be
                log.info(f"A2A: auto-selected local engine id={engine_id} name={_be}, seq={seq}")
            else:
                log.info(f"A2A: engine_id=0 no online engine for {agent_name}, seq={seq}, skip")
                _busy_row = _rt_eng.first_online_runtime(include_capacity_busy=True)
                if _busy_row:
                    _busy_reason = (f"所有在线引擎容量超阈值（满载/低内存，agent={agent_name}），"
                                    f"跳过本轮派发等待下一周期")
                    log.info(f"A2A #4516: {_busy_reason}, seq={seq}")
                    return _a2a_capacity_busy_response(
                        repo_key, seq, agent_name, evt, issue_number, _busy_reason,
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id, skill_path=skill_path)
                if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
                    _q_resp = requeue_a2a_on_engine_unreachable(
                        repo_key, seq, agent_name, evt, issue_number,
                        f"无在线本机引擎（auto-select 空集，agent={agent_name}）",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path)
                    if _q_resp:
                        log.info(f"A2A #5418/#6586: auto-select empty -> queued "
                                 f"seq={seq} agent={agent_name}")
                        return _q_resp
                try:
                    from src.domains.runtime.pipeline.event_pipeline import (
                        _fail_event, _local_engine_hidden_5294)
                    _msg_a2a = (f"A2A 派发失败：无可用引擎（auto-select 空集，"
                                f"无在线本机引擎，agent={agent_name}）")
                    if _local_engine_hidden_5294():
                        _msg_a2a += ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                     "本机直连引擎不参与派发，请改配 worker 引擎")
                    _fail_event(seq, _msg_a2a, diag=_dispatch_fail_diag(
                        "a2a_no_local_engine", agent_name=agent_name,
                        phase="dispatch", ref_seq=ref_seq, retryable=True,
                        suggested_action=(
                            "启动本机直连引擎或改配 worker 引擎后，使用同一 payload 重试")))
                except Exception as _swallow_e:
                    log.warning(f"run_a2a_dispatch: swallowed exception: {_swallow_e}")
                    _record_swallowed("a2a_dispatch.run_a2a_dispatch.no_local_engine")
                return {"status": "failed", "seq": int(seq or 0), "agent": agent_name}
        except Exception as _ae:
            log.warning(f"A2A: auto-select engine failed: {_ae}")
            if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
                _q_resp = requeue_a2a_on_engine_unreachable(
                    repo_key, seq, agent_name, evt, issue_number,
                    f"引擎可达性探测异常（auto-select: {str(_ae)[:150]}）",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path)
                if _q_resp:
                    return _q_resp
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(seq, f"A2A 派发失败：无可用引擎（auto-select 异常: {str(_ae)[:150]}）",
                            diag=_dispatch_fail_diag(
                                "a2a_engine_select_error", agent_name=agent_name,
                                phase="exception", ref_seq=ref_seq, retryable=True,
                                suggested_action=(
                                    "检查本机引擎注册与可达性后使用同一 payload 重试")))
            except Exception as _swallow_e:
                log.warning(f"run_a2a_dispatch: swallowed exception: {_swallow_e}")
                _record_swallowed("a2a_dispatch.run_a2a_dispatch.engine_select_error")
            return {"status": "failed", "seq": int(seq or 0), "agent": agent_name}
    kind = runtime_execution_kind(engine_id)
    _refresh_dispatch_context()
    if kind == EXEC_MODE_DIRECT:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_direct_block_reason,
            repo_is_private,
        )
        if repo_key and repo_is_private(repo_key):
            _priv_block = private_repo_direct_block_reason(
                repo_key, scene_id=_a2a_scene, agent_type=agent_name,
                user_id=_a2a_scene_uid, engine_id=engine_id,
                pool_engine_ids=_a2a_pool_eids or "",
                pool_selector=_a2a_pool_sel or "")
            _priv_msg = (
                f"A2A 派发失败：私有仓库 {repo_key} 禁止本机直跑，"
                f"仅允许 Loop 绑定的专属 workagent 执行"
                f"（reason_code={_priv_block}, agent={agent_name}）")
            log.warning(f"A2A: {_priv_msg} seq={seq} engine={engine_id}")
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(seq, _priv_msg, diag=_dispatch_fail_diag(
                    "a2a_private_repo_direct_forbidden", agent_name=agent_name,
                    phase="dispatch", ref_seq=ref_seq, retryable=True,
                    suggested_action=(
                        "确认私有仓库 Loop 绑定的专属 workagent 在线可达后使用同一 payload 重试")))
            except Exception as _swallow_e:
                log.warning(f"run_a2a_dispatch: swallowed exception: {_swallow_e}")
                _record_swallowed("a2a_dispatch.run_a2a_dispatch")
            return {"status": "failed", "seq": int(seq or 0), "agent": agent_name,
                    "error": _priv_msg, "error_code": _priv_block}
        from src.domains.runtime.pipeline.event_pipeline import _create_direct_task
        from src.domains.runtime.engine.direct_executor import start_direct_agent, _execute_agent
        _issue_id = _issue_ref
        evt["_skill_id"] = skill_id
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_DIRECTED
        _direct_src = (POOL_SOURCE_DIRECTED
                       if (_directive and _directive.get("hit"))
                       else _a2a_pool_src)
        _a2a_task_id = _create_direct_task(repo_key, seq, agent_name, _be,
                            _a2a_effective_skill, skill_path or "",
                            engine_id, evt, _issue_id, skill_id=skill_id,
                            pool_engine_source=_direct_src,
                            pool_engine_ids=_a2a_pool_eids)
        if not _a2a_task_id:
            _res = _dispatch_result_after_empty_task(seq, agent_name)
            if _res["status"] == "failed":
                log.warning(f"A2A: direct dispatch failed for {agent_name}, seq={seq} "
                            f"(reason=create_task_failed)")
            else:
                log.info(f"A2A: skipped direct dispatch for {agent_name}, seq={seq} "
                         f"(reason=already_taken_over)")
            return _res
        start_direct_agent(_execute_agent, (
            repo_key, seq, agent_name, _be, _a2a_effective_skill, evt, engine_id, _a2a_task_id,
        ), name=f"a2a-{agent_name}-{seq}")
        log.info(f"A2A: started agent execution for {agent_name} (direct, engine={engine_id})")
    else:
        from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task
        _remote_task_id = _enqueue_pipeline_task(repo_key, seq, agent_name, _be,
                               _a2a_effective_skill, evt,
                               skill_id, skill_path, engine_id,
                               _issue_ref,
                               user_id=_a2a_scene_uid,
                               pool_engine_ids=_a2a_pool_eids,
                               pool_engine_source=_a2a_pool_src,
                               scene_id=_a2a_scene, pool_explicit=_a2a_pool_exp)
        if not _remote_task_id:
            _res = _dispatch_result_after_empty_task(seq, agent_name)
            if _res["status"] == "failed":
                log.warning(f"A2A: remote dispatch failed for {agent_name}, seq={seq} "
                            f"(reason=create_task_failed)")
            else:
                log.info(f"A2A: skipped remote dispatch for {agent_name}, seq={seq} "
                         f"(reason=already_taken_over)")
            return _res
        log.info(f"A2A: enqueued task for {agent_name}, seq={seq}, engine={engine_id}, mode={kind}")
    return {"status": "ok", "seq": seq, "agent": agent_name}


class A2ADispatchError(Exception):

    kind = "dispatch_error"

    def __init__(self, message: str = "", *, base_url: str = "", source: str = "",
                 upstream_status: int = 0, reason: str = "", detail: str = "",
                 hint: str = "", candidates: list | None = None):
        super().__init__(message or reason or "A2A dispatch failed")
        self.base_url = (base_url or "").rstrip("/")
        self.source = source or ""
        self.upstream_status = int(upstream_status or 0)
        self.reason = reason or message or ""
        self.detail = detail or ""
        self.hint = hint or ""
        self.candidates = list(candidates or [])

    def as_detail(self, code: int = 0) -> dict:
        out = {
            "code": int(code or 0) or None,
            "message": str(self)[:300],
            "candidate_base_url": self.base_url,
            "source": self.source,
            "upstream_status": self.upstream_status,
            "reason": self.reason,
            "kind": self.kind,
        }
        if self.detail:
            out["upstream_body"] = self.detail[:500]
        if self.hint:
            out["hint"] = self.hint
        if self.candidates:
            out["candidates"] = self.candidates
        return out


class A2AUpstreamError(A2ADispatchError):

    kind = "upstream"


class A2ATransportError(A2ADispatchError):

    kind = "transport"


class A2AUnavailable(A2ADispatchError):

    kind = "unavailable"


def _takeover():
    from src.domains.runtime.engine import takeover
    return takeover


def _norm(base: str) -> str:
    return (base or "").strip().rstrip("/")


def resolve_a2a_dispatch_target(runtime_id: int = 0,
                                exclude: set[str] | None = None) -> dict:
    from src.kernel.prompt_builder import (A2A_TRUSTED_BASE_SOURCES,
                                           resolve_a2a_base_with_source)
    tk = _takeover()
    excluded = {_norm(b) for b in (exclude or set()) if _norm(b)}
    base, source = "", ""
    candidates: list[dict] = []
    reason = ""
    try:
        base, source = resolve_a2a_base_with_source(int(runtime_id or 0))
        base = _norm(base)
        if base:
            candidates.append({"base_url": base, "source": source or "",
                               "ok": None, "detail": "resolved"})
        if base and base not in excluded and source in A2A_TRUSTED_BASE_SOURCES:
            return {"base": base, "source": source, "verified": True,
                    "candidates": [{"base_url": base, "source": source,
                                    "ok": True, "detail": "trusted source"}],
                    "candidate_base_url": base, "reason": "trusted source"}
        if int(runtime_id or 0) > 0:
            rt_base = tk._a2a_internal_base(int(runtime_id or 0), exclude=set(excluded))
            cached = _norm(getattr(tk, "_A2A_DISPATCH_BASE_CACHE", ""))
            verified = bool(rt_base) and _norm(rt_base) == cached and bool(cached)
            return {"base": rt_base, "source": source or "", "verified": verified,
                    "candidates": candidates,
                    "candidate_base_url": base or rt_base,
                    "reason": "remote base verified" if verified
                    else "remote base unverified (best-effort)"}
        cached = _norm(getattr(tk, "_A2A_DISPATCH_BASE_CACHE", ""))
        if cached and cached not in excluded:
            return {"base": cached, "source": source or "", "verified": True,
                    "candidates": candidates, "candidate_base_url": base or cached,
                    "reason": "cached verified base"}
        if base and base not in excluded:
            ok, detail = tk._probe_dispatchable(base)
            reason = detail
            if ok:
                setattr(tk, "_A2A_DISPATCH_BASE_CACHE", base)
                return {"base": base, "source": source or "", "verified": True,
                        "candidates": [{"base_url": base, "source": source or "",
                                        "ok": True, "detail": detail}],
                        "candidate_base_url": base, "reason": detail}
            log.warning(f"takeover: skip a2a dispatch candidate {base} "
                        f"(source={source}; {detail})")
            candidates = [{"base_url": base, "source": source or "",
                           "ok": False, "detail": detail}]
            excluded.add(base)
        local = tk._a2a_internal_base(0, exclude=set(excluded))
        cached_after = _norm(getattr(tk, "_A2A_DISPATCH_BASE_CACHE", ""))
        verified = bool(local) and _norm(local) == cached_after and bool(cached_after)
        known = {c.get("base_url") for c in candidates}
        if local and local not in known:
            candidates.append({"base_url": local, "source": "local_candidate",
                               "ok": verified,
                               "detail": "probed" if verified else reason})
        return {"base": local, "source": source or "", "verified": verified,
                "candidates": candidates, "candidate_base_url": base or local,
                "reason": reason or ("no dispatchable a2a candidate"
                                     if not verified else "probed")}
    except Exception as e:
        log.debug(f"a2a_dispatch: resolve dispatch target skipped: {e}")
        reason = f"resolve failed: {e}"
    fallback = tk._a2a_internal_base(int(runtime_id or 0), exclude=set(excluded))
    return {"base": fallback, "source": source or "", "verified": False,
            "candidates": candidates, "candidate_base_url": base or fallback,
            "reason": reason or "resolve failed"}


def dispatch_a2a(base_url: str, body: dict, headers: dict | None = None,
                 timeout: float = 30.0) -> dict:
    import httpx
    base = _norm(base_url)
    if not base:
        raise A2AUnavailable("A2A base_url unresolved",
                             reason="A2A base_url unresolved", base_url="")
    url = f"{base}/api/a2a"
    try:
        r = httpx.post(url, json=body, headers=headers or {}, timeout=timeout)
    except (httpx.HTTPError, OSError) as e:
        raise A2ATransportError(f"A2A 传输异常（{base}）：{e}", base_url=base,
                                reason=f"传输层异常：{type(e).__name__}: {e}") from e
    status = int(getattr(r, "status_code", 0) or 0)
    text = str(getattr(r, "text", "") or "")[:500]
    if status >= 300:
        raise A2AUpstreamError(f"A2A 上游返回 HTTP {status}", base_url=base,
                               upstream_status=status,
                               reason=f"上游返回 HTTP {status}", detail=text)
    try:
        data = r.json()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {"raw": data}


def classify_dispatch_http_status(exc: A2ADispatchError) -> int:
    if isinstance(exc, A2AUpstreamError) and 400 <= exc.upstream_status < 500:
        return 422
    if isinstance(exc, A2AUnavailable):
        return 422
    return 502


def trigger_org_aggregate(dispatch: dict, targets: list[dict] | None,
                          terminal_status: str) -> dict:
    from src.domains.runtime.a2a_aggregate import (
        trigger_org_aggregate as _impl,
    )

    return _impl(dispatch, targets, terminal_status)


_CLARIFY_RESUMABLE_STATUSES = ("awaiting_input", "pending_review", "processing")


def _clarify_task_id_for_event(event_seq: int) -> str:
    if int(event_seq or 0) <= 0:
        return ""
    try:
        from src.kernel.owner_db import db_pair
        from src.domains.runtime.db_read import runtime_read
        db, _db_lock = db_pair("runtime")
        with runtime_read(db) as _c:
            row = _c.execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? "
                "ORDER BY created_at DESC LIMIT 1", (int(event_seq),)).fetchone()
        return str((row[0] if row else "") or "")
    except Exception as e:
        log.warning(f"clarify continuation: task lookup failed seq={event_seq}: {e}")
        return ""


def _resolve_continuation_target(repo_key: str, issue_number, context: str) -> dict:
    from src.domains.mgmt.public import get_node_by_tag
    from src.api.session_store import get_issue_scene, get_issue_stage

    _sentinels = ("", "pending_review", "done", "cancelled", "failed",
                  "awaiting_input", "resume", "bot_takeover", "issue_closed")
    st = get_issue_stage(repo_key, f"#{issue_number}") or {}
    target = str(st.get("owner_agent") or st.get("stage") or "").strip()
    if target in _sentinels:
        target = ""
        try:
            from src.domains.runtime.event_store import get_events
            for _e in reversed(get_events(
                    repo_key, issue_id=f"#{issue_number}", limit=20) or []):
                _a = str(_e.get("agent_type") or "").strip()
                if _a and _a not in _sentinels:
                    target = _a
                    break
        except Exception as e:
            log.warning(f"clarify continuation: last agent lookup failed "
                        f"{repo_key}/#{issue_number}: {e}")
        if not target:
            target = "issue"
    scene_id, scene_uid = get_issue_scene(repo_key, f"#{issue_number}")
    scene_id = scene_id or "default"
    node = get_node_by_tag(scene_id, target, repo_key=repo_key,
                           user_id=scene_uid or 0) or {}
    skill_name = str(node.get("skill") or "").strip()
    skill_id = 0
    skill_path = ""
    skill_origin = "bound" if skill_name else ""
    try:
        from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
        skill_name, skill_id, skill_path, skill_origin = apply_target_skill(
            {}, context, repo_key, skill_name, skill_id, skill_path, skill_origin)
    except Exception as e:
        log.warning(f"clarify continuation: target skill selection failed: {e}")
    if skill_name and not skill_id:
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            _res = resolve_skill_dispatch(
                skill_name, 0, repo_key=repo_key, user_id=scene_uid or 0,
                scene_id=scene_id, node_tag=target, agent_type=target,
                allow_user=False)
            skill_id = int(_res.get("skill_id") or 0)
            skill_name = _res.get("skill_name") or skill_name
            skill_path = _res.get("skill_path") or skill_name
        except Exception as e:
            log.warning(f"clarify continuation: skill resolve failed "
                        f"({target}@{scene_id}): {e}")
            skill_path = skill_name
    return {"agent": target, "scene_id": scene_id, "scene_uid": scene_uid or 0,
            "node_id": str(node.get("id") or target),
            "skill_name": skill_name, "skill_id": skill_id, "skill_path": skill_path,
            "skill_origin": skill_origin, "context": context}


def _continuation_result(status: str, *, event_seq=0, task_id: str = "",
                         reason: str = "", error: str = "",
                         target_agent: str = "", scene_id: str = "",
                         dedup_kind: str = "", dispatch=None) -> dict:
    return {
        "status": status,
        "dispatched": status == "dispatched",
        "queued": status == "queued",
        "busy": status == "busy",
        "failed": status == "failed",
        "event_seq": int(event_seq or 0),
        "task_id": task_id or "",
        "target_agent": target_agent,
        "scene_id": scene_id,
        "reason": reason,
        "error": error,
        "dedup_kind": dedup_kind,
        "dispatch": dispatch,
    }


def _fail_continuation_event(repo_key: str, issue_number, agent: str,
                             seq: int, reason: str) -> None:
    if int(seq or 0) <= 0:
        return
    try:
        from src.domains.runtime.pipeline.event_pipeline import _fail_event
        _fail_event(int(seq), reason, diag=_dispatch_fail_diag(
            "a2a_continuation_failed", agent_name=agent, phase="dispatch",
            retryable=True,
            suggested_action="确认目标引擎可用后重新发起 clarify 续跑"))
    except Exception as e:
        log.warning(f"clarify continuation: fail event seq={seq} failed: {e}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(int(seq), "failed")
        except Exception as _ue:
            log.warning(f"clarify continuation: update event failed seq={seq}: {_ue}")
    try:
        from src.domains.runtime.event_store import release_event_guard
        release_event_guard(repo_key, f"#{issue_number}", agent, int(seq))
    except Exception as e:
        log.warning(f"clarify continuation: release guard seq={seq} failed: {e}")


def dispatch_issue_continuation(repo_key: str, issue_number, *, context: str = "",
                                actor: str = "", source_seq: int = 0) -> dict:

    import hashlib

    from src.api.a2a_dispatch_guard import append_guarded_a2a_event
    from src.domains.runtime.issues_center import (
        _get_issue_title, get_issue_lifecycle_status)
    from src.kernel.repo_key import from_repo_key
    from src.kernel.issue_ident import native_issue_number

    num = native_issue_number(str(issue_number).lstrip("#"))
    if not num:
        return _continuation_result(
            "failed", error=f"invalid issue_number: {issue_number!r}")

    status = (get_issue_lifecycle_status(repo_key, num) or "").strip()
    if status not in _CLARIFY_RESUMABLE_STATUSES:
        return _continuation_result(
            "skipped",
            reason=(f"issue status '{status or 'unknown'}' is not "
                    "awaiting-input/resumable"))

    info = _resolve_continuation_target(repo_key, num, context)
    agent = info["agent"]
    scene_id = info["scene_id"]
    repository = from_repo_key(repo_key)
    title = ""
    try:
        title = _get_issue_title(repo_key, num) or ""
    except Exception:
        pass
    if not title:
        title = f"Clarify 续跑: {agent}"

    ctx_key = "clarify:" + hashlib.md5(
        f"{num}|{agent}|{context[:500]}".encode("utf-8")).hexdigest()
    payload = {
        "repository": repository,
        "account": actor,
        "issue_number": num,
        "pr_number": None,
        "context": context[:500],
        "source_seq": int(source_seq or 0),
        "ref_seq": int(source_seq or 0),
        "clarify_resume": True,
        **({"skill_name": info["skill_name"]} if info.get("skill_name") else {}),
        **({"skill_id": int(info["skill_id"])} if info.get("skill_id") else {}),
        **({"skill_origin": info["skill_origin"]} if info.get("skill_origin") else {}),
    }
    try:
        kind, value = append_guarded_a2a_event(
            repo_key, num, agent, scene_id,
            title=title, summary=f"Clarify 续跑: → {agent}",
            payload=payload, actor=actor, status="running",
            context_key=ctx_key,
            skill=str(info.get("skill_name") or ""),
            window_seconds=0)
    except Exception as e:
        log.warning(f"clarify continuation: create event failed "
                    f"{repo_key}/#{num} agent={agent}: {e}")
        return _continuation_result(
            "failed", target_agent=agent, scene_id=scene_id,
            error=f"event_store_error: {str(e)[:200]}")

    if kind != "ok":
        _existing_seq = 0
        try:
            _existing_seq = int((value or {}).get("seq") or 0)
        except (TypeError, ValueError):
            _existing_seq = 0
        return _continuation_result(
            "busy", event_seq=_existing_seq,
            task_id=_clarify_task_id_for_event(_existing_seq),
            target_agent=agent, scene_id=scene_id,
            reason=f"active dispatch reused ({kind})", dedup_kind=kind)

    seq = int(value or 0)
    if seq <= 0:
        return _continuation_result(
            "failed", target_agent=agent, scene_id=scene_id,
            error="event_store_returned_empty_seq")

    evt = {
        "type": "a2a_event",
        "repository": repository,
        "source": "a2a",
        "actor": actor,
        "account": actor,
        "issue_id": str(num),
        "payload": dict(payload),
    }
    _info_origin = str(info.get("skill_origin") or "")
    if _info_origin:
        evt["_skill_origin"] = _info_origin
        evt["_env_extra"] = {"GRAPE_SKILL_ORIGIN": _info_origin}
    _dispatch_exc = ""
    try:
        result = run_a2a_dispatch(
            repo_key, seq, agent, evt,
            skill_name=info["skill_name"], skill_id=info["skill_id"],
            skill_path=info["skill_path"], runtime_id=0, backend="",
            issue_number=str(num), repository=repository,
            ref_seq=int(source_seq or 0), allow_queue=False)
    except Exception as e:
        log.warning(f"clarify continuation: dispatch exception seq={seq} "
                    f"agent={agent}: {e}")
        _dispatch_exc = str(e)
        result = {"status": "failed", "seq": seq, "error": _dispatch_exc}

    _status = str((result or {}).get("status") or "").lower()
    _reason = str((result or {}).get("reason")
                  or (result or {}).get("skipped")
                  or (result or {}).get("error") or "")
    if _status in ("ok", "dispatched"):
        _result_seq = 0
        try:
            _result_seq = int((result or {}).get("seq") or 0)
        except (TypeError, ValueError):
            _result_seq = 0
        if _result_seq > 0:
            return _continuation_result(
                "dispatched", event_seq=seq,
                task_id=_clarify_task_id_for_event(seq),
                target_agent=agent, scene_id=scene_id,
                reason=_reason, dispatch=result)
        _err = _reason or "dispatch_returned_without_task"
        _fail_continuation_event(repo_key, num, agent, seq, _err)
        return _continuation_result(
            "failed", event_seq=seq,
            task_id=_clarify_task_id_for_event(seq),
            target_agent=agent, scene_id=scene_id,
            reason=_reason, error=_err, dispatch=result)
    if _status == "skipped":
        return _continuation_result(
            "skipped", event_seq=seq,
            task_id=_clarify_task_id_for_event(seq),
            target_agent=agent, scene_id=scene_id,
            reason=_reason, dispatch=result)
    if _status == "queued":
        return _continuation_result(
            "queued", event_seq=seq,
            task_id=_clarify_task_id_for_event(seq),
            target_agent=agent, scene_id=scene_id,
            reason=_reason, dispatch=result)
    _err = _dispatch_exc or _reason or "dispatch_failed"
    _fail_continuation_event(repo_key, num, agent, seq, _err)
    return _continuation_result(
        "failed", event_seq=seq,
        task_id=_clarify_task_id_for_event(seq),
        target_agent=agent, scene_id=scene_id,
        reason=_reason, error=_err, dispatch=result)


class A2ADispatchDeps:
    __slots__ = (
        "A2A_AGENT_NOT_IN_SCENE",
        "A2A_ALREADY_TAKEN_OVER",
        "A2A_ISSUE_CLOSED",
        "A2A_ISSUE_STATUS_DRIFT",
        "A2A_ISSUE_SYNC_ALREADY_HANDED_OFF",
        "A2A_TARGET_LOOKUP_FAILED",
        "A2A_TARGET_NOT_MANAGED",
        "A2A_TASK_CANCELLED",
        "A2A_TASK_FAILED",
        "DISPATCHABLE_AGENTS",
        "HANDOFF_RESULT_FAILED",
        "HANDOFF_RESULT_PENDING_REVIEW",
        "HANDOFF_RESULT_REJECTED",
        "HTTPException",
        "JSONResponse",
        "REASON_NOT_IN_SCENE",
        "_A2A_REPLAYABLE_STATUSES",
        "_A2A_REPO_VERDICT_CODES",
        "_A2A_SKIP_REASON_CODES",
        "_A2A_TERMINAL_STATUSES",
        "_CROSS_PIPELINE_HANDOFF_EXAMPLE",
        "_CROSS_PIPELINE_SKIP_CONTRACT",
        "_DEPLOY_TARGET_AGENTS",
        "_PIPELINE_HANDOFF_PATH",
        "_REJECT_FORWARD_SKIP",
        "_a2a_attach_compensation_notice",
        "_a2a_close_skip_enum",
        "_a2a_closed_issue_pending_review",
        "_a2a_compensation_intent",
        "_a2a_context_key",
        "_a2a_event_store_failed_response",
        "_a2a_guard_skip_response",
        "_a2a_http_error",
        "_a2a_idempotent_hit_response",
        "_a2a_issue_cancelled",
        "_a2a_issue_has_merged_pr",
        "_a2a_issue_vcs_check",
        "_a2a_lifecycle_hint",
        "_a2a_manual_compensation",
        "_a2a_pr_number",
        "_a2a_qa_review_skip_response",
        "_a2a_qa_verdict_skip_response",
        "_a2a_register_repo",
        "_a2a_repo_fallback_check",
        "_a2a_resolve_replay_successor",
        "_a2a_skip_binding_mismatch",
        "_a2a_skip_reason",
        "_a2a_skip_response",
        "_a2a_source_event_seq",
        "_a2a_stamp_degraded",
        "_a2a_supersede_old_event",
        "_a2a_target_failure",
        "_a2a_target_repo_skip_response",
        "_active_a2a_event_seqs",
        "_advance_a2a_issue_stage",
        "_attach_skipped_nodes",
        "_augment_a2a_dispatch_response",
        "_authorize_a2a",
        "_build_handoff_endpoint_hint",
        "_cancel_superseded_queued_a2a",
        "_collect_node_terminal_states",
        "_compute_skipped_nodes",
        "_copy_redispatch_markers",
        "_cross_pipeline_handoff",
        "_duplicate_a2a_original_refs",
        "_duplicate_a2a_skip_response",
        "_audit_duplicate_a2a_skip",
        "_enqueue_a2a_queued",
        "_force_round_idempotency_key",
        "_handoff_result_of",
        "_has_active_a2a_event",
        "_is_deploy_class",
        "_is_legal_forward_skip",
        "_is_valid_issue_number",
        "_issue_exists_in_db",
        "_issue_repo_mismatch",
        "_node_id",
        "_notify_skipped_nodes",
        "_qa_verdict_dispatch_markers",
        "_queued_a2a_response",
        "_repo_key_to_repository",
        "_resolve_a2a_current_stage",
        "_resolve_a2a_repo_scope",
        "_resolve_cross_repo_issue_number",
        "_runtime_db",
        "_scene_node_check",
        "is_jwt_or_api_key",
        "json",
        "log",
        "native_issue_number",
        "os",
        "qa_review_gate_markers",
        "resolve_actor_account",
        "run_a2a_dispatch",
    )
    __annotations__ = build_annotations(__slots__)
    __required__ = frozenset(__slots__)

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

    def as_dict(self) -> dict:
        """Return all slots as a dict for **kwargs unpacking."""
        return {s: getattr(self, s) for s in type(self).__slots__}


def _a2a_session_route(_runtime_db, repo_key, agent_name, runtime_id, _skill_origin,
                       skill_name, skill_id, skill_path):
    from src.kernel.session_manager import db_lock
    backend = ""
    with db_lock:
        c = _runtime_db().cursor()
        if not runtime_id:
            c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        else:
            c.execute("SELECT 0, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        if row:
            if not runtime_id:
                runtime_id = row[0] or 0
            if row[0]:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            if runtime_id and not backend:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            if not _skill_origin:
                skill_name = row[1] or ""
                skill_id = row[2] or 0
                if row[2]:
                    from src.domains.mgmt.public import get_skill_by_id
                    _sk = get_skill_by_id(row[2])
                    if _sk:
                        skill_name = _sk.get("skill_name") or skill_name
                        skill_path = _sk.get("skill_path") or skill_name
    return runtime_id, backend, skill_name, skill_id, skill_path


# 调用方随交办提供的 head 锚点字段（worktree/交付 sha）。取第一个
# 形似 sha 的值；仅用于与远端 PR head 比对留痕，不作为放行门。
_A2A_HEAD_ANCHOR_FIELDS = ("head_sha", "worktree_head_sha", "delivery_sha",
                           "_review_head_sha", "review_head_sha")


def _a2a_request_head_sha(payload) -> str:
    """从 payload 提取调用方 head 锚点；缺失或非 sha 形态返回空串。"""
    if not isinstance(payload, dict):
        return ""
    from src.kernel.sha_snapshot import MIN_SHA_LEN as _min
    for _key in _A2A_HEAD_ANCHOR_FIELDS:
        _val = str(payload.get(_key) or "").strip().lower()
        if len(_val) >= _min:
            return _val
    return ""


def _a2a_sre_subscribed(_runtime_db, repo_key):
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _runtime_db().cursor()
        c.execute(
            "SELECT subscribe_events FROM devops_agent_session WHERE repo_key=? AND agent_type='sre'",
            (repo_key,))
        row = c.fetchone()
    return (row[0] or "") if row else None


async def a2a_endpoint(request, body, user, A2A_AGENT_NOT_IN_SCENE=None, A2A_ALREADY_TAKEN_OVER=None, A2A_ISSUE_CLOSED=None, A2A_ISSUE_STATUS_DRIFT=None, A2A_ISSUE_SYNC_ALREADY_HANDED_OFF=None, A2A_TARGET_LOOKUP_FAILED=None, A2A_TARGET_NOT_MANAGED=None, A2A_TASK_CANCELLED=None, A2A_TASK_FAILED=None, DISPATCHABLE_AGENTS=None, HANDOFF_RESULT_FAILED=None, HANDOFF_RESULT_PENDING_REVIEW=None, HANDOFF_RESULT_REJECTED=None, HTTPException=None, JSONResponse=None, REASON_NOT_IN_SCENE=None, _A2A_REPLAYABLE_STATUSES=None, _A2A_REPO_VERDICT_CODES=None, _A2A_SKIP_REASON_CODES=None, _A2A_TERMINAL_STATUSES=None, _CROSS_PIPELINE_HANDOFF_EXAMPLE=None, _CROSS_PIPELINE_SKIP_CONTRACT=None, _DEPLOY_TARGET_AGENTS=None, _PIPELINE_HANDOFF_PATH=None, _REJECT_FORWARD_SKIP=None, _a2a_attach_compensation_notice=None, _a2a_close_skip_enum=None, _a2a_closed_issue_pending_review=None, _a2a_compensation_intent=None, _a2a_context_key=None, _a2a_event_store_failed_response=None, _a2a_guard_skip_response=None, _a2a_http_error=None, _a2a_idempotent_hit_response=None, _a2a_issue_cancelled=None, _a2a_issue_has_merged_pr=None, _a2a_issue_vcs_check=None, _a2a_lifecycle_hint=None, _a2a_manual_compensation=None, _a2a_pr_number=None, _a2a_qa_review_skip_response=None, _a2a_qa_verdict_skip_response=None, _a2a_register_repo=None, _a2a_repo_fallback_check=None, _a2a_resolve_replay_successor=None, _a2a_skip_binding_mismatch=None, _a2a_skip_reason=None, _a2a_skip_response=None, _a2a_source_event_seq=None, _a2a_stamp_degraded=None, _a2a_supersede_old_event=None, _a2a_target_failure=None, _a2a_target_repo_skip_response=None, _active_a2a_event_seqs=None, _advance_a2a_issue_stage=None, _attach_skipped_nodes=None, _augment_a2a_dispatch_response=None, _authorize_a2a=None, _build_handoff_endpoint_hint=None, _cancel_superseded_queued_a2a=None, _collect_node_terminal_states=None, _compute_skipped_nodes=None, _copy_redispatch_markers=None, _cross_pipeline_handoff=None, _duplicate_a2a_skip_response=None, _audit_duplicate_a2a_skip=None, _enqueue_a2a_queued=None, _force_round_idempotency_key=None, _handoff_result_of=None, _has_active_a2a_event=None, _is_deploy_class=None, _is_legal_forward_skip=None, _is_valid_issue_number=None, _issue_exists_in_db=None, _issue_repo_mismatch=None, _node_id=None, _notify_skipped_nodes=None, _qa_verdict_dispatch_markers=None, _queued_a2a_response=None, _repo_key_to_repository=None, _resolve_a2a_current_stage=None, _resolve_a2a_repo_scope=None, _resolve_cross_repo_issue_number=None, _runtime_db=None, _scene_node_check=None, is_jwt_or_api_key=None, json=None, log=None, native_issue_number=None, os=None, qa_review_gate_markers=None, resolve_actor_account=None, run_a2a_dispatch=None, **_extra):
    """Agent-to-Agent 业务派发体：搬自路由层，路由层仅保留解析/鉴权/委托。"""
    from src.domains.mgmt.public import skill_dispatch_binding_error as _skill_binding_error_type
    _SkillBindingError = _skill_binding_error_type()
    agent_name = body.agent or ""
    payload = body.payload or {}
    from src.domains.runtime.engine.repogit import (
        normalize_workspace_strict as _normalize_ws_strict,
    )
    _ws_strict = _normalize_ws_strict(
        getattr(body, "workspace_strict", "") or payload.get("workspace_strict", ""))
    if _ws_strict is not None:
        payload["workspace_strict"] = _ws_strict
    try:
        _source_seq = int(body.source_event_seq or payload.get("source_event_seq")
                          or payload.get("source_seq") or 0)
    except (TypeError, ValueError):
        _source_seq = 0

    _, _comp_cb_text = _a2a_compensation_intent(payload, _source_seq)
    _is_manual_comp = bool(_comp_cb_text)

    if not agent_name:
        raise _a2a_http_error(400, reason_code="missing_agent", retryable=True,
                                 message="missing agent field")
    from src.domains.runtime.engine.a2a_entry_validation import (
        field_error_message as _a2a_field_error_message,
        missing_required_fields as _a2a_missing_required_fields,
    )
    _a2a_identity_missing = _a2a_missing_required_fields(
        agent_name, payload, fields=("agent", "repository"))
    if _a2a_identity_missing:
        raise _a2a_http_error(
            400, reason_code="missing_required_fields", retryable=True,
            message=_a2a_field_error_message(_a2a_identity_missing),
            detail={"missing_fields": _a2a_identity_missing})
    if not payload.get("issue_number") and not payload.get("pr_number"):
        raise _a2a_http_error(
            400, reason_code="missing_anchor", error_code="A2A_MISSING_ANCHOR",
            retryable=False,
            message=("missing a2a anchor: payload.issue_number or payload.pr_number is required "
                     "(at least one). For a PR that has no linked Issue, pass pr_number and the "
                     "event is recorded by PR dimension without injecting ISSUE_NUMBER. If neither "
                     "anchor is available, post the conclusion as a PR comment and state the "
                     "degradation reason."),
            detail={
                "missing_fields": ["issue_number", "pr_number"],
                "hint": ("PR 无关联 Issue 时传 payload.pr_number；两者都没有则无法交办，"
                         "请在 PR 评论中承载结论并说明降级原因"),
                "example": {"agent": "coding", "payload": {"repository": "owner/repo",
                                                            "pr_number": "123",
                                                            "context": "..."}},
            })

    issue_number_early = str(payload.get("issue_number") or "")
    if agent_name not in DISPATCHABLE_AGENTS:
        raise _a2a_http_error(400, reason_code="invalid_agent", retryable=True,
                                 message=f"invalid agent '{agent_name}': must be one of {', '.join(DISPATCHABLE_AGENTS)}")
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))
    if not issue_number_early:
        _pr_anchor_raw = str(payload.get("pr_number") or "").strip().lstrip("#")
        if not _pr_anchor_raw.isdigit() or int(_pr_anchor_raw) <= 0:
            raise _a2a_http_error(
                400, reason_code="invalid_pr", error_code="A2A_INVALID_PR_ANCHOR",
                retryable=True,
                message=(f"invalid pr_number '{_pr_anchor_raw[:50]}': when issue_number is "
                         f"absent, pr_number must be a positive PR number (e.g. '123')"))
        payload["pr_number"] = _pr_anchor_raw
    try:
        repository_early = normalize_a2a_repository(payload.get("repository"))
    except InvalidRepositoryError as _repo_invalid:
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                              message=str(_repo_invalid))

    repository = repository_early
    _a2a_account_declared = "account" in payload
    account = str(payload.get("account", "") or "").strip()
    context = payload.get("context", "")
    issue_number = payload.get("issue_number", "")
    pr_number = _a2a_pr_number(payload)

    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    _a2a_resolution_source = _a2a_resolution.resolution_source
    repo_key = (_a2a_resolution.repo_key if _a2a_resolution.resolved
                else _a2a_resolution.probe_key)
    log.info(f"A2A: agent={agent_name}, repo={repository}, repo_key={repo_key}, "
             f"resolution_source={_a2a_resolution_source or 'none'}")

    _a2a_session_info = None
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(
                403, reason_code="repo_not_bound", error_code="REPO_NOT_BOUND_TO_USER",
                retryable=False,
                message=("当前用户未关联该仓库（user_repos 无关联记录，与凭据无关）："
                         "请先在仓库列表同步/加入该仓库，或由托管人在仓库成员中添加后再发起 A2A"))
    else:
        _a2a_session_info = _authorize_a2a(request, repo_key)

    from src.domains.mgmt.public import (
        is_write_repo_agent as _is_write_repo_agent,
        require_repo_credentials_complete as _require_repo_creds,
    )
    if user and _is_write_repo_agent(agent_name):
        _allow_incomplete = bool(payload.get("allow_incomplete_credentials"))
        _require_repo_creds(repo_key, f"向 {agent_name} 派发任务", user,
                           allow_incomplete_credentials=_allow_incomplete)

    _compensation_info = _a2a_manual_compensation(
        payload=payload, issue_number=issue_number, pr_number=pr_number,
        source_seq=_source_seq, repo_key=repo_key, account=account)
    if _compensation_info:
        issue_number = _compensation_info.get("issue_number") or issue_number
        issue_number_early = str(issue_number or "")
        pr_number = _compensation_info.get("pr_number") or pr_number
        _source_seq = int(_compensation_info.get("source_event_seq") or 0)
        log.info(f"A2A #5168: manual compensation source_seq={_source_seq} "
                 f"issue=#{issue_number} pr={pr_number or '<missing>'} "
                 f"marker={_compensation_info.get('compensated_by')}")

    issue_number_early = str(issue_number or "")
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))

    try:
        _cc_755 = payload.get("carried_context") if isinstance(payload.get("carried_context"), dict) else {}
        _mapped_num, _mapped_via = _resolve_cross_repo_issue_number(repo_key, issue_number_early, _cc_755)
        if _mapped_via in ("target_field", "db_mapping") and _mapped_num != issue_number_early:
            payload["issue_number"] = _mapped_num
            issue_number_early = _mapped_num
            issue_number = _mapped_num
            if isinstance(payload.get("carried_context"), dict):
                payload["carried_context"]["target_issue_number"] = native_issue_number(_mapped_num)
            log.info(f"A2A #755: issue_number backfilled to {_mapped_num} (via {_mapped_via}, repo={repo_key})")
    except Exception as _755_e:
        log.warning(f"A2A #755: entry issue_number backfill failed, keep original: {_755_e}")

    _pr_anchor = f"pr_{pr_number}" if (pr_number and not issue_number) else ""
    _event_anchor = str(issue_number) if issue_number else _pr_anchor
    _event_anchor_ref = f"#{_event_anchor}" if _event_anchor else ""

    _caller_login = ""
    if isinstance(user, dict):
        _caller_login = str(
            user.get("username") or user.get("login") or user.get("name") or ""
        ).strip()
    account = resolve_actor_account(
        {"type": "a2a_event", "actor": _caller_login, "payload": payload,
         "issue_id": f"#{issue_number}" if issue_number else "",
         "repository": repository},
        repo_key,
    )
    payload["account"] = account

    try:
        from src.kernel.assembly_selfcheck import check_assembly, format_report
        _assembly_report = check_assembly(
            role=(os.environ.get("GRAPE_PROCESS_ROLE") or "event"),
            required_ports=("vcs_cards", "vcs_provider"),
            required_modules=("src.domains.runtime.pipeline_status",
                              "src.domains.runtime.vcs.platform_card"))
    except Exception as _asm_e:
        log.warning(f"A2A #4887: assembly preflight skipped: {_asm_e}")
        _assembly_report = {"ok": True}
    if not _assembly_report.get("ok"):
        from src.domains.runtime.agents.failure_info import build_failure_info
        _missing_ports = list(_assembly_report.get("missing_ports") or [])
        _missing_modules = list(_assembly_report.get("missing_modules") or [])
        _asm_msg = format_report(_assembly_report) + "；" + (_assembly_report.get("hint") or "")
        _asm_fi = build_failure_info(
            error_type="AssemblyUnavailable", phase="dispatch",
            message=_asm_msg,
            port=_missing_ports[0] if _missing_ports else "",
            module=(_missing_modules[0].get("module") if _missing_modules else ""))
        log.error(f"A2A #4887: assembly unavailable before dispatch: {_asm_msg}")
        try:
            import hashlib as _asm_hashlib
            _asm_fp = _asm_hashlib.sha256(
                f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
            from src.domains.runtime.event_store import append_event as _asm_append
            _asm_append(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A assembly unavailable: {_asm_msg[:150]}",
                payload={"a2a_trace": True, "fingerprint": _asm_fp,
                         "repository": repository, "account": account,
                         "issue_number": issue_number, "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
                         "failure_info": _asm_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{_asm_msg[:200]}")
        except Exception as _asm_te:
            log.warning(f"A2A #4887: assembly failure trace write failed: {_asm_te}")
        return JSONResponse(status_code=503, content={
            "code": 503,
            "dispatched": False,
            "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
            "message": "A2A 未派发：本进程装配能力不可用（端口未绑定或关键模块缺失）",
            "missing_ports": _missing_ports,
            "missing_modules": _missing_modules,
            "failure_info": _asm_fi,
            "hint": (_assembly_report.get("hint") or "")
                    + "；修复后重启对应进程，或改走已装配的进程入口重试",
            "handoff_result": HANDOFF_RESULT_FAILED,
            "source_seq": _source_seq,
        })

    _repo_unregistered = False
    _repo_registry_error = ""
    try:
        from src.domains.mgmt import public as _mg_pub_mr
        if not _mg_pub_mr.repo_registered_any(repo_key):
            _repo_unregistered = True
            log.info(f"A2A: repo not in managed_repos, require reachability evidence before dispatch: {repo_key}")
    except Exception as _mr_e:
        _repo_unregistered = True
        _repo_registry_error = A2A_TARGET_LOOKUP_FAILED
        log.warning(f"A2A #4091: managed_repos existence check failed (fail-closed, "
                    f"reachability evidence required): {repo_key}: {_mr_e}")

    import re as _re_idem
    _idem_key = str(body.idempotency_key or payload.get("idempotency_key", "") or "").strip()
    if _idem_key and not _re_idem.fullmatch(r"[A-Za-z0-9_:.\-]{1,128}", _idem_key):
        raise _a2a_http_error(
            400, reason_code="invalid_idempotency_key", retryable=False,
            message=("invalid idempotency_key: 1-128 chars of [A-Za-z0-9_:.-] expected"
                     " (derive it from source task_id + target agent, e.g. 'task-42:qa')"))

    _force = bool(getattr(body, "force", False) or payload.get("force"))
    _queue_top_explicit = "queue" in getattr(body, "model_fields_set", set())
    _queue_payload_explicit = isinstance(payload, dict) and "queue" in payload
    if _queue_top_explicit:
        _queue = bool(getattr(body, "queue", False))
    elif _queue_payload_explicit:
        _queue = bool(payload.get("queue"))
    else:
        _queue = False
    _queue_explicit = _queue_top_explicit or _queue_payload_explicit
    _a2a_ctx_key = _a2a_context_key(_idem_key, context)
    _queue_replay_old_seq = 0
    _replay_supersede_seq = 0

    if _force:
        try:
            from src.domains.mgmt.public import log_audit as _audit_fn
            _audit_fn(
                "a2a_force_handoff",
                user_id=(user or {}).get("id", 0),
                operator_id=(user or {}).get("id", 0),
                detail={"repo_key": repo_key, "agent": agent_name,
                        "issue_number": issue_number_early, "idempotency_key": _idem_key},
            )
            log.warning(f"A2A force=true: repo={repo_key} agent={agent_name} "
                        f"issue={issue_number_early} idem={_idem_key} (dispatch gate bypassed)")
        except Exception as _fe:
            log.warning(f"A2A force audit failed: {_fe}")

    import hashlib as _hashlib
    _fingerprint = _hashlib.sha256(
        f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
    from src.api.a2a_dispatch_idempotency import (
        compute_dispatch_fingerprint, find_fingerprint_duplicate, A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY)
    _dispatch_fp = compute_dispatch_fingerprint(
        repository, issue_number_early, agent_name, payload)
    # 生命周期交棒幂等锚（与评论载体解耦）。仅当 payload 显式声明
    # issue-sync 交办时生效；跨流水线与场内派发共用同一键。
    from src.api.a2a_handoff_anchor import resolve_issue_sync_anchor
    _issue_sync_anchor = resolve_issue_sync_anchor(
        payload, repo_key, pr_number, issue_number)
    # A2A 门禁（去重/取消）的降级标记袋。门禁读取失败不再等价于
    # 「无重复 / 未取消」，标记统一并入响应 detail，调用方与运维都能看到。
    _a2a_degraded: dict = {}
    _qa_dispatch_gate: dict = {}
    _qa_gate_markers: dict = {}
    _qa_review_gate: dict = {}
    try:
        target_scene_id = payload.get("target_scene_id", "")
        target_node = payload.get("target_node", "")
        carried_context = payload.get("carried_context") or {}
        target_assignee = payload.get("target_assignee", "")
        engine_config = payload.get("engine_config")

        if str(target_scene_id or "").strip() and not str(target_node or "").strip():
            target_node = _DEFAULT_TARGET_NODE
            _a2a_degraded["cross_pipeline_default_node"] = (
                "target_node omitted; defaulting to 'vod' (deprecated since #4922). "
                "Pass an explicit target_node in payload; the default will be "
                "re-evaluated after a release cycle.")
            log.info(
                "A2A: cross-pipeline handoff without target_node, using default "
                f"vod (repo={repo_key} issue=#{issue_number})")


        _a2a_missing_fields = _a2a_missing_required_fields(
            agent_name, payload, account=account,
            account_declared=_a2a_account_declared,
            fields=("account", "context"))
        if _a2a_missing_fields:
            raise _a2a_http_error(
                400, reason_code="missing_required_fields", retryable=True,
                message=_a2a_field_error_message(_a2a_missing_fields),
                detail={"missing_fields": _a2a_missing_fields})

        if issue_number:
            from src.domains.runtime.engine.takeover import active_takeover_for
            _tko_sess = active_takeover_for(repo_key, f"#{issue_number}")
            if _tko_sess:
                log.info(f"A2A: rejected — issue=#{issue_number} is under active takeover "
                         f"{_tko_sess.get('id')} (agent={_tko_sess.get('agent_type')})")
                try:
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(
                        repo_key, "a2a_event", "already_taken_over",
                        detail=f"takeover={_tko_sess.get('id') or ''}",
                        issue_id=f"#{issue_number}")
                except Exception as _tko_audit_e:
                    log.warning(f"A2A: takeover skip audit failed: {_tko_audit_e}")
                _tko_message = (f"Issue #{issue_number} 正被 "
                                f"{_tko_sess.get('username') or '用户'} 接管中（"
                                f"takeover={_tko_sess.get('id')}），禁止自动派发；"
                                f"请勿改用其它仓库键重试")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "already_taken_over", agent=_tko_sess.get("agent_type") or "",
                    source_seq=_source_seq, status="error", status_code=409,
                    reason=_tko_message,
                    error_code=A2A_ALREADY_TAKEN_OVER,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    reason_code="already_taken_over",
                    retryable=False, queue=False,
                    details={"takeover_id": _tko_sess.get("id") or "",
                             "agent": _tko_sess.get("agent_type") or ""},
                    extra={"error": "already_taken_over",
                           "takeover_id": _tko_sess.get("id") or ""}),
                    _a2a_degraded)

        _a2a_ref_seq = _a2a_source_event_seq(_a2a_session_info)
        if not _a2a_ref_seq and _source_seq:
            _a2a_ref_seq = int(_source_seq)
        if _compensation_info:
            _a2a_ref_seq = int(_compensation_info.get("source_event_seq") or 0)
            _source_seq = _a2a_ref_seq
        if not _source_seq and _a2a_ref_seq:
            _source_seq = int(_a2a_ref_seq)

        _ref_seq_scope = ""
        _source_seq_scope = ""
        try:
            from src.domains.runtime.event_store import is_live_event_seq as _is_live_seq
            _ref_live = bool(_a2a_ref_seq) and _is_live_seq(repo_key, int(_a2a_ref_seq))
            _src_live = bool(_source_seq) and _is_live_seq(repo_key, int(_source_seq))
            if not _ref_live and _src_live:
                log.info(
                    f"A2A: normalize non-live ref_seq={_a2a_ref_seq} to live "
                    f"source_seq={_source_seq} (repo={repo_key})")
                _a2a_ref_seq = int(_source_seq)
                _ref_live = True
            if not _src_live and _ref_live:
                log.info(
                    f"A2A: normalize non-live source_seq={_source_seq} to live "
                    f"ref_seq={_a2a_ref_seq} (repo={repo_key})")
                _source_seq = int(_a2a_ref_seq)
                _src_live = True
            _ref_seq_scope = "live" if _ref_live else ""
            _source_seq_scope = "live" if _src_live else ""
            if (_a2a_ref_seq or _source_seq) and not (_ref_live or _src_live):
                log.warning(
                    f"A2A: cross-segment seq not in live events domain "
                    f"(ref={_a2a_ref_seq}, source={_source_seq}, repo={repo_key}) — "
                    f"kept for audit but marked unresolved")
        except Exception as _seq_scope_e:
            log.warning(f"A2A: seq domain resolve failed: {_seq_scope_e}")

        _lifecycle_drift_force_recoverable = False
        _allow_cancelled_handoff = False
        # 同一幂等键重放（原事件已被补偿置 cancelled）自动解除终态。
        _cancelled_idem_replay = False
        # closed Issue 显式后续语义放行标记（空=未放行）。
        _closed_followup = ""
        _allow_closed_followup = False
        _allow_pr_review = False
        _pr_review_state = ""
        # 提前关闭 Issue + 关联 PR 仍 open 时放行返工类交办（落 bypass 审计）。
        _allow_pr_rework = False
        _pr_rework_bypass: dict = {}
        if issue_number:
            from src.api.a2a_dispatch_idempotency import (
                check_issue_lifecycle, record_dispatch_block_skip,
                should_allow_closed_dispatch, closed_issue_alternatives,
                A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY, A2A_ISSUE_CLOSED_REASON,
                record_pending_review_fallback,
                check_associated_pr_reviewable, A2A_REVIEW_AGENTS,
                A2A_PR_REWORK_AGENTS, A2A_PR_REWORK_BYPASS_REASON,
                record_closed_prematurely_pr_rework_allow,
                A2A_ISSUE_CLOSED_PREMATURELY_REASON)
            import asyncio as _aio_closed
            _lifecycle = await _aio_closed.to_thread(
                check_issue_lifecycle, repo_key, issue_number)
            _block_code = str((_lifecycle or {}).get("code") or "")
            _task_status = str((_lifecycle or {}).get("task_status") or "")
            _issue_state = str((_lifecycle or {}).get("issue_state") or "")
            _state_source = str((_lifecycle or {}).get("state_source") or "")
            _state_source_detail = str(
                (_lifecycle or {}).get("state_source_detail") or "")
            if _block_code and _force and bool(_lifecycle.get("drift")) and bool(
                    _lifecycle.get("recoverable")):
                _lifecycle_drift_force_recoverable = True
                log.info(
                    f"A2A #5990: force=true recover state drift "
                    f"issue=#{issue_number} platform_status="
                    f"{_lifecycle.get('platform_status')} vcs_state="
                    f"{_lifecycle.get('vcs_state')} code={_block_code}")
            if _block_code:
                _cancelled_recoverable = False
                if _block_code == "task_cancelled":
                    try:
                        from src.domains.runtime.engine import cascade_resume as _cr
                        _cancelled_recoverable = _cr.issue_cancelled_recoverable(
                            repo_key, issue_number)
                    except Exception as _cre:
                        log.warning(
                            f"A2A #5357: cascade resume probe failed "
                            f"issue=#{issue_number}: {_cre}")
                    if _cancelled_recoverable:
                        log.info(
                            f"A2A #5357: cancelled issue #{issue_number} has delivered "
                            f"upstream conclusion → auto-recover handoff to {agent_name} "
                            f"(Issue #4933)")
                        _allow_cancelled_handoff = True
                    elif _force and _issue_state == "open":
                        _allow_cancelled_handoff = True
                        log.info(
                            f"A2A #6047: force=true re-dispatch cancelled task "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} issue_state={_issue_state} "
                            f"source={_state_source_detail or _state_source}")
                    # 同一幂等键重跑（原事件已被补偿置 cancelled）视为
                    # 合法重放——自动解除 cancelled 终态并重新派发，无需调用方先
                    # force。只在命中可重派终态事件时放行，取消后的新信号仍拒绝。
                    if _idem_key:
                        try:
                            from src.domains.runtime.event_store import (
                                find_event_by_idempotency_key as _find_idem_ev)
                            _prev_ev = _find_idem_ev(repo_key, _idem_key)
                            if _prev_ev:
                                _prev_issue = str(_prev_ev.get("issue_id") or "").strip().lstrip("#")
                                _req_issue = str(issue_number or "").strip().lstrip("#")
                                _prev_agent = str(_prev_ev.get("agent_type") or "").strip()
                                _prev_status = str(_prev_ev.get("status") or "")
                                if (_prev_status in _A2A_REPLAYABLE_STATUSES
                                        and _prev_issue and _prev_issue == _req_issue
                                        and _prev_agent and _prev_agent == str(agent_name or "").strip()):
                                    _cancelled_idem_replay = True
                                    log.info(
                                        f"A2A #7655: cancelled issue #{issue_number} "
                                        f"idempotent replay key={_idem_key} "
                                        f"prev_seq={_prev_ev.get('seq')} "
                                        f"status={_prev_status} → allow replay")
                                elif _prev_status in _A2A_REPLAYABLE_STATUSES:
                                    log.info(
                                        f"A2A #7655: replay probe rejected key={_idem_key} "
                                        f"prev_issue={_prev_ev.get('issue_id') or '-'} "
                                        f"prev_agent={_prev_agent or '-'} "
                                        f"request_issue=#{issue_number} agent={agent_name}")
                        except Exception as _ir_e:  # noqa: BLE001 - 探测失败保持拒绝
                            log.warning(
                                f"A2A #7655: replay probe failed "
                                f"issue=#{issue_number}: {_ir_e}")
                # Issue 已关闭但携带显式后续语义（context 标记或
                # force=true）时按口径 A 放行；否则保留拒绝并附结构化替代。
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    if _task_status in ("cancelled", "canceled"):
                        log.info(
                            f"A2A #6181: cancelled issue really closed on VCS "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} gitcode_state={_issue_state} "
                            f"source={_state_source_detail or _state_source} "
                            f"— force follow-up not allowed")
                    else:
                        _allow_closed_followup, _closed_followup = (
                            should_allow_closed_dispatch(True, context, force=_force))
                        # 复核类交办的对象是 PR 而非 Issue。Issue 已关闭
                        # 但关联 PR 仍处于 open 时，放行复核角色派发，无需调用方另加
                        # 后续语义标记；PR 已合并/关闭或无法确认时保持原有拒绝。
                        # 返工交办（qa 发现 Required 后回推 coding）的
                        # 对象同样是 PR。提前关闭 Issue 但关联 PR 仍 open 时，按 PR
                        # 生命周期放行并落 bypass 审计；PR 已终结/无法确认仍拒绝，
                        # 由下方结构化错误体回填 PR 归因。
                        _rework_candidate = (
                            _block_code == A2A_ISSUE_CLOSED_PREMATURELY_REASON
                            and agent_name in A2A_PR_REWORK_AGENTS)
                        if (not _allow_closed_followup and pr_number
                                and (agent_name in A2A_REVIEW_AGENTS
                                     or _rework_candidate)):
                            _pr_guard = await _aio_closed.to_thread(
                                check_associated_pr_reviewable, repo_key, pr_number)
                            _pr_review_state = str(_pr_guard.get("state") or "")
                            _pr_live_head = str(_pr_guard.get("head_sha") or "")
                            if _pr_guard.get("reviewable"):
                                _closed_followup = f"pr_open:PR#{pr_number}"
                                if agent_name in A2A_REVIEW_AGENTS:
                                    _allow_pr_review = True
                                elif _rework_candidate:
                                    _allow_pr_rework = True
                                    _req_head = _a2a_request_head_sha(payload)
                                    _reanchor = bool(
                                        _req_head and _pr_live_head
                                        and _req_head != _pr_live_head)
                                    _pr_rework_bypass = {
                                        "bypass_reason": A2A_PR_REWORK_BYPASS_REASON,
                                        "associated_pr_number": str(pr_number),
                                        "associated_pr_state": "open",
                                        "compared_head_sha": _req_head,
                                        "compared_live_head_sha": _pr_live_head,
                                        "reanchor_head": _reanchor,
                                    }
                                    await _aio_closed.to_thread(
                                        record_closed_prematurely_pr_rework_allow,
                                        repo_key, issue_number, agent_name,
                                        pr_number, "open", _req_head,
                                        _pr_live_head, _reanchor)
                    if _allow_closed_followup or _allow_pr_review or _allow_pr_rework:
                        log.info(
                            f"A2A #5260/#6521/#7521: closed issue allowed "
                            f"(followup={_allow_closed_followup}, "
                            f"pr_review={_allow_pr_review}, "
                            f"pr_rework={_allow_pr_rework}) "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} state={_issue_state} "
                            f"pr_state={_pr_review_state or '-'} "
                            f"source={_state_source_detail or _state_source} "
                            f"followup={_closed_followup}")
                        _a2a_degraded["closed_followup_exempt"] = _closed_followup
                        if _pr_rework_bypass:
                            _a2a_degraded.update(_pr_rework_bypass)
                        if isinstance(payload, dict):
                            payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
                        if _allow_closed_followup:
                            try:
                                from src.domains.runtime.issues_center import (
                                    resume_issue_for_closed_followup)
                                await _aio_closed.to_thread(
                                    resume_issue_for_closed_followup,
                                    repo_key, issue_number, _closed_followup)
                            except Exception as _cfe:
                                log.warning(
                                    f"A2A #5260: closed-followup reflow exempt failed "
                                    f"issue=#{issue_number}: {_cfe}")
            _sre_release_handoff = False
            if _block_code == "issue_closed" and agent_name == "sre":
                try:
                    from src.domains.runtime.pr_issue_auto_close import (
                        was_autoclosed_on_merge)
                    from src.domains.runtime.issues_center import (
                        issue_pending_release)
                    if (was_autoclosed_on_merge(repo_key, issue_number)
                            and issue_pending_release(repo_key, issue_number)):
                        _sre_release_handoff = True
                        log.info(
                            f"A2A #6141: allow sre release handoff for "
                            f"merge-autoclosed issue #{issue_number} "
                            f"(release pending, repo={repo_key})")
                except Exception as _sre_gate_e:
                    log.warning(
                        f"A2A #6141: sre release gate probe failed for "
                        f"issue #{issue_number}: {_sre_gate_e}")
            _sre_exempt_handoff = False
            if (_block_code in ("issue_closed", "issue_closed_prematurely")
                    and agent_name == "sre" and not _sre_release_handoff):
                try:
                    from src.domains.runtime.sre_merge_exempt import (
                        allow_sre_after_close, resume_card_for_sre)
                    _exempt_ok, _exempt_why = await _aio_closed.to_thread(
                        allow_sre_after_close, repo_key, issue_number)
                    if _exempt_ok:
                        _sre_exempt_handoff = True
                        await _aio_closed.to_thread(
                            resume_card_for_sre, repo_key, issue_number)
                        log.info(
                            f"A2A sre exempt-after-close: allowed handoff "
                            f"issue=#{issue_number} repository={repository}")
                    else:
                        log.info(
                            f"A2A sre exempt-after-close not applied: "
                            f"issue=#{issue_number} repository={repository} "
                            f"reason={_exempt_why}")
                except Exception as _sre_ex:
                    log.warning(
                        f"A2A sre exempt-after-close check failed "
                        f"issue=#{issue_number}: {_sre_ex}")
            if (_block_code and not _cancelled_recoverable
                    and not _lifecycle_drift_force_recoverable
                    and not _allow_cancelled_handoff
                    and not _cancelled_idem_replay
                    and not _allow_closed_followup
                    and not _allow_pr_review
                    and not _allow_pr_rework
                    and not _sre_release_handoff
                    and not _sre_exempt_handoff):
                _platform_status = str(
                    _lifecycle.get("platform_status") or _task_status or "unknown")
                _vcs_state = str(
                    _lifecycle.get("vcs_state") or _issue_state or "unknown")
                _state_source = str(_lifecycle.get("state_source") or "")
                _stage = str(_lifecycle.get("stage") or "")
                _drift = bool(_lifecycle.get("drift"))
                _recoverable = bool(_lifecycle.get("recoverable"))
                _terminal_type = str(_lifecycle.get("terminal_type") or "")
                _gitcode_state = str(
                    _lifecycle.get("gitcode_state") or _vcs_state or "unknown")
                _consistent = bool(_lifecycle.get("consistent"))
                _recovery_action = str(
                    _lifecycle.get("recovery_action") or "none")
                _ignorable = bool(_lifecycle.get("ignorable"))
                _ignore_code = str(_lifecycle.get("ignore_code") or "")
                _block_detail = record_dispatch_block_skip(
                    repo_key, issue_number, agent_name, _block_code,
                    task_status=_task_status, issue_state=_issue_state,
                    source=_state_source, source_detail=_state_source_detail,
                    terminal_type=_terminal_type,
                    gitcode_state=_gitcode_state,
                    consistent=_consistent,
                    recoverable=_recoverable,
                    ignorable=_ignorable)
                _block_error_code = {
                    "task_cancelled": A2A_TASK_CANCELLED,
                    "task_failed": A2A_TASK_FAILED,
                    "issue_closed": A2A_ISSUE_CLOSED,
                    "issue_status_drift": A2A_ISSUE_STATUS_DRIFT,
                    "issue_closed_prematurely": A2A_ISSUE_CLOSED,
                }.get(_block_code, A2A_ISSUE_CLOSED)
                _state_note = (f"platform_status={_platform_status},"
                               f"vcs_state={_vcs_state},"
                               f"terminal_type={_terminal_type or 'unknown'},"
                               f"gitcode_state={_gitcode_state},"
                               f"consistent={_consistent},"
                               f"recoverable={_recoverable}")
                if _block_code == "issue_status_drift":
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number,
                        platform_status=_platform_status, vcs_state=_vcs_state)
                else:
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number)
                _block_reason = f"{_block_reason}（{_state_note}）"
                _closed_alternatives = []
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    _closed_alternatives = closed_issue_alternatives(
                        repository, issue_number, agent_name, pr_number)
                    _block_hint = (
                        "Issue 已因合并 PR 自动关闭，直接重试无效：请在 "
                        "payload.context 写明后续语义（如「复审」/followup）"
                        "或 force=true 放行，或先 reopen Issue，或改用 PR 级"
                        "交办入口（见 detail.alternatives 的具体命令）。")
                    if _pr_review_state:
                        _block_hint = (
                            f"{_block_hint}（关联 PR 当前 state={_pr_review_state}，"
                            "仅 PR 处于 open 时复核交办会自动放行）")
                else:
                    _block_hint = _a2a_lifecycle_hint(_block_code)
                if (_block_code == A2A_ISSUE_CLOSED_REASON
                        and pr_number
                        and _a2a_issue_has_merged_pr(repo_key, issue_number)):
                    _pending_detail = record_pending_review_fallback(
                        repo_key, issue_number, agent_name, pr_number,
                        repository, _block_code)
                    log.info(
                        f"A2A #6386: closed issue fallback → "
                        f"{HANDOFF_RESULT_PENDING_REVIEW} "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} pr={pr_number} code={_block_code} "
                        f"detail={_pending_detail}")
                    return _a2a_stamp_degraded(_a2a_closed_issue_pending_review(
                        _block_code, issue_number, agent_name, pr_number,
                        repository, _task_status, _issue_state,
                        _state_source, _source_seq), _a2a_degraded)
                if _ignorable and _ignore_code:
                    _block_hint = (
                        "该 Issue 已进入不可恢复终态，自动化调用方可读取 "
                        f"ignore_code={_ignore_code} 判定为「忽略」并跳过，无需重试；"
                        "如需继续请人工重新打开 Issue（reopen）后交办。")
                log.info(
                    f"A2A #5357: rejected — {_block_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"agent={agent_name} task_status={_task_status} "
                    f"issue_state={_issue_state} platform_status={_platform_status} "
                    f"vcs_state={_vcs_state} drift={_drift} "
                    f"recoverable={_recoverable} source={_state_source}")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _block_code, agent=agent_name, source_seq=_source_seq,
                    reason=_block_reason,
                    status="skipped", status_code=200, retryable=False,
                    queue=False, error_code=_block_error_code,
                    hint=_block_hint,
                    example=(
                        {"agent": agent_name or "qa", "force": True,
                         "payload": {
                             "repository": repository,
                             "issue_number": str(native_issue_number(issue_number)),
                             "pr_number": str(pr_number or ""),
                             "context": "后续复审：合并后仍需 QA 复审"}}
                        if _closed_alternatives else None),
                    task_status=_task_status, issue_state=_issue_state,
                    state_source=_state_source,
                    extra={"platform_status": _platform_status,
                           "vcs_state": _vcs_state,
                           "gitcode_state": _gitcode_state,
                           "terminal_type": _terminal_type,
                           "consistent": _consistent,
                           "recovery_action": _recovery_action,
                           "ignorable": _ignorable,
                           "ignore_code": _ignore_code,
                           "platform_stage": _stage,
                           "drift": _drift,
                           "recoverable": _recoverable},
                    detail={
                        "issue_number": native_issue_number(issue_number),
                        "repository": repository,
                        "task_status": _task_status,
                        "issue_state": _issue_state,
                        "platform_status": _platform_status,
                        "vcs_state": _vcs_state,
                        "gitcode_state": _gitcode_state,
                        "terminal_type": _terminal_type,
                        "consistent": _consistent,
                        "recovery_action": _recovery_action,
                        "ignorable": _ignorable,
                        "ignore_code": _ignore_code,
                        "platform_stage": _stage,
                        "drift": _drift,
                        "recoverable": _recoverable,
                        "issue_user_state": _issue_state,
                        "status": _task_status,
                        "state_source": _state_source,
                        "state_source_detail": _state_source_detail,
                        "audit": _block_detail,
                        **({"associated_pr_number": str(pr_number),
                            "associated_pr_state": _pr_review_state}
                           if _pr_review_state else {}),
                        **({"reopen_hint": (
                                "grape git-repo issues update --owner "
                                f"{str(repository).split('/', 1)[0] if '/' in str(repository) else '<owner>'} "
                                f"--repo {str(repository).split('/', 1)[1] if '/' in str(repository) else '<repo>'} "
                                f"--number {native_issue_number(issue_number)} "
                                "--json '{\"state\":\"open\"}'"),
                            "pr_level_handoff_hint": (
                                "改由 PR 级事件（PR 评论触发订阅链路）发起复审，"
                                "不受 Issue 关闭门禁约束"),
                            "alternatives": _closed_alternatives}
                           if _closed_alternatives else {}),
                    }), _a2a_degraded)

        if target_scene_id and issue_number:
            import asyncio as _aio_cross
            _cross_guard = None
            if not _force:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _cross_guard = await _aio_cross.to_thread(
                    guard_terminal_dispatch, repo_key, issue_number,
                    target_node or _DEFAULT_TARGET_NODE,
                    (payload if isinstance(payload, dict) else {}))
            _redirect = await _aio_cross.to_thread(
                _cross_pipeline_handoff,
                repo_key, issue_number, target_scene_id, target_node or _DEFAULT_TARGET_NODE,
                carried_context, target_assignee, engine_config, context, repository, account,
                source_seq=_source_seq, guard_state=_cross_guard,
                degraded=_a2a_degraded,
                workspace_strict=_ws_strict or "",
                queue_requested=bool(_queue),
                queue_explicit=_queue_explicit,
                issue_sync_anchor=_issue_sync_anchor,
                force=bool(_force),
                idempotency_key=_idem_key,
            )
            if _redirect.get("ok"):
                log.info(f"A2A #329: cross-pipeline handoff redirected to scene={target_scene_id} node={target_node or _DEFAULT_TARGET_NODE}")
                return _a2a_stamp_degraded(_redirect["response"], _a2a_degraded)
            if _redirect.get("error"):
                _skip_code = _redirect["error"]
                log.info(
                    f"A2A #329: cross-pipeline handoff skipped: code={_skip_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"target_node={target_node or _DEFAULT_TARGET_NODE} "
                    f"reason={_a2a_skip_reason(_skip_code)}")
                _skip_detail = {}
                _skip_error_code, _skip_missing = _CROSS_PIPELINE_SKIP_CONTRACT.get(
                    _skip_code, ("", []))
                if _skip_code in ("target_scene_not_found", "target_scene_missing_node"):
                    _skip_detail = {"target_node": target_node or _DEFAULT_TARGET_NODE}
                # (45748)：重复交办把既有记录 seq 放进 detail 与顶层同名键，
                # 调用方无需拆 original_event 即可核对是否已送达。
                _skip_extra = {}
                if _skip_code == "duplicate_handoff":
                    _dup_seq = int(_redirect.get("existing_seq") or 0)
                    _skip_detail = {"existing_seq": _dup_seq, "duplicate_of": _dup_seq}
                    _skip_extra = {"existing_seq": _dup_seq, "duplicate_of": _dup_seq}
                # A2A scene gate：仓外场景交办 → 409，并把本仓库可用场景清单回传，
                # 调用方据此直接改对（不再去历史事件抄 target_scene_id）。
                _avail_scenes: list = []
                if _skip_code == "target_scene_not_in_repo":
                    _avail_scenes = _redirect.get("available_scenes") or []
                    _skip_detail = {
                        "requested_scene_id": (_redirect.get("requested_scene_id")
                                               or target_scene_id),
                        "available_scenes": _avail_scenes,
                        "target_node": target_node or _DEFAULT_TARGET_NODE,
                    }
                if _skip_code == "issue_sync_already_handed_off":
                    _skip_detail = {
                        "existing_seq": int(_redirect.get("existing_seq") or 0),
                        "issue_sync_key": _redirect.get("issue_sync_key", ""),
                        "pr_number": (_issue_sync_anchor or {}).get("pr_number", ""),
                        "issue_number": (_issue_sync_anchor or {}).get(
                            "issue_number", ""),
                        "target_node": target_node or _DEFAULT_TARGET_NODE,
                    }
                if _skip_code == "issue_sync_already_handed_off":
                    _skip_detail = {
                        "existing_seq": int(_redirect.get("existing_seq") or 0),
                        "issue_sync_key": _redirect.get("issue_sync_key", ""),
                        "pr_number": (_issue_sync_anchor or {}).get("pr_number", ""),
                        "issue_number": (_issue_sync_anchor or {}).get(
                            "issue_number", ""),
                        "target_node": target_node or "vod",
                    }
                if _skip_code == "duplicate_handoff":
                    _skip_detail = {
                        "existing_seq": int(_redirect.get("existing_seq") or 0),
                        "existing_status": str(
                            _redirect.get("existing_status") or ""),
                        "idempotency_key": str(
                            _redirect.get("idempotency_key") or _idem_key or ""),
                        "existing_agent": str(_redirect.get("existing_agent") or ""),
                        "checked_dimensions": list(
                            _redirect.get("checked_dimensions") or []),
                    }
                # Full repo-scoped list, no text-side truncation: a shortened
                # message would read as "these are all the scenes you have".
                _avail_txt = "、".join(
                    f"{_s.get('name') or _s.get('id')}({_s.get('id')})"
                    for _s in _avail_scenes) or "本仓库当前无可用场景"
                _err_msg = _a2a_skip_reason(_skip_code, agent=target_node or _DEFAULT_TARGET_NODE)
                _hint = ("请核对 payload.target_scene_id / payload.target_node 后重试；"
                         "可同时提供两个字段一次性完成跨流水线交办")
                if _skip_code == "target_scene_not_in_repo":
                    _err_msg = (f"目标场景 {target_scene_id!r} 未在仓库 {repository} 应用"
                                f"（交办只允许本仓库已应用的场景）；当前可用场景：{_avail_txt}。")
                    _hint = ("请先在场景中心把该场景应用到本仓库后重试，"
                             "或改用 available_scenes 中的场景；"
                             "禁止提交其它仓库/官方模板里的场景 ID")
                if _skip_code == "issue_sync_already_handed_off":
                    _hint = ("同一 PR→Issue 的生命周期交棒已完成，默认不重派；"
                             "确需重派请带 force=true，绑定时会刷新为最新事件")
                if _skip_code == "duplicate_handoff":
                    _hint = ("同一 Issue 的目标节点已有真实历史事件判定为重复；"
                             "可等待前序交接完成，或带 force=true 重派。")
                _skip_extra = {k: v for k, v in _build_handoff_endpoint_hint(
                    available_endpoint=_PIPELINE_HANDOFF_PATH).items()
                    if k != "reason"}
                if _skip_code == "duplicate_handoff":
                    _skip_extra.update(_skip_detail)
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _skip_code, agent=target_node or _DEFAULT_TARGET_NODE, source_seq=_source_seq,
                    status="error" if _skip_code == "target_scene_not_in_repo" else "ok",
                    detail=_skip_detail,
                    status_code=409 if _skip_code == "target_scene_not_in_repo" else 200,
                    original_event=_redirect.get("original_event"),
                    # 跨流水线跳过同样透出结构化错误码/缺失字段/样例，
                    # 调用方可直接修正 target_scene_id / target_node 后重试。
                    error_code=_skip_error_code,
                    error_message=_err_msg,
                    missing_fields=_skip_missing,
                    hint=_hint,
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=(
                        str(_redirect.get("idempotency_key") or _idem_key or "")
                        if _skip_code == "duplicate_handoff" else _idem_key),
                    # 跨流水线条带与 mgmt 代理失败同一份端点提示
                    # （reason 已由顶层 skip 原因占用，这里只补端点与改道样例）。
                    extra=_skip_extra,
                ), _a2a_degraded)

        _issue_vcs_verdict_cache = ""
        if issue_number and repo_key:
            try:
                if not _issue_exists_in_db(repo_key, issue_number):
                    _other_repo_key = _issue_repo_mismatch(repo_key, issue_number)
                    _mismatch_verdict = (
                        _a2a_issue_vcs_check(repo_key, issue_number) if _other_repo_key else "")
                    if _mismatch_verdict:
                        _issue_vcs_verdict_cache = _mismatch_verdict
                    if _other_repo_key and _mismatch_verdict == "not_found":
                        _expected_repository = _repo_key_to_repository(_other_repo_key)
                        _rm_reason = _a2a_skip_reason(
                            "repo_mismatch", issue_number=issue_number,
                            expected_repository=_expected_repository,
                            actual_repository=repository)
                        log.info(
                            f"A2A #2555: repo mismatch — code=repo_mismatch "
                            f"issue=#{issue_number} "
                            f"expected={_expected_repository} actual={repository} "
                            f"agent={agent_name} reason={_rm_reason}")
                        return _a2a_stamp_degraded(_a2a_skip_response(
                            "repo_mismatch", agent=agent_name, source_seq=_source_seq,
                            reason=_rm_reason,
                            detail={
                                "issue_number": native_issue_number(issue_number),
                                "expected_repository": _expected_repository,
                                "actual_repository": repository,
                            }), _a2a_degraded)
            except Exception as _rm_e:
                log.warning(f"A2A #2555: repo mismatch check failed: {_rm_e}")

        if issue_number and repo_key:
            if (_a2a_issue_cancelled(repo_key, issue_number, degraded=_a2a_degraded)
                    and not _lifecycle_drift_force_recoverable
                    and not _cancelled_idem_replay):
                # Issue 虽被级联取消，但上游真实交付已落盘（report_missing
                # 已回填 / 结构化完成事件）时，允许下游 a2a 继续（自动恢复），不再一刀切
                # 返回 task_cancelled；用户主动取消且无交付证据则维持原拒绝语义。
                _recoverable = False
                try:
                    from src.domains.runtime.engine import cascade_resume as _cr
                    _recoverable = _cr.issue_cancelled_recoverable(repo_key, issue_number)
                    if not _recoverable and _source_seq:
                        _recoverable = _cr.node_work_completed(_source_seq)
                except Exception as _cre:
                    log.warning(f"A2A: cascade resume probe failed issue=#{issue_number}: {_cre}")
                if _recoverable:
                    log.info(
                        f"A2A: cancelled issue #{issue_number} has delivered upstream "
                        f"conclusion → auto-recover handoff to {agent_name} (Issue #4933)")
                elif _allow_cancelled_handoff:
                    log.info(
                        f"A2A #6047: force=true bypass cancelled gate "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} (VCS open)")
                else:
                    _cancel_reason = _a2a_skip_reason(
                        "task_cancelled", issue_number=issue_number)
                    log.info(
                        f"A2A: rejected — task cancelled, code=task_cancelled "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} status=cancelled "
                        f"reason={_cancel_reason}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "task_cancelled", agent=agent_name, source_seq=_source_seq,
                        reason=_cancel_reason, retryable=False, queue=False,
                        error_code=A2A_TASK_CANCELLED,
                        hint=_a2a_lifecycle_hint("task_cancelled"),
                        task_status="cancelled", issue_state="",
                        state_source="platform_task",
                        detail={
                            "issue_number": native_issue_number(issue_number),
                            "repository": repository,
                            "task_status": "cancelled",
                            "issue_state": "",
                            "status": "cancelled",
                            "recoverable": False,
                            "state_source": "platform_task",
                        }), _a2a_degraded)
        seq = 0


        import asyncio as _aio

        if _repo_unregistered:
            _fb_hint = None
            if user and is_jwt_or_api_key(user):
                _fb_hint = user
            elif _a2a_session_info:
                _fb_hint = {"user_id": _a2a_session_info.get("user_id") or 0,
                            "username": _a2a_session_info.get("username") or ""}
            _verdict = ""
            if _fb_hint is not None:
                _verdict = await _aio.to_thread(_a2a_repo_fallback_check, repo_key, _fb_hint)
            if _verdict == "ok":
                _a2a_register_repo(repo_key)
                _repo_unregistered = False
            else:
                _err_code = (_repo_registry_error
                             or _A2A_REPO_VERDICT_CODES.get(_verdict)
                             or A2A_TARGET_NOT_MANAGED)
                raise _a2a_target_failure(
                    repo_key=repo_key, repository=repository,
                    issue_number=issue_number, agent_name=agent_name, account=account,
                    error_code=_err_code,
                    resolution_source=_a2a_resolution_source,
                    attempted_keys=_a2a_resolution.attempted_keys,
                    context=context if isinstance(context, str) else "",
                    idempotency_key=_idem_key, fingerprint=_fingerprint)

        from src.domains.runtime.a2a_repo_scope import outbound_target_error as _outbound_err
        _target_err = _outbound_err(repo_key, skip_provider_check=True,
                                    skip_account_check=True)
        if _target_err:
            raise _a2a_target_failure(
                repo_key=repo_key, repository=repository,
                issue_number=issue_number, agent_name=agent_name, account=account,
                error_code=_target_err,
                resolution_source=_a2a_resolution_source,
                attempted_keys=_a2a_resolution.attempted_keys,
                context=context if isinstance(context, str) else "",
                idempotency_key=_idem_key, fingerprint=_fingerprint)

        if issue_number and not _issue_exists_in_db(repo_key, issue_number):
            _issue_verdict = _issue_vcs_verdict_cache or await _aio.to_thread(
                _a2a_issue_vcs_check, repo_key, issue_number)
            if _issue_verdict == "not_found":
                log.info(f"A2A #755: rejected — issue #{issue_number} not found in target repo {repo_key}")
                raise _a2a_http_error(
                    400, reason_code="issue_not_found", retryable=False,
                    detail={"issue_number": str(issue_number), "repo_key": repo_key},
                    message=(f"issue_number '{issue_number}' not found in repository "
                             f"'{repository}' (repo_key={repo_key}): "
                             f"跨仓转交请先在目标仓完成建单，再用真实落地单号发起 A2A"))

        # 同 payload fingerprint 幂等预检（鉴权后，避免未认证探测）。
        # 与 时间窗/活跃门禁互补：时间窗只看 issue+scene+agent，本检把
        # payload 纳入键，同一 payload 重复事件直接幂等返回已有事件，不建第二个 task。
        _fp_dup = None
        if issue_number and not _force and not _idem_key:
            # 仅对「已完成」命中提前幂等返回；活跃态仍交给 / 既有
            # duplicate_a2a / active_dispatch / 排队三态处理（保持对外 reason 契约）。
            # 锚交办命中时由长期锚台账先裁决 issue_sync_already_handed_off；
            # 锚台账降级则回到 payload 指纹门禁兜底。force 时跳过指纹判重。
            # 显式 idempotency_key 优先——走下方幂等命中分支返回
            # `idempotent:true` 原事件，不被 payload 指纹去重抢先判成 duplicate_key。
            _fp_dup = find_fingerprint_duplicate(
                repo_key, issue_number, agent_name, _dispatch_fp,
                exclude_seq=_a2a_ref_seq, statuses=("completed",))
            if _fp_dup and not _queue and not _issue_sync_anchor:
                return _a2a_stamp_degraded(_a2a_guard_skip_response(
                    repo_key, issue_number, agent_name, "",
                    "duplicate_key", _fp_dup, idempotency_key=_idem_key),
                    _a2a_degraded)

        _qa_review_delay_blockers = []
        if agent_name == "coding" or (pr_number and agent_name == "qa"):
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                evaluate_coding_dispatch, persist_review_head,
            )
            if agent_name == "qa":
                from src.domains.runtime.engine.qa_review_dispatch_guard import (
                    evaluate_qa_review_dispatch,
                )
                _qa_review_gate = await _aio.to_thread(
                    evaluate_qa_review_dispatch, repo_key, pr_number,
                    issue_number, _a2a_ref_seq, _force, _idem_key, payload)
                _qa_review_action = str(_qa_review_gate.get("action") or "")
                if _qa_review_action == "dedupe" or (
                        _qa_review_action == "delay" and not _queue):
                    return _a2a_stamp_degraded(_a2a_qa_review_skip_response(
                        repo_key, issue_number, agent_name,
                        _qa_review_gate, pr_number,
                        repository=repository), _a2a_degraded)
                if _qa_review_action == "delay":
                    _qa_review_delay_blockers = sorted({
                        int(s) for s in (
                            _qa_review_gate.get("blocking_seqs")
                            or [_qa_review_gate.get("downstream_seq") or 0])
                        if int(s or 0) > 0})
                _gate_head = str(_qa_review_gate.get("head_sha") or "").strip()
                if _gate_head and isinstance(payload, dict) and not any(
                        str(payload.get(_k) or "").strip()
                        for _k in ("_review_head_sha", "review_head_sha")):
                    payload["_review_head_sha"] = _gate_head
                payload = await _aio.to_thread(
                    persist_review_head, repo_key, pr_number, payload)
            else:
                _qa_dispatch_gate = await _aio.to_thread(
                    evaluate_coding_dispatch, repo_key, pr_number, payload)
                if _force and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                    try:
                        from src.domains.mgmt.public import log_audit as _qv_audit_fn
                        _qv_audit_fn(
                            "a2a_qa_verdict_force_bypass",
                            user_id=(user or {}).get("id", 0),
                            operator_id=(user or {}).get("id", 0),
                            detail={"repo_key": repo_key,
                                    "agent": agent_name,
                                    "issue_number": issue_number_early,
                                    "pr_number": str(pr_number or ""),
                                    "action": _qa_dispatch_gate.get("action") or "",
                                    "reason": _qa_dispatch_gate.get("reason") or "",
                                    "verdict": _qa_dispatch_gate.get("verdict") or "",
                                    "verdict_seq": int(
                                        _qa_dispatch_gate.get("verdict_seq") or 0),
                                    "verdict_head_sha": _qa_dispatch_gate.get(
                                        "verdict_head_sha") or "",
                                    "live_head_sha": _qa_dispatch_gate.get(
                                        "live_head_sha") or ""},
                        )
                        log.warning(
                            f"A2A #5270: force=true bypassed qa_verdict gate "
                            f"repo={repo_key} pr=#{pr_number} "
                            f"reason={_qa_dispatch_gate.get('reason') or '-'}")
                    except Exception as _qv_audit_e:
                        log.warning(f"A2A #5270: qa verdict force audit failed: {_qv_audit_e}")
                _qa_gate_markers = _qa_verdict_dispatch_markers(_qa_dispatch_gate)
                _fresh_ctx = str(_qa_dispatch_gate.get("fresh_context") or "").strip()
                if _fresh_ctx and _fresh_ctx != str(context or "").strip():
                    context = _fresh_ctx
                    if isinstance(payload, dict):
                        payload["context"] = context
                    _a2a_ctx_key = _a2a_context_key(_idem_key, context)

        if _idem_key:
            from src.domains.runtime.event_store import find_event_by_idempotency_key
            _existing = find_event_by_idempotency_key(repo_key, _idem_key)
            if _existing:
                _existing = _a2a_resolve_replay_successor(repo_key, _existing)
                _existing_status = str(_existing.get("status") or "")
                _existing_seq = int(_existing.get("seq") or 0)
                if _existing_status in _A2A_REPLAYABLE_STATUSES:
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    if _force:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: force=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                    elif _queue:
                        _queue_replay_old_seq = _existing_seq
                        log.info(f"A2A #2741: queue=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → queued replay key={_idem_key}")
                    else:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: default replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                    # 已放行的同键重放（旧事件 failed/cancelled/
                    # superseded 均可能）若 Issue 仍处 cancelled，统一重新激活，
                    # 使重派后的 awaiting-input 等后续动作不再被终态 409 拒绝。
                    if _cancelled_idem_replay:
                        try:
                            from src.domains.runtime.issues_center import (
                                reactivate_issue as _reactivate_issue)
                            _ra = _reactivate_issue(
                                repo_key, issue_number,
                                operator_id=(user or {}).get("id") or 0,
                                operator="a2a_idempotent_replay")
                            log.info(
                                f"A2A #7655: idempotent replay reactivated "
                                f"issue=#{issue_number} "
                                f"reason={_ra.get('reason') or 'ok'} "
                                f"changed={_ra.get('changed')}")
                        except Exception as _ra_e:  # noqa: BLE001 - 恢复失败不阻断重派
                            log.warning(
                                f"A2A #7655: replay reactivate failed "
                                f"issue=#{issue_number}: {_ra_e}")
                elif _force and _existing_status in _A2A_TERMINAL_STATUSES:
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    _replay_supersede_seq = _existing_seq
                    log.info(f"A2A #2248: force=true bypass idempotency terminal hit "
                             f"key={_req_idem_key} seq={_existing_seq} "
                             f"status={_existing_status} → round key={_idem_key}")
                else:
                    from src.domains.runtime.event_store import next_replay_idempotency_key
                    _suggested = ""
                    if _existing_status in _A2A_REPLAYABLE_STATUSES or _existing_status in _A2A_TERMINAL_STATUSES:
                        _suggested = next_replay_idempotency_key(
                            repo_key, _idem_key, _existing_seq)
                    log.info(f"A2A: idempotent hit key={_idem_key} seq={_existing_seq} "
                             f"status={_existing_status}, return existing event")
                    return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                        _existing, agent_name=agent_name, source_seq=_source_seq,
                        suggested_idempotency_key=_suggested,
                        idempotency_key=_idem_key),
                        _a2a_degraded)

        if _a2a_session_info and _a2a_session_info.get("session_key"):
            try:
                from src.kernel.session_manager import db_lock as _prsub_lock
                _caller_task_id = _a2a_session_info["session_key"]
                with _prsub_lock:
                    _prsub_c = _runtime_db().cursor()
                    _prsub_c.execute("SELECT issue_id FROM agent_tasks WHERE id=?", (_caller_task_id,))
                    _prsub_row = _prsub_c.fetchone()
                if _prsub_row and _prsub_row[0] and _prsub_row[0].startswith("#pr_"):
                    log.info(
                        f"A2A: rejected — PR subscription QA (task={_caller_task_id}, "
                        f"issue={_prsub_row[0]}), A2A disabled "
                        f"code=pr_subscription_a2a_disabled issue=#{issue_number} "
                        f"repository={repository} "
                        f"reason={_a2a_skip_reason('pr_subscription_a2a_disabled')}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "pr_subscription_a2a_disabled", agent=agent_name,
                        source_seq=_source_seq,
                        detail={"issue_number": native_issue_number(issue_number)} if issue_number else {}),
                        _a2a_degraded)
            except Exception as _prsub_e:
                log.warning(f"A2A: PR subscription check failed: {_prsub_e}")

        from src.api.session_store import is_agent_enabled
        if not is_agent_enabled(repo_key, agent_name):
            log.warning(f"A2A: agent '{agent_name}' disabled for repo={repo_key}, rejected")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "agent_disabled", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=403,
                reason=f"agent {agent_name} disabled",
                reason_code="agent_disabled", retryable=False, queue=False,
                details={"agent": agent_name}),
                _a2a_degraded)

        if issue_number:
            _scene_ck = _scene_node_check(repo_key, issue_number, agent_name)
            if not _scene_ck.get("in_scene"):
                _reason = _scene_ck.get("conflict_reason") or REASON_NOT_IN_SCENE
                _valid = list(_scene_ck.get("valid_targets") or [])
                _scene_node_ids = [_node_id(n) for n in (_scene_ck.get("nodes") or [])]
                _nis_reason = _a2a_skip_reason("not_in_scene", agent=agent_name)
                _nis_message = (f"agent '{agent_name}' is not accepted by the current "
                                f"scene pipeline (scene={_scene_ck.get('scene_id')}, "
                                f"nodes={_scene_node_ids}, conflict_reason={_reason}, "
                                f"valid_targets={_valid})")
                log.info(f"A2A: agent '{agent_name}' not in scene '{_scene_ck.get('scene_id')}' for issue=#{issue_number}, skipped code=not_in_scene reason={_nis_reason} conflict_reason={_reason} valid_targets={_valid} (nodes={_scene_node_ids})")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "not_in_scene", agent=agent_name, source_seq=_source_seq,
                    status="skipped", status_code=409,
                    reason=_nis_reason, message=_nis_message,
                    detail={"agent": agent_name, "conflict_reason": _reason},
                    error_code=A2A_AGENT_NOT_IN_SCENE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    error_message=_nis_reason,
                    missing_fields=(
                        ["target_scene_id", "target_node"]
                        if _reason == REASON_NOT_IN_SCENE else []),
                    hint=("若目标 Agent 属于其它流水线，请改用 cross-pipeline 交办："
                          "在 payload 同时提供 target_scene_id 与 target_node，或调用 "
                          "POST /api/pipeline/handoff"),
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    reason_code=_A2A_SKIP_REASON_CODES.get(_reason, _reason),
                    retryable=False,
                    queue=False,
                    details={"conflict_reason": _reason,
                             "valid_targets": _valid,
                             "agent": agent_name},
                    extra={
                        "scene": _scene_ck.get("scene_id"),
                        "conflict_reason": _reason,
                        "valid_targets": _valid,
                    }), _a2a_degraded)

        _skipped_nodes: list = []
        _legal_skip: bool = False
        _skip_current_stage: str = ""
        if issue_number:
            _skip_current_stage = _resolve_a2a_current_stage(repo_key, issue_number)
            _skip_terminal_nodes = _collect_node_terminal_states(
                repo_key, issue_number) or set()
            _skipped_nodes = _compute_skipped_nodes(
                _scene_ck.get("nodes") or [],
                _skip_current_stage,
                agent_name,
                terminal_nodes=_skip_terminal_nodes)
        if _skipped_nodes:
            _skip_labels: list = []
            _skip_target_is_deploy = (
                to_role(str(agent_name or "").strip().lower()) in DEPLOY_TARGET)
            if _skip_target_is_deploy:
                try:
                    from src.api.watchdog_redispatch_guard import load_issue_labels
                    _skip_labels = load_issue_labels(repo_key, issue_number) or []
                except Exception as e:
                    log.warning(f"A2A #5183: read issue labels failed "
                                f"issue=#{issue_number}: {e}")
                    _skip_labels = []
            _skip_title = ""
            if _skip_target_is_deploy and not _is_deploy_class(_skip_labels):
                try:
                    from src.domains.runtime.issues_center import _get_issue_title
                    _skip_title = _get_issue_title(
                        repo_key, native_issue_number(issue_number)) or ""
                except Exception:
                    _skip_title = ""
            _legal_skip = _is_legal_forward_skip(
                _scene_ck.get("nodes") or [], _skip_current_stage, agent_name,
                labels=_skip_labels, issue_title=_skip_title)
            if _legal_skip:
                log.info(f"A2A #5183: legal forward skip (issue=#{issue_number} "
                         f"agent={agent_name} skipped={_skipped_nodes}) — "
                         f"annotated in payload, user notice suppressed")
        if _skipped_nodes and _REJECT_FORWARD_SKIP:
            log.info(f"A2A #2792: forward skip rejected (issue=#{issue_number} "
                     f"agent={agent_name} skipped={_skipped_nodes})")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "forward_skip_rejected", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=422,
                reason=(f"forward skip rejected (skipped_nodes={_skipped_nodes}): "
                        "A2A 前向越站被拒绝（案 1 已启用），请按场景节点顺序交办；"
                        "回滚/重派方向不受限制"),
                reason_code="forward_skip_rejected", retryable=False, queue=False,
                details={"skipped_nodes": _skipped_nodes},
                extra={"skipped_nodes": _skipped_nodes}), _a2a_degraded)

    except HTTPException:
        raise
    except _SkillBindingError as _sbe:
        log.warning(f"A2A: skill dispatch binding mismatch rejected: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as _a2a_e:
        from src.domains.runtime.agents.failure_info import failure_info_from_exception
        _a2a_fi = failure_info_from_exception(_a2a_e, phase="dispatch")
        log.error(f"A2A: processing failed before event creation: {_a2a_e} "
                  f"module={_a2a_fi.get('module', '-')} port={_a2a_fi.get('port', '-')} "
                  f"at={_a2a_fi.get('first_frame', '-')}")
        try:
            from src.domains.runtime.event_store import append_event as _append_trace
            _append_trace(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A failed before event creation: {str(_a2a_e)[:150]}",
                payload={"a2a_trace": True, "fingerprint": _fingerprint,
                         "idempotency_key": _idem_key, "repository": repository,
                         "account": account, "issue_number": issue_number,
                         "pr_number": pr_number, "context": context[:500],
                         "error": str(_a2a_e)[:300], "failure_info": _a2a_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{str(_a2a_e)[:200]}")
        except Exception as _te:
            log.warning(f"A2A: trace write failed: {_te}")
        return _a2a_stamp_degraded(_a2a_skip_response(
            "processing_failed", agent=agent_name, source_seq=_source_seq,
            status="failed", status_code=500,
            reason=f"a2a processing failed: {str(_a2a_e)[:150]}",
            reason_code="processing_failed", retryable=True, queue=False,
            details={"fingerprint": _fingerprint},
            handoff_result=HANDOFF_RESULT_FAILED,
            extra={"fingerprint": _fingerprint,
                   "failure_info": _a2a_fi},
            hint="retry with the same idempotency_key, or verify via "
                 "GET /api/a2a/status"), _a2a_degraded)
    _startup_error = None
    try:
        from src.domains.runtime.engine.direct_executor import _execute_agent
        from src.kernel.session_manager import db, db_lock
        backend = ""
        runtime_id = int(payload.get("runtime_id", 0) or 0)
        skill_name = ""
        skill_id = 0
        skill_path = ""
        _skill_source = ""
        _skill_origin = ""
        repo_name = repository.split("/", 1)[-1] if "/" in repository else repository
        try:
            from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
            (skill_name, skill_id, skill_path,
             _skill_origin) = apply_target_skill(
                payload, context, repo_key, skill_name, skill_id, skill_path,
                _skill_origin)
            if _skill_origin:
                log.info(f"A2A: target skill selected ({_skill_origin}) "
                         f"{agent_name}={skill_name} sid={skill_id}")
        except Exception as _ts_e:
            if isinstance(_ts_e, _SkillBindingError):
                raise
            log.warning(f"A2A: target skill selection failed: {_ts_e}")
        try:
            runtime_id, backend, skill_name, skill_id, skill_path = _a2a_session_route(
                _runtime_db, repo_key, agent_name, runtime_id,
                _skill_origin, skill_name, skill_id, skill_path)
        except Exception:
            pass

        _a2a_issue_scene = ""
        _a2a_issue_uid = 0
        if issue_number:
            try:
                from src.api.session_store import get_issue_scene
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                _a2a_issue_scene, _a2a_issue_uid = get_issue_scene(repo_key, f"#{issue_number}")
                _a2a_issue_scene = _a2a_issue_scene or "default"
                if is_plugin_mode() and _a2a_issue_scene and not _skill_origin:
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name, scene_id=_a2a_issue_scene, user_id=_a2a_issue_uid)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        from src.domains.runtime.pipeline.event_pipeline import (
                            _fail_skill_resolve_event, resolve_scene_node_skill_id)
                        from src.api.scene_skill_scope import evaluate as _eval_scope
                        _node_sid = 0
                        try:
                            _node_sid = resolve_scene_node_skill_id(
                                repo_key, agent_name, scene_id=_a2a_issue_scene,
                                user_id=_a2a_issue_uid)
                        except Exception:
                            _node_sid = 0
                        _ev = _eval_scope(
                            {"skill": _pipe_skill, "skill_id": _node_sid,
                             "tag": agent_name, "id": agent_name},
                            repo_key, "repo",
                            scene_id=_a2a_issue_scene,
                            operator_id=_a2a_issue_uid or "")
                        if not _ev["ok"]:
                            from src.api.scene_skill_scope import (
                                should_degrade_skill_scope_mismatch)
                            if should_degrade_skill_scope_mismatch(_ev):
                                from src.domains.runtime.pipeline.event_pipeline import (
                                    _alert_skill_scope_mismatch_once)
                                _alert_skill_scope_mismatch_once(
                                    repo_key, _pipe_skill, _a2a_issue_scene,
                                    agent_name, _ev)
                            else:
                                _reason = _ev["reason"]
                                _fr = _fail_skill_resolve_event(
                                    repo_key, _pipe_skill, _a2a_issue_scene, agent_name,
                                    _reason,
                                    issue_id=f"#{issue_number}" if issue_number else "",
                                    scope_info=_ev)
                                _fr_paths = list(_fr.get("repair_paths") or [])
                                _fr_msg = _reason
                                if _fr_paths:
                                    _fr_msg = f"{_reason}；修复路径：{_fr_paths[0]}"
                                return _a2a_stamp_degraded(JSONResponse(
                                    status_code=400,
                                    content={"code": 400, "status": "failed",
                                             "dispatched": False,
                                             "seq": _fr.get("seq", 0),
                                             "agent": agent_name,
                                             "skill": _pipe_skill,
                                             "skill_resolve_failed": True,
                                             "root_cause": _fr.get("root_cause") or "",
                                             "repair_paths": _fr_paths,
                                             "skill_scope": _ev.get("actual_scope") or "",
                                             "scene_scope": _ev.get("expected_scope") or "repo",
                                             "rebind_candidates": list(_ev.get("rebind_candidates") or []),
                                             "handoff_result": HANDOFF_RESULT_FAILED,
                                             "source_seq": _source_seq,
                                             "message": _fr_msg}), _a2a_degraded)
                        from src.domains.mgmt.public import resolve_skill_dispatch
                        from src.api.scene_skill_scope import scope_mismatch_policy
                        _allow_user = bool(_a2a_issue_uid) and (
                            scope_mismatch_policy() in ("warn", "allow"))
                        _res = resolve_skill_dispatch(
                            _pipe_skill, _node_sid, repo_key=repo_key,
                            user_id=_a2a_issue_uid, scene_id=_a2a_issue_scene,
                            node_tag=agent_name, agent_type=agent_name,
                            allow_user=_allow_user)
                        skill_id = _res["skill_id"]
                        skill_name = _res.get("skill_name") or _pipe_skill
                        skill_path = _res.get("skill_path") or _pipe_skill
                        _skill_source = _res.get("skill_source") or ""
                        log.info(f"A2A: issue scene skill override: {agent_name}={skill_name} sid={skill_id} (scene={_a2a_issue_scene})")
            except Exception as _oe:
                from src.domains.mgmt.public import skill_dispatch_binding_error as _sde_type
                _SDE = _sde_type()
                if isinstance(_oe, _SDE):
                    raise
                log.warning(f"A2A: issue scene skill override failed: {_oe}")

        _a2a_soul = ""
        _a2a_soul_name = ""
        if issue_number and _a2a_issue_scene:
            try:
                from src.domains.runtime.pipeline.event_pipeline import (
                    resolve_skill_from_pipeline as _rsp_soul,
                    resolve_soul_from_pipeline_pair as _rsoul_pair)
                _node_skill = (_rsp_soul(repo_key, agent_name, scene_id=_a2a_issue_scene,
                                         user_id=_a2a_issue_uid) or "").strip()
                _a2a_soul, _pair_name = _rsoul_pair(repo_key, agent_name,
                                                    scene_id=_a2a_issue_scene,
                                                    user_id=_a2a_issue_uid)
                if _a2a_soul and not _node_skill:
                    _a2a_soul_name = _pair_name
                    skill_name = ""
                    skill_id = 0
                    skill_path = ""
                    log.info(f"A2A: soul-only node override agent={agent_name} "
                             f"(scene={_a2a_issue_scene}, soul_len={len(_a2a_soul)})")
            except Exception as _soul_e:
                log.warning(f"A2A: scene soul override failed: {_soul_e}")

        if not skill_name and not _a2a_soul:
            try:
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                if is_plugin_mode():
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        log.info(f"A2A (plugin): skill for {agent_name}={_pipe_skill}")
            except Exception as e:
                log.warning(f"A2A: plugin skill lookup failed: {e}")
            if not skill_name:
                try:
                    _defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "configs", "agent-skill-mapping.json")
                    if os.path.exists(_defaults_path):
                        with open(_defaults_path, "r", encoding="utf-8") as _f:
                            _defaults = json.load(_f)
                        _scene = _defaults.get("scenes", {}).get("default", {})
                        try:
                            from src.domains.mgmt.public import get_repo_scene
                            _scene_id = get_repo_scene(repo_key) or "default"
                            _scene = _defaults.get("scenes", {}).get(_scene_id, _defaults.get("scenes", {}).get("default", {}))
                        except Exception:
                            pass
                        _mapping = _scene.get("mapping", {}) if isinstance(_scene, dict) else {}
                        _default_skill = _mapping.get(agent_name, "")
                        if _default_skill:
                            skill_name = _default_skill
                            _skill_origin = "bound"
                            log.info(f"A2A: fallback skill for {agent_name}={_default_skill}")
                except Exception as e:
                    log.warning(f"A2A: fallback skill lookup failed: {e}")

        _delivery_resolution = {}
        if agent_name == "coding":
            try:
                from src.domains.runtime.engine.delivery_verify import (
                    resolve_dispatch_delivery_mode,
                )
                _delivery_resolution = resolve_dispatch_delivery_mode(
                    payload, repo_key=repo_key, agent_name=agent_name,
                    scene_id=_a2a_issue_scene, user_id=_a2a_issue_uid or 0,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path)
            except Exception as _dm_e:
                log.warning(f"A2A: delivery mode resolve failed: {_dm_e}")
        _payload = _copy_redispatch_markers({
            "repository": repository,
            "account": account,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "context": context,
            "source_seq": _source_seq,
            "carried_context": carried_context if (target_scene_id or carried_context) else {},
            "engine_config": engine_config if (target_scene_id or engine_config) else None,
            "dispatch_fingerprint": _dispatch_fp,
        }, payload)
        if _skill_source:
            _payload["skill_source"] = _skill_source
        if skill_name:
            _payload["skill_name"] = skill_name
        if skill_id:
            _payload["skill_id"] = int(skill_id)
        if _skill_origin:
            _payload["skill_origin"] = _skill_origin
        if _delivery_resolution:
            _payload[DELIVERY_MODE_FIELD] = _delivery_resolution.get(DELIVERY_MODE_FIELD)
            _payload[DELIVERY_MODE_SOURCE_FIELD] = _delivery_resolution.get(
                DELIVERY_MODE_SOURCE_FIELD)

        evt = {
            "type": "a2a_event",
            "repository": repository,
            "source": "a2a",
            "actor": "",
            "account": account,
            "issue_id": _event_anchor_ref,
            "_a2a_context": context,
            "_skill_path": skill_path,
            "payload": _payload,
        }
        if _a2a_soul:
            evt["_soul"] = _a2a_soul
            evt["_soul_name"] = _a2a_soul_name
        if _skill_origin:
            evt["_skill_origin"] = _skill_origin
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_SKILL_ORIGIN"] = _skill_origin
            evt["_env_extra"] = _evt_ext
        if _ws_strict is not None:
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_WORKSPACE_STRICT"] = _ws_strict
            evt["_env_extra"] = _evt_ext

        if agent_name == "coding" and issue_number:
            try:
                import asyncio as _aio_tg
                from src.domains.runtime.engine.target_repo_dispatch import (
                    augment_and_inject_target, evaluate_coding_target_dispatch,
                    fetch_latest_spec_text, resolve_dispatch_context,
                )
                _tg_ctx = await _aio_tg.to_thread(
                    resolve_dispatch_context, repo_key, issue_number)
                _tg_target = (_tg_ctx or {}).get("target") or {}
                _tg_repo = str(_tg_target.get("repo_key") or "")
                if _tg_repo and _tg_repo != repo_key:
                    _tg_spec = await _aio_tg.to_thread(
                        fetch_latest_spec_text, repo_key, issue_number)
                    _target_gate = await _aio_tg.to_thread(
                        evaluate_coding_target_dispatch, repo_key, issue_number,
                        (_tg_ctx or {}).get("scene_id") or "", _tg_spec,
                        None, _tg_ctx)
                    if _target_gate.get("action") in ("block", "fallback_issue"):
                        return _a2a_stamp_degraded(
                            _a2a_target_repo_skip_response(
                                repo_key, issue_number, agent_name, _target_gate,
                                source_seq=_source_seq), _a2a_degraded)
                    _tg_env = evt.get("_env_extra")
                    if not isinstance(_tg_env, dict):
                        _tg_env = {}
                    _tg_res = await _aio_tg.to_thread(
                        augment_and_inject_target, repo_key, issue_number,
                        agent_name, _tg_env, None, "", _tg_ctx)
                    if _tg_env:
                        evt["_env_extra"] = _tg_env
                    evt["_target_repo_gated"] = True
                    if (_tg_res or {}).get("degraded"):
                        _a2a_degraded.update(_tg_res["degraded"])
            except Exception as _tg_e:
                _a2a_degraded["target_repo_gate"] = f"skipped_fail_open: {_tg_e}"
                log.warning(f"A2A #6101: target-repo gate skipped (degraded) "
                            f"repo={repo_key} issue=#{issue_number}: {_tg_e}")

        _event_scene = ""
        _exclude_seq = 0
        try:
            _exclude_seq = int(payload.get("exclude_event_seq") or 0)
        except (TypeError, ValueError):
            _exclude_seq = 0
        _round_dedup_active = False
        _issue_sync_claimed = False

        if issue_number:
            try:
                from src.domains.runtime.pr_issue_auto_close import (
                    check_fold_terminal, fold_terminal_skip_result)
                _fold = check_fold_terminal(repo_key, issue_number, agent_name,
                                            detail_prefix="webhook_a2a")
                if _fold:
                    _fold_pr = str(_fold.get("carrier_pr") or "")
                    try:
                        from src.api.a2a_dispatch_guard import detect_dispatch_storm
                        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                    except Exception as _fse:
                        log.warning(f"A2A #2075: storm detection failed: {_fse}")
                    log.info(f"A2A #2075: folded-terminal skip issue=#{issue_number} "
                             f"agent={agent_name} carrier_pr={_fold_pr}")
                    _fold_body = fold_terminal_skip_result(
                        _fold, agent_name, status="ok", extra={
                            "handoff_result": HANDOFF_RESULT_REJECTED,
                            "message": "issue is folded-terminal (carrier PR merged); "
                                       "A2A dispatch is suppressed",
                        })
                    _fold_failed = _a2a_close_skip_enum(_fold_body, path="fold_terminal")
                    return _a2a_stamp_degraded(
                        JSONResponse(status_code=500 if _fold_failed else 200, content={
                            **_fold_body,
                            "dispatched": False,
                            "handoff_result": (HANDOFF_RESULT_FAILED if _fold_failed
                                               else HANDOFF_RESULT_REJECTED),
                            "source_seq": int(_source_seq or 0),
                        }), _a2a_degraded)
            except Exception as _fold_e:
                _a2a_degraded["fold_terminal_guard"] = f"skipped_fail_open: {_fold_e}"
                log.warning(f"A2A #2075: folded-terminal guard failed "
                            f"repo={repo_key} issue=#{issue_number}: {_fold_e}")


        # A2A 派发门禁——下游 running 时不再派发上游 + 时间窗去重
        # + 短窗活跃重复拦截 + 短窗告警。
        # 必须早于 issue_state 阶段推进：被跳过的派发不应改写 Issue 阶段归属。
        # force=true 保持原有语义：人工强制派发可越过门禁。
        # 锚交办的判重唯一由长期锚台账给出（issue_sync_already_handed_off），
        # 不先被短窗 duplicate_key/active_dispatch 抢先判成「窗口内重复」。
        # 仍保留终态守卫与场景解析（_terminal/_guard_scene 供后续派发复用）。
        if issue_number and not _force:
            from src.api.a2a_dispatch_guard import (
                find_running_downstream, find_window_duplicate,
                find_active_duplicate, resolve_scene)
            _guard_scene, _guard_nodes = resolve_scene(repo_key, issue_number)
            _event_scene = _guard_scene
            if not _queue and not _issue_sync_anchor:
                from src.domains.runtime.event_store import prepare_a2a_round_dedup
                _round_probe = dict(payload) if isinstance(payload, dict) else {}
                if not _round_probe.get("source_event_seq") and _source_seq:
                    _round_probe["source_event_seq"] = int(_source_seq)
                if not _round_probe.get("ref_seq") and _a2a_ref_seq:
                    _round_probe["ref_seq"] = int(_a2a_ref_seq)
                _round_plan = prepare_a2a_round_dedup(
                    repo_key, f"#{issue_number}", agent_name, _round_probe,
                    exclude_seq=_exclude_seq, allow_supersede=True)
                _round_dedup_active = bool(_round_plan.get("round"))
            import asyncio as _aio
            from src.api.a2a_terminal_guard import guard_terminal_dispatch
            _terminal = await _aio.to_thread(
                guard_terminal_dispatch, repo_key, issue_number, agent_name,
                (payload if isinstance(payload, dict) else {}))
            if isinstance(payload, dict):
                _backfilled_ctx = str(payload.get("context") or "").strip()
                if _backfilled_ctx and _backfilled_ctx != context:
                    context = _backfilled_ctx
                    _payload["context"] = _backfilled_ctx
                    evt["_a2a_context"] = _backfilled_ctx
            if _terminal:
                from src.api.terminal_disposition import available_actions
                _terminal_reason = _terminal.get("reason") or "needs_human_terminal"
                _terminal_content = {
                    "status": "ok", "seq": 0, "agent": agent_name,
                    "dispatched": False,
                    "skipped": _terminal_reason, "queued": False,
                    "scene": _guard_scene,
                    "reason": f"{_terminal_reason}:{_terminal.get('detail') or ''}",
                    "triggers": _terminal.get("triggers") or [],
                    "carrier_pr": _terminal.get("carrier_pr") or 0,
                    "folded": bool(_terminal.get("folded")),
                    "conflict_scope": _terminal.get("conflict_scope") or "",
                    "manual_status": _terminal.get("manual_status") or "",
                    "manual_applied": bool(_terminal.get("manual_applied")),
                    "manual_actions": available_actions(_terminal),
                    "message": ("issue is folded into a terminal carrier PR "
                                "(needs-human/needs-human-terminal); coding dispatch skipped "
                                "and the issue moved to a manual state. Use the terminal "
                                "disposition entry (new_carrier/reassign/close) or force=true "
                                "to override manually."),
                }
                log.info(f"A2A terminal guard: skip coding dispatch issue=#{issue_number} "
                         f"triggers={_terminal.get('triggers')}")
                _terminal_resp = {**_terminal_content,
                                  "handoff_result": HANDOFF_RESULT_REJECTED,
                                  "source_seq": int(_source_seq or 0)}
                _terminal_failed = _a2a_close_skip_enum(
                    _terminal_resp, path="terminal_guard")
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                try:
                    detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                except Exception as _tse:
                    log.warning(f"A2A #2816: storm detection failed: {_tse}")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(JSONResponse(
                    status_code=500 if _terminal_failed else 200,
                    content={**_terminal_resp,
                             "handoff_result": (HANDOFF_RESULT_FAILED if _terminal_failed
                                                else HANDOFF_RESULT_REJECTED),
                             "source_seq": int(_source_seq or 0)}), _compensation_info),
                    _a2a_degraded)
            if agent_name == "coding" and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                return _a2a_stamp_degraded(_a2a_qa_verdict_skip_response(
                    repo_key, issue_number, agent_name,
                    _qa_dispatch_gate, pr_number, source_seq=_source_seq), _a2a_degraded)
            if _qa_review_delay_blockers:
                _qr_markers = qa_review_gate_markers(_qa_review_gate)
                _qr_existing = min(_qa_review_delay_blockers)
                _qr_primary_seq = int(_qa_review_gate.get("downstream_seq") or 0)
                if _qr_primary_seq <= 0:
                    _qr_primary_seq = _qr_existing
                _qr_qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_qr_existing,
                    reason="qa_review_downstream_coding_active",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=(f"A2A: → {agent_name} "
                             "(queued: qa_review_downstream_coding_active)"),
                    blocking_seqs=_qa_review_delay_blockers,
                    qa_verdict_markers=_qr_markers)
                if _qr_qseq == 0:
                    log.error(f"A2A #5379: qa review queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _qr_idem = _qr_qseq < 0
                if _qr_idem:
                    _qr_qseq = -_qr_qseq
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                         context=(context or ""))
                try:
                    from src.domains.runtime.pipeline.event_pipeline import (
                        reconcile_queued_a2a,
                    )
                    reconcile_queued_a2a(repo_key)
                except Exception as _qrr:
                    log.warning(f"A2A #5379: qa review queue reconcile failed: {_qrr}")
                log.info(f"A2A #5379: qa review queued behind active coding "
                         f"(issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qr_qseq} blocking={_qa_review_delay_blockers})")
                return _a2a_stamp_degraded(_queued_a2a_response(
                    agent_name, issue_number,
                    reason="qa_review_downstream_coding_active",
                    scene_id=_guard_scene, existing_seq=_qr_existing,
                    blocking_seqs=_qa_review_delay_blockers,
                    queue_seq=_qr_qseq,
                    downstream_event={"seq": _qr_primary_seq,
                                      "status": _qa_review_gate.get("downstream_status")
                                      or "", "agent": "coding"},
                    idempotent=_qr_idem, source_seq=_source_seq,
                    message=("downstream coding is still running/queued; this QA "
                             "re-review is queued and will be dispatched automatically "
                             "after all blocking coding events are terminal")),
                    _a2a_degraded)
            # 生命周期锚去重（场内派发，与跨流水线共用同一键）。锚已
            # 绑定 running/completed 事件 → issue_sync_already_handed_off，不建新事件。
            # 必须早于 find_window_duplicate 判重与 _advance_a2a_issue_stage，确保重复交棒零状态写入。
            # 台账异常按 degraded 放行，此时不持有锚占位，由 find_window_duplicate 等既有判重门禁兜底。
            if _issue_sync_anchor:
                from src.api.a2a_handoff_anchor import (
                    claim_issue_sync_anchor as _claim_anchor,
                    record_issue_sync_anchor_skip as _record_anchor_skip)
                _anchor_kind, _anchor_info = _claim_anchor(
                    repo_key, issue_number, agent_name, _issue_sync_anchor)
                if _anchor_kind == "duplicate":
                    from src.domains.runtime.routes.webhook import (
                        _duplicate_a2a_original_refs)
                    _aseq = int((_anchor_info or {}).get("seq") or 0)
                    _record_anchor_skip(repo_key, issue_number, agent_name,
                                        _issue_sync_anchor, _anchor_info)
                    log.info(f"A2A #7007: issue-sync anchor duplicate "
                             f"key={_issue_sync_anchor.get('key')} existing_seq={_aseq} "
                             f"issue=#{issue_number} target={agent_name}")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_skip_response(
                            "issue_sync_already_handed_off", agent=agent_name,
                            source_seq=_source_seq,
                            reason=(f"issue-sync anchor already handed off for "
                                    f"PR #{_issue_sync_anchor.get('pr_number')} → "
                                    f"Issue #{_issue_sync_anchor.get('issue_number')} "
                                    f"(existing_seq={_aseq}); duplicate handoff dropped"),
                            detail={"existing_seq": _aseq,
                                    "issue_sync_key": _issue_sync_anchor.get("key", ""),
                                    "pr_number": _issue_sync_anchor.get("pr_number", ""),
                                    "issue_number": _issue_sync_anchor.get("issue_number", "")},
                            original_event=(_duplicate_a2a_original_refs(repo_key, _aseq)
                                            if _aseq else None),
                            extra={"dedup_reason": "issue_sync_anchor",
                                   "issue_sync_key": _issue_sync_anchor.get("key", "")},
                            status_code=200, reason_code="issue_sync_already_handed_off",
                            error_code=A2A_ISSUE_SYNC_ALREADY_HANDED_OFF,
                            retryable=False, queue=False,
                            repo_key=repo_key, idempotency_key=_idem_key),
                        _compensation_info), _a2a_degraded)
                _issue_sync_claimed = _anchor_kind == "claimed"
                if _anchor_kind == "degraded" and _fp_dup and not _queue:
                    return _a2a_stamp_degraded(_a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, "",
                        "duplicate_key", _fp_dup, idempotency_key=_idem_key),
                        _a2a_degraded)
            # 锚抢占成功才跳过短窗下游/活跃判重，由长期锚台账统一裁决；
            # 锚降级时保留既有判重门禁兜底。
            _down = (None if _issue_sync_claimed else find_running_downstream(
                repo_key, issue_number, agent_name, _guard_scene, _guard_nodes,
                exclude_seq=_a2a_ref_seq))
            if _down:
                if _queue:
                    _dq_blocking = list(_down.get("blocking_seqs") or [_down["seq"]])
                    _target_active_scene = target_scene_id or _guard_scene
                    for _target_active_seq in _active_a2a_event_seqs(
                            repo_key, f"#{issue_number}", agent_name,
                            scene_id=_target_active_scene, degraded=_a2a_degraded):
                        if _target_active_seq not in _dq_blocking:
                            _dq_blocking.append(_target_active_seq)
                    _dq_blocking.sort()
                    _dq_qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_down["seq"], reason="downstream_running",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: downstream_running)",
                        blocking_seqs=_dq_blocking,
                        qa_verdict_markers=_qa_gate_markers,
                        compensation_info=_compensation_info)
                    if _dq_qseq < 0:
                        _reused_seq = -_dq_qseq
                        _reuse_blocking = [s for s in _dq_blocking if s != _reused_seq]
                        _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number,
                                reason="downstream_running", scene_id=_guard_scene,
                                existing_seq=_down["seq"], blocking_seqs=_reuse_blocking,
                                queue_seq=_reused_seq, downstream_event=_down,
                                idempotent=True, source_seq=_source_seq,
                                message="same context already queued; existing queued event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _dq_qseq:
                        log.error(f"A2A: downstream queue event store failed agent={agent_name} issue=#{issue_number}")
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                    try:
                        from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                        reconcile_queued_a2a(repo_key)
                    except Exception as _dqr:
                        log.warning(f"A2A: downstream queue reconcile failed: {_dqr}")
                    log.info(f"A2A: queued behind downstream_running "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_dq_qseq} downstream_seq={_down['seq']} "
                             f"blocking={_dq_blocking})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number,
                            reason="downstream_running", scene_id=_guard_scene,
                            existing_seq=_down["seq"], blocking_seqs=_dq_blocking,
                            queue_seq=_dq_qseq, downstream_event=_down,
                            source_seq=_source_seq,
                            message="a downstream event is still running; this handoff is "
                                    "queued and will be dispatched automatically after that "
                                    "event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "downstream_running", _down,
                        idempotency_key=_idem_key), _compensation_info),
                    _a2a_degraded)
            # 手动补发（a2a-redo）显式排除源事件自身，避免同 Issue
            # 同 agent 的 completed 源事件在 120s 窗内把补发再次拦成 duplicate_key。
            # 仅作用于时间窗/活跃去重，find_running_downstream 下游保护不受影响。
            try:
                _exclude_seq = int(payload.get("exclude_event_seq") or 0)
            except (TypeError, ValueError):
                _exclude_seq = 0
            _dup = (None if _issue_sync_claimed else find_window_duplicate(
                repo_key, issue_number, agent_name, _guard_scene,
                exclude_seq=_exclude_seq, idempotency_key=_idem_key))
            if _dup:
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "duplicate_key", _dup,
                        idempotency_key=_idem_key), _compensation_info),
                    _a2a_degraded)
            # （审查 P3）：同 issue+scene+agent 短窗活跃事件即使 context
            # 不同也拦截，避免 coding 已 running 时再次派发空跑（force 仍可越过；
            # queue=true 走 排队语义，不在此拦截）。
            if not _queue and not _issue_sync_claimed:
                _active = find_active_duplicate(
                    repo_key, issue_number, agent_name, _guard_scene,
                    _a2a_ctx_key, exclude_seq=_exclude_seq)
                if _active:
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_guard_skip_response(
                            repo_key, issue_number, agent_name, _guard_scene,
                            "active_dispatch", _active,
                            idempotency_key=_idem_key), _compensation_info),
                        _a2a_degraded)

        if issue_number and not _event_scene:
            _event_scene = _a2a_issue_scene or ""

        def _bind_sync_claim(event_seq, status: str = "running") -> None:
            if _issue_sync_anchor and int(event_seq or 0) > 0:
                from src.api.a2a_handoff_anchor import (
                    bind_issue_sync_anchor as _bind_anchor)
                _bind_anchor(repo_key, _issue_sync_anchor, int(event_seq),
                             status=status)

        def _release_sync_claim() -> None:
            if _issue_sync_claimed:
                from src.api.a2a_handoff_anchor import (
                    release_issue_sync_anchor as _release_anchor)
                _release_anchor(repo_key, _issue_sync_anchor)

        # Issue 生命周期阶段推进（D9/D10，见 vod-skill-upgrade-plan.md §3.0.2）
        # A2A 交办 → issue_state 归属转移到目标 agent（允许回退，如 qa 回 coding）
        # 不做跳步修正、不做回退取消：stage-owner 机制保证最新归属的 agent 负责处理
        #（issue-comment-stage-owner-routing-design.md）；旧的 A2A 发起方早已完成其交办。
        if issue_number:
            _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")

        if agent_name == "sre" and issue_number and pr_number:
            try:
                _sub_raw = _a2a_sre_subscribed(_runtime_db, repo_key)
                if _sub_raw is not None:
                    _raw = _sub_raw.strip()
                    if _raw and _raw != "[]" and _raw != "null":
                        log.info(
                            f"A2A: sre subscribed + pr_number={pr_number}, skip task "
                            f"creation (stage=sre, code=sre_subscribed "
                            f"issue=#{issue_number} repository={repository} "
                            f"reason={_a2a_skip_reason('sre_subscribed')})")
                        _release_sync_claim()
                        return _a2a_stamp_degraded(_a2a_skip_response(
                            "sre_subscribed", agent=agent_name,
                            source_seq=_source_seq,
                            detail={"issue_number": native_issue_number(issue_number)}),
                            _a2a_degraded)
            except Exception:
                pass

        if _pr_anchor and not _force:
            _pr_existing_seq = _has_active_a2a_event(
                repo_key, _event_anchor_ref, agent_name,
                context_key=_a2a_ctx_key, degraded=_a2a_degraded)
            if _pr_existing_seq:
                log.info(f"A2A: duplicate skip — PR anchor {_event_anchor_ref} "
                         f"agent={agent_name} already has running event "
                         f"seq={_pr_existing_seq}")
                _release_sync_claim()
                _audit_duplicate_a2a_skip(agent_name, repo_key, _pr_existing_seq)
                return _a2a_stamp_degraded(_duplicate_a2a_skip_response(
                    agent_name, repo_key, _pr_existing_seq,
                    source_seq=_source_seq,
                    idempotency_key=_idem_key), _a2a_degraded)

        if issue_number:
            if _queue_replay_old_seq:
                _rqseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_queue_replay_old_seq, reason="terminal_replay",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued: terminal_replay)",
                    blocking_seqs=[_queue_replay_old_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _rqseq < 0:
                    _reused_seq = -_rqseq
                    log.info(f"A2A #2741: terminal replay queue idempotent hit "
                             f"queue_seq={_reused_seq} old_seq={_queue_replay_old_seq}")
                    _a2a_supersede_old_event(
                        repo_key, _queue_replay_old_seq, _reused_seq,
                        "terminal idempotency replay (queued)")
                    _bind_sync_claim(_reused_seq, status="queued")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="terminal_replay",
                            existing_seq=_queue_replay_old_seq,
                            existing_status=_existing_status, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="terminal idempotency key replay already queued; "
                                    "existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _rqseq:
                    log.error(f"A2A #2741: terminal replay queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    _release_sync_claim()
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name)
                _a2a_supersede_old_event(
                    repo_key, _queue_replay_old_seq, _rqseq,
                    "terminal idempotency replay (queued)")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _rqr:
                    log.warning(f"A2A #2741: terminal replay queue reconcile failed: {_rqr}")
                log.info(f"A2A #2741: queued terminal replay (issue=#{issue_number} "
                         f"agent={agent_name} queue_seq={_rqseq} "
                         f"old_seq={_queue_replay_old_seq})")
                _bind_sync_claim(_rqseq, status="queued")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="terminal_replay",
                        existing_seq=_queue_replay_old_seq,
                        existing_status=_existing_status, queue_seq=_rqseq,
                        source_seq=_source_seq,
                        message="terminal idempotency key hit; replay is queued and will be "
                                "dispatched automatically after the old event is superseded"),
                    _compensation_info), _a2a_degraded)
            _cross_scene_takeover = False
            if not _round_dedup_active and issue_number and _a2a_issue_scene:
                try:
                    from src.domains.runtime.event_store import (
                        find_cross_scene_handoff_for_scene,
                    )
                    _handoff = find_cross_scene_handoff_for_scene(
                        repo_key, f"#{issue_number}", _a2a_issue_scene)
                    if _handoff:
                        _cross_scene_takeover = True
                        log.info(f"A2A #7613: cross_scene_handoff found for "
                                 f"issue=#{issue_number} scene={_a2a_issue_scene} "
                                 f"handoff_seq={_handoff.get('seq')} — bypass active dedup for takeover")
                except Exception as _cs_e:
                    log.warning(f"A2A #7613: cross_scene_handoff check failed: {_cs_e}")
            _existing_seq = 0 if (_round_dedup_active or _cross_scene_takeover) else _has_active_a2a_event(
                repo_key, f"#{issue_number}", agent_name, context_key=_a2a_ctx_key,
                degraded=_a2a_degraded)
            if _existing_seq and _force:
                log.info(f"A2A: force=true — bypass active-event dedup (issue=#{issue_number} "
                         f"agent={agent_name} existing_seq={_existing_seq})")
                _cancel_superseded_queued_a2a(
                    repo_key, f"#{issue_number}", agent_name, _a2a_ctx_key, "force=true",
                    degraded=_a2a_degraded)
            elif _existing_seq and _queue:
                _qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_existing_seq, reason="active_a2a_event",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued)",
                    blocking_seqs=[_existing_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _qseq < 0:
                    _reused_seq = -_qseq
                    log.info(f"A2A: queue idempotent hit — reuse queued seq={_reused_seq}")
                    _bind_sync_claim(_reused_seq, status="queued")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="active_a2a_event",
                            existing_seq=_existing_seq, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="same context already queued; existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _qseq:
                    log.error(f"A2A: queue event store failed for agent={agent_name}, issue=#{issue_number}")
                    _release_sync_claim()
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _re:
                    log.warning(f"A2A: queue reconcile after enqueue failed: {_re}")
                log.info(f"A2A: queued (issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qseq} existing_seq={_existing_seq})")
                _bind_sync_claim(_qseq, status="queued")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="active_a2a_event",
                        existing_seq=_existing_seq, queue_seq=_qseq,
                        source_seq=_source_seq,
                        message="same issue+agent already has an active a2a event (existing_seq); "
                                "this handoff is queued and will be dispatched automatically "
                                "after that event reaches a terminal state"),
                    _compensation_info), _a2a_degraded)
            elif _existing_seq:
                log.info(f"A2A: duplicate skip — issue=#{issue_number} agent={agent_name} already has running event seq={_existing_seq}")
                # 拦截响应携带原任务产物引用（task_ref/result_ref），
                # 下游凭引用可续接原任务产物，无需重新定位
                _release_sync_claim()
                _audit_duplicate_a2a_skip(agent_name, repo_key, _existing_seq)
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _duplicate_a2a_skip_response(
                        agent_name, repo_key, _existing_seq,
                        source_seq=_source_seq,
                        idempotency_key=_idem_key),
                    _compensation_info), _a2a_degraded)

        _is_subtask_mode = payload.get("is_subtask_mode", False)
        if _is_subtask_mode and issue_number:
            try:
                from src.api.session_store import set_subtask_mode
                set_subtask_mode(repo_key, f"#{issue_number}", True)
                log.info(f"A2A: subtask_mode enabled for issue=#{issue_number}")
            except Exception as _stm:
                log.warning(f"A2A: set_subtask_mode failed: {_stm}")

        _parent_issue = payload.get("parent_issue", "")
        if _parent_issue and issue_number:
            try:
                from src.api.session_store import set_parent_issue
                set_parent_issue(repo_key, f"#{issue_number}", _parent_issue)
                log.info(f"A2A: parent_issue={_parent_issue} set for issue=#{issue_number}")
            except Exception as _pi:
                log.warning(f"A2A: set_parent_issue failed: {_pi}")

        from src.domains.runtime.event_store import append_event
        _a2a_title = ""
        if issue_number:
            try:
                from src.domains.runtime.issues_center import _get_issue_title
                _a2a_title = _get_issue_title(repo_key, native_issue_number(issue_number)) or ""
            except Exception:
                pass
        if not _a2a_title:
            _a2a_title = (f"A2A: {agent_name} (PR #{pr_number})"
                          if _pr_anchor else f"A2A: {agent_name}")
        _a2a_payload = _attach_skipped_nodes(_copy_redispatch_markers({"repository": repository, "account": account, "issue_number": issue_number, "pr_number": pr_number, "context": context[:500], "source_seq": _source_seq, "is_subtask_mode": _is_subtask_mode, "parent_issue": _parent_issue, "carried_context": carried_context if (target_scene_id or carried_context) else {}, "engine_config": engine_config if (target_scene_id or engine_config) else None, "ref_seq": _a2a_ref_seq, "ref_seq_scope": _ref_seq_scope, "source_seq_scope": _source_seq_scope, "idempotency_key": _idem_key, "fingerprint": _fingerprint, "dispatch_fingerprint": _dispatch_fp}, payload), _skipped_nodes)
        if _delivery_resolution:
            _a2a_payload[DELIVERY_MODE_FIELD] = _delivery_resolution.get(DELIVERY_MODE_FIELD)
            _a2a_payload[DELIVERY_MODE_SOURCE_FIELD] = _delivery_resolution.get(
                DELIVERY_MODE_SOURCE_FIELD)
        _sig_ps = payload.get("platform_skill")
        if _sig_ps is not None:
            _a2a_payload["platform_skill"] = _sig_ps
        _sig_files = payload.get("_pr_diff_files")
        if isinstance(_sig_files, list) and _sig_files:
            _a2a_payload["_pr_diff_files"] = [str(_f) for _f in _sig_files if _f]
        if _compensation_info:
            _a2a_payload["compensated_by"] = _compensation_info.get("compensated_by")
            _a2a_payload["source_event_seq"] = int(_compensation_info.get("source_event_seq") or 0)
            if _compensation_info.get("source_pr_number_missing"):
                _a2a_payload["source_pr_number_missing"] = True
        if _closed_followup:
            _a2a_payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
        if _ws_strict is not None:
            _a2a_payload["workspace_strict"] = _ws_strict
        if agent_name == "qa":
            _rhead = str(payload.get("_review_head_sha") or "").strip()
            if _rhead:
                _a2a_payload["_review_head_sha"] = _rhead
            if _qa_review_gate:
                _a2a_payload.update(qa_review_gate_markers(_qa_review_gate))
        if agent_name == "coding" and _qa_gate_markers:
            _a2a_payload.update(_qa_gate_markers)
        _a2a_dispatch_key = ""
        try:
            from src.domains.runtime.a2a_event_dispatch_dedupe import (
                DISPATCH_KEY_PAYLOAD_FIELD as _DK_FIELD,
                a2a_dispatch_identity as _dk_identity,
                compute_a2a_event_dispatch_key as _dk_compute,
            )
            from src.api.a2a_dispatch_idempotency import (
                detect_comment_only_rectification as _dk_rect,
            )
            _dk = _dk_identity(_a2a_payload)
            _dk_rectified = bool(_dk_rect(_a2a_payload))
            if (not _force and _dk["pr_number"] and _dk["head_sha"]
                    and not _dk_rectified and not _compensation_info
                    and not _replay_supersede_seq and not _queue_replay_old_seq
                    and "-fr-" not in str(_idem_key or "")):
                _a2a_dispatch_key = _dk_compute(
                    repo_key, _dk["pr_number"], _dk["head_sha"], agent_name,
                    round_number=_dk["round"])
                if _a2a_dispatch_key:
                    _a2a_payload[_DK_FIELD] = _a2a_dispatch_key
        except Exception as _dk_e:
            log.warning(f"A2A #7179: dispatch key build failed (allow): {_dk_e}")
        if _event_anchor and not _force:
            from src.api.a2a_dispatch_guard import (
                append_guarded_a2a_event, ISSUE_NODE_INFLIGHT_REASON,
                CODING_NODE_INFLIGHT_REASON)
            _guard_kind, _guard_result = append_guarded_a2a_event(
                repo_key, _event_anchor, agent_name, _event_scene,
                title=_a2a_title, summary=f"A2A: → {agent_name}",
                payload=_a2a_payload, actor=account, status="running",
                context_key=_a2a_ctx_key, idempotency_key=_idem_key,
                exclude_seq=_exclude_seq, fingerprint=_dispatch_fp,
                entity_type=("pull_request" if _pr_anchor else ""),
                skill=skill_name)
            # Issue 级在途互斥命中时，queue=true 不得入队——入队会再落
            # 一个 queued issue 节点，同单在途数变 2（原双节点缺陷在排队下重现）。
            # 直接走下方拒绝分支，待旧节点终态后由调用方重派。
            # 编码在途互斥同为硬互斥（入队会再落一条在途编码事件）。
            # 回归：append_guarded_a2a_event 的返回契约是 (kind, value)
            # —— kind=ok 时 value 是事件 seq（int），只有拒绝类 kind 才是 dict。
            # 此处一律按 dict 取 mutex_reason 会在正常落库路径抛 AttributeError，
            # 使每个走门禁落库的 /api/a2a 请求必崩，且事件停在 running 僵尸。
            # 先回收 seq：后续排队/派发段若再抛异常，兜底也能把事件置 failed。
            if isinstance(_guard_result, int):
                seq = _guard_result
            _guard_dict = _guard_result if isinstance(_guard_result, dict) else {}
            _guard_mutex_reason = (
                str(_guard_dict.get("mutex_reason") or "")
                if isinstance(_guard_dict, dict) else "")
            if (_guard_kind == "cross_channel_active" and _queue
                    and _guard_mutex_reason not in (ISSUE_NODE_INFLIGHT_REASON,
                                                    CODING_NODE_INFLIGHT_REASON)):
                # P2：显式 queue=true 时不硬拒跨通道冲突，落 queued 行，
                # 等持守卫的前序终态后由 drain 补派（避免合法 handoff 断链）。
                _holder_seq = int(_guard_dict.get("seq") or 0)
                if _holder_seq > 0:
                    _qa_queue_markers = dict(_qa_gate_markers)
                    if agent_name == "qa" and _qa_review_gate:
                        _qa_queue_markers.update(
                            qa_review_gate_markers(_qa_review_gate))
                    _qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_holder_seq, reason="cross_channel_active",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: cross_channel_active)",
                        blocking_seqs=[_holder_seq],
                        qa_verdict_markers=_qa_queue_markers,
                        compensation_info=_compensation_info)
                    if _qseq < 0:
                        _bind_sync_claim(-_qseq, status="queued")
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number, reason="cross_channel_active",
                                scene_id=_event_scene, existing_seq=_holder_seq,
                                queue_seq=-_qseq, idempotent=True,
                                source_seq=_source_seq,
                                message="same context already queued; existing queued "
                                        "event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _qseq:
                        _release_sync_claim()
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    _bind_sync_claim(_qseq, status="queued")
                    log.info(f"A2A: queued behind cross_channel_active "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_qseq} holder_seq={_holder_seq})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="cross_channel_active",
                            scene_id=_event_scene, existing_seq=_holder_seq,
                            blocking_seqs=[_holder_seq], queue_seq=_qseq,
                            source_seq=_source_seq,
                            message="same issue+agent stage is running from another trigger "
                                    "channel; this handoff is queued and will be dispatched "
                                    "automatically after that event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
            if _guard_kind in ("duplicate_key", "active_dispatch",
                               "duplicate_fingerprint", "cross_channel_active"):
                # 门禁未派发本次交办 → 释放锚占位，避免空占位挡住后续重派。
                _release_sync_claim()
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, _event_anchor, agent_name, _event_scene,
                        _guard_kind, _guard_result,
                        idempotency_key=_idem_key), _compensation_info),
                    _a2a_degraded)
            seq = _guard_result
        else:
            _force_guard_claimed = False
            if issue_number and _force:
                from src.api.a2a_dispatch_guard import (
                    claim_stage_guard_or_record_override)
                from src.domains.runtime.event_store import (
                    update_event_guard_seq, release_event_guard)
                _force_guard_claimed, _ = \
                    claim_stage_guard_or_record_override(
                        repo_key, issue_number, agent_name)
            seq = append_event(
                repo_key=repo_key,
                event_type="a2a_event",
                title=_a2a_title,
                issue_id=_event_anchor_ref or "#0",
                source="a2a",
                agent_type=agent_name,
                actor=account,
                summary=f"A2A: → {agent_name}",
                payload=_a2a_payload,
                status="running",
                scene_id=_event_scene,
                entity_type=("pull_request" if _pr_anchor else ""),
                idempotency_key=_idem_key,
                skill=skill_name,
            )
            if _force_guard_claimed:
                if int(seq or 0) > 0:
                    update_event_guard_seq(
                        repo_key, f"#{issue_number}", agent_name, int(seq))
                else:
                    release_event_guard(
                        repo_key, f"#{issue_number}", agent_name, 0)
        if seq < 0:
            # L2：并发窗口内撞唯一索引 → 返回已有事件（与前置查询同语义）
            _bind_sync_claim(-seq)
            _dup = find_event_by_idempotency_key(repo_key, _idem_key) or {
                "seq": -seq,
                "status": "",
                "agent_type": agent_name,
                "issue_id": _event_anchor_ref,
            }
            log.info(f"A2A: idempotent race hit key={_idem_key} seq={-seq}, return existing event")
            return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                _dup, agent_name=agent_name, source_seq=_source_seq,
                idempotency_key=_idem_key), _a2a_degraded)
        if not seq:
            _release_sync_claim()
            log.error(f"A2A: append_event returned 0, cannot create event for agent={agent_name}, issue=#{issue_number}")
            return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                _source_seq, agent=agent_name,
                detail=({"issue_number": native_issue_number(issue_number)}
                        if issue_number else {})), _a2a_degraded)
        if _issue_sync_anchor and int(seq) > 0:
            _bind_sync_claim(seq)
            log.info(f"A2A #7007: issue-sync anchor bound "
                     f"key={_issue_sync_anchor.get('key')} seq={seq}")
        log.info(f"A2A: event created, seq={seq}")

        if _replay_supersede_seq and seq > 0:
            _a2a_supersede_old_event(
                repo_key, _replay_supersede_seq, seq,
                "force replay terminal idempotency key" if _force
                else "default replay terminal idempotency key",
                force=_force)

        if _skipped_nodes and not _legal_skip:
            await _notify_skipped_nodes(
                repo_key, repository, issue_number, agent_name,
                _skipped_nodes, scene_id=_event_scene, source_seq=seq)

        if _event_anchor:
            try:
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                detect_dispatch_storm(repo_key, _event_anchor, agent_name, upcoming=0)
            except Exception as _storm_e:
                log.warning(f"A2A #1770: storm detection failed: {_storm_e}")

        from src.domains.runtime.engine.takeover_window import request_allow_queue
        _allow_queue_req = request_allow_queue(body.allow_queue, body.payload)
        _dispatch_result = run_a2a_dispatch(
            repo_key, seq, agent_name, evt,
            skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
            runtime_id=runtime_id or 0, backend=backend,
            issue_number=issue_number, repository=repository,
            ref_seq=_a2a_ref_seq,
            force=bool(_force),
            guard_state=(_terminal if (issue_number and not _force) else None),
            allow_queue=_allow_queue_req,
            queue_requested=bool(_queue),
            queue_explicit=_queue_explicit,
        )
        if isinstance(_dispatch_result, dict):
            _dispatch_result.setdefault("reused", False)
            _dispatch_result.setdefault(
                "superseded_old",
                [int(s) for s in (_a2a_payload.get("superseded_old") or [])])
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                _dispatch_result, agent_name, _event_anchor, source_seq=_source_seq,
                skipped_nodes=_skipped_nodes, qa_gate=_qa_dispatch_gate,
                repo_key=repo_key),
            _compensation_info), _a2a_degraded)
    except _SkillBindingError as _sbe:
        log.warning(f"A2A: skill dispatch binding mismatch rejected before enqueue: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except A2ADispatchTimeout as _toe:
        _timeout_seq = int(seq or 0)
        if _timeout_seq <= 0:
            log.warning(f"A2A: dispatch timed out without a created event: {_toe}")
            _startup_error = _toe
        else:
            from src.domains.runtime.routes.webhook import (
                _a2a_dispatch_timeout_hint as _timeout_hint_fn)
            log.warning(
                f"A2A #8488: dispatch timed out after event accepted "
                f"seq={_timeout_seq} agent={agent_name}: {opt_truncate(str(_toe), 'GRAPE_A2A_TIMEOUT_REASON_MAX')}")
            _timeout_resp = {
                "status": "accepted_unconfirmed",
                "accepted": True,
                "acceptance_status": "accepted_unconfirmed",
                "seq": _timeout_seq,
                "event_seq": _timeout_seq,
                "agent": agent_name,
                "handoff_seq": _timeout_seq,
                "ok": True,
                "dispatched": False,
                "retryable": True,
                "error_code": "a2a_dispatch_timeout",
                "reason": f"dispatch timed out after event accepted: {opt_truncate(str(_toe), 'GRAPE_A2A_TIMEOUT_REASON_MAX')}",
                "message": ("服务端已受理并创建事件，但等待派发结果超时；"
                            "事件保持未失败，请按 hint 回查状态，"
                            "同幂等键重试不会重复派发"),
                "hint": _timeout_hint_fn(_timeout_seq),
                "event": {
                    "seq": _timeout_seq,
                    "status": "running",
                    "agent": agent_name,
                    "issue_id": f"#{issue_number}" if issue_number else "",
                },
            }
            return _a2a_stamp_degraded(_a2a_attach_compensation_notice({
                **_timeout_resp,
                "handoff_result": "ok",
                "source_seq": int(_source_seq or 0),
            }, _compensation_info), _a2a_degraded)
    except Exception as e:
        log.warning(f"A2A: failed to start agent execution: {e}")
        if seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _fail_event(
                    seq, f"A2A 派发启动异常: {str(e)[:150]}",
                    diag={"phase": "dispatch", "code": "a2a_dispatch_exception",
                          "manual_redispatch_required": True,
                          "compensation_attempted": False,
                          "compensation_exhausted": False,
                          "suggested_command": manual_redispatch_hint(seq)})
            except Exception as _swallow_e:
                log.warning(f"a2a_endpoint: swallowed exception: {_swallow_e}")
                _record_swallowed("a2a_dispatch.a2a_endpoint")
        _startup_error = e

    if _startup_error is not None:
        _failed_seq = int(seq or 0)
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                {"status": "failed", "seq": _failed_seq, "agent": agent_name,
                 "source_seq": _source_seq, "handoff_seq": _failed_seq,
                 "ok": False,
                 "reason": f"{type(_startup_error).__name__}: {str(_startup_error)[:200]}",
                 "error": f"A2A 派发启动异常: {str(_startup_error)[:150]}",
                 "error_code": "a2a_dispatch_exception"},
                agent_name, _event_anchor,
                source_seq=_source_seq, repo_key=repo_key), _compensation_info),
            _a2a_degraded)

    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
        {"status": "ok", "seq": seq, "agent": agent_name,
         "source_seq": _source_seq,
         "handoff_seq": int(seq or 0),
         "reused": False,
         "superseded_old": [int(s) for s in (_a2a_payload.get("superseded_old") or [])],
         "dispatched": True,
         "handoff_result": _handoff_result_of("ok", seq)}, _compensation_info),
        _a2a_degraded)
