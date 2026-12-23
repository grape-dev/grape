"""A2A 业务派发模块（canonical: 派发实现 + 路由业务体）。"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

from src.kernel.config import log
from src.kernel.db_registry import db_lock_held
from src.kernel.issue_ident import native_issue_number
from src.domains.runtime.slotted_state import build_annotations, init_slotted



#: Issue #5434：handoff 事件同步投递的总超时（秒）。持锁派发/线程池回取同一把
#: db_lock 会永久阻塞；超时后抛 A2ADispatchTimeout，排队 drain 侧回滚为 queued。
# 数值口径（架构守护 B2 占位法，policy bound 非实测最终值）：
#   _DEFAULT_DISPATCH_TIMEOUT_SECONDS=30.0 <undecided: 需要 bus.emit(handoff)
#   端到端时长分布（p99）实测——超时即抛 A2ADispatchTimeout 并回滚为 queued>
# 已有 env override（GRAPE_A2A_DISPATCH_TIMEOUT），测量到位后收敛最终值
# （登记于 docs/issue-5418/pending-values.md 代登记节）。
_DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30.0


class A2ADispatchTimeout(RuntimeError):
    """handoff 同步投递超过总超时（Issue #5434）。"""


def _dispatch_timeout_seconds() -> float:
    try:
        _v = float(os.environ.get("GRAPE_A2A_DISPATCH_TIMEOUT",
                                  str(_DEFAULT_DISPATCH_TIMEOUT_SECONDS)))
    except Exception:
        _v = _DEFAULT_DISPATCH_TIMEOUT_SECONDS
    return _v if _v > 0 else _DEFAULT_DISPATCH_TIMEOUT_SECONDS


#: Issue #5434：持锁调用方的 handoff 投递卸载到独立线程（不持有调用方锁）。
_HANDOFF_DEFER_EXECUTOR = ThreadPoolExecutor(max_workers=2,
                                             thread_name_prefix="a2a-handoff")


def _requeue_after_deferred_failure(seq: int, err: Exception) -> None:
    """deferred handoff 投递失败 → 回滚 queued 退避补派（Issue #5434 复审）。

    原实现仅 ``log.warning``：持锁入口返回 ``async/deferred`` 后事件停在 running，
    投递却已失败，形成无人派发的 running 空洞。这里复用 drain 侧回滚收口；
    ``_requeue_queued_event`` 内已有「agent_tasks 已物化则不回滚」的幂等判据，
    不会二次派发已开始的事件。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import _requeue_queued_event
        _requeue_queued_event(
            seq, f"A2A deferred handoff emit failed: {str(err)[:150]}")
    except Exception as _re:  # noqa: BLE001 - 回滚失败只留痕，不抛回投递线程
        log.warning(f"A2A deferred handoff requeue failed seq={seq}: {_re}")


def _emit_handoff_deferred(bus, handoff_event, seq: int) -> None:
    def _run() -> None:
        import asyncio as _a
        try:
            _a.run(bus.emit(handoff_event))
        except Exception as e:  # noqa: BLE001
            log.warning(f"A2A deferred handoff emit failed seq={seq}: {e}")
            _requeue_after_deferred_failure(seq, e)

    try:
        _HANDOFF_DEFER_EXECUTOR.submit(_run)
    except Exception as e:  # noqa: BLE001
        log.warning(f"A2A deferred handoff submit failed seq={seq}: {e}")
        _requeue_after_deferred_failure(seq, e)


def _run_handoff_emit_bounded(bus, handoff_event) -> None:
    """无运行中事件循环时同步投递 handoff，并加总超时兜底（Issue #5434）。

    原实现 ``asyncio.run(bus.emit(...))`` 无超时：一旦派发链阻塞（如跨线程回取
    db_lock），调用线程会永久挂起。这里用独立 loop + ``wait_for`` 限定总时长。
    """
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
    """A2A scene gate：legacy 派发路径下“场景未在仓内登记”是否 fail-closed（默认关）。

    ``GRAPE_DISPATCH_SCENE_STRICT=1/true/yes/on`` 打开。关（默认）时保持既有
    广播降级语义，避免存量脏 issue 在升级瞬间集体失败。

    覆盖范围仅限本函数的 legacy 派发段：plugin 模式（含事件驱动主链）在到达
    该门禁前已 return，不受此开关影响；新增脏绑定的准入拦截由交办侧的仓库
    作用域门禁负责，不依赖本开关。
    """
    return str(os.environ.get("GRAPE_DISPATCH_SCENE_STRICT", "0")).strip().lower() in (
        "1", "true", "yes", "on")


def _resolve_event_payload(event, evt) -> dict:
    """取 listener 事件对应的持久化 payload（优先 DB，兜底嵌套 evt.payload）。

    Issue #2118 复审：`run_a2a_dispatch` 在 plugin/queue_remote 路径只把 handoff
    入队就返回，真正失败由本 listener 后置处理。此时复核 stage_guard／是否为聚合
    重排事件必须以持久化 payload 为准（嵌套 evt 只是快照，可能缺后续写入字段）。
    """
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
    """Issue #2118 复审：自动推进事件在下游确认接受派发后才推进 stage。

    仅当事件携带 auto-advance stage_guard，且当前 stage 仍等于 guard.from
    （调用方未提前写）时，才把 stage 推进到 guard.to；人工/其它路径已改 stage 时
    不覆盖。失败路径不在此处理，由 `_fail_event` 统一留痕并保持原 stage。
    """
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
    """listener 未确认成功派发（failed/blocked/异常）的统一收口。

    Issue #2118 复审（Critical）：plugin/queue_remote 路径下 `run_a2a_dispatch`
    只代表「handoff 已发/已入队」，真正的 `dispatch_node` 结果只在 listener 可见。
    聚合重排事件（payload.aggregate_recheck）失败时必须走
    `_requeue_or_degrade_aggregate_recheck`，否则退避重排/耗尽转 pending_review
    的承诺在异步路径失效，组织 Issue 会静默停在 qa。其余事件仍走 `_fail_event`
    留痕并保持/回滚 stage。
    """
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
        # Issue #6003：区分「已尝试补偿且仍失败」与「未尝试补偿」。
        # 只有前者才能声称「自动补偿已用尽」；blocked/unknown 等未补偿路径仍需人工
        # 重派，但不得渲染成补偿耗尽。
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
                # Issue #6586：失败必带可重试性与建议动作，调用方无需反查日志。
                "retryable": True,
                "suggested_action": (
                    "使用同一 payload 重试；若目标引擎不可达事件将持久排队，"
                    "或按建议命令人工重派"),
                # Issue #4887：异常归因（模块名/端口名/堆栈首帧）随终态落库。
                "module": attribution.get("module", ""),
                "port": attribution.get("port", ""),
                "first_frame": attribution.get("first_frame", ""),
                # Issue #6003：人工重派标记独立于补偿结果；仅补偿已尝试且失败才声明耗尽。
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
        except Exception as e:  # noqa: BLE001 - 失败收口自身的失败仅留痕
            log.debug(f"a2a_dispatch: update_event_status({seq}, failed) fallback failed: {e}")


def _attribution_from_message(message: str) -> dict:
    """Issue #4887：从错误文案提取端口名/模块名（不伪造未知字段）。"""
    try:
        from src.kernel.assembly_selfcheck import extract_from_message
        return extract_from_message(message)
    except Exception:  # noqa: BLE001
        return {}


def _attribution_from_exception(exc: BaseException) -> dict:
    """Issue #4887：异常对象归一为模块名/端口名/堆栈首帧。"""
    try:
        from src.kernel.assembly_selfcheck import attribution_for_exception
        return attribution_for_exception(exc)
    except Exception:  # noqa: BLE001
        return {}


_ENGINE_UNREACHABLE_MARKERS = (
    "no engine available", "no available engine", "engine_unavailable",
    "engines all offline", "all offline", "引擎全部离线", "引擎离线",
    "目标引擎不可用", "engine not online", "unreachable", "connection refused",
    "timed out", "connecterror",
)


def _looks_engine_unreachable(message: str) -> bool:
    """Issue #5418：判定失败文案是否属「目标引擎不可达」（可持久排队而非终态失败）。"""
    text = str(message or "").lower()
    return any(marker in text for marker in _ENGINE_UNREACHABLE_MARKERS)


def _requeue_on_engine_unreachable(queue_requested: bool, queue_explicit: bool,
                                   from_queue_drain: bool = False) -> bool:
    """引擎不可达时是否原地转持久 queued。

    未声明 queue 的直投与 queue=true 同口径转排队；显式 queue=false 保留即时失败。
    排队 drain 自行负责续投/退避，不在派发入口二次排队。
    """
    if from_queue_drain:
        return False
    return bool(queue_requested) or not bool(queue_explicit)


def _dispatch_fail_diag(code: str, *, agent_name: str = "", node_id: str = "",
                        phase: str = "dispatch", ref_seq: int = 0,
                        retryable: bool = True,
                        suggested_action: str = "") -> dict:
    """Issue #6586：派发失败的结构化诊断（错误码/阶段/目标节点/可重试性/建议动作）。"""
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
    """Issue #5418/#6407：把持久 queued 结果包成统一排队响应（两条路径共用）。"""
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
        skill_name: str = "", skill_id: int = 0, skill_path: str = "") -> dict | None:
    """Issue #5418：把已建事件原地转为持久 queued 并返回统一排队响应。

    返回 None 表示事件已不可转换（终态/不存在），调用方应继续原失败语义。
    """
    from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
    info = requeue_a2a_event_engine_unreachable(
        int(seq or 0), reason=reason or "engine_unreachable",
        dispatch_evt=evt if isinstance(evt, dict) else None,
        runtime_id=runtime_id, backend=backend, skill_name=skill_name,
        skill_id=skill_id, skill_path=skill_path)
    if not info:
        return None
    return _queued_dispatch_response(
        seq, agent_name, info, reason or "engine_unreachable",
        "目标引擎当前不可达；事件已进入持久排队，引擎恢复后自动续投，无需人工 redispatch")


def requeue_a2a_on_rate_limited(
        repo_key: str, seq: int, agent_name: str, evt: dict,
        admission: dict | None = None, runtime_id: int = 0, backend: str = "",
        skill_name: str = "", skill_id: int = 0, skill_path: str = "") -> dict | None:
    """Issue #6407：出站限流命中 → 事件原地转持久 queued，按批间隔延后重投。

    返回 None 表示事件已不可排队（终态/不存在），调用方继续原派发语义。
    """
    from src.domains.runtime.event_store import (
        requeue_a2a_event_engine_unreachable)
    admission = admission or {}
    batch_interval_ms = int(admission.get("batch_interval_ms") or 0)
    retry_after_ms = int(admission.get("retry_after_ms") or batch_interval_ms)
    # retry_after 已取「批间隔」与「窗口剩余」的较大值，首次延后与巡检续投同一口径。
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
    """Issue #5418：派发前尽力判定目标引擎是否确定不可达（不确定返回空串）。

    只拦截「已确定无可用引擎」的两类证据：定向引擎心跳不活、场景绑定池全离线。
    其余不确定情况交回原派发路径，避免把配置错误误排成队列。
    """
    try:
        from src.domains.runtime.engine.engine_select import resolve_directive_engine
        _payload = evt.get("payload") if isinstance(evt, dict) else {}
        _payload = _payload if isinstance(_payload, dict) else {}
        _directive = resolve_directive_engine(
            _payload.get("engine_config"), repo_key, agent_name)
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
        from src.domains.runtime.pipeline.event_pipeline import _scene_pool_gate
        _mode, _gate_payload, _gate_fail = _scene_pool_gate(
            _scene_id, agent_name, repo_key=repo_key, user_id=_scene_uid)
        if _mode == "pool":
            _pool = (_gate_payload or {}).get("pool_engine_ids")
            if _pool is None:
                return (f"场景绑定的引擎全部离线（scene={_scene_id}，"
                        f"agent={agent_name}）")
    except Exception as exc:  # noqa: BLE001 - 预判失败不阻断原派发
        log.debug(f"A2A #5418: engine unreachable preflight failed: {exc}")
    return ""


async def _on_handoff_dispatch(event):
    """Event-driven A2A dispatch listener (Phase 4).

    Listens on 'agent/handoff' events emitted by the A2A endpoint.
    Uses pipeline_executor.dispatch_node to route through the configured event mode.
    """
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
    # Issue #5418：请求声明 queue=true 时，listener 是异步派发失败的唯一收口点。
    queue_requested = bool(payload.get("queue"))
    # Issue #6586：直投（未声明 queue）与 queue=true 共用「引擎不可达转持久排队」；
    # 仅显式 queue=false 保留 #5418 的即时失败语义。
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
        """Issue #6003：dispatch 失败后按 idempotency_key 自动补偿恰好一次。"""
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
            # Issue #476：listener 失败统一走 _fail_event（原裸 update_event_status 无诊断字段）
            _err = result.get("error") or result.get("errors") or "dispatch_node 返回 failed"
            if isinstance(_err, list):
                _err = "; ".join(str(x) for x in _err)
            # Issue #6407：下游取消不是执行失败 → 收敛 cancelled + retryable，
            # 不再走自动补偿/终态 failed，避免「派发侧成功、下游无任务」的伪成功。
            if is_dispatch_cancelled(status, _err, result.get("reason")):
                record_dispatch_cancelled(
                    event.seq,
                    f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}）：{str(_err)[:200]}",
                    target_agent=target_agent)
                return
            # Issue #5418/#6586：目标引擎不可达 → 直投与 queue=true 同口径原地转
            # 持久 queued，不落终态失败；聚合重排事件仍按自身退避/降级收口。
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
            # Issue #6003：一次自动补偿；成功则继续 running，由下游正常收敛 completed。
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
            # Issue #2118 复审：自动推进事件在 plugin 事件驱动路径下，run_a2a_dispatch
            # 只因「handoff 事件已发」就返回 ok；真正的 dispatch_node 结果只在 listener
            # 可见。因此 stage 推进必须落在这里（确认下游已接受派发），而非调用方提前写。
            _advance_auto_advance_stage(event, evt)
        else:
            # Issue #6407：blocked/未知 状态若实为下游取消，同样收敛 cancelled+retryable。
            if is_dispatch_cancelled(status, result.get("reason"),
                                     result.get("error")):
                record_dispatch_cancelled(
                    event.seq,
                    f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}, "
                    f"status={status or 'unknown'}）：{str(result)[:200]}",
                    target_agent=target_agent)
                return
            # blocked/未知：节点未实际派发，绝不能推进 stage（否则 stage 指向从未
            # 运行的下游）；统一留痕，聚合重排事件仍按退避重排/降级。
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
        # Issue #6407：异常文案属下游取消 → cancelled + retryable，不误判 failed。
        if is_dispatch_cancelled(str(e)):
            record_dispatch_cancelled(
                event.seq,
                f"A2A 交办派发被下游取消（target={target_agent}, node={node_id}）：{str(e)[:200]}",
                target_agent=target_agent)
            return
        # Issue #5418/#6586：异常属可达性（连接/超时）→ 直投与 queue=true 同口径
        # 持久排队等待恢复；聚合重排事件仍按自身退避/降级收口。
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
        # Issue #6003：dispatch 阶段异常同样先自动补偿一次；成功则不判失败。
        _comp = await _try_compensate()
        if _comp and str((_comp or {}).get("status") or "").lower() == "dispatched":
            _advance_auto_advance_stage(event, evt)
            return
        # Issue #2118 复审（Critical）：异常路径只调用共享收口，由
        # _record_dispatch_not_confirmed 内部决定「重排」或「终态失败」。
        # 此前在收口之后又无条件 _fail_event，会把刚写回的 queued 重排事件
        # 立即覆盖为 failed（event_store 终态保护只拦终态覆盖终态，不拦
        # queued->failed），导致退避重排与耗尽转 pending_review 全部失效。
        _record_dispatch_not_confirmed(
            event, payload, evt, target_agent, node_id,
            f"A2A 交办派发异常（target={target_agent}, node={node_id}）：{str(e)[:200]}",
            "a2a_dispatch_exception", "exception",
            _attribution_from_exception(e),
        )


def _takeover_binding(repo_key: str, issue_number, agent_name: str) -> tuple[list, list]:
    """解析场景节点绑定与命中本机的 direct 引擎列表（无绑定返回空列表对）。"""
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
    """Issue #4360：本地定向节点的派发前 hold 窗口。

    仅显式 allow_queue（请求体或环境开关）时生效；默认返回 None，走原派发路径。
    ``force``/``reissue`` 属人工处置，直接跳过 hold（与终态/重放守卫的放行口径一致）。
    命中时返回 held / hold_running / window_passed 结构化响应；需要新建占位
    task 时由本函数调用 `_enqueue_pipeline_task(takeover_placeholder=True)`。
    """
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
    """Issue #6609：为 pr_number=0 的建 PR 卡解析目标分支（仅取显式/场景权威值）。

    来源优先级：payload/persisted 的显式分支字段 → 场景 work_branch。两者都没有时
    返回空串，由解析器显式标 ``target_branch_unresolved``，不回落仓库默认分支。
    """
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
    except Exception as exc:  # noqa: BLE001 - 场景基线读取失败按未解析处理
        log.debug(f"A2A base sha: scene work branch lookup failed "
                  f"repo={repo_key}: {exc}")
        return ""


def _explicit_target_ref(payload: dict, persisted: dict) -> str:
    """只取载荷/历史里显式声明的目标分支，不回落场景（与场景基线分开供三元校验）。"""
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
    """读取场景声明的需求目标交付分支（与注入值分开，供三元一致性校验）。"""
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
    except Exception as exc:  # noqa: BLE001 - 场景读取失败按未声明处理，由解析器标注
        log.debug(f"A2A baseline: scene work branch lookup failed "
                  f"repo={repo_key}: {exc}")
        return ""


def _injected_work_branch(payload: dict, persisted: dict, evt: dict) -> str:
    """取派发时已注入任务的 ``GRAPE_WORK_BRANCH``（可能来自上游重派，需与场景复核）。"""
    for source in (payload, persisted, (evt or {}).get("_env_extra")):
        if isinstance(source, dict):
            val = str(source.get("GRAPE_WORK_BRANCH") or "").strip()
            if val:
                return val
    return ""


def _write_baseline_annotation(payload: dict, evt: dict, resolution: dict) -> dict:
    """把基线三元标注写入建 PR 卡 payload（并镜像到事件 payload），返回写入字段。

    标注只含 reason/source/conflict/values/priority，不碰 sha 快照；调用方在
    跳过 sha 解析时保住 #7005 未声明签名在 a2a 路径的留痕。
    """
    if not resolution:
        return {}
    try:
        from src.kernel.baseline_resolution import baseline_annotation
        fields = baseline_annotation(resolution)
    except Exception as exc:  # noqa: BLE001 - 标注失败降级，不阻断派发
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
    """pr_number=0 时是否需要解析 base：仅适用的建 PR 卡进入（Issue #7177）。

    ``is_applicable_card`` 先行判否——文档/非代码类卡片即使继承了历史
    unresolved 标记也不再被拖回解析链（这正是误报的来源）。
    """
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
    # 只有建 PR 卡（coding）有 base 需求；非建 PR 卡（如 QA 审查）的 issue 锚点不写
    # 快照/unresolved，否则会给与建 PR 缺口无关的卡片产生告警（Issue #6609 QA 复审）。
    if str(agent_name or "").strip().lower() != "coding":
        return False
    return bool(target_branch
                or payload.get("issue_number") or persisted.get("issue_number")
                or (evt or {}).get("issue_id"))


def _apply_base_snapshot(payload: dict, persisted: dict, fields: dict,
                         *, seq: int, agent_name: str) -> None:
    """Issue #5514/#6609：目标 base 快照 / 失配标记 / 对齐清空（从 apply 主函数抽离）。

    - 上次快照与实时 tip 不一致 → 写失配标记并用实时 tip 重派；
    - 一致 → 显式清空失配/重派标记（保留 ``base_sha_snapshot`` 审计）；
    - 本次解析失败 → 保留既有快照并显式标 unresolved；首次即失败 → 显式
      unresolved 卡片态，不再派发「空快照且无标记」的卡片；
    - Issue #6609：历史卡片 unresolved、本次解析命中 → 以新快照重派并清空错误码。
    """
    from src.kernel.sha_snapshot import (
        REDISPATCH_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD,
        SNAPSHOT_NOT_APPLICABLE_FIELD, SNAPSHOT_SOURCE_FIELD,
        SNAPSHOT_UNRESOLVED_FIELD,
        clear_base_sha_mismatch, detect_mismatch, mark_base_sha_mismatch,
    )
    from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc

    if fields.get(SNAPSHOT_NOT_APPLICABLE_FIELD):
        # 不适用卡片不参与快照/失配判定；显式清空可能继承的 unresolved/error。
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
            # 只整形 fields；由外层统一 payload.update(fields) 写入一次，避免重复写。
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
        # 本次 base 解析失败：不得丢掉既有快照，显式标 unresolved 供下游告警。
        fields[SNAPSHOT_FIELD] = prev_base
        fields[SNAPSHOT_SOURCE_FIELD] = str(
            persisted.get(SNAPSHOT_SOURCE_FIELD)
            or fields.get(SNAPSHOT_SOURCE_FIELD) or "")
        fields[SNAPSHOT_UNRESOLVED_FIELD] = True
        payload.setdefault(SNAPSHOT_FIELD, prev_base)
        payload[SNAPSHOT_UNRESOLVED_FIELD] = True
        _metrics_sha_inc("apply", "base_sha_unresolved")
    elif not prev_base and unresolved:
        # 首次派发即解析失败：显式 unresolved 卡片态（下游按缺快照告警/重派）。
        payload[SNAPSHOT_UNRESOLVED_FIELD] = True
        _metrics_sha_inc("apply", "base_sha_unresolved")
    if new_base and prev_unresolved:
        # Issue #6609：unresolved 卡片刷新命中 → 当前派发即用新快照，显式标记
        # 重派并清除历史错误码，Agent 侧读新卡片即可继续。
        fields[REDISPATCH_FIELD] = True
        fields[SNAPSHOT_UNRESOLVED_FIELD] = False
        fields[SNAPSHOT_ERROR_FIELD] = ""
        _metrics_sha_inc("apply", "base_sha_unresolved_refreshed")


def apply_a2a_sha_authority(repo_key: str, seq: int, agent_name: str,
                            evt: dict, payload: dict) -> dict:
    """在真正派发前解析交付 sha 并透传 context（Issue #5108 / #6389）。

    覆盖正常派发与排队 drain（两者都经过 run_a2a_dispatch）。``payload.context`` 原样
    落库/下发，不做 sha 归一改写；交付 PR head 走独立字段 ``delivery_sha`` 并写入任务
    env。无法解析 delivery sha 时保留 context，但写「context_sha 仅供参考、以
    GRAPE_DELIVERY_SHA 为准」权威标注。

    Issue #5514：派发卡片同时固化目标分支 base sha 快照 ``target_base_sha``；若事件
    上一次派发已带快照且基线已推进，显式写 ``base_sha_mismatch`` 并用实时 tip 作为
    新的卡片快照重派（``base_sha_redispatched=True``），旧快照保留在
    ``base_sha_snapshot`` 供审计。

    best-effort：解析/写库失败只告警，不阻断派发。返回写回的字段（无则空 dict）。
    """
    if not isinstance(payload, dict):
        return {}
    context = str(payload.get("context") or "")
    # Issue #6771：pr_number=0（数字或字符串）是无现存 PR 的建 PR 卡，归一为空后
    # 才能走分支 tip 解析且让非建 PR 卡照常被 _needs_base_sha_resolution 拦下。
    from src.domains.runtime.engine.a2a_sha_authority import normalize_pr_ref
    pr_number = normalize_pr_ref(payload.get("pr_number"))
    _persisted: dict = {}
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime import public as _rt_public
            _persisted = _rt_public.event_payload(int(seq)) or {}
        except Exception as exc:  # noqa: BLE001 - 读不到历史 payload 不影响对齐
            log.debug(f"A2A sha authority: load persisted payload failed seq={seq}: {exc}")
    _target_branch = _target_branch_for_base_sha(repo_key, payload, _persisted, evt)
    # Issue #7017：建 PR 卡（pr_number 为空）的交付基线三元统一入口——场景声明的
    # 需求目标交付分支 > 注入的 GRAPE_WORK_BRANCH > 载荷 target_base_ref。冲突时按该
    # 优先级落到唯一确定性基线并携带三角标注，禁止下游静默择一。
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
        except Exception as exc:  # noqa: BLE001 - 解析失败降级，不阻断派发
            log.warning(f"A2A baseline: resolve failed seq={seq} "
                        f"agent={agent_name}: {exc}")
            _baseline_resolution = None
        if _baseline_resolution and _baseline_resolution.get("target_base_ref"):
            _target_branch = _baseline_resolution["target_base_ref"]
    if not str(pr_number or "").strip():
        # Issue #7177：非代码/文档类卡片显式写 not_applicable 并短路解析；继承来的
        # 历史 unresolved 在此被清空，不再把卡片拖回解析链。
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
                except Exception as exc:  # noqa: BLE001 - 回写失败不阻断派发
                    log.warning(f"A2A base sha not_applicable: merge failed "
                                f"seq={seq}: {exc}")
            from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
            _metrics_sha_inc("apply", "not_applicable")
            return _na_fields
        # Issue #6609：pr_number=0 的建 PR 类卡片不再短路；仅在带锚点/快照/权威
        # 分支时进入 branch-tip / 已有快照解析，纯空载荷保持 skipped。
        if not _needs_base_sha_resolution(
                payload, _persisted, evt, _target_branch, agent_name):
            from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
            _metrics_sha_inc("apply", "skipped")
            # Issue #7017：建 PR 卡即便跳过 sha 解析，也要把三元基线标注落卡片，
            # 否则 #7005 未声明签名只在 env 路径留痕，a2a 路径无从判断。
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
    # Issue #6874：同 Issue open PR 预检需要 Issue 锚点；PR 锚点事件（#pr_<n>）没有
    # Issue 号，按无 Issue 处理，不跨 PR 借用 base。
    _issue_anchor = str(payload.get("issue_number")
                        or _persisted.get("issue_number") or "").strip().lstrip("#")
    if not _issue_anchor:
        _evt_iid = str((evt or {}).get("issue_id") or "").strip()
        if _evt_iid and not _evt_iid.startswith("#pr_"):
            _issue_anchor = _evt_iid.lstrip("#")
    try:
        from src.domains.runtime.engine.repogit import (
            resolve_issue_open_pr_base as _open_pr_base,
            resolve_repo_default_branch as _default_branch,
        )
    except Exception as _rb_e:  # noqa: BLE001 - 预检解析器不可用时仍按纯解析链派发
        log.warning(f"A2A sha authority: base resolvers unavailable seq={seq}: {_rb_e}")
        _open_pr_base = None
        _default_branch = None
    # Issue #7255：revalidate 按实时分支 tip 刷新过锚点时，以它为交付 head 权威来源，
    # 覆盖可能滞后的 provider 详情（#5204），避免按旧 head 派发/出报告。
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
    except Exception as exc:  # noqa: BLE001 - 对齐失败降级，不阻断派发
        log.warning(f"A2A sha authority: build failed seq={seq} agent={agent_name}: {exc}")
        from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
        _metrics_sha_inc("apply", "build_failed")
        return {}
    if not info:
        from src.domains.runtime.engine.a2a_sha_authority import _metrics_sha_inc
        _metrics_sha_inc("apply", "no_info")
        return {}
    fields = {k: v for k, v in info.items() if k != "context"}
    # Issue #7017：把已解析的 base sha 回填给基线三元入口，得到可区分的 reason
    # （冲突 / #7005 未声明 / #6874 sha 不可解析）并与冲突标注一并落 payload/env。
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
        except Exception as exc:  # noqa: BLE001 - 标注失败降级，不阻断派发
            log.warning(f"A2A baseline: annotate failed seq={seq} "
                        f"agent={agent_name}: {exc}")
    # Issue #5514：目标 base sha 快照 + 基线推进失配标记 / 对齐清空。
    try:
        _apply_base_snapshot(payload, _persisted, fields, seq=seq,
                             agent_name=agent_name)
    except Exception as exc:  # noqa: BLE001 - 快照失败降级，不阻断派发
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
        # 把解析出的交付 sha 固定进任务 env，保证建树/交付环境用同一提交，
        # 消除「派发对齐后 head 又前进」的窗口（direct / worker 同源消费 _env_extra）。
        ext = evt.get("_env_extra")
        if not isinstance(ext, dict):
            ext = {}
        if fields.get("delivery_sha"):
            ext = evt.get("_env_extra")
            if not isinstance(ext, dict):
                ext = {}
            # Issue #5931：权威 delivery_sha 可用时必须覆盖事件阶段由 webhook payload
            # 推出的旧 head。旧实现用 setdefault，旧值已存在时永远不会被刷新，任务
            # env 停留在上一轮已归档的 head（QA 在旧树上复跑）。
            ext["GRAPE_REVIEW_HEAD_SHA"] = fields["delivery_sha"]
            from src.domains.runtime.engine.a2a_sha_authority import (
                DELIVERY_SHA_SOURCE_API)
            ext["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = (
                fields.get("delivery_sha_source") or DELIVERY_SHA_SOURCE_API)
            # Issue #6513：记录该 head 的解析时点，长排队后执行端可据此判断与实时
            # pulls head 的时序差（执行时还会按 live head 再同步一次）。
            if fields.get("delivery_sha_resolved_at"):
                ext["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] = fields["delivery_sha_resolved_at"]
            if fields.get("delivery_ref"):
                ext["GRAPE_REVIEW_HEAD_REF"] = fields["delivery_ref"]
                # Issue #6873：派发卡片显式携带 PR head ref；与 GRAPE_REVIEW_HEAD_REF
                # 同口径无条件覆盖，避免事件旧值在权威 delivery_ref 刷新后残留。
                ext["GRAPE_PR_HEAD_REF"] = fields["delivery_ref"]
            evt["_env_extra"] = ext
        # Issue #5514/#6609：目标 base sha 快照进任务 env，下游 non_ff/conflict 以它为准。
        # Issue #6609：unresolved 刷新命中时必须覆盖旧 env 值，不得沿用陈旧快照。
        if fields.get("target_base_sha"):
            ext["GRAPE_TARGET_BASE_SHA"] = fields["target_base_sha"]
            if fields.get("target_base_ref"):
                ext["GRAPE_TARGET_BASE_REF"] = fields["target_base_ref"]
            evt["_env_extra"] = ext
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime.event_store import merge_event_payload
            _merged = {"context": new_context, **fields}
            # Issue #5981（验收第 4 条）：入队侧落锚点观测，供与执行时 live head 比对。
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
                except Exception as _obs_e:  # noqa: BLE001 - 观测失败不阻断派发
                    log.warning(f"A2A sha authority: enqueue anchor obs failed "
                                f"seq={seq}: {_obs_e}")
            merge_event_payload(int(seq), _merged)
        except Exception as exc:  # noqa: BLE001 - 事件详情回显落库失败不阻断派发
            log.warning(f"A2A sha authority: merge payload failed seq={seq}: {exc}")
    log.info(f"A2A sha authority: seq={seq} agent={agent_name} "
             f"context_sha={fields.get('context_sha') or '-'} "
             f"delivery_sha={fields.get('delivery_sha') or '-'} "
             f"target_base_sha={fields.get('target_base_sha') or '-'} "
             f"base_sha_mismatch={bool(fields.get('base_sha_mismatch'))} "
             f"context_preserved=True")
    return fields


def _read_event_status(seq: int) -> str:
    """回读事件真实状态（Issue #6048 复审 R2/R3）。

    events 属于 runtime 域：必须用 runtime 域访问器（event_store.db / db_lock），
    不能用进程本域的 session_manager.db——三库/own-DSN 拓扑会读错库，异常被吞后
    回执退化为 skipped，与「入队失败如实回执 failed」的目标相反。
    读取失败返回空串（交由调用方按 skipped 保守处理，不影响既有语义）。
    """
    try:
        from src.domains.runtime.event_store import db as _es_db
        from src.domains.runtime.db_read import runtime_read
        with runtime_read(_es_db) as _c:
            _c.execute("SELECT status FROM events WHERE seq=?", (seq,))
            _r = _c.fetchone()
        return str(_r[0] or "") if _r else ""
    except Exception as _e:  # noqa: BLE001 - 回读失败不阻断回执
        log.warning(f"A2A: read event status failed seq={seq}: {_e}")
        return ""


def _dispatch_result_after_empty_task(seq: int, agent_name: str,
                                      skipped_reason: str = "already_taken_over") -> dict:
    """入队/建任务返回空串后的回执：回读事件终态区分 failed / skipped。

    ``_enqueue_pipeline_task`` / ``_create_direct_task`` 对「接管跳过」与
    「创建/入队失败」都返回空串，且失败已由内部 fail-closed 写事件 failed。
    回执必须与事件库真实状态一致：failed → failed，其它 → skipped。
    """
    if _read_event_status(seq) == "failed":
        return {"status": "failed", "seq": seq, "agent": agent_name,
                "error": "agent task create/enqueue failed (see event failure_info)"}
    return {"status": "skipped", "seq": seq, "agent": agent_name,
            "reason": skipped_reason}


def _enforce_dispatch_pre_gates(repo_key: str, seq: int, agent_name: str,
                                evt_payload: dict, issue_number,
                                *, force: bool, manual_replay: bool,
                                ref_seq: int = 0) -> dict | None:
    """派发前双闸（Issue #7290）：基线快照 fail-closed + 同 Issue coding 原子租约。

    返回阻断响应（``failed`` / ``skipped``），``None`` 表示放行。闸门必须在建会话
    前收口，结果落显式失败/跳过事件，不得被后续兜底吞成 ``status=ok``。``force`` /
    人工重派越过租约，保留人工覆盖能力。
    """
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
        except Exception as _bfe:  # noqa: BLE001 - 留痕失败不吞阻断结果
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
    except Exception as _lse:  # noqa: BLE001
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


def run_a2a_dispatch(repo_key: str, seq: int, agent_name: str, evt: dict,
                     skill_name: str = "", skill_id: int = 0, skill_path: str = "",
                     runtime_id: int = 0, backend: str = "", issue_number="",
                     repository: str = "", ref_seq: int = 0,
                     reissue: bool = False, force: bool = False,
                     guard_state: dict | None = None,
                     allow_queue=None, queue_requested: bool = False,
                     queue_explicit: bool = False, from_queue_drain: bool = False,
                     admit: bool = True) -> dict:
    """派发已创建的 A2A 事件（plugin 事件总线优先，legacy 派发兜底）。

    Issue #1667：从 webhook.a2a_endpoint 抽出，供正常 A2A 与排队 drain 复用。
    返回与 /api/a2a 兼容的响应字典。

    Issue #2508：投递前执行「事件终态 + 关联任务终态」双检，命中即静默跳过并写
    ``terminal_event_replay`` 审计；``reissue=True``（人工重派）或事件已带
    ``_reissue`` 标记时放行，保留人工恢复能力。

    Issue #2816 复审：终态载体短路由 ``POST /api/a2a`` 门禁执行，而排队事件
    随 drain 直接进入本函数投递，不再读标签/标记行。故在**本函数入口**复查同一
    guard，避免终态标记前入队的 coding 事件在终态后落地。``force=True``（人工
    处置/强制派发）与 ``reissue`` 手动重派同样放行。

    Issue #2816 复审（判断项）：入口 guard 已在 async 端点经 ``to_thread`` 计算过，
    同步调用方无需再次做阻塞 VCS 读。``guard_state`` 为「已预判结果」透传：
    ``None`` = 未预判（drain 等线程内自行判定），``{}`` = 已预判放行，非空 = 命中。

    Issue #2075：折叠承载 PR 已合入的 Issue 在任何投递入口都短路（排队补发/重放
    不经 webhook 门禁，此处复查同一标记），事件落 ``skipped`` 并留 skip 原因。
    """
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
                    except Exception as _ue:  # noqa: BLE001 - 留痕失败不阻断短路
                        log.warning(f"A2A #2075: mark skipped event failed seq={seq}: {_ue}")
                log.info(f"A2A #2075: folded-terminal skip dispatch issue=#{issue_number} "
                         f"agent={agent_name} carrier_pr={_fold_pr}")
                return fold_terminal_skip_result(_fold, agent_name, seq=seq)
        except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
            log.warning(f"A2A #2075: folded-terminal guard failed repo={repo_key} "
                        f"issue=#{issue_number}: {_fold_e}")
    # 组织下派默认跳过末尾 SRE/部署节点：不复制场景，只在派发入口短路。
    # 子 Issue 仍使用源场景（可见/可审计），到 SRE 时直接完成，部署由组织级负责。
    if str(agent_name or "") == "sre" and issue_number:
        _skip_sre = False
        try:
            from src.api.session_store import get_issue_skip_terminal_sre
            _skip_sre = get_issue_skip_terminal_sre(repo_key, issue_number)
        except Exception as _read_e:
            # 读标记失败时保持原有 SRE 派发语义，避免一次 DB 抖动把 SRE 静默吞掉。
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
                # 标记读取为真但收口失败：不能继续派发 SRE（会绕开组织级部署策略），
                # 把事件置 failed，让 parent 进入待人工处理而不是伪成功。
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
    # Issue #5129：PR 锚点事件在 endpoint 侧以 evt.issue_id='#pr_<n>' 落库；
    # 终态重放/内容维度也按同一锚点核对，避免 issue_number 为空时退化为无锚点。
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
    # 载体提示兜底：evt 顶层字段（非仅 payload）也参与显式载体判定，避免排队行
    # 缺 payload 时丢失 pr_number/carrier_pr 优先级。
    if isinstance(evt, dict):
        for _hint_key in ("carrier_pr", "pr_number"):
            if not _evt_payload.get(_hint_key) and evt.get(_hint_key):
                _evt_payload[_hint_key] = evt.get(_hint_key)
    if issue_number and not _manual_replay and not force:
        if guard_state is not None:
            # 调用方已（在 executor 中）完成判定：直接复用，避免事件循环内二次阻塞。
            _terminal = guard_state if isinstance(guard_state, dict) else {}
        else:
            try:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _terminal = guard_terminal_dispatch(
                    repo_key, issue_number, agent_name, _evt_payload,
                    exclude_seq=seq)
            except Exception as _te:
                # 判定数据源/依赖异常一律放行（与 guard 内部保守放行同口径）。
                log.warning(f"A2A #2816: terminal guard failed seq={seq}: {_te}")
                _terminal = {}
        if _terminal:
            _t_reason = _terminal.get("reason") or "needs_human_terminal"
            # 排队事件已被 drain 抢占为 running；短路后必须落终态，否则巡检会把
            # 这条永远不会执行的 running 事件当成停滞。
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
        # Issue #2508 review: the fingerprint alone is identical for every
        # handoff to the same node, so the gate also compares the request
        # content (context + pr_number) before blocking anything.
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
    # Issue #6227：派发前同源幂等闸（a2a_dispatch / events redispatch / webhook 三入口
    # 汇聚于本函数）。同一源事件已 running/completed 时只允许一个会话，命中即把当前
    # 事件置 skipped 并写 event_skipped(reason=duplicate_same_source)，不产生第二个会话。
    # 原子性由 fingerprint 台账 UNIQUE(repo_key, fingerprint) 跨进程占位承担（claim 即
    # 绑定 running），force / reissue（人工强制/重派）保持越过语义。
    if int(seq or 0) > 0 and not _manual_replay and not force:
        # Issue #7406：目标场景参与同源键，同源扇往不同场景的交棒各自派发。
        # payload 显式场景优先，缺失时回落 Issue 当前场景（跨场景交棒 payload 已带
        # target_scene_id，无需再读库）。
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
            except Exception as _sce:  # noqa: BLE001 - 场景回落失败按旧格式放行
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
        # 请求级三态：显式 false 优先于 env=1；未传保持 None 交给 env（claimer 闸门）。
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
    # Issue #5108：派发瞬间按最新 PR head 对齐 context 基准 sha，并把双 sha 落库回显。
    apply_a2a_sha_authority(repo_key, seq, agent_name, evt, _evt_payload)
    # Issue #7290：派发前双闸——目标基线不可解析即 fail-closed 阻断；同 Issue 已有
    # coding 派发在跑则让位。两者都在建会话前收口并落显式失败/跳过事件。
    _gate_block = _enforce_dispatch_pre_gates(
        repo_key, seq, agent_name, _evt_payload, issue_number,
        force=bool(force), manual_replay=bool(_manual_replay), ref_seq=ref_seq)
    if _gate_block is not None:
        return _gate_block
    # Issue #6675：QA 复审派发前按「实际已审 head」去重——比较本次锚点
    # （apply 后解析的 delivery_sha）与已完成 QA 事件回写的 reviewed_head_sha。
    # 锚点已被覆盖（等值或祖先）→ 折叠为 no-op，不新派任务、不追加 PR 审查评论。
    # force / 人工重派保持越过语义。
    if (int(seq or 0) > 0 and not _manual_replay and not force
            and str(agent_name or "").strip().lower() == "qa"):
        _rd_pr = str(_evt_payload.get("pr_number") or "").strip().lstrip("#")
        # 只认 apply 后解析的 delivery_sha：解析失败时不拿队列里的旧锚点判覆盖，
        # 避免「当前 head 已继续前移」被过期锚点误折叠。
        _rd_anchor = str(_evt_payload.get("delivery_sha") or "").strip()
        if _rd_pr and _rd_anchor:
            try:
                from src.domains.runtime.engine.qa_review_dispatch_guard import (
                    REASON_DEDUP_BY_REVIEWED_HEAD, evaluate_reviewed_head_dedupe,
                )
                from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                    event_round as _qa_event_round,
                )
                _rd_round = _qa_event_round(
                    _evt_payload, str(_evt_payload.get("idempotency_key") or ""))
                from src.domains.runtime.engine.repogit import repo_base_dir
                _rd_repo_dir = repo_base_dir(repo_key) or ""
                _rd = evaluate_reviewed_head_dedupe(
                    repo_key, _rd_pr, _rd_anchor, exclude_seq=int(seq),
                    repo_dir=_rd_repo_dir, round_number=_rd_round)
            except Exception:  # noqa: BLE001 - 去重失败 fail-open 派发，但保留堆栈
                log.exception(f"A2A #6675: reviewed-head dedupe failed (fail-open) "
                              f"seq={seq} pr=#{_rd_pr}")
                _rd = {}
            if isinstance(_rd, dict) and _rd.get("fold"):
                _rd_head = str(_rd.get("reviewed_head_sha") or "")
                _rd_covered = int(_rd.get("covered_by_seq") or 0)
                # Issue #6859：锚点来源可为平台表（事件链缺失时补位）或事件侧 completed 记录。
                _rd_source = str(_rd.get("anchor_source") or "reviewed_event")
                try:
                    from src.domains.runtime.event_store import update_event_complete
                    update_event_complete(
                        int(seq), "cancelled", exit_code=0,
                        result=(f"{REASON_DEDUP_BY_REVIEWED_HEAD}: anchor={_rd_anchor[:12]} "
                                f"covered_by_seq={_rd_covered} "
                                f"reviewed_head={_rd_head[:12]} "
                                f"anchor_source={_rd_source}"))
                except Exception as _rd_ue:
                    log.warning(f"A2A #6675: mark folded event cancelled failed "
                                f"seq={seq}: {_rd_ue}")
                log.info(f"A2A #6675: reviewed-head dedupe folded seq={seq} "
                         f"pr=#{_rd_pr} anchor={_rd_anchor[:12]} "
                         f"reviewed_head={_rd_head[:12] or '-'} "
                         f"covered_by_seq={_rd_covered} source={_rd_source}")
                _rd_anchor_only = _rd_covered <= 0
                _rd_result = {
                    "status": "skipped", "seq": int(seq or 0), "agent": agent_name,
                    "skipped": REASON_DEDUP_BY_REVIEWED_HEAD,
                    "reason": f"{REASON_DEDUP_BY_REVIEWED_HEAD}:{_rd_covered}",
                    "dedup_by_reviewed_head": True,
                    "reviewed_head_sha": _rd_head,
                    "anchor_source": _rd_source,
                    "covered_by_seq": _rd_covered,
                    "reuse_event_seq": _rd_covered,
                    "reuse_conclusion": not _rd_anchor_only,
                    "handoff_result": "rejected",
                }
                if _rd_anchor_only:
                    _rd_result.update(
                        dedupe_kind="platform_anchor",
                        action="dedupe_by_platform_anchor",
                        message=("the PR head is already recorded in the review "
                                 f"anchor (source={_rd_source}); dispatch folded "
                                 "without a second review. No completed QA event "
                                 "conclusion is reused."))
                else:
                    _rd_result.update(
                        dedupe_kind="reviewed_event",
                        action="reuse_existing_qa_conclusion",
                        message=("the PR head was already reviewed by a completed "
                                 "qa event (reviewed_head_sha covers this anchor); "
                                 "dispatch folded without a second review"))
                return _rd_result
    # Issue #6407：出站派发准入。人工处置（force/reissue）不占窗口；排队补派
    # （admit=True）重新过准入，未获准入者原地回 queued 延后，不整批绕过窗口上限。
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
    # Issue #5418/#6586：目标引擎已确定不可达 → 直投与 queue=true 同口径原地转持久 queued。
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
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
        if is_plugin_mode() and get_execution_mode() != EXEC_MODE_DIRECT:
            import asyncio as _aio
            from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain
            from src.domains.mgmt.public import get_node_by_tag

            # Determine scene and node config — 用 Issue 级场景，不是仓库级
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
                    # Issue #5418/#6586：reader 侧（listener）据此把「引擎不可达」转为
                    # 持久排队；queue_explicit 区分「未声明」与显式 false。
                    "queue": bool(queue_requested),
                    "queue_explicit": bool(queue_explicit),
                    "evt": dict(evt, ref_seq=ref_seq),
                },
            )

            # Register the dispatch listener (idempotent — only once)
            bus = get_event_bus()
            if not bus.has_listeners("agent/handoff"):
                bus.on_sync("agent/handoff", _on_handoff_dispatch)

            # Emit the handoff event (async, run in background thread for sync endpoint)
            try:
                loop = _aio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                _aio.ensure_future(bus.emit(handoff_event))
            elif db_lock_held():
                # Issue #5434 入口持锁守卫：调用方仍持 db_lock 时绝不在本线程内联
                # 派发（会长时间占锁/跨线程回取同一把锁）。卸载到独立线程，锁释放后
                # 再由 listener 完成入队与 stage 推进（与既有 async 语义一致）。
                log.warning(f"A2A plugin: caller holds db_lock, defer handoff emit "
                            f"agent={agent_name} seq={seq} (Issue #5434)")
                _emit_handoff_deferred(bus, handoff_event, seq)
                return {"status": "ok", "seq": seq, "agent": agent_name,
                        "mode": "event-driven", "async": True, "deferred": "db_lock_held"}
            else:
                _run_handoff_emit_bounded(bus, handoff_event)

            log.info(f"A2A (plugin): agent/handoff emitted for {agent_name}, seq={seq}, mode={mode}")
            # async=True：仅表示 handoff 事件已发出，dispatch_node 结果稍后由 listener
            # 决定。自动推进调用方据此推迟 stage 写入（Issue #2118 复审），避免
            # listener 后置 failed 时 stage 已指向从未运行的下游。
            return {"status": "ok", "seq": seq, "agent": agent_name,
                    "mode": "event-driven", "async": True}
    except A2ADispatchTimeout:
        # Issue #5434：超时是「未确认派发」，交给调用方回滚为 queued；不得
        # 落入 legacy 兜底再派一次（会造成同事件双派发）。
        raise
    except Exception as e:
        log.warning(f"A2A plugin event-driven path failed: {e}, falling back to legacy dispatch")

    # Legacy dispatch (also serves as fallback for plugin mode)
    from src.domains.runtime.engine.engine_select import pick_engine, engine_name, get_scene_pool_engine_ids
    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    # A2A 交办的场景来自 issue_state（智能推荐完成或用户手动选择已持久化）
    _a2a_scene, _a2a_scene_uid = "default", 0
    _a2a_scene_resolved = False
    if issue_number:
        try:
            from src.api.session_store import get_issue_scene
            _a2a_scene_raw, _a2a_scene_uid = get_issue_scene(repo_key, f"#{issue_number}")
            # A2A scene gate：按“解析出的场景”判定，不区分人工绑定与仓库默认
            # 场景回退（get_issue_scene 会回退 managed_repos.dev_scene）。真正要
            # 拦的是“这个场景在本仓库没有副本”，只要解析命中且仓内不存在就拦；
            # 解析为空（→ 'default' 由调用方兜底）的任务保持既有广播语义。
            _a2a_scene_resolved = bool(str(_a2a_scene_raw or "").strip())
            _a2a_scene = _a2a_scene_raw or "default"
        except Exception as _se653:
            # Issue #653：场景解析失败曾是静默回退「default」的旁路（节点查不到 → 全局池），必须留痕
            log.warning(f"A2A: get_issue_scene failed for repo={repo_key} "
                        f"issue=#{issue_number}: {_se653}")
    # Issue #5999：legacy 兜底路径解析场景节点 Soul。soul-only 节点不得把 agent_type
    # 当作技能名继续物化（否则会触发官方技能回退），skill 保持空串。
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
    # Issue #2791（评审 P1）：legacy 兜底路径（非 plugin / plugin 事件驱动异常回退）
    # 同样「定向优先」——命中即锁定 `engine_config.runtime_id`，不跑 pick_engine、
    # 也不过场景池门（场景池全灭也不否定派发）；未命中才落到既有池选择。
    # 解析实现单点在 engine_select.resolve_directive_engine，本处不复制判定。
    _directive = None
    try:
        from src.domains.runtime.engine.engine_select import resolve_directive_engine
        _directive = resolve_directive_engine(
            (evt.get("payload") or {}).get("engine_config"), repo_key, agent_name)
    except Exception as _dir_e:
        log.warning(f"A2A: resolve engine_config directive failed: {_dir_e}")
        _directive = None
    # Issue #3790 复审 R1'：场景池门禁在 pick_engine 之前单点解析一次——direct / remote /
    # None 早退三条分支同样需要 `pool_engine_source`（scene_missing），否则未登记场景
    # 在这些链路上仍无法区分「场景未注册」与「引擎离线」。定向派发不读场景池，跳过门禁。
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
                # Issue #5978：门禁的非空场景池 = 显式圈定的实例集合
                _a2a_pool_exp = int(_gp_a2a.get("pool_explicit", 0) or 0)
            elif _gf_a2a:
                _a2a_gate_fail = _gf_a2a
        except Exception as _gate_e:
            log.warning(f"A2A: scene pool gate failed (fail-open): {_gate_e}")
        # Issue #3790 复审 Optional：A2A evt 无 scene_id 键，事件 payload 回填必须显式
        # 用已解析的 Issue 场景，避免事件中心缺 scene_id 维度。
        try:
            from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
            if _a2a_pool_src == POOL_SOURCE_SCENE_MISSING:
                from src.domains.runtime.pipeline.event_pipeline import _land_scene_missing_payload
                _land_scene_missing_payload(seq, repo_key, _a2a_scene, agent_name)
        except Exception as _land_e:
            log.warning(f"A2A: land scene_missing payload failed seq={seq}: {_land_e}")
    # A2A scene gate (hardening, off by default)：issue 显式绑定、但场景在本仓库未登记
    # （scene_missing）时，不再回到广播兜底——那样会被任意空闲引擎领走并用错技能。
    # 环境变量 GRAPE_DISPATCH_SCENE_STRICT=1 打开；存量脏 issue 清理完成后再开，
    # 避免上线瞬间一批历史单集体 failed。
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
            # No `skipped` key here: the response contract states that every
            # skipped response carries ok/reason/detail, and this is a hard
            # failure (status=failed + error_code), not a soft skip.
            return {"status": "failed", "seq": seq, "agent": agent_name,
                    "error": _strict_reason,
                    "error_code": A2A_TARGET_SCENE_NOT_IN_REPO}
    if _directive and _directive.get("hit"):
        engine_id = _directive["runtime_id"]
        log.info(f"A2A (directed): engine_config.runtime_id={engine_id} "
                 f"({_directive.get('engine_name') or '-'}) locked, "
                 f"pick_engine/scene pool skipped, seq={seq}")
    else:
        engine_id = pick_engine(repo_key, agent_name, fallback_runtime_id=runtime_id or 0,
                                scene_id=_a2a_scene, user_id=_a2a_scene_uid)
    # Issue #5098：瞬时不可达解算必须先于 `if engine_id is None` 早退——否则 legacy
    # （非 plugin）模式下 pick_engine=None 先判死，后续池回填块不可达。绑定引擎全不可达
    # 但仅有瞬时原因时取原始绑定首 id 占位继续入队重试；永久错误仍走下方 #259 立即失败。
    # 降级点只在 helper 内（engine_select.resolve_transient_dispatch_retry_5098 已吞并
    # 异常并落 WARNING 返回原值），入口不再包一层不可达的 try/except 与重复日志。
    from src.domains.runtime.pipeline.event_pipeline import (
        _resolve_transient_dispatch_retry_5098 as _resolve_retry_5098)
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM_5098
    engine_id, _a2a_pool_eids = _resolve_retry_5098(
        engine_id, _a2a_pool_eids, _a2a_scene or "", agent_name,
        repo_key, _a2a_scene_uid, _a2a_pool_src == _PSM_5098)
    if engine_id is None:
        log.info(f"A2A: no available engine for repo={repo_key} agent={agent_name}, seq={seq}, skip")
        # Issue #5418/#6586：无可用引擎 → 直投与 queue=true 同口径持久排队，等待恢复续投。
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
        # Issue #418：早退统一走 _fail_event，回写 result/exit_code/completed_at
        # （原裸 update_event_status 落库无诊断字段，排障需倒查日志）
        _fail_reason = (f"A2A 派发失败：无可用引擎（pick_engine=None，agent={agent_name}，"
                        f"repo={repository}）")
        # Issue #3790 复审 R1'：None 早退也要带原因码（场景未注册 vs 引擎离线）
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
        except Exception:
            pass
        # a2a-input-validation-fix：派发失败必须如实告知调用方（原先返回 status=ok seq=0，
        # agent 误以为交办成功直接结束任务 → 死机）。失败语义走 failed + error 字段。
        return {"status": "failed", "seq": int(seq or 0), "agent": agent_name, "error": f"no available engine for agent '{agent_name}' (repo={repository}): 目标引擎不可用，任务未派发，请按失败降级流程处理"}
    # Plugin 模式 + engine_id=0：非 direct 模式均走广播（queue_remote + auto）；仅 direct 走本机 direct
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _is_plugin
    from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
    if engine_id == 0 and _is_plugin() and get_execution_mode() != EXEC_MODE_DIRECT:
        from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task
        _be = backend or "opencode"
        # [#1208 A2A selector 修复 2026-11-12] 兜底广播分支三分叉 gate（同 run_pipeline 口径）
        # Issue #3790：门禁在 pick_engine 之前已单点解析（复用其结果），避免「先单独取池、
        # 再 gate 二次解析」导致来源被丢弃 + 告警重复计数一次。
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
            # 门禁异常 fail-open：回落既有池解析（无来源标记），广播语义不变
            _pool_eids = get_scene_pool_engine_ids(
                _a2a_scene, agent_name, repo_key=repo_key, user_id=_a2a_scene_uid)
            # Issue #5978：回落解析出的非空池同样是场景显式绑定
            try:
                from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_a2a
                _pool_exp_a2a = _rpe_a2a(_pool_eids, "", scene_id=_a2a_scene)
            except Exception as _rpe_exc:
                # QA CS3-02 整改（2026-12-05）：静默回填 pool_explicit=0 会让显式集合
                # 语义静默降级为广播，且无服务端痕迹可查——落 WARNING + 堆栈。
                log.warning(f"resolve_pool_explicit fallback failed, defaulting "
                            f"pool_explicit=0 (broadcast semantics): {_rpe_exc}",
                            exc_info=True)
                _pool_exp_a2a = 0
        # Issue #5098：瞬时不可达解算已在上方 `if engine_id is None` 早退之前完成
        # （含池回填 + 引擎占位），此处不再重复解析。
        if _pool_eids is None:
            # Issue #5418/#6586：场景绑定引擎全离线 → 直投与 queue=true 同口径持久排队。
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
            # Issue #259 方案A：场景派发失败 → 不入队，事件置 failed 并明确提示
            # Issue #541：报错区分「场景仓内不存在 / 未绑定引擎 / 引擎全部离线」
            log.warning(f"A2A: scene={_a2a_scene} agent={agent_name} engines all offline, skip (Issue #259)")
            # 引擎绑定真实性同步：改走统一 helper，人话原因落 events.result/agent_tasks.errors
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_scene_all_offline
                _fail_scene_all_offline(seq, _a2a_scene, agent_name, "A2A", repo_key=repo_key or "")
            except Exception:
                # Issue #418：helper 异常兜底同样走 _fail_event（原裸 update_event_status）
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
            # 混合版本滚动升级：a2a_dispatch 已带 pool_selector，但进程内 event_pipeline
            # 仍是旧签名。selector 为空时降级为普通入队；非空 selector 不能丢语义，继续抛。
            if "pool_selector" not in str(_te) or _pool_sel_a2a:
                raise
            # Issue #5978 复审 Optional：旧签名同样不认识 pool_explicit/scene_id，
            # 本降级分支只能传池 → 标记按 0（广播）落库，即滚动升级窗口内场景绑定的
            # 显式集合在关闭广播的引擎上会退化为不可认领。这是既有降级口径（不伪造
            # 参数、不吞 TypeError），仅在此显式记录，恢复条件 = 进程内模块升到新签名。
            log.warning(
                "A2A: enqueue module does not accept pool_selector; "
                "fallback without selector and pool_explicit marker "
                "(mixed-version process)")
            _bcast_task_id = _enqueue_pipeline_task(
                *_enq_args,
                pool_engine_ids=_pool_eids, user_id=_a2a_scene_uid,
            )
        # Issue #3201：接管守门命中时入队返回空串 → 按 skipped 返回，不得误报 ok。
        # Issue #6048 复审 R3：入队失败同样返回空串（事件置 failed），必须回读终态区分。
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
    # backend 取已注册引擎的类型名（不沿用字面默认，engine-selection-design.md v2）
    _be = engine_name(engine_id) or backend
    # engine_id=0：auto/direct 兜底 → 自动选本机在线引擎
    if not engine_id:
        try:
            from src.domains.runtime import public as _rt_eng
            _erow = _rt_eng.first_online_runtime()
            if _erow:
                engine_id = _erow[0]
                _be = _erow[1] or _be
                log.info(f"A2A: auto-selected local engine id={engine_id} name={_be}, seq={seq}")
            else:
                log.info(f"A2A: engine_id=0 no online engine for {agent_name}, seq={seq}, skip")
                # Issue #5418/#6586：无在线本机引擎 → 直投与 queue=true 同口径持久排队。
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
                # Issue #418：auto-select 空集早退统一走 _fail_event（完整诊断回写）
                try:
                    from src.domains.runtime.pipeline.event_pipeline import (
                        _fail_event, _local_engine_hidden_5294)
                    _msg_a2a = (f"A2A 派发失败：无可用引擎（auto-select 空集，"
                                f"无在线本机引擎，agent={agent_name}）")
                    # Issue #5294：开关态下「无在线本机引擎」是开关生效的结果，不是机器
                    # 掉线——文案必须点明，否则用户会继续去配本机引擎（同一个空池）。
                    if _local_engine_hidden_5294():
                        _msg_a2a += ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                     "本机直连引擎不参与派发，请改配 worker 引擎")
                    _fail_event(seq, _msg_a2a, diag=_dispatch_fail_diag(
                        "a2a_no_local_engine", agent_name=agent_name,
                        phase="dispatch", ref_seq=ref_seq, retryable=True,
                        suggested_action=(
                            "启动本机直连引擎或改配 worker 引擎后，使用同一 payload 重试")))
                except Exception:
                    pass
                return {"status": "failed", "seq": int(seq or 0), "agent": agent_name}
        except Exception as _ae:
            log.warning(f"A2A: auto-select engine failed: {_ae}")
            # Issue #5418/#6586：引擎可达性探测异常按不可达排队（直投与 queue=true 同口径）。
            if _requeue_on_engine_unreachable(queue_requested, queue_explicit, from_queue_drain):
                _q_resp = requeue_a2a_on_engine_unreachable(
                    repo_key, seq, agent_name, evt, issue_number,
                    f"引擎可达性探测异常（auto-select: {str(_ae)[:150]}）",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path)
                if _q_resp:
                    return _q_resp
            # Issue #418：auto-select 异常早退统一走 _fail_event（完整诊断回写）
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(seq, f"A2A 派发失败：无可用引擎（auto-select 异常: {str(_ae)[:150]}）",
                            diag=_dispatch_fail_diag(
                                "a2a_engine_select_error", agent_name=agent_name,
                                phase="exception", ref_seq=ref_seq, retryable=True,
                                suggested_action=(
                                    "检查本机引擎注册与可达性后使用同一 payload 重试")))
            except Exception:
                pass
            return {"status": "failed", "seq": int(seq or 0), "agent": agent_name}
    kind = runtime_execution_kind(engine_id)
    if kind == EXEC_MODE_DIRECT:
        from src.domains.runtime.pipeline.event_pipeline import _create_direct_task
        from src.domains.runtime.engine.direct_executor import start_direct_agent, _execute_agent
        _issue_id = _issue_ref
        evt["_skill_id"] = skill_id
        # Issue #3790 复审 R1'：direct 分支不走 _enqueue_pipeline_task，来源需显式落任务行
        # （定向派发以 directed 收口，定向不读场景池）。
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_DIRECTED
        _direct_src = (POOL_SOURCE_DIRECTED
                       if (_directive and _directive.get("hit"))
                       else _a2a_pool_src)
        _a2a_task_id = _create_direct_task(repo_key, seq, agent_name, _be,
                            _a2a_effective_skill, skill_path or "",
                            engine_id, evt, _issue_id, skill_id=skill_id,
                            pool_engine_source=_direct_src,
                            pool_engine_ids=_a2a_pool_eids)
        # Issue #3201：守门命中时 _create_direct_task 返回空串——不得继续 start_direct_agent
        # （task_id="" 会让 _execute_agent_inner 无 task 行照常 build prompt / 跑 agent，
        # 与本地接管双写 worktree），按 skipped 如实返回，交给 drain 视作「已跳过」而非失败。
        if not _a2a_task_id:
            # Issue #6048：_create_direct_task 创建失败已走 fail-closed 收口（事件 failed），
            # 不能与「接管跳过」混为一谈返回 skipped——回执必须与事件库真实状态一致。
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
        # Issue #3201：接管守门命中时入队返回空串 → 按 skipped 返回；drain 视 skipped 为
        # 已跳过（seq 非空、非 failed），不会误走 _fail_event 把事件改成 failed。
        # Issue #6048 复审 R3：入队失败同样返回空串（事件置 failed），必须回读终态区分。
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


# ===== Issue #4345：A2A 派发基址候选解析 / 派发结果分类（单一来源）=====
#
# 人工「重派」与 takeover finish 共用同一套候选解析语义：
#   显式 task_a2a_api_url > 网关 /a2a 前缀 > RUNTIME_SERVER_URL 回退。
# 前两者可信任、不探测；回退命中时先 ``/api/health`` + ``POST /api/a2a`` 双重
# 校验，失败则在同机候选集内重选，仍无可用候选返回 ``verified=False`` —— 调用方
# 必须短路，不得再把请求 POST 到未验证基址（Issue #3910/#4345 共同根因）。
#
# 底层探测原语仍留在 ``takeover``（唯一实现，已被既有回归用例覆盖）；本模块只做
# 「编排 + 结果分类」，通过模块属性动态取用，避免第二份探活实现再次漂移。

class A2ADispatchError(Exception):
    """A2A 派发失败：携带可映射到本端 HTTP 回执的结构化字段。"""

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
        """HTTP 回执 detail：candidate_base_url/source/upstream_status/reason 必带。"""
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
    """上游有响应但状态码非 2xx（4xx/5xx/3xx）。"""

    kind = "upstream"


class A2ATransportError(A2ADispatchError):
    """连接/超时/DNS 等传输层异常（无上游状态码）。"""

    kind = "transport"


class A2AUnavailable(A2ADispatchError):
    """候选基址不可用或无法解析（未发出派发请求）。"""

    kind = "unavailable"


def _takeover():
    """动态取 takeover 模块，保证既有 monkeypatch（tests 直接改模块属性）生效。"""
    from src.domains.runtime.engine import takeover
    return takeover


def _norm(base: str) -> str:
    return (base or "").strip().rstrip("/")


def resolve_a2a_dispatch_target(runtime_id: int = 0,
                                exclude: set[str] | None = None) -> dict:
    """解析 A2A 派发目标（候选探测 + 可达性校验）。

    返回 ``{"base", "source", "verified", "candidates", "candidate_base_url", "reason"}``：
    - ``verified=True``：基址来自可信任来源，或 health + ``POST /api/a2a`` 双重校验通过；
    - ``verified=False``：回退基址探测失败且无其它可用候选 —— 调用方必须短路，
      禁止把业务请求 POST 到该基址（否则上游 4xx 会被误包装成本端 5xx）。
    """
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
    except Exception as e:  # noqa: BLE001 — 解析失败不得阻断调用方兜底
        log.debug(f"a2a_dispatch: resolve dispatch target skipped: {e}")
        reason = f"resolve failed: {e}"
    fallback = tk._a2a_internal_base(int(runtime_id or 0), exclude=set(excluded))
    return {"base": fallback, "source": source or "", "verified": False,
            "candidates": candidates, "candidate_base_url": base or fallback,
            "reason": reason or "resolve failed"}


def dispatch_a2a(base_url: str, body: dict, headers: dict | None = None,
                 timeout: float = 30.0) -> dict:
    """向 A2A 端点 POST 一个派发请求，并把失败分类为上游/传输两类异常。

    上游有状态码时抛 ``A2AUpstreamError``（``upstream_status`` 可逐档透传）；
    连接/超时等无状态码异常抛 ``A2ATransportError``。成功返回解析后的 JSON dict。
    """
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
    """派发异常 → 本端 HTTP 状态码。

    上游 4xx（含基址不可用）→ 422（重派通道不可用，前端可提示指定 --base-url）；
    上游 5xx / 传输异常 → 502（本端 5xx，原因标注传输层）。
    入口幂等/接管/自循环闸的 409 不在本函数处理（由路由自身维护）。
    """
    if isinstance(exc, A2AUpstreamError) and 400 <= exc.upstream_status < 500:
        return 422
    if isinstance(exc, A2AUnavailable):
        return 422
    return 502


# ===== Issue #2251: 组织下派终态 → 幂等触发 org_aggregate =====
# 实现已下沉 runtime 域（a2a_aggregate），这里保留兼容入口；域间调用请走
# ``src.domains.runtime.public.trigger_org_aggregate`` 契约口。
def trigger_org_aggregate(dispatch: dict, targets: list[dict] | None,
                          terminal_status: str) -> dict:
    from src.domains.runtime.a2a_aggregate import (
        trigger_org_aggregate as _impl,
    )

    return _impl(dispatch, targets, terminal_status)


# ===== Issue #6024: clarify 续跑派发（复用 A2A 同一派发入口） =====
# clarify 只写会话 + 发评论 + 置 processing 而不派发时，awaiting-input 多轮链路会
# 长期卡在 processing（#846 实证）。这里把「建 a2a_event + 走 run_a2a_dispatch」
# 收敛为一个可复用的续跑入口：与 POST /api/a2a、排队 drain 共用同一派发实现与
# 同一派发门禁（append_guarded_a2a_event），避免出现第二套派发语义。
_CLARIFY_RESUMABLE_STATUSES = ("awaiting_input", "pending_review", "processing")


def _clarify_task_id_for_event(event_seq: int) -> str:
    """反查 event_seq 关联的最新 agent_tasks.id（无则空串）。

    Issue #6024 QA：clarify 路由由 mgmt 进程服务，三库模式下 mgmt 主库没有 runtime
    域的 ``agent_tasks``（见 ``issues_center._DomainDbProxy`` 说明），直读会静默返回
    空。改用 runtime 域 owner 连接（``db_pair("runtime")``）：三库走 runtime DSN，
    单库/本域进程回落进程主库，避免 task_id 静默丢失。
    """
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
    except Exception as e:  # noqa: BLE001 - 任务反查失败不掩盖派发结果
        log.warning(f"clarify continuation: task lookup failed seq={event_seq}: {e}")
        return ""


def _resolve_continuation_target(repo_key: str, issue_number, context: str) -> dict:
    """解析续跑目标（当前阶段节点 + 场景 + 技能）——与 A2A 调用方携带的信息同源。"""
    from src.domains.mgmt.public import get_node_by_tag
    from src.api.session_store import get_issue_scene, get_issue_stage

    _sentinels = ("", "pending_review", "done", "cancelled", "failed",
                  "awaiting_input", "resume", "bot_takeover", "issue_closed")
    st = get_issue_stage(repo_key, f"#{issue_number}") or {}
    target = str(st.get("owner_agent") or st.get("stage") or "").strip()
    if target in _sentinels:
        # 人工态 stage（awaiting_input 等）不是可派发节点：回退到最近真实 agent。
        target = ""
        try:
            from src.domains.runtime.event_store import get_events
            for _e in reversed(get_events(
                    repo_key, issue_id=f"#{issue_number}", limit=20) or []):
                _a = str(_e.get("agent_type") or "").strip()
                if _a and _a not in _sentinels:
                    target = _a
                    break
        except Exception as e:  # noqa: BLE001 - 回退失败保持兜底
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
    # Issue #6233：context 显式点名目标技能优先于当前阶段节点绑定。
    try:
        from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
        skill_name, skill_id, skill_path, skill_origin = apply_target_skill(
            {}, context, repo_key, skill_name, skill_id, skill_path, skill_origin)
    except Exception as e:  # noqa: BLE001 - 点名解析失败保持节点绑定兜底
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
        except Exception as e:  # noqa: BLE001 - 技能解析失败退回节点声明名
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
    """收敛 clarify 续跑各分支的返回字段，避免散落的重复 dict（QA Standards）。"""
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
    """把已落 running 的续跑事件收口为 failed 并释放阶段守卫。

    Issue #6024 QA Standards：``append_guarded_a2a_event`` 已落 running 且持有
    ``event_active_guard``；派发抛异常时若只改本地 result 而不落事件终态，
    事件会长期 running、守卫被占，后续同 Issue+agent 派发被 cross_channel_active
    拦住。``_fail_event`` 会经 ``update_event_complete`` 释放守卫；这里再按 seq
    精确释放一次，兜底终态写入失败的情况（只删本 seq 持有的行，不误删新守卫）。
    """
    if int(seq or 0) <= 0:
        return
    try:
        from src.domains.runtime.pipeline.event_pipeline import _fail_event
        _fail_event(int(seq), reason, diag=_dispatch_fail_diag(
            "a2a_continuation_failed", agent_name=agent, phase="dispatch",
            retryable=True,
            suggested_action="确认目标引擎可用后重新发起 clarify 续跑"))
    except Exception as e:  # noqa: BLE001 - 终态写入失败仍要继续释放守卫
        log.warning(f"clarify continuation: fail event seq={seq} failed: {e}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(int(seq), "failed")
        except Exception as _ue:  # noqa: BLE001
            log.warning(f"clarify continuation: update event failed seq={seq}: {_ue}")
    try:
        from src.domains.runtime.event_store import release_event_guard
        release_event_guard(repo_key, f"#{issue_number}", agent, int(seq))
    except Exception as e:  # noqa: BLE001
        log.warning(f"clarify continuation: release guard seq={seq} failed: {e}")


def dispatch_issue_continuation(repo_key: str, issue_number, *, context: str = "",
                                actor: str = "", source_seq: int = 0) -> dict:
    """clarify 续跑：建 ``a2a_event`` 并复用 ``run_a2a_dispatch`` 真正派发新任务。

    Issue #6024：与 POST /api/a2a 共用 ``append_guarded_a2a_event`` 门禁与
    ``run_a2a_dispatch`` 派发实现；返回可判定结果：

    - ``status="dispatched"``：已真正派发（``run_a2a_dispatch`` 返回 seq>0 且建了
      任务），``event_seq`` 为新建事件号（可继续反查 task）；
    - ``status="busy"``：同 Issue 同阶段已有活跃执行持有阶段守卫，本次未建事件、
      未入队，需在持有者终态后重试（不伪报 dispatched，避免答复丢失）；
    - ``status="skipped"``：Issue 非可续跑态（终态/active 等），未派发；
    - ``status="queued"``：出站限流命中，事件已原地转持久 queued（非失败），
      保留排队、到期由巡检续投，不改 failed；
    - ``status="failed"``：建事件或派发失败，``error`` 显式给出原因，事件已收口 failed。

    本路径固定 ``allow_queue=False``，但 ``run_a2a_dispatch`` 的准入限流仍会把事件
    原地转 queued（不占用队列开关）；无引擎/异常时 ``run_a2a_dispatch`` 已先
    ``_fail_event`` 并返回 ``failed + seq``，必须按 failed 返回，不能当作已派发。

    clarify 的时间窗去重传 ``window_seconds=0``：上一轮 completed 落在默认 120s
    窗口内时不再把秒回判为重复（#846 快答场景），但同阶段在跑的阶段守卫仍生效。
    """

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
            # QA Spec：#846 快答场景下上一轮 completed 可能仍在默认 120s 窗口内，
            # 时间窗去重不看 message context 会把新答复判成重复 → 关闭时间窗去重；
            # 同阶段在跑的阶段守卫（cross_channel_active）仍由 claim_stage_guard 生效。
            window_seconds=0)
    except Exception as e:  # noqa: BLE001 - 建事件异常显式归为失败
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
        # duplicate_key/active_dispatch/cross_channel_active/duplicate_fingerprint
        # 均未真正入队（本路径 allow_queue=False），不得伪报 queued/resumed；
        # 显式 busy 让调用方在持有者终态后重试，避免跨通道答复静默丢失。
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
    except Exception as e:  # noqa: BLE001 - 派发异常显式归为失败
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
        # Issue #6024 QA：run_a2a_dispatch 无引擎/异常时先 _fail_event 再返回
        # failed + seq；status=ok 也不等于已派发，必须 result.seq>0 才算真正派发，
        # 否则按 failed 返回，避免事件已 failed 却回 ok:true/resumed:true 的静默失败。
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
        # run_a2a_dispatch 的 skipped 分支已按原因把事件置终态
        # （cancelled/skipped/skipped_takeover）并释放守卫，这里不再二次改 failed。
        return _continuation_result(
            "skipped", event_seq=seq,
            task_id=_clarify_task_id_for_event(seq),
            target_agent=agent, scene_id=scene_id,
            reason=_reason, dispatch=result)
    if _status == "queued":
        # Issue #6407：限流命中时事件已原地转持久 queued（非失败），保留排队、
        # 不改 failed；到期由 reconcile 续投。
        return _continuation_result(
            "queued", event_seq=seq,
            task_id=_clarify_task_id_for_event(seq),
            target_agent=agent, scene_id=scene_id,
            reason=_reason, dispatch=result)
    # 派发失败：无论 run_a2a_dispatch 内部是否已收口，都确保事件 failed、守卫释放，
    # 防止异常路径留下长期 running 事件占用阶段守卫。
    _err = _dispatch_exc or _reason or "dispatch_failed"
    _fail_continuation_event(repo_key, num, agent, seq, _err)
    return _continuation_result(
        "failed", event_seq=seq,
        task_id=_clarify_task_id_for_event(seq),
        target_agent=agent, scene_id=scene_id,
        reason=_reason, error=_err, dispatch=result)



class A2ADispatchDeps:
    """a2a 业务派发依赖的显式容器（替代路由侧的依赖名快照注入）。

    路由层在调用前显式构造并传入；声明字段全部为必需，缺字段或未声明字段在构造边界报错。
    """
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
    # 依赖容器（非渐进式状态）：路由装配必须显式传入全部依赖，漏传在构造边界报错。
    __required__ = frozenset(__slots__)

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)


def _a2a_session_route(_runtime_db, repo_key, agent_name, runtime_id, _skill_origin,
                       skill_name, skill_id, skill_path):
    """同步查询 A2A session 路由绑定（持 db_lock 的短查询，避免 async 内直接持锁）。"""
    from src.kernel.session_manager import db_lock
    backend = ""
    with db_lock:
        c = _runtime_db().cursor()
        # payload 未指定 runtime_id 时，从 session 表查绑定的引擎
        if not runtime_id:
            c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        else:
            # payload 指定了 runtime_id：只查 skill/skill_id
            c.execute("SELECT 0, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        if row:
            # payload 指定了 runtime_id 时不覆盖；否则用 session 表的值
            if not runtime_id:
                runtime_id = row[0] or 0
            if row[0]:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            # payload 指定 runtime_id 时查该 runtime 的 backend 名
            if runtime_id and not backend:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            # Issue #6233：context 点名/显式目标技能优先，节点绑定仅在未点名时兜底。
            if not _skill_origin:
                skill_name = row[1] or ""
                skill_id = row[2] or 0
                if row[2]:
                    from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
                    _sk = get_skill_by_id(row[2])
                    if _sk:
                        skill_name = _sk.get("skill_name") or skill_name
                        skill_path = _sk.get("skill_path") or skill_name
    return runtime_id, backend, skill_name, skill_id, skill_path


def _a2a_sre_subscribed(_runtime_db, repo_key):
    """同步读取 SRE 订阅配置；无行返回 None。"""
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _runtime_db().cursor()
        c.execute(
            "SELECT subscribe_events FROM devops_agent_session WHERE repo_key=? AND agent_type='sre'",
            (repo_key,))
        row = c.fetchone()
    return (row[0] or "") if row else None


async def a2a_endpoint(request, body, user, deps: "A2ADispatchDeps"):
    """Agent-to-Agent 业务派发体：搬自路由层，路由层仅保留解析/鉴权/委托。

    ``deps`` 必须由调用方显式构造传入；模块不再持有全局默认工厂，避免依赖
    来源随导入顺序变化。
    """
    A2A_AGENT_NOT_IN_SCENE = deps.A2A_AGENT_NOT_IN_SCENE
    A2A_ALREADY_TAKEN_OVER = deps.A2A_ALREADY_TAKEN_OVER
    A2A_ISSUE_CLOSED = deps.A2A_ISSUE_CLOSED
    A2A_ISSUE_STATUS_DRIFT = deps.A2A_ISSUE_STATUS_DRIFT
    A2A_ISSUE_SYNC_ALREADY_HANDED_OFF = deps.A2A_ISSUE_SYNC_ALREADY_HANDED_OFF
    A2A_TARGET_LOOKUP_FAILED = deps.A2A_TARGET_LOOKUP_FAILED
    A2A_TARGET_NOT_MANAGED = deps.A2A_TARGET_NOT_MANAGED
    A2A_TASK_CANCELLED = deps.A2A_TASK_CANCELLED
    A2A_TASK_FAILED = deps.A2A_TASK_FAILED
    DISPATCHABLE_AGENTS = deps.DISPATCHABLE_AGENTS
    HANDOFF_RESULT_FAILED = deps.HANDOFF_RESULT_FAILED
    HANDOFF_RESULT_PENDING_REVIEW = deps.HANDOFF_RESULT_PENDING_REVIEW
    HANDOFF_RESULT_REJECTED = deps.HANDOFF_RESULT_REJECTED
    HTTPException = deps.HTTPException
    JSONResponse = deps.JSONResponse
    REASON_NOT_IN_SCENE = deps.REASON_NOT_IN_SCENE
    _A2A_REPLAYABLE_STATUSES = deps._A2A_REPLAYABLE_STATUSES
    _A2A_REPO_VERDICT_CODES = deps._A2A_REPO_VERDICT_CODES
    _A2A_SKIP_REASON_CODES = deps._A2A_SKIP_REASON_CODES
    _A2A_TERMINAL_STATUSES = deps._A2A_TERMINAL_STATUSES
    _CROSS_PIPELINE_HANDOFF_EXAMPLE = deps._CROSS_PIPELINE_HANDOFF_EXAMPLE
    _CROSS_PIPELINE_SKIP_CONTRACT = deps._CROSS_PIPELINE_SKIP_CONTRACT
    _DEPLOY_TARGET_AGENTS = deps._DEPLOY_TARGET_AGENTS
    _PIPELINE_HANDOFF_PATH = deps._PIPELINE_HANDOFF_PATH
    _REJECT_FORWARD_SKIP = deps._REJECT_FORWARD_SKIP
    _a2a_attach_compensation_notice = deps._a2a_attach_compensation_notice
    _a2a_close_skip_enum = deps._a2a_close_skip_enum
    _a2a_closed_issue_pending_review = deps._a2a_closed_issue_pending_review
    _a2a_compensation_intent = deps._a2a_compensation_intent
    _a2a_context_key = deps._a2a_context_key
    _a2a_event_store_failed_response = deps._a2a_event_store_failed_response
    _a2a_guard_skip_response = deps._a2a_guard_skip_response
    _a2a_http_error = deps._a2a_http_error
    _a2a_idempotent_hit_response = deps._a2a_idempotent_hit_response
    _a2a_issue_cancelled = deps._a2a_issue_cancelled
    _a2a_issue_has_merged_pr = deps._a2a_issue_has_merged_pr
    _a2a_issue_vcs_check = deps._a2a_issue_vcs_check
    _a2a_lifecycle_hint = deps._a2a_lifecycle_hint
    _a2a_manual_compensation = deps._a2a_manual_compensation
    _a2a_pr_number = deps._a2a_pr_number
    _a2a_qa_review_skip_response = deps._a2a_qa_review_skip_response
    _a2a_qa_verdict_skip_response = deps._a2a_qa_verdict_skip_response
    _a2a_register_repo = deps._a2a_register_repo
    _a2a_repo_fallback_check = deps._a2a_repo_fallback_check
    _a2a_resolve_replay_successor = deps._a2a_resolve_replay_successor
    _a2a_skip_binding_mismatch = deps._a2a_skip_binding_mismatch
    _a2a_skip_reason = deps._a2a_skip_reason
    _a2a_skip_response = deps._a2a_skip_response
    _a2a_source_event_seq = deps._a2a_source_event_seq
    _a2a_stamp_degraded = deps._a2a_stamp_degraded
    _a2a_supersede_old_event = deps._a2a_supersede_old_event
    _a2a_target_failure = deps._a2a_target_failure
    _a2a_target_repo_skip_response = deps._a2a_target_repo_skip_response
    _active_a2a_event_seqs = deps._active_a2a_event_seqs
    _advance_a2a_issue_stage = deps._advance_a2a_issue_stage
    _attach_skipped_nodes = deps._attach_skipped_nodes
    _augment_a2a_dispatch_response = deps._augment_a2a_dispatch_response
    _authorize_a2a = deps._authorize_a2a
    _build_handoff_endpoint_hint = deps._build_handoff_endpoint_hint
    _cancel_superseded_queued_a2a = deps._cancel_superseded_queued_a2a
    _collect_node_terminal_states = deps._collect_node_terminal_states
    _compute_skipped_nodes = deps._compute_skipped_nodes
    _copy_redispatch_markers = deps._copy_redispatch_markers
    _cross_pipeline_handoff = deps._cross_pipeline_handoff
    _duplicate_a2a_original_refs = deps._duplicate_a2a_original_refs
    _duplicate_a2a_skip_response = deps._duplicate_a2a_skip_response
    _enqueue_a2a_queued = deps._enqueue_a2a_queued
    _force_round_idempotency_key = deps._force_round_idempotency_key
    _handoff_result_of = deps._handoff_result_of
    _has_active_a2a_event = deps._has_active_a2a_event
    _is_deploy_class = deps._is_deploy_class
    _is_legal_forward_skip = deps._is_legal_forward_skip
    _is_valid_issue_number = deps._is_valid_issue_number
    _issue_exists_in_db = deps._issue_exists_in_db
    _issue_repo_mismatch = deps._issue_repo_mismatch
    _node_id = deps._node_id
    _notify_skipped_nodes = deps._notify_skipped_nodes
    _qa_verdict_dispatch_markers = deps._qa_verdict_dispatch_markers
    _queued_a2a_response = deps._queued_a2a_response
    _repo_key_to_repository = deps._repo_key_to_repository
    _resolve_a2a_current_stage = deps._resolve_a2a_current_stage
    _resolve_a2a_repo_scope = deps._resolve_a2a_repo_scope
    _resolve_cross_repo_issue_number = deps._resolve_cross_repo_issue_number
    _runtime_db = deps._runtime_db
    _scene_node_check = deps._scene_node_check
    is_jwt_or_api_key = deps.is_jwt_or_api_key
    json = deps.json
    log = deps.log
    native_issue_number = deps.native_issue_number
    os = deps.os
    qa_review_gate_markers = deps.qa_review_gate_markers
    resolve_actor_account = deps.resolve_actor_account
    run_a2a_dispatch = deps.run_a2a_dispatch
    from src.domains.mgmt.public import skill_dispatch_binding_error as _skill_binding_error_type
    _SkillBindingError = _skill_binding_error_type()
    agent_name = body.agent or ""
    payload = body.payload or {}
    # Issue #4429：请求级 workspace_strict（body 顶层优先，payload 兼容；非法值保持默认）。
    from src.domains.runtime.engine.repogit import (
        normalize_workspace_strict as _normalize_ws_strict,
    )
    _ws_strict = _normalize_ws_strict(
        getattr(body, "workspace_strict", "") or payload.get("workspace_strict", ""))
    if _ws_strict is not None:
        payload["workspace_strict"] = _ws_strict
    # Issue #2050：结构化 handoff 的源段 seq（body 顶层优先，payload 兼容）。
    try:
        _source_seq = int(body.source_event_seq or payload.get("source_event_seq")
                          or payload.get("source_seq") or 0)
    except (TypeError, ValueError):
        _source_seq = 0

    # Issue #5168（QA 二轮 Spec#3）：手工补发允许请求缺 issue_number，由源事件继承；
    # 其它派发仍强制必填。这里只做**意图判定**，源事件解析在鉴权之后。
    _, _comp_cb_text = _a2a_compensation_intent(payload, _source_seq)
    _is_manual_comp = bool(_comp_cb_text)

    if not agent_name:
        raise _a2a_http_error(400, reason_code="missing_agent", retryable=True,
                                 message="missing agent field")
    # Issue #6003：agent/repository 的存在性校验收敛到统一 helper，与后续
    # account/context 校验共用字段级错误信封（missing_required_fields）。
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
    # Issue #5129：锚点由 issue_number 硬性必填放宽为 issue_number / pr_number 至少其一。
    # PR 订阅场景（PR 未关联 Issue）以 pr_number 为锚点按 PR 维度建事件；两者都缺失时
    # 返回可读 4xx + 降级指引，不再裸报 missing issue_number。
    # Issue #5168：手工补发同样允许缺 issue_number（由源事件继承），已由下方宽松判定覆盖。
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

    # ── A2A 入口有效性校验（a2a-input-validation-fix）：内容错误必须同步 400 拒绝，
    # 不做"存在性检查"式的放通——否则 agent 拿到 ok 后直接结束任务，错误在异步派发
    # 内部爆发，任务死机（2026-10-14 实际事故）。
    # Issue #382/#395: repository 必须是字符串——str() 字符串化会让 dict 绕过格式校验，
    # 下游 repository.startswith 对 dict 抛 AttributeError → 500。
    if not isinstance(payload.get("repository"), str):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message="invalid repository: must be a string in 'owner/repo' format")
    repository_early = payload.get("repository") or ""
    issue_number_early = str(payload.get("issue_number") or "")
    # 1. agent 名必须在平台白名单内（agent 写错目标名时立刻暴露）
    if agent_name not in DISPATCHABLE_AGENTS:
        raise _a2a_http_error(400, reason_code="invalid_agent", retryable=True,
                                 message=f"invalid agent '{agent_name}': must be one of {', '.join(DISPATCHABLE_AGENTS)}")
    # 2. issue_number 形态校验（Issue #3055）：判据唯一来源 = kernel.issue_ident；
    #    纯数字（GitCode/GitHub）与平台字符串 ident（gitee IK*）同为合法形态，
    #    "纯数字"文案退役（原 isdigit 把自家 DB 的合法 ident 拦成 400）。
    #    Issue #5129：PR 锚点路径 issue_number 允许缺省，不在此校验。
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
    # 3. repository 必须是 owner/repo 二段格式
    if repository_early.count("/") != 1 or not all(p.strip() for p in repository_early.split("/")):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message=f"invalid repository '{repository_early[:100]}': must be full 'owner/repo' format, bare repo name is not accepted")

    repository = repository_early  # Issue #382/#395: 已校验为 str，直接复用，不再取原始对象
    # Issue #1668：不再用 repository（仓库属主）兜底 account；解析放到 repo_key/单号回填后。
    _a2a_account_declared = "account" in payload  # Issue #6003：校验区分「未声明」与「显式空串」
    account = str(payload.get("account", "") or "").strip()
    context = payload.get("context", "")
    issue_number = payload.get("issue_number", "")
    pr_number = _a2a_pr_number(payload)

    # repo_key 解析：带前缀按前缀；无前缀查 managed_repos 反查实际 provider
    # （Issue #544 审查修正② / #4091：与 GET /api/a2a/status 统一走 _resolve_a2a_repo_scope）
    # Issue #4091：解析单点同时给出 resolution_source / attempted_keys；未注册时
    # repo_key 为空——下方 _repo_unregistered 分支必须拿正向证据才能继续，
    # 在此之前对外的键只作可达性探测（probe_key），禁止用于派发。
    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    _a2a_resolution_source = _a2a_resolution.resolution_source
    repo_key = (_a2a_resolution.repo_key if _a2a_resolution.resolved
                else _a2a_resolution.probe_key)
    log.info(f"A2A: agent={agent_name}, repo={repository}, repo_key={repo_key}, "
             f"resolution_source={_a2a_resolution_source or 'none'}")

    # ── 鉴权前置（Issue #5168 QA 二轮 Standards#2）──
    # 源事件补发解析会按任意 seq 读取事件，必须先完成 JWT/托管仓库校验或
    # `_authorize_a2a` 仓库级鉴权，避免未授权调用方探测其它事件。
    _a2a_session_info = None
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            # Issue #3427：a2a 403 与 token 类错误解耦——此处失败与凭据无关，
            # 是 user_repos 未关联（未同步/未加入该仓库），文案指向关联动作。
            raise _a2a_http_error(
                403, reason_code="repo_not_bound", error_code="REPO_NOT_BOUND_TO_USER",
                retryable=False,
                message=("当前用户未关联该仓库（user_repos 无关联记录，与凭据无关）："
                         "请先在仓库列表同步/加入该仓库，或由托管人在仓库成员中添加后再发起 A2A"))
    else:
        # 会话 token（repo 作用域）或 仓库 bot token（兼容存量 worker）
        _a2a_session_info = _authorize_a2a(request, repo_key)

    # Issue #7037 D2：写仓 Agent 派发前校验托管凭据（vod/issue/qa 只读，不拦）。
    # 只拦用户/API Key 发起的派发；执行侧 bot/session 通道由流水线节点守卫兜底，
    # 不在这里二次拦截（避免内部编排链在同一判据上互相死锁）。
    # Issue #7037 BK-2：跨域判据只经 mgmt.public，不直连 mgmt 域内部模块
    # （三库拓扑下 runtime 直读 mgmt 内部实现会吃过期 VIEW 列）。
    from src.domains.mgmt.public import (
        is_write_repo_agent as _is_write_repo_agent,
        require_repo_credentials_complete as _require_repo_creds,
    )
    if user and _is_write_repo_agent(agent_name):
        # 复审 CS5-16：凭据豁免不复用 A2A 的 force（那个开关的语义是越过
        # downstream_running / duplicate_key / active_dispatch 三类派发门禁）。
        # 只认 payload 里显式的 allow_incomplete_credentials；今天没有任何调用方传它，
        # 等于 A2A 链路默认不豁免——想跳过守卫必须自己写明意图。
        _allow_incomplete = bool(payload.get("allow_incomplete_credentials"))
        _require_repo_creds(repo_key, f"向 {agent_name} 派发任务", user,
                           allow_incomplete_credentials=_allow_incomplete)

    # ── Issue #5168：手工补发（compensated_by=manual）上下文继承 ──
    # 仅补发分支解析源事件并回填；常规派发（无 manual 标记/source_event_seq）行为不变。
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

    # Issue #5168（QA 二轮 Spec#3）：补发允许缺省 issue_number 并由源事件继承。
    # Issue #5129 并集：PR 锚点路径 issue_number 允许缺省（早置校验已保证
    # issue/pr 至少其一），此处不做缺 issue 的 fail-closed，只做形态校验。
    issue_number_early = str(issue_number or "")
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))

    # ── Issue #755 方案A入口：跨仓单号回填 ──
    # 源仓单号在目标仓 issue 表不存在时，按 carried_context.target_issue_number /
    # DB 反查 source_issue_number 解析真实落地单号并回填 payload.issue_number；
    # 下游 evt / 事件 / 任务注入 ISSUE_NUMBER 全链路使用回填值（resolve_issue_id
    # 从 payload.issue_number 提取，回填后自然生效）。未命中不改写（行为不变）。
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

    # Issue #5129：PR 锚点只在缺 issue_number 时生效；值仅用于事件/anchor 维度，
    # 不写回 payload.issue_number（不伪造 Issue 号）。
    # 必须在 Issue #755 单号回填之后计算：回填会把 issue_number 换成目标仓真实单号，
    # 事件 issue_id / append_guarded_a2a_event 去重键 / 派发锚点须取回填后的值。
    _pr_anchor = f"pr_{pr_number}" if (pr_number and not issue_number) else ""
    _event_anchor = str(issue_number) if issue_number else _pr_anchor
    _event_anchor_ref = f"#{_event_anchor}" if _event_anchor else ""

    # Issue #1668：a2a_event 触发人账号解析（payload.account → 已认证调用方登录名 → Issue creator，空则告警）。
    # 禁止回退仓库属主：解析结果同步写入 payload.account / 事件 actor / 任务 ACCOUNT。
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

    # ── Issue #4887：装配能力派发前预检 ──
    # 没有装配层（端口未绑定）或运行进程缺关键模块时，旧实现走到 provider 构造才抛
    # PortNotBound / ModuleNotFoundError，被压成无归因的 500/「Unexpected server error」。
    # 这里在派发边界按同一自检口径拒绝，返回含端口名/模块名/修复提示的结构化失败，
    # 并落事件 failed 终态（failure_info 可直接归因）。
    try:
        from src.kernel.assembly_selfcheck import check_assembly, format_report
        _assembly_report = check_assembly(
            role=(os.environ.get("GRAPE_PROCESS_ROLE") or "event"),
            required_ports=("vcs_cards", "vcs_provider"),
            required_modules=("src.domains.runtime.pipeline_status",
                              "src.domains.runtime.vcs.platform_card"))
    except Exception as _asm_e:  # noqa: BLE001 - 自检自身异常不阻断正常请求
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
        except Exception as _asm_te:  # noqa: BLE001 - 留痕失败不改写结构化拒绝
            log.warning(f"A2A #4887: assembly failure trace write failed: {_asm_te}")
        return JSONResponse(status_code=503, content={
            "code": 503,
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

    # ── 仓库真实性校验（a2a-input-validation-fix 第4条，防假仓库）：
    # Issue #671 方案 B：注册表优先 + 平台可达性回退。
    # repo_key 在 managed_repos（本平台真实托管）→ 快路径放行；未命中 → 标记
    # _repo_unregistered，待鉴权通过后走 _a2a_repo_fallback_check
    # （可达性校验 + 幂等补录），保证同一 repo_key 与 git-repo 命令两链路判定一致。
    # Issue #4091：查表异常**不再 fail-open**（原 `except` 后保持 False 等价于
    # 「查不到也当已注册」——未注册键就此进入派发，必然上游 404 且被 defer 吞掉）。
    # 现在异常 → 按未注册处理并要求正向证据（探测 ok 才补录），错误码
    # A2A_MANAGED_LOOKUP_FAILED 落进事件终态供运维区分「读口故障」与「真的没注册」。
    # Issue #5193：受理事件证据只用于**读侧** status 认「handoff 已受理过」；写侧
    # handoff 仍必须做实时可达性探测——否则已下线/移除的仓库只要留有历史受理事件
    # 就会被继续受理新交办（blast radius）。证据新鲜度不设窗口，探测即实时判在/不在。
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

    # ── Issue #544 L2：幂等键（来源 task_id + 目标角色派生）──
    # 同仓同键的重复 A2A 请求直接返回已有事件（不创建新事件、不重复派发），
    # 供客户端在超时/失败后带键安全重试。键格式：1-128 位 [A-Za-z0-9_:.-]。
    # ⚠️ 审查修正①：键格式校验可前置（纯 400 不泄露数据），但幂等命中查询必须在
    # 鉴权（_authorize_a2a / 用户级托管校验）之后执行——否则未认证调用方可凭
    # 已有键探测并获取事件 seq/status/issue_id。命中查询见下方鉴权块之后。
    import re as _re_idem
    _idem_key = str(body.idempotency_key or payload.get("idempotency_key", "") or "").strip()
    if _idem_key and not _re_idem.fullmatch(r"[A-Za-z0-9_:.\-]{1,128}", _idem_key):
        raise _a2a_http_error(
            400, reason_code="invalid_idempotency_key", retryable=False,
            message=("invalid idempotency_key: 1-128 chars of [A-Za-z0-9_:.-] expected"
                     " (derive it from source task_id + target agent, e.g. 'task-42:qa')"))

    # Issue #2248：force/queue 解析前移到幂等键命中判定之前——否则终态旧事件会
    # 永久短路，force=true 无法让修复轮重派。ctx_key 仍按调用方原始键推导，
    # 保持 #1667 活跃/排队去重语义与派生重派键解耦。
    _force = bool(getattr(body, "force", False) or payload.get("force"))
    # Issue #6586：queue 可放 body 顶层或 payload.queue（顶层优先）；显式声明取值为
    # false 时保留 #5418 的即时失败语义，未声明则与 queue=true 同口径转持久排队。
    # 顶层显式性以 pydantic model_fields_set 判定，与 git_repo_api 的 auto_close 一致。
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
    # Issue #2741：命中可重派终态时的重派上下文（0 = 非重派路径）。
    _queue_replay_old_seq = 0
    _replay_supersede_seq = 0

    # E1（宿主实测）：force 是「越过派发门禁」的开关，kit 侧已用提示语禁止，
    # 但宿主仍可直接调 CLI 带 force —— 服务端至少必须留痕，事后能追到谁在什么时候
    # 用 force 越过了哪道门禁（detail 只放标识，不放 payload 正文）。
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

    # ── Issue #544 L3：失败留痕 ──
    # 请求指纹（幂等键缺省时核对接口按它查询）；处理异常且尚未建事件 → 落失败留痕事件
    import hashlib as _hashlib
    _fingerprint = _hashlib.sha256(
        f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
    # Issue #4909：派发幂等 fingerprint（repository + issue_number + agent +
    # payload 规范化摘要）。与 #4385 的 prrev 去重键完全隔离，不复用其 key。
    from src.api.a2a_dispatch_idempotency import (
        compute_dispatch_fingerprint, find_fingerprint_duplicate,
        A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY)
    _dispatch_fp = compute_dispatch_fingerprint(
        repository, issue_number_early, agent_name, payload)
    # Issue #7007：生命周期交棒幂等锚（与评论载体解耦）。仅当 payload 显式声明
    # issue-sync 交办时生效；跨流水线与场内派发共用同一键。
    from src.api.a2a_handoff_anchor import resolve_issue_sync_anchor
    _issue_sync_anchor = resolve_issue_sync_anchor(
        payload, repo_key, pr_number, issue_number)
    # Issue #3865：A2A 门禁（去重/取消）的降级标记袋。门禁读取失败不再等价于
    # 「无重复 / 未取消」，标记统一并入响应 detail，调用方与运维都能看到。
    _a2a_degraded: dict = {}
    # Issue #5034：coding 派发前「最新 QA verdict 与 PR head 对齐」门禁判定袋。
    _qa_dispatch_gate: dict = {}
    # Issue #5034 R2：仅 verdict_fail_dispatch 时生成幂等键维度（见 helper）。
    _qa_gate_markers: dict = {}
    # Issue #5132：qa 派发前「同 (PR, head_sha) / 下游 coding 运行中」门禁判定袋。
    _qa_review_gate: dict = {}
    try:
        # Issue #329: cross-pipeline handoff — extract carried context fields.
        # When target_scene_id is specified, redirect the A2A to the target scene's
        # target_node (default vod). This enables cross-pipeline continuation without
        # creating a duplicate Issue. The dedup guard (acd07be2) naturally prevents
        # duplicate issue_opened events for the same Issue in the target scene.
        target_scene_id = payload.get("target_scene_id", "")
        target_node = payload.get("target_node", "")
        carried_context = payload.get("carried_context") or {}
        target_assignee = payload.get("target_assignee", "")
        engine_config = payload.get("engine_config")

        # Issue #4922（架构守护 A14 整改，2026-11-28）：跨流水线交办缺
        # target_node 时保持 base 一贯的缺省 vod 语义（对外契约兼容，不用
        # 400 收紧既有调用方）；结构化日志留痕 + 响应 detail 带迁移提示，
        # 提示期至少一个发布周期，是否最终收紧由仓库所有者书面裁决。
        if str(target_scene_id or "").strip() and not str(target_node or "").strip():
            target_node = "vod"
            _a2a_degraded["cross_pipeline_default_node"] = (
                "target_node omitted; defaulting to 'vod' (deprecated since #4922). "
                "Pass an explicit target_node in payload; the default will be "
                "re-evaluated after a release cycle.")
            log.info(
                "A2A: cross-pipeline handoff without target_node, using default "
                f"vod (repo={repo_key} issue=#{issue_number})")

        # 鉴权已在 Issue #5168 补发解析之前完成（见函数开头），此处复用同一结果。

        # Issue #6003：鉴权通过后再复核 account/context 必填字段，避免未认证调用方
        # 借字段校验探测并泄露数据；缺失时同步 400、不创建半成品事件。
        _a2a_missing_fields = _a2a_missing_required_fields(
            agent_name, payload, account=account,
            account_declared=_a2a_account_declared,
            fields=("account", "context"))
        if _a2a_missing_fields:
            raise _a2a_http_error(
                400, reason_code="missing_required_fields", retryable=True,
                message=_a2a_field_error_message(_a2a_missing_fields),
                detail={"missing_fields": _a2a_missing_fields})

        # Issue #3201：接管 active 期间同一 Issue 的 A2A 派发统一拒绝（整 issue 冻结，
        # 不提供 force 旁路）。守门下沉在建 task 出口，这里只负责给出清晰的 409 文案。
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
                    # Issue #4091：409 保留原始幂等键与结构化理由（不改写仓库键重派）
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

        # Issue #1948 / #1973：解析调用方自身事件 seq，供派发门禁精确排除自身
        # running 事件（下游 qa 打回上游 coding 时不能把自己判成「下游 running」自锁）。
        _a2a_ref_seq = _a2a_source_event_seq(_a2a_session_info)
        # Issue #5379：显式 body/payload source_event_seq 是调用方自报的「自身事件」，
        # 会话反查失败（bot/跨仓 token 通道无身份）时必须回退用它做 self-exclusion，
        # 否则自身 running 事件仍会把 coding→qa 重审判成 qa_review_downstream_*。
        if not _a2a_ref_seq and _source_seq:
            _a2a_ref_seq = int(_source_seq)
        # Issue #5168：补发事件的 ref_seq 指向被补发源事件 seq（一跳追溯），
        # 不沿用调用方会话 seq，保证下游仅凭 payload 即可定位源事件。
        if _compensation_info:
            _a2a_ref_seq = int(_compensation_info.get("source_event_seq") or 0)
            _source_seq = _a2a_ref_seq
        # Issue #2050：结构化 handoff 必带源段 seq。显式 body/payload 优先；
        # 缺省时用会话反查到的调用方 event_seq 兜底，保证所有经 agent 会话发起的
        # A2A 都落结构化 source_seq（供巡检直接判定「已交棒」，文本仅降级）。
        if not _source_seq and _a2a_ref_seq:
            _source_seq = int(_a2a_ref_seq)

        # Issue #6072：跨段引用 seq 统一为仓库实时事件 seq（live 域）。archive
        # 档案段序号（如 380xx）与 live events 表序号（如 173xxx）分属两个域，
        # 不能混写进同一台账引用。这里在新增写入前把非 live 的引用归一为可解析
        # 的 live 序号；两侧都解析不到时保留原值但标注 scope 为空并告警，绝不
        # 静默丢弃审计线索。
        _ref_seq_scope = ""
        _source_seq_scope = ""
        try:
            from src.domains.runtime.event_store import is_live_event_seq as _is_live_seq
            _ref_live = bool(_a2a_ref_seq) and _is_live_seq(repo_key, int(_a2a_ref_seq))
            _src_live = bool(_source_seq) and _is_live_seq(repo_key, int(_source_seq))
            if not _ref_live and _src_live:
                # 归一不是静默覆盖：留日志保留原 ref 值，审计可回溯（Issue #6072 复审）。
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

        # Issue #4909 / #5357：Issue 生命周期派发门禁——把「任务被终止/失败」与
        # 「Issue 已关闭」拆成 task_cancelled / task_failed / issue_closed，分别回填
        # task_status / issue_state 与可执行恢复指引；禁止静默建任务（含跨流水线）。
        # Issue #5990：组合判定平台 status/stage 与 VCS state。真实关闭 = 两者均关闭；
        # 平台终态 + VCS open 属同步漂移（drift/recoverable），force=true 可重发恢复。
        _lifecycle_drift_force_recoverable = False
        _allow_cancelled_handoff = False
        # Issue #5260：closed Issue 显式后续语义放行标记（空=未放行）。
        _closed_followup = ""
        _allow_closed_followup = False
        # Issue #6521：closed Issue + 关联 PR 可复核时放行复核类交办。
        _allow_pr_review = False
        _pr_review_state = ""
        if issue_number:
            from src.api.a2a_dispatch_idempotency import (
                check_issue_lifecycle, record_dispatch_block_skip,
                should_allow_closed_dispatch, closed_issue_alternatives,
                A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY, A2A_ISSUE_CLOSED_REASON,
                record_pending_review_fallback,
                check_associated_pr_reviewable, A2A_REVIEW_AGENTS)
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
                # Issue #5990：漂移场景的唯一 agent 可达恢复路径——handoff 调用方通常
                # 是会话 token，无法调用 user-only 的 issues resume/reopen。force=true
                # 只越过漂移，不越过真实关闭（下面仍按 _block_code 拦截）。
                _lifecycle_drift_force_recoverable = True
                log.info(
                    f"A2A #5990: force=true recover state drift "
                    f"issue=#{issue_number} platform_status="
                    f"{_lifecycle.get('platform_status')} vcs_state="
                    f"{_lifecycle.get('vcs_state')} code={_block_code}")
            if _block_code:
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘时允许下游
                # a2a 继续（自动恢复），与既有取消门禁同口径，避免被本前置门禁误杀。
                _cancelled_recoverable = False
                if _block_code == "task_cancelled":
                    try:
                        from src.domains.runtime.engine import cascade_resume as _cr
                        _cancelled_recoverable = _cr.issue_cancelled_recoverable(
                            repo_key, issue_number)
                    except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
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
                        # Issue #6047：force=true 仅对「平台任务 cancelled 且 VCS 仍 open」
                        # 组合允许重发；VCS closed（check_issue_lifecycle 会升级为
                        # issue_closed）或 VCS 状态不可确认（unknown）一律不回退。
                        _allow_cancelled_handoff = True
                        log.info(
                            f"A2A #6047: force=true re-dispatch cancelled task "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} issue_state={_issue_state} "
                            f"source={_state_source_detail or _state_source}")
                # Issue #5260：Issue 已关闭但携带显式后续语义（context 标记或
                # force=true）时按口径 A 放行；否则保留拒绝并附结构化替代。
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    if _task_status in ("cancelled", "canceled"):
                        # Issue #6181/#6047：平台 cancelled + VCS closed 已被
                        # check_issue_lifecycle 升级为 issue_closed（真实关闭，
                        # consistent=True / recoverable=False），不得被 #5260 的
                        # force 显式后续语义越过——保留下方结构化 issue_closed 拒单；
                        # force 放行仅限 completed/done 等交付终态与 drift 场景。
                        log.info(
                            f"A2A #6181: cancelled issue really closed on VCS "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} gitcode_state={_issue_state} "
                            f"source={_state_source_detail or _state_source} "
                            f"— force follow-up not allowed")
                    else:
                        _allow_closed_followup, _closed_followup = (
                            should_allow_closed_dispatch(True, context, force=_force))
                        # Issue #6521：复核类交办的对象是 PR 而非 Issue。Issue 已关闭
                        # 但关联 PR 仍处于 open 时，放行复核角色派发，无需调用方另加
                        # 后续语义标记；PR 已合并/关闭或无法确认时保持原有拒绝。
                        if (not _allow_closed_followup and pr_number
                                and agent_name in A2A_REVIEW_AGENTS):
                            _pr_guard = await _aio_closed.to_thread(
                                check_associated_pr_reviewable, repo_key, pr_number)
                            _pr_review_state = str(_pr_guard.get("state") or "")
                            if _pr_guard.get("reviewable"):
                                _allow_pr_review = True
                                _closed_followup = f"pr_open:PR#{pr_number}"
                    if _allow_closed_followup or _allow_pr_review:
                        log.info(
                            f"A2A #5260/#6521: closed issue allowed "
                            f"(followup={_allow_closed_followup}, "
                            f"pr_review={_allow_pr_review}) "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} state={_issue_state} "
                            f"pr_state={_pr_review_state or '-'} "
                            f"source={_state_source_detail or _state_source} "
                            f"followup={_closed_followup}")
                        _a2a_degraded["closed_followup_exempt"] = _closed_followup
                        if isinstance(payload, dict):
                            payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
                        # 仅显式后续语义路径把 Issue 拉回 processing；PR 可复核路径
                        # 的 Issue 已如常收口，只派发关联 PR 的复核，不再翻动 Issue。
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
                # Issue #6141：PR 合入触发「合入后自动关闭」后，sre 发布任务的交办
                # 不应被结单侧提前关单拦死。仅当「合入自动关单（reason=merged）且
                # 发布尚未落盘（阶段未到 sre 且未发布）」时定向放行；人工关闭、
                # 创建阶段误提前关闭、已完成发布均不放宽（保持原有拦截语义）。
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
                except Exception as _sre_gate_e:  # noqa: BLE001 - 探测失败不放宽
                    log.warning(
                        f"A2A #6141: sre release gate probe failed for "
                        f"issue #{issue_number}: {_sre_gate_e}")
            # sre 的输入是「合入」本身，Issue 关闭不该拦发布棒：合入证据在、
            # 该单还没跑过 sre、非人工终态时定向放行。判据集中在
            # sre_merge_exempt；放行时把平台卡复位为 processing+sre，远端不动。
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
                    and not _allow_closed_followup
                    and not _allow_pr_review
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
                # Issue #6181：终态结构化字段——平台终态类型 / GitCode 侧 state /
                # 一致性 / 恢复动作 / 忽略错误码，调用方仅凭错误体即可判定。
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
                    # Issue #6102：误提前关闭同属 A2A_ISSUE_CLOSED，但 reason_code 可区分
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
                # Issue #6181：可读 reason 同步渲染终态结构化字段，CLI 直接展示即可判定。
                _block_reason = f"{_block_reason}（{_state_note}）"
                # Issue #5260：closed Issue 拒绝附带结构化可执行替代。
                _closed_alternatives = []
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    _closed_alternatives = closed_issue_alternatives(
                        repository, issue_number, agent_name, pr_number)
                    _block_hint = (
                        "Issue 已因合并 PR 自动关闭，直接重试无效：请在 "
                        "payload.context 写明后续语义（如「复审」/followup）"
                        "或 force=true 放行，或先 reopen Issue，或改用 PR 级"
                        "交办入口（见 detail.alternatives 的具体命令）。")
                    # Issue #6521：复核角色自动放行的前提是关联 PR 仍可复核；PR
                    # 已合并/关闭或无法确认时给出 PR 维度归因，调用方不必再猜。
                    if _pr_review_state:
                        _block_hint = (
                            f"{_block_hint}（关联 PR 当前 state={_pr_review_state}，"
                            "仅 PR 处于 open 时复核交办会自动放行）")
                else:
                    _block_hint = _a2a_lifecycle_hint(_block_code)
                # Issue #6386：仅对「已合入 PR」的 issue_closed 回落 pending-review；
                # issue_closed_prematurely（PR 未合入即误关）保留原拒绝语义，不掩盖
                # 提前关闭，也不吞掉 reopen 指引。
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
            # Issue #2816 复审（判断项）：跨流水线派发的终态 guard 在 async 端点内
            # 用 executor 预判，避免 run_a2a_dispatch 在事件循环里同步读 VCS。
            import asyncio as _aio_cross
            _cross_guard = None
            if not _force:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _cross_guard = await _aio_cross.to_thread(
                    guard_terminal_dispatch, repo_key, issue_number,
                    target_node or "vod",
                    (payload if isinstance(payload, dict) else {}))
            # Issue #3758 R2：_cross_pipeline_handoff 内的 work_branch 校验会同步
            # fetch --prune / 远端 HTTP，必须放到线程池执行，避免阻塞事件循环。
            _redirect = await _aio_cross.to_thread(
                _cross_pipeline_handoff,
                repo_key, issue_number, target_scene_id, target_node or "vod",
                carried_context, target_assignee, engine_config, context, repository, account,
                source_seq=_source_seq, guard_state=_cross_guard,
                degraded=_a2a_degraded,
                workspace_strict=_ws_strict or "",
                queue_requested=bool(_queue),
                queue_explicit=_queue_explicit,
                issue_sync_anchor=_issue_sync_anchor,
                force=bool(_force),
            )
            if _redirect.get("ok"):
                # Issue #2327 评审 O7：ok=True 只表示「redirect 分支已处理」，不代表派发成功——
                # 成功与否看 response.status / handoff_result（失败时仍是 ok=True + 真实 seq 回显）。
                log.info(f"A2A #329: cross-pipeline handoff redirected to scene={target_scene_id} node={target_node or 'vod'}")
                return _a2a_stamp_degraded(_redirect["response"], _a2a_degraded)
            if _redirect.get("error"):
                _skip_code = _redirect["error"]
                log.info(
                    f"A2A #329: cross-pipeline handoff skipped: code={_skip_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"target_node={target_node or 'vod'} "
                    f"reason={_a2a_skip_reason(_skip_code)}")
                # Issue #729：拦截响应透传 original_event（含 task_ref/result_ref）
                # Issue #2555：统一补 ok=false + reason + detail（目标码只回传 target_node，
                # 不回传 scene id / 节点清单）。
                _skip_detail = {}
                _skip_error_code, _skip_missing = _CROSS_PIPELINE_SKIP_CONTRACT.get(
                    _skip_code, ("", []))
                if _skip_code in ("target_scene_not_found", "target_scene_missing_node"):
                    _skip_detail = {"target_node": target_node or "vod"}
                # A2A scene gate：仓外场景交办 → 409，并把本仓库可用场景清单回传，
                # 调用方据此直接改对（不再去历史事件抄 target_scene_id）。
                _avail_scenes: list = []
                if _skip_code == "target_scene_not_in_repo":
                    _avail_scenes = _redirect.get("available_scenes") or []
                    _skip_detail = {
                        "requested_scene_id": (_redirect.get("requested_scene_id")
                                               or target_scene_id),
                        "available_scenes": _avail_scenes,
                        "target_node": target_node or "vod",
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
                # Full repo-scoped list, no text-side truncation: a shortened
                # message would read as "these are all the scenes you have".
                _avail_txt = "、".join(
                    f"{_s.get('name') or _s.get('id')}({_s.get('id')})"
                    for _s in _avail_scenes) or "本仓库当前无可用场景"
                _err_msg = _a2a_skip_reason(_skip_code, agent=target_node or "vod")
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
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _skip_code, agent=target_node or "vod", source_seq=_source_seq,
                    status="error" if _skip_code == "target_scene_not_in_repo" else "ok",
                    detail=_skip_detail,
                    # A14: only target_scene_not_in_repo is 409 (weekly-13
                    # baseline semantics); the not_found / missing_node
                    # cross-pipeline skips keep HTTP 200.
                    status_code=409 if _skip_code == "target_scene_not_in_repo" else 200,
                    original_event=_redirect.get("original_event"),
                    # Issue #4922：跨流水线跳过同样透出结构化错误码/缺失字段/样例，
                    # 调用方可直接修正 target_scene_id / target_node 后重试。
                    error_code=_skip_error_code,
                    error_message=_err_msg,
                    missing_fields=_skip_missing,
                    hint=_hint,
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    # Issue #6986：跨流水线条带与 mgmt 代理失败同一份端点提示
                    # （reason 已由顶层 skip 原因占用，这里只补端点与改道样例）。
                    extra={k: v for k, v in _build_handoff_endpoint_hint(
                        available_endpoint=_PIPELINE_HANDOFF_PATH).items()
                        if k != "reason"},
                ), _a2a_degraded)

        # Issue #2555：仓库归属校验（正向证据判定，置于取消判定之前）。
        _issue_vcs_verdict_cache = ""
        # 仅当「本仓无该单号 + 他仓存在该单号」同时成立才返回 repo_mismatch；
        # 命中即不再执行取消判定，避免目标仓同号取消单误报 task_cancelled。
        # QA 第 2 轮：归属还须本仓 VCS 复核——多仓同号是常态，新建单可能尚未同步进
        # grape DB（DB 无、VCS 有）；只有 VCS 也确认本仓 404 才可定性为仓库不匹配，
        # 否则沿用 #755 的 exists/unknown 放行口径，不误拒合法交办。
        if issue_number and repo_key:
            try:
                if not _issue_exists_in_db(repo_key, issue_number):
                    _other_repo_key = _issue_repo_mismatch(repo_key, issue_number)
                    _mismatch_verdict = (
                        _a2a_issue_vcs_check(repo_key, issue_number) if _other_repo_key else "")
                    if _mismatch_verdict:
                        # 供下方 #755 方案B 复用，避免同一请求重复外呼 VCS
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

        # Issue #51: cancelled 任务的 A2A 信号一律拒绝（防止取消后流水线继续流转）
        # Issue #3865：issue 属 runtime 域，检查下沉到 _a2a_issue_cancelled（域读 +
        # 失败打 cancel_check_unavailable，不再静默 fail-open）。
        if issue_number and repo_key:
            if (_a2a_issue_cancelled(repo_key, issue_number, degraded=_a2a_degraded)
                    and not _lifecycle_drift_force_recoverable):
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘（report_missing
                # 已回填 / 结构化完成事件）时，允许下游 a2a 继续（自动恢复），不再一刀切
                # 返回 task_cancelled；用户主动取消且无交付证据则维持原拒绝语义。
                _recoverable = False
                try:
                    from src.domains.runtime.engine import cascade_resume as _cr
                    _recoverable = _cr.issue_cancelled_recoverable(repo_key, issue_number)
                    # Issue #5248：Issue 被级联取消，但**源节点工作已完成**
                    # （结构化产出 / 回填真实结论）→ 允许轻量交棒下游；
                    # 仅看 Issue 级上游交付会漏掉「本节点已完成、Issue 随后被补偿取消」。
                    if not _recoverable and _source_seq:
                        _recoverable = _cr.node_work_completed(_source_seq)
                except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
                    log.warning(f"A2A: cascade resume probe failed issue=#{issue_number}: {_cre}")
                if _recoverable:
                    log.info(
                        f"A2A: cancelled issue #{issue_number} has delivered upstream "
                        f"conclusion → auto-recover handoff to {agent_name} (Issue #4933)")
                elif _allow_cancelled_handoff:
                    # Issue #6047：force=true 已在生命周期门禁确认「VCS 仍 open」，
                    # 此处的历史 cancelled 门禁同样放行，避免二次拦截。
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

        # 鉴权：用户级身份（JWT/API Key，校验托管仓库）或内部 bot/会话 token（_authorize_a2a）

        import asyncio as _aio  # Issue #3349：本端点内同步 VCS 调用统一经它卸载到线程

        # Issue #671：注册表未命中 → 平台可达性回退（鉴权之后执行，
        # 未认证调用方不触发外呼）。
        # Issue #4091：本分支是「未注册仓库」的唯一出路，且必须拿到**正向证据**
        # （探测 ok）才继续；任何否定结论（404 / 403 / 无 token / 网络异常 / 平台不支持）
        # 都落事件终态 failed + 结构化 400——原实现只回一句 message、事件表不留终态，
        # 调用方拿不到 404 与错误码，交办就此静默丢失。
        if _repo_unregistered:
            _fb_hint = None
            if user and is_jwt_or_api_key(user):
                _fb_hint = user
            elif _a2a_session_info:
                _fb_hint = {"user_id": _a2a_session_info.get("user_id") or 0,
                            "username": _a2a_session_info.get("username") or ""}
            _verdict = ""
            if _fb_hint is not None:
                # Issue #3349：可达性回退是同步 VCS 调用（get_repo_info），卸载到线程，
                # 避免 async 端点在上游变慢时独占事件循环。
                _verdict = await _aio.to_thread(_a2a_repo_fallback_check, repo_key, _fb_hint)
            if _verdict == "ok":
                # 放行 + 幂等补录（自愈注册缺口，重复调用不产生重复行）
                _a2a_register_repo(repo_key)
                # 补录成功 = 已注册，后续出站硬校验按注册表证据处理
                _repo_unregistered = False
            else:
                # 无凭据（_verdict 为空）→ 不外呼，直接判不可达（A2A_TARGET_NOT_MANAGED）；
                # 有凭据的探测结论按 _A2A_REPO_VERDICT_CODES 映射。读口故障优先回显自己的码。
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

        # ── Issue #4091：出站前 owner/repo 硬校验（单点，派发链路之前）──
        # 校验项：非空可拆两段 / 无空白 / owner 不含 @ / owner 不是 bot 或账号名形态。
        # 命中即终止并落事件终态：账号名不是仓库属主维度，一旦出站就是
        # grape_dev_bot/grape-skills 那条 404 事故路径（Spec「出站前 owner/repo 硬校验」）。
        from src.domains.runtime.a2a_repo_scope import outbound_target_error as _outbound_err
        # 审查 R2：provider 白名单在此**显式跳过**（原先的 ``not _repo_unregistered``
        # 恒为 True，是一条判据失效的死分支，注释还与行为不符）。本端点到达此处时，
        # 仓库必已由注册表背书：上方 ``_repo_unregistered`` 分支要么落终态拒绝，要么拿到
        # 可达性 ok 并 ``_a2a_register_repo()`` 补录。注册表/探测证据强于运行时平台卡
        # 枚举（缺 ``configs/platforms`` 的老 worker 枚举出空集，会误拒已注册的
        # gitee/github 仓）。「平台不支持该 provider」由探测结论
        # ``unsupported`` → ``A2A_TARGET_INVALID_PROVIDER``（_A2A_REPO_VERDICT_CODES）给出。
        # Issue #5466：账号名启发式同样跳过——已注册/补录完成即注册表证据，允许
        # ``managed_repos.bot_username == owner`` 的自反部署形态正常派发；该启发式
        # 仅保留给未注册/derived 键（未注册分支已在上面落终态或补录）。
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

        # ── Issue #755 方案B：issue_number 目标仓存在性校验（鉴权后，未认证不外呼）──
        # 跨仓 A2A 沿用源仓单号（目标仓 VCS 404）会污染异步链路：入口同步 400 拒绝
        # 并提示转交建单状态（与 a2a-input-validation-fix 同口径，错误不流入异步派发）。
        # DB 快查命中（平台已知 Issue）→ 放行不外呼；VCS 明确 404 → 400；
        # 网络/无 token（unknown）→ 放行，不误杀正常链路。
        if issue_number and not _issue_exists_in_db(repo_key, issue_number):
            # Issue #3349：存在性校验同样是同步 VCS 调用（get_issue），卸载到线程。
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

        # Issue #4909：同 payload fingerprint 幂等预检（鉴权后，避免未认证探测）。
        # 与 #1770 时间窗/活跃门禁互补：时间窗只看 issue+scene+agent，本检把
        # payload 纳入键，同一 payload 重复事件直接幂等返回已有事件，不建第二个 task。
        _fp_dup = None
        if issue_number and not _force and not _idem_key:
            # 仅对「已完成」命中提前幂等返回；活跃态仍交给 #1667/#1770 既有
            # duplicate_a2a / active_dispatch / 排队三态处理（保持对外 reason 契约）。
            # Issue #7007：锚交办命中时由长期锚台账先裁决 issue_sync_already_handed_off；
            # 锚台账降级则回到 payload 指纹门禁兜底。force 时跳过指纹判重。
            # Issue #2741：显式 idempotency_key 优先——走下方幂等命中分支返回
            # `idempotent:true` 原事件，不被 payload 指纹去重抢先判成 duplicate_key。
            _fp_dup = find_fingerprint_duplicate(
                repo_key, issue_number, agent_name, _dispatch_fp,
                exclude_seq=_a2a_ref_seq, statuses=("completed",))
            if _fp_dup and not _queue and not _issue_sync_anchor:
                return _a2a_stamp_degraded(_a2a_guard_skip_response(
                    repo_key, issue_number, agent_name, "",
                    "duplicate_key", _fp_dup), _a2a_degraded)

        # Issue #5034：QA verdict/PR head 对齐门禁（鉴权与目标仓校验之后、
        # 幂等命中之前）。qa 派发落被审 head sha 供后续比对；coding 派发读取最新
        # 一轮 verdict + 实时 PR head，命中「pass 且 head 一致」阻断，fail 同轮幂等。
        # Issue #5379：QA 复审被下游 coding 占用且显式 queue=true 时，延后到
        # 场景/技能解析完成后统一入队（阻塞前序=全部活跃 coding seq）。
        # Issue #6749：coding 即使 pr 缺失/"0"/"" 也进入守卫，由守卫统一归一并
        # 以 skipped=no_pr 留痕；issue 级派发因此不再触碰 PR 对齐门禁。
        _qa_review_delay_blockers = []
        if agent_name == "coding" or (pr_number and agent_name == "qa"):
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                evaluate_coding_dispatch, persist_review_head,
            )
            if agent_name == "qa":
                # Issue #5132：同 (PR, head_sha) 已完成复审 / 下游 coding 仍在
                # running/queued → 幂等跳过或延迟；force=true 显式复审可放行。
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
                    # queue=true：落 queued 事件，等全部阻塞 coding 终态后补派。
                    _qa_review_delay_blockers = sorted({
                        int(s) for s in (
                            _qa_review_gate.get("blocking_seqs")
                            or [_qa_review_gate.get("downstream_seq") or 0])
                        if int(s or 0) > 0})
                # 门禁已解析到实时 head，直接回填，避免 persist_review_head 再外呼一次。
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
                # Issue #5270：force=true 越过 coding 派发去重门禁时，除通用
                # a2a_force_handoff 外再落一条本门禁专属审计（verdict/head 证据），
                # 让「是谁用 force 越过了 qa_verdict 去重」可追溯。审计失败不改派发。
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
                    except Exception as _qv_audit_e:  # noqa: BLE001 - 审计失败不阻断派发
                        log.warning(f"A2A #5270: qa verdict force audit failed: {_qv_audit_e}")
                _qa_gate_markers = _qa_verdict_dispatch_markers(_qa_dispatch_gate)
                _fresh_ctx = str(_qa_dispatch_gate.get("fresh_context") or "").strip()
                if _fresh_ctx and _fresh_ctx != str(context or "").strip():
                    context = _fresh_ctx
                    if isinstance(payload, dict):
                        payload["context"] = context
                    _a2a_ctx_key = _a2a_context_key(_idem_key, context)

        # Issue #544 审查修正①：幂等命中查询在鉴权之后——未认证调用方不得
        # 凭已有幂等键探测/获取事件信息（seq/status/issue_id）。
        if _idem_key:
            from src.domains.runtime.event_store import find_event_by_idempotency_key
            _existing = find_event_by_idempotency_key(repo_key, _idem_key)
            if _existing:
                # Issue #2741：沿重派链取最新一次尝试（旧事件已 superseded 时）。
                _existing = _a2a_resolve_replay_successor(repo_key, _existing)
                _existing_status = str(_existing.get("status") or "")
                _existing_seq = int(_existing.get("seq") or 0)
                if _existing_status in _A2A_REPLAYABLE_STATUSES:
                    # Issue #2741：failed/cancelled/superseded 不再永久占用幂等键。
                    # 派生新键（唯一索引不变）并重派；queue=true 走排队重派。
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
                elif _force and _existing_status in _A2A_TERMINAL_STATUSES:
                    # Issue #2248：force=true 且命中 completed/timeout 终态旧事件 → 允许重派。
                    # 新事件用轮次派生键落库，保持 (repo_key, idempotency_key) 唯一性。
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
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
                        suggested_idempotency_key=_suggested),
                        _a2a_degraded)

        # PR 订阅模式拦截：PR 订阅触发的 QA 不允许 A2A（只做审查，不流转流水线）
        # 通过 session token 反查调用方 agent_tasks.issue_id：
        #   PR订阅QA 的 issue_id 以 "#pr_" 开头（伪 ID），流水线 QA 的 issue_id 是真实 Issue 号
        #   session token 通道（agent CLI 调用）可反查；bot token 通道（服务端 resume/redispatch）无身份，放行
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

        # Agent 启用检查（仓库级 enable，见 agent-enable-toggle-design.md）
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

        # 场景节点校验：目标 agent 不在当前场景的 pipeline nodes 里 → 拦截（不创建事件）
        # 防止 agent skill 硬编码 A2A 目标（如 coding→qa）与自定义场景 pipeline 冲突
        # （项目场景 nodes=单一事实源；空 nodes → 任何 agent 都不在场景 → 拦截；见 a2a-scene-node-check-fix-design.md）
        if issue_number:
            _scene_ck = _scene_node_check(repo_key, issue_number, agent_name)
            if not _scene_ck.get("in_scene"):
                # Issue #3582: 409 结构化——conflict_reason（not_in_scene /
                # node_disabled / skill_unresolvable）+ valid_targets（当前
                # 有效目标清单，与 scenes detail 同一解析函数产出），调用方
                # 可据此修正目标后重试；沿用 #2555 单点收口的 skip 响应。
                # QA 复审回归：`skipped` 保持稳定枚举 not_in_scene（旧消费方与
                # help 文档均按此字面判定），粒度归因放 conflict_reason；
                # 409 契约字段（ok/reason/detail/agent/handoff_result/source_seq）齐全。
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
                    # Issue #4091：409 带结构化错误码 + 原幂等键 + 解析来源，
                    # 调用方据此判定「场景不匹配」而非「仓库键错了」，不改键重派。
                    error_code=A2A_AGENT_NOT_IN_SCENE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    # Issue #4922：409 必须能直接读懂「缺什么、下一步怎么改」。
                    error_message=_nis_reason,
                    missing_fields=(
                        ["target_scene_id", "target_node"]
                        if _reason == REASON_NOT_IN_SCENE else []),
                    hint=("若目标 Agent 属于其它流水线，请改用 cross-pipeline 交办："
                          "在 payload 同时提供 target_scene_id 与 target_node，或调用 "
                          "POST /api/pipeline/handoff"),
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    # Issue #4811：409 子原因枚举（未挂 scene / 节点禁用 / 技能不可解析）
                    # + 不可直接重试（须先修正目标）+ 不可排队（queue=false）。
                    # 走同一映射表，保证 409 分支与文档/契约一致（不产出裸
                    # not_in_scene，而是稳定的 agent_not_in_scene）。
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

        # Issue #2792（#2747 子单4，Spec 案 2）：前向跳步披露——零语义变更。
        # A2A 层仍「不干预」（agent 有权交办到任意目标含回滚），只把被越过的节点
        # 算成 skipped_nodes 落进事件 payload 并提醒用户。口径见 a2a_skip_nodes：
        # 回滚/相邻顺推/阶段不可解析/场景声明内 skip 全返回空 = 既有语义零变化。
        _skipped_nodes: list = []
        _legal_skip: bool = False
        _skip_current_stage: str = ""
        if issue_number:
            _skip_current_stage = _resolve_a2a_current_stage(repo_key, issue_number)
            # Issue #6455：按节点本轮终态复核——已完成/存在 running 产物的节点
            # 不列入 skipped，避免把刚完成（如 12 秒内完成）的节点误报为「本轮未执行」。
            _skip_terminal_nodes = _collect_node_terminal_states(
                repo_key, issue_number) or set()
            _skipped_nodes = _compute_skipped_nodes(
                _scene_ck.get("nodes") or [],
                _skip_current_stage,
                agent_name,
                terminal_nodes=_skip_terminal_nodes)
        # Issue #5183：合法跳步白名单——部署/发布类前向跳步（典型 issue→sre
        # 且 Issue 命中 deploy 标签/标题）仍照常落 `skipped_nodes` 事件链，但不再
        # 发用户可见提醒评论。deploy 证据是必要条件，单独 issue→sre 组合不豁免。
        if _skipped_nodes:
            _skip_labels: list = []
            _skip_target_is_deploy = (
                str(agent_name or "").strip() in _DEPLOY_TARGET_AGENTS)
            if _skip_target_is_deploy:
                # 仅目标为部署落点时才读标签（复用巡检路径的同一实现）。
                try:
                    from src.api.watchdog_redispatch_guard import load_issue_labels
                    _skip_labels = load_issue_labels(repo_key, issue_number) or []
                except Exception as e:
                    log.warning(f"A2A #5183: read issue labels failed "
                                f"issue=#{issue_number}: {e}")
                    _skip_labels = []
            _skip_title = ""
            if _skip_target_is_deploy and not _is_deploy_class(_skip_labels):
                # 标签未命中时才读标题兜底（零 API、读本地事件，按需触发）。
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
        # 案 1 开关位（默认关闭）：打开后前向越站直接 422 拒绝、不建事件、不发提醒。
        # 本单不改案 1 门（Spec 明言案 1 不实现），合法跳步白名单只作用于提醒路径。
        # 回滚方向 `_skipped_nodes` 恒为空，故不受本开关影响（Spec：回滚不受限）。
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

        # 启动后台执行目标 Agent（由 _execute_agent 判定产出后存储事件）
    except HTTPException:
        raise
    except _SkillBindingError as _sbe:
        # Issue #6820 A：错档在入队前拒绝，返回可重试结构化信封，不写普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as _a2a_e:
        # Issue #544 L3：应用层处理失败 → 事件表留可查的失败记录（含请求指纹），
        # 供核对接口/技能超时后自动核对使用；响应 500 带指纹。
        # Issue #4887：未捕获异常统一包装为可归因 failure_info（模块名/端口名/堆栈首帧），
        # 不再只留一句「a2a processing failed」。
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
            # Issue #4811：500 也走统一失败信封，不再只给请求体摘要；保留
            # fingerprint 供按事件表留痕回查（不是请求体替换）。
            reason_code="processing_failed", retryable=True, queue=False,
            details={"fingerprint": _fingerprint},
            handoff_result=HANDOFF_RESULT_FAILED,
            # Issue #4887：保留 failure_info 供事件表回查定位模块/端口/首帧。
            extra={"fingerprint": _fingerprint,
                   "failure_info": _a2a_fi},
            hint="retry with the same idempotency_key, or verify via "
                 "GET /api/a2a/status"), _a2a_degraded)
    _startup_error = None
    try:
        from src.domains.runtime.engine.direct_executor import _execute_agent
        from src.kernel.session_manager import db, db_lock
        backend = ""
        # payload.runtime_id 优先（接管场景：指定路由到本机 worker）
        runtime_id = int(payload.get("runtime_id", 0) or 0)
        skill_name = ""
        skill_id = 0
        skill_path = ""
        _skill_source = ""
        _skill_origin = ""
        repo_name = repository.split("/", 1)[-1] if "/" in repository else repository
        # Issue #6233：A2A context 显式点名目标技能 / 随单显式 skill 优先于场景节点绑定。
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
            # Issue #6820 A：显式/点名技能 name/id 错档必须冒泡到端点拒绝，不能
            # 被这里吞掉后再走节点绑定/错包入队。
            if isinstance(_ts_e, _SkillBindingError):
                raise
            log.warning(f"A2A: target skill selection failed: {_ts_e}")
        try:
            runtime_id, backend, skill_name, skill_id, skill_path = _a2a_session_route(
                _runtime_db, repo_key, agent_name, runtime_id,
                _skill_origin, skill_name, skill_id, skill_path)
        except Exception:
            pass

        # Issue 级场景优先：scene 非 default 时，用 issue scene 的 skill 覆盖 session 的 skill
        # 防止场景中心切换场景后污染已选定场景的 issue
        _a2a_issue_scene = ""
        if issue_number:
            try:
                from src.api.session_store import get_issue_scene
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                _a2a_issue_scene, _a2a_issue_uid = get_issue_scene(repo_key, f"#{issue_number}")
                _a2a_issue_scene = _a2a_issue_scene or "default"
                if is_plugin_mode() and _a2a_issue_scene and not _skill_origin:
                    # 2026-10-10：去掉 != "default" —— 与 event_pipeline 主路径口径一致，
                    # default 场景 skill 改动在 a2a 路径同样生效
                    # Issue #6233：仅在未点名目标技能时按场景节点绑定兜底。
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name, scene_id=_a2a_issue_scene, user_id=_a2a_issue_uid)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        # Issue #657/#1758: 统一 scope 判官，显式 skill_id 同样校验；
                        # 不匹配 → skill_resolve_failed 事件 + 400 结构化字段。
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
                                # Issue #6499：scope 不匹配按配置降级为一次性告警后放行。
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
                                # Issue #6249：400 回执透出根因 + 至少一条可执行修复路径。
                                _fr_paths = list(_fr.get("repair_paths") or [])
                                _fr_msg = _reason
                                if _fr_paths:
                                    _fr_msg = f"{_reason}；修复路径：{_fr_paths[0]}"
                                return _a2a_stamp_degraded(JSONResponse(
                                    status_code=400,
                                    content={"code": 400, "status": "failed",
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
                        # Issue #6499：owner 授权（随单 user id）且平台已降级放行时，
                        # 名字解析可命中 user 档技能；默认仍只认 repo→official。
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
                        # Issue #3789：降级来源可观测（skill_id 权威 / name_degraded）
                        _skill_source = _res.get("skill_source") or ""
                        log.info(f"A2A: issue scene skill override: {agent_name}={skill_name} sid={skill_id} (scene={_a2a_issue_scene})")
            except Exception as _oe:
                from src.domains.mgmt.public import skill_dispatch_binding_error as _sde_type
                _SDE = _sde_type()
                if isinstance(_oe, _SDE):
                    # Issue #6820：name/skill_id 错档必须阻断派发，不能降级到错包继续入队。
                    raise
                log.warning(f"A2A: issue scene skill override failed: {_oe}")

        # Issue #5999：场景节点 Soul 解析——soul-only 节点必须清空 session/默认技能，
        # 且不再走 legacy 默认技能回退（否则会按 agent_type 静默装上官方技能）。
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

        # 回退：DB 未配置 skill 时从 pipelines.json (plugin) 或 agent-skill-mapping.json (legacy) 获取默认 skill
        if not skill_name and not _a2a_soul:
            # Plugin mode: try pipelines.json first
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
                # Legacy fallback: agent-skill-mapping.json
                try:
                    # 保持解析到不存在的 src/configs：legacy 默认技能回退须维持未命中，
                    # 纯搬移不复活该回退（否则同一请求会静默换装技能）。
                    _defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "configs", "agent-skill-mapping.json")
                    if os.path.exists(_defaults_path):
                        with open(_defaults_path, "r", encoding="utf-8") as _f:
                            _defaults = json.load(_f)
                        _scene = _defaults.get("scenes", {}).get("default", {})
                        try:
                            from src.domains.mgmt.public import get_repo_scene  # 跨域走 owner public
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

        _payload = _copy_redispatch_markers({
            "repository": repository,
            "account": account,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "context": context,
            "source_seq": _source_seq,
            # Issue #329: pass through cross-pipeline fields for downstream agents
            "carried_context": carried_context if (target_scene_id or carried_context) else {},
            "engine_config": engine_config if (target_scene_id or engine_config) else None,
            # Issue #6675：派发 fingerprint 随事件下传，队列入队以它兜底 idempotency_key。
            "dispatch_fingerprint": _dispatch_fp,
            # Issue #627: production release binding context pass-through
        }, payload)
        # Issue #3789：仅在确有降级/权威来源结论时写入，避免无条件空串（与 event_pipeline 同写法）
        if _skill_source:
            _payload["skill_source"] = _skill_source
        # Issue #6233：目标技能随 a2a_event 落库（执行体可据此取正确 SKILL.md）。
        if skill_name:
            _payload["skill_name"] = skill_name
        if skill_id:
            _payload["skill_id"] = int(skill_id)
        if _skill_origin:
            _payload["skill_origin"] = _skill_origin

        evt = {
            "type": "a2a_event",
            "repository": repository,
            "source": "a2a",
            "actor": "",
            "account": account,
            # Issue #5129：PR 锚点事件按 PR 维度落库/派发（#pr_<n>），不伪造 issue_number。
            "issue_id": _event_anchor_ref,
            "_a2a_context": context,
            "_skill_path": skill_path,
            "payload": _payload,
        }
        # Issue #5999：Soul 正文随事件下传；soul-only 节点 skill 已清空，供派发侧跳过技能回退。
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
        # Issue #4429：请求级 STRICT 覆盖随事件 env 下传（direct / worker 同源消费）。
        if _ws_strict is not None:
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_WORKSPACE_STRICT"] = _ws_strict
            evt["_env_extra"] = _evt_ext

        # Issue #6101：coding 派发前「目标实现仓能力」门禁（建事件之前）。
        # 场景声明了与宿主仓分离的目标实现仓时，校验目标仓是否具备 Spec 声明的
        # 语言栈 / Affected Modules；不匹配 fail-closed 阻断（或回退 issue 补配置）。
        # 无目标仓声明时零改动（不读 Spec、不探测）。
        if agent_name == "coding" and issue_number:
            try:
                import asyncio as _aio_tg
                from src.domains.runtime.engine.target_repo_dispatch import (
                    augment_and_inject_target, evaluate_coding_target_dispatch,
                    fetch_latest_spec_text, resolve_dispatch_context,
                )
                # 单点解析 scene + advanced_options（避免 resolve_scene_id /
                # resolve_target_repo / evaluate 各自重复读库）。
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
                    # 标记本事件已过门禁：下游 _enqueue_pipeline_task 重派兜底不再重复探测。
                    evt["_target_repo_gated"] = True
                    if (_tg_res or {}).get("degraded"):
                        _a2a_degraded.update(_tg_res["degraded"])
            except Exception as _tg_e:  # noqa: BLE001 - 门禁自身异常不阻断正常派发
                # QA 复审：fail-open 必须打降级标记，不能仅静默告警。
                _a2a_degraded["target_repo_gate"] = f"skipped_fail_open: {_tg_e}"
                log.warning(f"A2A #6101: target-repo gate skipped (degraded) "
                            f"repo={repo_key} issue=#{issue_number}: {_tg_e}")

        # _force / _queue / _a2a_ctx_key 已在 Issue #2248 幂等命中判定前解析并复用：
        # _a2a_ctx_key 基于调用方原始键（重派派生键不改变活跃/排队去重维度）。
        # Issue #1770（审查 P6）：普通 a2a 落库也持久化 Issue 场景维度，避免 scene_id 空值
        # 被当作通配导致场景切换后旧场景事件误拦。
        _event_scene = ""
        # Issue #1962：手动补发的源事件自排除（0 = 不过滤），预检与原子复查共用。
        _exclude_seq = 0
        try:
            _exclude_seq = int(payload.get("exclude_event_seq") or 0)
        except (TypeError, ValueError):
            _exclude_seq = 0
        _round_dedup_active = False
        _issue_sync_claimed = False

        # Issue #2075：折叠承载 PR 已合入的 Issue 统一短路，优先于其它门禁且不受
        # force 放宽——终结单不应再被任何路径唤醒（重放/补发/人工强制同口径）。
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
                    except Exception as _fse:  # noqa: BLE001 - 观测失败不阻断短路
                        log.warning(f"A2A #2075: storm detection failed: {_fse}")
                    log.info(f"A2A #2075: folded-terminal skip issue=#{issue_number} "
                             f"agent={agent_name} carrier_pr={_fold_pr}")
                    _fold_body = fold_terminal_skip_result(
                        _fold, agent_name, status="ok", extra={
                            "handoff_result": HANDOFF_RESULT_REJECTED,
                            "message": "issue is folded-terminal (carrier PR merged); "
                                       "A2A dispatch is suppressed",
                        })
                    # Issue #6871：折叠短路同样是直接构造的 a2a 出口，收敛 skipped
                    # 枚举并按契约回显 source_seq。
                    _fold_failed = _a2a_close_skip_enum(_fold_body, path="fold_terminal")
                    return _a2a_stamp_degraded(
                        JSONResponse(status_code=500 if _fold_failed else 200, content={
                            **_fold_body,
                            "handoff_result": (HANDOFF_RESULT_FAILED if _fold_failed
                                               else HANDOFF_RESULT_REJECTED),
                            "source_seq": int(_source_seq or 0),
                        }), _a2a_degraded)
            except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
                _a2a_degraded["fold_terminal_guard"] = f"skipped_fail_open: {_fold_e}"
                log.warning(f"A2A #2075: folded-terminal guard failed "
                            f"repo={repo_key} issue=#{issue_number}: {_fold_e}")


        # Issue #1770：A2A 派发门禁——下游 running 时不再派发上游 + 时间窗去重
        # + 短窗活跃重复拦截 + 短窗告警。
        # 必须早于 issue_state 阶段推进：被跳过的派发不应改写 Issue 阶段归属。
        # force=true 保持原有语义：人工强制派发可越过门禁。
        # Issue #7007：锚交办的判重唯一由长期锚台账给出（issue_sync_already_handed_off），
        # 不先被短窗 duplicate_key/active_dispatch 抢先判成「窗口内重复」。
        # 仍保留终态守卫与场景解析（_terminal/_guard_scene 供后续派发复用）。
        if issue_number and not _force:
            from src.api.a2a_dispatch_guard import (
                find_running_downstream, find_window_duplicate,
                find_active_duplicate, resolve_scene)
            _guard_scene, _guard_nodes = resolve_scene(repo_key, issue_number)
            _event_scene = _guard_scene
            # Issue #7178：带源段 seq 的派发把同轮复用/新轮取代放在活跃与时间窗预检
            # 之前（由 append_guarded_a2a_event 在原子段内裁决），否则同源段二次 handoff
            # 与新轮 handoff 会被预检截成 duplicate/active_dispatch，既无 reused 也不取代
            # 旧在途事件。queue/force 保持原有语义，不参与该预排。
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
            # Issue #2816：折叠进已终态载体 PR 的单不再重派 coding。命中
            # needs-human 标签或载体 PR 的 needs-human-terminal 标记行即短路，
            # 并把 Issue 置人工态（awaiting_input），巡检据此不再补偿派发。
            import asyncio as _aio
            from src.api.a2a_terminal_guard import guard_terminal_dispatch
            _terminal = await _aio.to_thread(
                guard_terminal_dispatch, repo_key, issue_number, agent_name,
                (payload if isinstance(payload, dict) else {}))
            # Issue #4334：重派守卫可能把原事件 context 回填进 payload，同步到
            # 已组装的 evt payload，避免空 context 覆盖既有产物。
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
                # Issue #6871：终态短路的 skipped 直接来自 guard 的 reason（含 watchdog
                # 重派码），必须收口进封闭枚举；未登记取值改以 HTTP 500 失败信封返回。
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
            # Issue #5034：最新 QA verdict 已通过且 head 未变 / 同轮 verdict 已派发
            # → 阻断本次 coding 派发，event_skipped 留痕（禁止静默丢弃）。
            if agent_name == "coding" and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                return _a2a_stamp_degraded(_a2a_qa_verdict_skip_response(
                    repo_key, issue_number, agent_name,
                    _qa_dispatch_gate, pr_number, source_seq=_source_seq), _a2a_degraded)
            if _qa_review_delay_blockers:
                # Issue #5379：显式 queue=true 的 QA 复审不硬拒，落 queued 事件，
                # 阻塞前序为全部活跃 coding seq；coding 终态后由 drain 自动补派。
                _qr_markers = qa_review_gate_markers(_qa_review_gate)
                _qr_existing = min(_qa_review_delay_blockers)
                # 响应里的 downstream_event 必须与 downstream_status 指向同一条
                # primary 事件：existing_seq 取最早阻塞用于等待，而状态取自门禁
                # 判定的 primary（最新）事件，不能用 existing_seq 配 primary 状态。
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
            # Issue #7007：生命周期锚去重（场内派发，与跨流水线共用同一键）。锚已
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
                        "duplicate_key", _fp_dup), _a2a_degraded)
            # Issue #7007：锚抢占成功才跳过短窗下游/活跃判重，由长期锚台账统一裁决；
            # 锚降级时保留既有判重门禁兜底。
            _down = (None if _issue_sync_claimed else find_running_downstream(
                repo_key, issue_number, agent_name, _guard_scene, _guard_nodes,
                exclude_seq=_a2a_ref_seq))
            if _down:
                # Issue #1948 / #1973（方案 C）：声明排队的派发不再「跳过即丢弃」，
                # 落一条 status=queued 事件行，关联真正阻塞的下游事件；下游完成后
                # 由 drain 钩子自动补派。
                if _queue:
                    # 阻塞集合 = 全部下游活跃事件（含已排队下游）+ 目标 agent 自身
                    # 活跃事件。目标 agent 正在 running/queued 时若只等下游，下游终态
                    # 后会补派出第二份同 agent 任务（#1973 复审 b/残留 2）。
                    _dq_blocking = list(_down.get("blocking_seqs") or [_down["seq"]])
                    # 不按 context_key 收窄：同 Issue 下目标 agent 已有任意活跃任务时，
                    # 补派第二份会造成同 agent 并发双跑。按场景收窄避免异场景过度阻塞，
                    # 并取全部活跃 seq 避免多活跃漏判（#1973 复审残留 2）。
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
                        # 幂等复用行不得把自身计入阻塞（目标活跃事件查询会看到它）。
                        _reuse_blocking = [s for s in _dq_blocking if s != _reused_seq]
                        # 排队成功即把 Issue 归属推进到目标 agent（补派后不残留阻塞下游）。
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
                        "downstream_running", _down), _compensation_info),
                    _a2a_degraded)
            # Issue #1962：手动补发（a2a-redo）显式排除源事件自身，避免同 Issue
            # 同 agent 的 completed 源事件在 120s 窗内把补发再次拦成 duplicate_key。
            # 仅作用于时间窗/活跃去重，find_running_downstream 下游保护不受影响。
            # Issue #7178：带源段的派发由 guard 原子段先裁同轮复用/新轮取代，预检让位。
            _dup = (None if (_issue_sync_claimed or _round_dedup_active)
                    else find_window_duplicate(
                        repo_key, issue_number, agent_name, _guard_scene,
                        exclude_seq=_exclude_seq, idempotency_key=_idem_key))
            if _dup:
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "duplicate_key", _dup), _compensation_info), _a2a_degraded)
            # Issue #1770（审查 P3）：同 issue+scene+agent 短窗活跃事件即使 context
            # 不同也拦截，避免 coding 已 running 时再次派发空跑（force 仍可越过；
            # queue=true 走 #1667 排队语义，不在此拦截）。
            if not _queue and not _issue_sync_claimed and not _round_dedup_active:
                _active = find_active_duplicate(
                    repo_key, issue_number, agent_name, _guard_scene,
                    _a2a_ctx_key, exclude_seq=_exclude_seq)
                if _active:
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_guard_skip_response(
                            repo_key, issue_number, agent_name, _guard_scene,
                            "active_dispatch", _active), _compensation_info),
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

        # 订阅感知 A2A 去重（event-routing-subscription-design.md §2.6）：
        # SRE 已配置订阅 → PR 合并事件触发的 A2A 交办视为重复，只推进 stage、不创建任务。
        # 但无 pr_number 的直接部署请求（Issue A2A 交办、非 PR 场景）不跳过，需正常创建任务。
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

        # Issue #5129：PR 锚点路径复用同一活跃事件防回声（去重键 = #pr_<n> + agent + context）。
        if _pr_anchor and not _force:
            _pr_existing_seq = _has_active_a2a_event(
                repo_key, _event_anchor_ref, agent_name,
                context_key=_a2a_ctx_key, degraded=_a2a_degraded)
            if _pr_existing_seq:
                log.info(f"A2A: duplicate skip — PR anchor {_event_anchor_ref} "
                         f"agent={agent_name} already has running event "
                         f"seq={_pr_existing_seq}")
                _release_sync_claim()
                return _a2a_stamp_degraded(_duplicate_a2a_skip_response(
                    agent_name, repo_key, _pr_existing_seq,
                    source_seq=_source_seq), _a2a_degraded)

        # 同 issue + 同 agent_type 的未完成 A2A 去重：
        # PR 合并后 QA 和 Issue Agent 可能同时触发 A2A → sre，导致重复创建部署任务。
        # 检查是否已有 running/dispatched 状态的同 agent A2A 事件，有则跳过。
        # Issue #587：去重判定键 = 事件活跃(running/dispatched)；已终态事件不阻断新交接
        # Issue #1667：去重键增加 context/idempotency_key 维度；命中活跃事件时支持
        #   queue=true（排队，前序终态后自动派发）/ force=true（立即新建事件）。
        # _force / _queue / _a2a_ctx_key 已在 #1770 派发门禁前解析。
        if issue_number:
            # Issue #2741：queue=true 命中 failed/cancelled/superseded 幂等键 → 入队重派。
            # 以旧终态事件为阻塞前序，旧事件置 superseded 后由终态钩子自动补派。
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
                            existing_seq=_queue_replay_old_seq, queue_seq=_reused_seq,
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
                        existing_seq=_queue_replay_old_seq, queue_seq=_rqseq,
                        source_seq=_source_seq,
                        message="terminal idempotency key hit; replay is queued and will be "
                                "dispatched automatically after the old event is superseded"),
                    _compensation_info), _a2a_degraded)
            _existing_seq = 0 if _round_dedup_active else _has_active_a2a_event(
                repo_key, f"#{issue_number}", agent_name, context_key=_a2a_ctx_key,
                degraded=_a2a_degraded)
            if _existing_seq and _force:
                log.info(f"A2A: force=true — bypass active-event dedup (issue=#{issue_number} "
                         f"agent={agent_name} existing_seq={_existing_seq})")
                _cancel_superseded_queued_a2a(
                    repo_key, f"#{issue_number}", agent_name, _a2a_ctx_key, "force=true",
                    degraded=_a2a_degraded)
            elif _existing_seq and _queue:
                # 审查修复②：排队落库改为「查重 + 插入」同一 db_lock/事务内原子完成，
                # 无 idempotency_key 的并发同上下文请求不会再产生多条排队行。
                # Issue #1948 / #1973：复用门禁前已解析的 _a2a_ref_seq，不再二次解析。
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
                # 审查修复①：覆盖「活跃判定 → 排队落库」竞态窗口——若前序在间隙内已终态，
                # 终态钩子已在本次写入前执行完，排队行将无人派发；此处立即对账兜底。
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
                # Issue #729：拦截响应携带原任务产物引用（task_ref/result_ref），
                # 下游凭引用可续接原任务产物，无需重新定位
                _release_sync_claim()
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _duplicate_a2a_skip_response(
                        agent_name, repo_key, _existing_seq, source_seq=_source_seq),
                    _compensation_info), _a2a_degraded)

        # 多任务模式：VOD A2A 交办时携带 is_subtask_mode → 持久化
        _is_subtask_mode = payload.get("is_subtask_mode", False)
        if _is_subtask_mode and issue_number:
            try:
                from src.api.session_store import set_subtask_mode
                set_subtask_mode(repo_key, f"#{issue_number}", True)
                log.info(f"A2A: subtask_mode enabled for issue=#{issue_number}")
            except Exception as _stm:
                log.warning(f"A2A: set_subtask_mode failed: {_stm}")

        # 子任务快速通道：A2A 携带 parent_issue → 持久化
        _parent_issue = payload.get("parent_issue", "")
        if _parent_issue and issue_number:
            try:
                from src.api.session_store import set_parent_issue
                set_parent_issue(repo_key, f"#{issue_number}", _parent_issue)
                log.info(f"A2A: parent_issue={_parent_issue} set for issue=#{issue_number}")
            except Exception as _pi:
                log.warning(f"A2A: set_parent_issue failed: {_pi}")

        # 立即创建 event（status=running），Agent 执行完再更新
        from src.domains.runtime.event_store import append_event
        # 从 tasks 表获取 Issue 真实标题（A2A 标题不能用 "A2A: agent" — Pipeline 列表需要显示 Issue 标题）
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
        # Issue #476：源事件 seq（触发本次交办的调用方事件；无 session 时为 0）。
# Issue #1948 / #1973：已在派发门禁前解析，复用同一值，保证门禁排除与落库引用一致。
        _a2a_payload = _attach_skipped_nodes(_copy_redispatch_markers({"repository": repository, "account": account, "issue_number": issue_number, "pr_number": pr_number, "context": context[:500], "source_seq": _source_seq, "is_subtask_mode": _is_subtask_mode, "parent_issue": _parent_issue, "carried_context": carried_context if (target_scene_id or carried_context) else {}, "engine_config": engine_config if (target_scene_id or engine_config) else None, "ref_seq": _a2a_ref_seq, "ref_seq_scope": _ref_seq_scope, "source_seq_scope": _source_seq_scope, "idempotency_key": _idem_key, "fingerprint": _fingerprint, "dispatch_fingerprint": _dispatch_fp}, payload), _skipped_nodes)
        # Issue #6104 复审：qa 复审分流信号（platform_skill / diff 文件清单）此前被
        # 白名单丢弃 → A2A 触发路径恒判 unknown。仅透传显式字段，不落任意 payload 键。
        _sig_ps = payload.get("platform_skill")
        if _sig_ps is not None:
            _a2a_payload["platform_skill"] = _sig_ps
        _sig_files = payload.get("_pr_diff_files")
        if isinstance(_sig_files, list) and _sig_files:
            _a2a_payload["_pr_diff_files"] = [str(_f) for _f in _sig_files if _f]
        # Issue #5168：补发事件的结构化标记/缺 PR 标识必须随事件落库
        # （context 文本仅保留，下游不再依赖其解析）。
        if _compensation_info:
            _a2a_payload["compensated_by"] = _compensation_info.get("compensated_by")
            _a2a_payload["source_event_seq"] = int(_compensation_info.get("source_event_seq") or 0)
            if _compensation_info.get("source_pr_number_missing"):
                _a2a_payload["source_pr_number_missing"] = True
        # Issue #5260：显式后续语义放行标记落库——排队 drain / 派发入口据此
        # 跳过终态守卫，保证 closed Issue 的合法后续交办不被二次短路。
        if _closed_followup:
            _a2a_payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
        # Issue #4429：请求级 STRICT 覆盖落库（重派/接管读快照时仍可还原）。
        if _ws_strict is not None:
            _a2a_payload["workspace_strict"] = _ws_strict
        # Issue #5034：qa 派发落被审 head sha（门禁侧据此与 PR 当前 head 对齐；
        # 只写显式字段，`_copy_redispatch_markers` 不会透传任意 payload 键）。
        if agent_name == "qa":
            _rhead = str(payload.get("_review_head_sha") or "").strip()
            if _rhead:
                _a2a_payload["_review_head_sha"] = _rhead
            # Issue #5132：qa 事件落门禁判定标记（allow 也可查，便于追溯
            # 「本轮为何未被幂等跳过」）。
            if _qa_review_gate:
                _a2a_payload.update(qa_review_gate_markers(_qa_review_gate))
        # Issue #5034 R2：coding 派发落本轮 verdict 维度，供幂等键
        # (repo, pr, head_sha, verdict) 在后续重复触发时精确命中。仅在
        # verdict_fail_dispatch（本轮派发依据）时写；head_mismatch 等 fail-open
        # 分支的 verdict 不是本次派发依据，不得污染幂等键。
        if agent_name == "coding" and _qa_gate_markers:
            _a2a_payload.update(_qa_gate_markers)
        # Issue #7179：a2a_event 派发业务幂等键（repo, pr, head_sha；无 head 时由
        # 派发层回落事件 seq）。仅在常规交办时登记——force / 显式补发 / 幂等键重派 /
        # 同 head 仅评论整改各自有合法后续语义，不能被并发闸吞掉。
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
        except Exception as _dk_e:  # noqa: BLE001 - 幂等键计算失败不阻断交办
            log.warning(f"A2A #7179: dispatch key build failed (allow): {_dk_e}")
        if _event_anchor and not _force:
            # Issue #1770（审查 P4）：门禁复查 + 事件落库在同一 db_lock 内原子完成，
            # 消除并发同键「查询都未命中 → 双落库」的 TOCTOU。
            # Issue #5129：PR 锚点同样走该原子门禁（去重键落地为 #pr_<n>）。
            from src.api.a2a_dispatch_guard import (
                append_guarded_a2a_event, ISSUE_NODE_INFLIGHT_REASON,
                CODING_NODE_INFLIGHT_REASON)
            _guard_kind, _guard_result = append_guarded_a2a_event(
                repo_key, _event_anchor, agent_name, _event_scene,
                title=_a2a_title, summary=f"A2A: → {agent_name}",
                payload=_a2a_payload, actor=account, status="running",
                context_key=_a2a_ctx_key, idempotency_key=_idem_key,
                exclude_seq=_exclude_seq, fingerprint=_dispatch_fp,
                dispatch_key=_a2a_dispatch_key,
                entity_type=("pull_request" if _pr_anchor else ""),
                skill=skill_name, allow_round_supersede=not _queue)
            # Issue #6892：Issue 级在途互斥命中时，queue=true 不得入队——入队会再落
            # 一个 queued issue 节点，同单在途数变 2（原双节点缺陷在排队下重现）。
            # 直接走下方拒绝分支，待旧节点终态后由调用方重派。
            # Issue #7120：编码在途互斥同为硬互斥（入队会再落一条在途编码事件）。
            # Issue #6892 回归：append_guarded_a2a_event 的返回契约是 (kind, value)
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
                # Issue #5119 P2：显式 queue=true 时不硬拒跨通道冲突，落 queued 行，
                # 等持守卫的前序终态后由 drain 补派（避免合法 handoff 断链）。
                _holder_seq = int(_guard_dict.get("seq") or 0)
                if _holder_seq > 0:
                    # Issue #6540：qa 复审排队时须随队列 payload 透传复审门禁标记，
                    # 否则 drain 补派后丢失 rectification_source 审计留痕。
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
                               "duplicate_fingerprint", "duplicate_dispatch_key",
                               "cross_channel_active"):
                if _guard_kind == "duplicate_dispatch_key":
                    log.info(f"A2A #7179: duplicate (repo,pr,head) dispatch collapsed "
                             f"repo={repo_key} pr={_pr_anchor or pr_number} "
                             f"agent={agent_name} existing_seq="
                             f"{(_guard_dict or {}).get('seq') or 0}")
                # 门禁未派发本次交办 → 释放锚占位，避免空占位挡住后续重派。
                _release_sync_claim()
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, _event_anchor, agent_name, _event_scene,
                        _guard_kind, _guard_result), _compensation_info),
                    _a2a_degraded)
            seq = _guard_result
        else:
            _force_guard_claimed = False
            if issue_number and _force:
                # Issue #5119 P1：force 允许越过门禁，但不能静默复现双通道重叠。
                # 仍尝试抢占阶段守卫：抢到则落库后回填 seq（后续非 force 派发可见）；
                # 抢不到（已有 issue_updated/a2a 在跑）显式落豁免审计后照常强制派发。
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
            # Issue #544 L2：并发窗口内撞唯一索引 → 返回已有事件（与前置查询同语义）
            _bind_sync_claim(-seq)
            _dup = find_event_by_idempotency_key(repo_key, _idem_key) or {
                "seq": -seq,
                "status": "",
                "agent_type": agent_name,
                "issue_id": _event_anchor_ref,
            }
            log.info(f"A2A: idempotent race hit key={_idem_key} seq={-seq}, return existing event")
            return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                _dup, agent_name=agent_name, source_seq=_source_seq), _a2a_degraded)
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

        # Issue #2741：重派成功 → 旧终态事件标记 superseded 留痕（含 superseded_by_seq）。
        if _replay_supersede_seq and seq > 0:
            _a2a_supersede_old_event(
                repo_key, _replay_supersede_seq, seq,
                "force replay terminal idempotency key" if _force
                else "default replay terminal idempotency key")

        # Issue #2792：跳步事件已落库 → 在 Issue 上向用户显式提醒（失败不阻断交办）。
        # Issue #5183：合法跳步白名单（部署/发布类）只落事件链，不发用户提醒。
        if _skipped_nodes and not _legal_skip:
            await _notify_skipped_nodes(
                repo_key, repository, issue_number, agent_name,
                _skipped_nodes, scene_id=_event_scene, source_seq=seq)

        # Issue #1770：短时间窗内同 Issue/PR 锚点同目标 agent 多次派发 → 告警日志。
        if _event_anchor:
            try:
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                detect_dispatch_storm(repo_key, _event_anchor, agent_name, upcoming=0)
            except Exception as _storm_e:
                log.warning(f"A2A #1770: storm detection failed: {_storm_e}")

        # 请求级三态：显式 false 必须保留（覆盖 env=1），未传才交给环境变量。
        from src.domains.runtime.engine.takeover_window import request_allow_queue
        _allow_queue_req = request_allow_queue(body.allow_queue, body.payload)
        _dispatch_result = run_a2a_dispatch(
            repo_key, seq, agent_name, evt,
            skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
            runtime_id=runtime_id or 0, backend=backend,
            # Issue #5129：PR 锚点按 #pr_<n> 维度派发；issue_number 语义保持真实 Issue 号。
            issue_number=issue_number, repository=repository,
            ref_seq=_a2a_ref_seq,
            # Issue #2816 复审：入口已按 _force 做过终态短路；派发入口的同款
            # 复查必须继承 force 语义，否则人工强制派发会在第二道门被拦回。
            # 同时透传入口已算好的 guard 结果，避免在事件循环内二次同步读 VCS。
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
        # Issue #6820 A：错档在任务入队前拒绝，返回可重试结构化信封，不落普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected before enqueue: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as e:
        log.warning(f"A2A: failed to start agent execution: {e}")
        # 事件已创建（running）但执行启动失败 → 立即置 failed，防卡 running 僵尸
        # Issue #418：try 兜底早退统一走 _fail_event（原裸 update_event_status 无诊断字段）
        if seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _fail_event(
                    seq, f"A2A 派发启动异常: {str(e)[:150]}",
                    diag={"phase": "dispatch", "code": "a2a_dispatch_exception",
                          # Issue #6003：入口启动异常未经过补偿，只标人工重派，
                          # compensation_attempted=False 避免谎称「自动补偿已用尽」。
                          "manual_redispatch_required": True,
                          "compensation_attempted": False,
                          "compensation_exhausted": False,
                          "suggested_command": manual_redispatch_hint(seq)})
            except Exception:
                pass
        _startup_error = e

    if _startup_error is not None:
        # Issue #7247：启动异常一律按 failed 回报，不再退化到 ok/seq=0。事件已创建
        # （seq>0）时保留 event_seq 并回读 failure_info；事件未创建（seq=0）时标
        # dispatch_outcome=not_dispatched，调用方据此区分「已派发但失败」与「未派发」。
        _failed_seq = int(seq or 0)
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                # Issue #7269：失败信封必须自带 `ok=false` 与 `reason`，调用方
                # 只读顶层即可判定失败并定位异常类型，不必回查 failure_info。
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
         # Issue #7178：新事件即新一轮，未复用；被取代的旧在途事件显式回传。
         "reused": False,
         "superseded_old": [int(s) for s in (_a2a_payload.get("superseded_old") or [])],
         "handoff_result": _handoff_result_of("ok", seq)}, _compensation_info),
        _a2a_degraded)
