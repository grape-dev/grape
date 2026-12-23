"""A2A 事件派发（可被 POST /api/a2a 与排队 drain 共用）。

Issue #1667：排队（queue）语义需要在前序事件终态后重新派发排队事件，
把原 webhook.py 内联的派发逻辑抽到本模块，避免 webhook ↔ event_pipeline
循环依赖，并保证正常路径与排队路径使用同一套派发实现。
"""
import os
from concurrent.futures import ThreadPoolExecutor
from src.kernel.config import log
from src.kernel.db_registry import db_lock_held
from src.kernel.issue_ident import native_issue_number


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
            from src.api.event_store import update_event_status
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
                              message: str, **extra) -> dict:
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
    resp.update(extra)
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
    from src.api.pipeline_config import get_node_by_tag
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
                    from src.api.event_store import merge_event_payload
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
            from src.api.event_store import merge_event_payload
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
        from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
        with _es_lock:
            _c = _es_db.cursor()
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
        from src.api.event_store import update_event_status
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
                        from src.api.event_store import update_event_status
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
                        from src.api.event_store import update_event_status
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
                        from src.api.event_store import update_event_status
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

    from src.api.event_store import find_terminal_event_replay, is_event_reissue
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
                    from src.api.event_store import update_event_status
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
        from src.api.event_store import _content_key as _content_key_fn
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
                from src.api.event_store import update_event_status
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
                    from src.api.event_store import update_event_complete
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
            from src.api.pipeline_config import get_node_by_tag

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
                    from src.api.event_pipeline import _fail_event
                    _fail_event(seq, _a2a_gate_fail, diag=_dispatch_fail_diag(
                        "a2a_scene_selector_zero_hit", agent_name=agent_name,
                        phase="dispatch", ref_seq=ref_seq, retryable=True,
                        suggested_action=(
                            "确认场景节点绑定的 selector 能命中在线引擎，或改用池绑定后重试")))
                except Exception:
                    from src.api.event_store import update_event_status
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
                    from src.api.event_store import update_event_status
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
        db, db_lock = db_pair("runtime")
        with db_lock:
            row = db.cursor().execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? "
                "ORDER BY created_at DESC LIMIT 1", (int(event_seq),)).fetchone()
        return str((row[0] if row else "") or "")
    except Exception as e:  # noqa: BLE001 - 任务反查失败不掩盖派发结果
        log.warning(f"clarify continuation: task lookup failed seq={event_seq}: {e}")
        return ""


def _resolve_continuation_target(repo_key: str, issue_number, context: str) -> dict:
    """解析续跑目标（当前阶段节点 + 场景 + 技能）——与 A2A 调用方携带的信息同源。"""
    from src.api.pipeline_config import get_node_by_tag
    from src.api.session_store import get_issue_scene, get_issue_stage

    _sentinels = ("", "pending_review", "done", "cancelled", "failed",
                  "awaiting_input", "resume", "bot_takeover", "issue_closed")
    st = get_issue_stage(repo_key, f"#{issue_number}") or {}
    target = str(st.get("owner_agent") or st.get("stage") or "").strip()
    if target in _sentinels:
        # 人工态 stage（awaiting_input 等）不是可派发节点：回退到最近真实 agent。
        target = ""
        try:
            from src.api.event_store import get_events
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
            from src.api.event_store import update_event_status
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
