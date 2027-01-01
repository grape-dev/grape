from __future__ import annotations

from typing import Callable

from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.domains.runtime.routes import events as ev


def _redispatch_query_candidate_rows(c, tag, scope_extra, scope_params, require_remote):
    sql = (
        "SELECT ar.id, ar.credential_id FROM agent_runtimes ar "
        "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
        "AND (ec.tag=? OR ec.tag='all') "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ar.status='online' AND ar.healthy=1"
        + (" AND ar.credential_id > 0" if require_remote else "")
        + (scope_extra or "")
        + " ORDER BY ar.busy_slots ASC, ar.id ASC"
    )
    c.execute(sql, (tag, *(scope_params or [])))
    return c.fetchall() or []


def _redispatch_evaluate_candidate_rows(rows):
    ids, by_id = [], {}
    for row in rows or []:
        try:
            rid = int(row[0] or 0)
        except (TypeError, ValueError):
            continue
        if rid and rid not in by_id:
            ids.append(rid)
            by_id[rid] = row
    if not ids:
        return None, {"status": "no_candidate", "runtime_id": 0,
                      "reason_code": "no_candidates", "reason_codes": [],
                      "blocked": [], "candidates": []}
    from src.domains.runtime.engine.dispatch_decision import select_dispatchable_candidate
    from src.domains.runtime.public import machine_health_capacity_reader
    sel = select_dispatchable_candidate(
        ids, allow_compute=False,
        provider_capacity_reader=machine_health_capacity_reader)
    rid = int(sel.get("runtime_id") or 0)
    if rid and rid in by_id:
        return by_id[rid], {
            "status": "selected", "runtime_id": rid,
            "reason_code": "eligible", "reason_codes": [],
            "blocked": list(sel.get("blocked") or []),
            "candidates": list(sel.get("candidates") or []),
        }
    return None, {
        "status": "blocked", "runtime_id": 0,
        "reason_code": sel.get("reason_code") or "dispatch_blocked",
        "reason_codes": list(sel.get("reason_codes") or []),
        "blocked": list(sel.get("blocked") or []),
        "candidates": list(sel.get("candidates") or []),
    }


def _redispatch_merge_selection_info(primary, fallback):
    if primary.get("status") == "blocked" and fallback.get("status") == "blocked":
        merged = dict(primary)
        blocked = list(primary.get("blocked") or [])
        seen = {b.get("runtime_id") for b in blocked}
        for item in fallback.get("blocked") or []:
            if item.get("runtime_id") not in seen:
                blocked.append(item)
                seen.add(item.get("runtime_id"))
        candidates = list(primary.get("candidates") or [])
        seen_candidates = {c.get("runtime_id") for c in candidates}
        for item in fallback.get("candidates") or []:
            if item.get("runtime_id") not in seen_candidates:
                candidates.append(item)
                seen_candidates.add(item.get("runtime_id"))
        codes = list(primary.get("reason_codes") or [])
        for code in fallback.get("reason_codes") or []:
            if code not in codes:
                codes.append(code)
        merged["blocked"] = blocked
        merged["candidates"] = candidates
        merged["reason_codes"] = codes
        merged["reason_code"] = codes[0] if codes else merged.get("reason_code")
        return merged
    if primary.get("status") == "no_candidate":
        return fallback
    if fallback.get("status") == "blocked":
        return fallback
    return primary


def _redispatch_select_engine_row(c, tag, scope_extra="", scope_params=(),
                                  require_remote=False, allow_local_fallback=False):
    row, info = _redispatch_evaluate_candidate_rows(
        _redispatch_query_candidate_rows(
            c, tag, scope_extra, scope_params, require_remote))
    if row or not allow_local_fallback:
        return row, info
    local_row, local_info = _redispatch_evaluate_candidate_rows(
        _redispatch_query_candidate_rows(
            c, tag, scope_extra, scope_params, False))
    if local_row:
        return local_row, local_info
    return None, _redispatch_merge_selection_info(info, local_info)


def _redispatch_record_selection(state, info):
    if isinstance(getattr(state, "_binding_info", None), dict) and info:
        state._binding_info["engine_selection"] = info


def _redispatch_loop_binding(repo_key, issue_id, agent_type, user_id=0):
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_loop_scene,
    )
    scene, scene_uid, scene_err = private_repo_loop_scene(
        repo_key, issue_id=str(issue_id or ""))
    return scene, int(user_id or scene_uid or 0), str(agent_type or ""), scene_err


def _redispatch_load_and_authorize(state):
    _event_type_from_evt = _fold = _fold_detail = _fold_num = _last = check_fold_terminal = enqueue_task = fold_terminal_skip_result = None
    get_meta_value = native_issue_number = None
    import json as _json
    state._json = _json
    from src.kernel.session_manager import db_lock
    state.db_lock = db_lock
    state.db = ev._rt_db
    from src.domains.runtime.engine.service import requeue_task, get_task, enqueue_task, update_task_status
    state.requeue_task = requeue_task
    state.get_task = get_task

    try:
        from src.domains.mgmt.public import get_meta_value, set_meta_value
        state.set_meta_value = set_meta_value
        _last = get_meta_value(f"redispatch:{state.seq}") or ""
        if _last:
            import time as _time
            state._time = _time
            try:
                if state._time.time() - float(_last) < 30 and not state.skip_debounce:
                    raise ev.HTTPException(status_code=409, detail={"code": 409, "message": "已重新派发过，请 30s 后再试"})
            except ValueError:
                pass
    except ev.HTTPException:
        raise
    except Exception:
        pass

    state.evt = ev._load_event(state.seq)

    # 6190：事件行 event_type 是复派发快照的真值；旧任务行在历史 a2a 复派发中可能为空，
    # 不可用空串覆盖事件行，否则 DEVOPS_EVENT_TYPE 随本机直连/快照重建丢失。
    from src.domains.runtime.pipeline.event_pipeline import event_type_from_evt as _event_type_from_evt
    state._evt_row_type = _event_type_from_evt(state.evt)

    from src.api.deps import check_repo_write_access
    check_repo_write_access(state.user, state.evt.get("repo_key", "") or "", "repo.task.cancel")

    # 2075：已折叠终结的 Issue 拒绝重派/重放（覆盖人工补发路径）。守卫放在
    # 鉴权之后——未授权请求不得先拿到 409 与承载 PR 信息，也不得先写 skip 审计。
    try:
        from src.domains.runtime.pr_issue_auto_close import (
            check_fold_terminal, fold_terminal_skip_result)
        from src.kernel.issue_ident import native_issue_number
        _fold_num = native_issue_number(state.evt.get("issue_id"))
        if _fold_num:
            _fold = check_fold_terminal(state.evt.get("repo_key", "") or "", _fold_num,
                                        state.evt.get("agent_type", "") or "",
                                        detail_prefix=f"redispatch seq={state.seq}")
            if _fold:
                _fold_detail = fold_terminal_skip_result(
                    _fold, state.evt.get("agent_type", "") or "", seq=state.seq, status="rejected")
                _fold_detail.update({
                    "code": 409,
                    "message": "该 Issue 已折叠终结（承载 PR 已合入），拒绝重派",
                })
                raise ev.HTTPException(status_code=409, detail=_fold_detail)
    except ev.HTTPException:
        raise
    except Exception as _fold_e:
        ev.log.warning(f"[redispatch] folded-terminal check failed: {_fold_e}")
    return False, None


def _redispatch_self_loop_and_dedup_guards(state):

    # 5207：无关联任务的路径也带默认绑定信息（有任务时下面按快照刷新）。
    _ = _blk = _cid4088 = _comment_evt_types_4088 = _evt_type_4088 = _gate4088 = _hit4088 = _msg = None
    _pj4088 = _pl_4088 = _prk4088 = _prov4088 = _self_service = _takeover_issue_id = _tko_issue_id = _tko_issue_raw = None
    _tko_repo_key = _tko_sess = _xid4088 = active_takeover_for = comment_dispatch_guard_allows_redispatch = None
    _, state._binding_info = ev._refresh_task_binding(None, state.evt, state.refresh_binding)

    # 2547：旧版入口审计留痕已移至出口包装（成功 redispatch/失败 redispatch_failed
    # 复用与快照重建、终态重建、无关联任务重触发等分支全部收敛到这一处，避免只在
    # 某个分支加判定而漏掉其余出口（重派会与本地接管会话双写同一 worktree）。

    _tko_repo_key = state.evt.get("repo_key", "") or ""
    _tko_issue_raw = state.evt.get("issue_id", "") or ""
    if _tko_repo_key and _tko_issue_raw:
        _tko_issue_id = ""
        _tko_sess = None
        try:
            from src.domains.runtime.engine.takeover import active_takeover_for
            from src.domains.runtime.pipeline.event_pipeline import _takeover_issue_id
            _tko_issue_id = _takeover_issue_id(_tko_issue_raw)
            _tko_sess = active_takeover_for(_tko_repo_key, _tko_issue_id) if _tko_issue_id else None
        except Exception as _tko_e:
            ev.log.warning(f"[redispatch] takeover guard check failed (allow): {_tko_e}")
        if _tko_sess:
            ev.log.info(f"[redispatch] seq={state.seq} blocked: {_tko_repo_key}{_tko_issue_id} "
                     f"under active takeover {_tko_sess.get('id')} "
                     f"(agent={_tko_sess.get('agent_type')})")
            raise ev.HTTPException(status_code=409, detail={
                "code": 409,
                "message": "接管进行中，已拦截重派（already_taken_over）",
                "takeover_id": _tko_sess.get("id") or "",
            })

    # 1.0a）自循环回声禁止经重派复活。
    # 判定按本条事件现算，与首派同源：操作者命中 bot 名单（路径 A）或 user-token 仓里
    # 操作者与主机账号同源且有在跑任务（路径 B）→ 拦；此外内容命中代发台账 → 拦
    # （该内容是我们代发的，与操作者无关）。留痕只在判据此刻不可用时兜底，不因同一
    # Issue 的历史留痕封禁同类型的正常事件。
    #
    # 4965：拦截命中时提供 owner/维护者的受控清除分支
    # （clear_self_loop=True + 必填 reason + 仓库 owner/维护者强校验）。被拦事件无 agent_task，

    # 重派只能走 no-task 的 run_pipeline(replay=True)，故向本次重放传一次性放行坐标打破
    # 「清除等重派成功 / 重派等清除标记」死锁（详见 _self_loop_replay_bypass）；重派成功后
    # 再由 _run_redispatch 调 _finalize_self_loop_clear 清除标记并写审计（失败路径不删标记，
    # 无需补偿，避免「已清除未重派」半完成态）。
    # 未携带清除意图的调用仍 409 拒绝，并在错误体携带自助入口标识。
    _blk = ev._self_loop_block_info(state.evt)
    state._clear_authorized = False
    if _blk.get("blocked"):
        _self_service = ev._self_service_detail(state.seq, state.evt, state.user, _blk)
        if state.clear_self_loop:
            if not _self_service.get("allowed"):
                raise ev.HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "repo_role_required",
                    "message": "仅该事件所属仓库的 owner/维护者可清除自循环标记并重派",
                    "self_service": _self_service,
                })
            if not (state.reason or "").strip():
                raise ev.HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "reason_required",
                    "message": "清除自循环标记前必须填写原因",
                    "self_service": _self_service,
                })
            state._clear_authorized = True
        else:
            _msg = (("事件操作者为平台账号（" + (_blk.get("reason") or "") + "），重派会复活自循环"
                     "；仓库 owner/维护者可填原因受控清除后重派")
                    if _blk.get("source") == "actor" else
                    "事件曾被自循环检测拦截（" + (_blk.get("reason") or "") + "），重派需管理台人工处置"
                    if _blk.get("source") == "event_skipped" else
                    "事件内容为系统代发（台账命中），重派会复活自循环，已拒绝")
            raise ev.HTTPException(status_code=409, detail={
                "code": 409, "message": _msg, "self_service": _self_service,
            })

    # 1.0b）4088：评论族事件重派的派发幂等守卫——(repo, agent, comment_id)
    # 命中且 event_seq 不同（跨 seq 重放）→ 拒绝重派并回显命中事件 seq（该评论
    # 已有首派事件，重复重派会再次送达同一 Agent 产生重复回执）；同 seq（本事件
    # 自身恢复）放行。无 cid / 非评论事件不拦截。
    _redispatch_comment_dispatch_guards(state)
    return False, None


def _redispatch_comment_dispatch_guards(state):
    try:
        _evt_type_4088 = state.evt.get("event_type", "") or ""
        from src.domains.runtime.pipeline.event_pipeline import (
            _COMMENT_EVENT_TYPES as _comment_evt_types_4088,
        )
        if _evt_type_4088 in _comment_evt_types_4088:
            _pl_4088 = state.evt.get("payload") or {}
            if isinstance(_pl_4088, str):
                try:
                    import json as _pj4088
                    _pl_4088 = _pj4088.loads(_pl_4088)
                except Exception:
                    _pl_4088 = {}
            if isinstance(_pl_4088, dict):
                from src.kernel.repo_key import parse_repo_key as _prk4088
                from src.kernel.outbound_ledger import extract_event_content_id as _xid4088
                _prov4088 = _prk4088(state.evt.get("repo_key", "") or "")[0]
                _cid4088 = _xid4088(_prov4088, _pl_4088)
                if _cid4088:
                    from src.domains.runtime.event_store import comment_dispatch_guard_allows_redispatch
                    _gate4088 = comment_dispatch_guard_allows_redispatch(
                        state.evt.get("repo_key", "") or "",
                        state.evt.get("agent_type", "") or "", _cid4088, state.seq)
                    if not _gate4088.get("allowed"):
                        _hit4088 = int(_gate4088.get("hit_seq") or 0)
                        ev.log.info(f"[redispatch] seq={state.seq} blocked: comment_id={_cid4088} "
                                 f"already dispatched at seq={_hit4088} (duplicate_comment_dispatch)")
                        raise ev.HTTPException(status_code=409, detail={"code": 409,
                            "message": f"重复评论派发：comment_id={_cid4088} 已有派发事件 "
                                       f"seq={_hit4088}，请改为重派该事件",
                            "idempotent": True, "idempotent_hit_seq": _hit4088})
                    if _evt_type_4088 == "issue_comment":
                        from src.domains.runtime.comment_dispatch_ledger import (
                            canonical_issue_id as _canonical_issue_id,
                            comment_dispatch_allows_redispatch,
                            extract_source_comment_id)
                        _gate_ledger = comment_dispatch_allows_redispatch(
                            state.evt.get("repo_key", "") or "",
                            _canonical_issue_id(state.evt.get("issue_id", "") or ""),
                            state.evt.get("agent_type", "") or "", _cid4088, state.seq,
                            source_comment_id=extract_source_comment_id(_pl_4088))
                        if not _gate_ledger.get("allowed"):
                            _hit_seq = int(_gate_ledger.get("hit_seq") or 0)
                            _decision = str(_gate_ledger.get("decision") or "dispatched")
                            _hit_txt = str(_hit_seq) if _hit_seq > 0 else "unknown"
                            ev.log.info(f"[redispatch] seq={state.seq} blocked: "
                                        f"comment_id={_cid4088} decision={_decision} "
                                        f"hit_seq={_hit_txt} (comment dispatch ledger)")
                            if _decision == "stale":
                                _newer_cid = str(
                                    _gate_ledger.get("newer_comment_id")
                                    or _gate_ledger.get("stale_by_comment_id") or "")
                                _message = (
                                    f"旧件重派被拒绝：comment_id={_cid4088} 为同链旧件，"
                                    f"已有更晚评论 comment_id={_newer_cid or 'unknown'}"
                                    f"（已派发事件 seq={_hit_txt}）")
                                _detail = {
                                    "code": 409, "message": _message,
                                    "idempotent": True,
                                    "idempotent_hit_seq": _hit_seq,
                                    "decision": "stale",
                                    "newer_comment_id": _newer_cid,
                                    "stale_by_comment_id": str(
                                        _gate_ledger.get("stale_by_comment_id")
                                        or _newer_cid),
                                }
                            else:
                                _message = (
                                    f"重复评论派发：comment_id={_cid4088} 已有派发事件 "
                                    f"seq={_hit_txt}，请改为重派该事件")
                                _detail = {
                                    "code": 409, "message": _message,
                                    "idempotent": True,
                                    "idempotent_hit_seq": _hit_seq,
                                    "decision": _decision,
                                }
                            raise ev.HTTPException(status_code=409, detail=_detail)
    except ev.HTTPException:
        raise
    except Exception as _e4088:
        ev.log.warning(f"[redispatch] comment dispatch guard check failed (allow-through): {_e4088}")


def _redispatch_prepare_replay_task(state):

    # 1.5）onboarding 主事件重派 → 任务级自愈（46 重构后兼容）：
    #     历史 onboarding_exp/onboarding_explore 事件仍可能被 redispatch；onboarding 后端已改为「按模板创建标准任务」，
    #     旧事件映射到新任务 type（onboarding_exp→experience，onboarding_explore→dev）后走 retry_onboarding_task 补建。
    _onb_target = _owner = _repo = retry_onboarding_task = split_owner_repo = tr = None
    _onb_target = (
        "experience" if state.evt.get("event_type") == "onboarding_exp"
        else "dev" if state.evt.get("event_type") == "onboarding_explore" else ""
    )
    if _onb_target:
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.onboarding import retry_onboarding_task
        _owner, _repo = split_owner_repo(state.evt.get("repo_key", "") or "")
        ev.log.info(f"[redispatch] seq={state.seq} onboarding {_onb_target}: task-level retry, repo={state.evt.get('repo_key')}")
        state._res = retry_onboarding_task(state.evt.get("repo_key", "") or "", _owner, _onb_target)
        try:
            ev._mark_event_redispatched(state.seq, None, "onboarding 重建任务")
        except Exception:
            pass
        try:
            from src.domains.mgmt.public import set_meta_value as _smv
            state._smv = _smv
            import time as _time
            state._time = _time
            state._smv(f"redispatch:{state.seq}", str(state._time.time()))
        except Exception:
            pass
        if not (state._res or {}).get("ok"):
            raise ev.HTTPException(status_code=409, detail={"code": 409,
                "message": f"引导重派失败：{(state._res or {}).get('reason', 'unknown')}"})
        # 2547：引导重派为任务级自愈（无新 agent 任务）——回执 task_id=None
        # + note 说明，不再用 "(new)" 占位冒充任务 id。
        return True, ev._redispatch_success(None, (state._res or {}).get("seq", 0), original_seq=state.seq,
                                   note="onboarding 重派走任务级自愈重建，不产生新 agent 任务（task_id 为空）",
                                   **ev._redispatch_binding_extra(state._binding_info))

    state.task_id = ""
    with state.db_lock:
        state.c = state.db.cursor()
        state.c.execute("SELECT id, status, runtime_id FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (state.seq,))
        tr = state.c.fetchone()
        if tr:
            state.task_id, state.task_status, state._orig_rid = tr[0], tr[1] or "", tr[2] or 0
    # 521：回执 task_id 一律返回收敛后实际有效任务（queued 复用=原 ID，终态重建=新 ID）
    state._effective_task_id = state.task_id
    state._effective_engine_id = state._orig_rid if tr else 0
    # 4412（QA 第二轮）：终态重建时保存被取代的旧任务快照，供 retry_preview
    # 保留历史 attempt/幂等键（见 _redispatch_success.prior_task）。
    state._prior_task = None

    return False, None


def _redispatch_local_only_branch(state):
    if not state.local_only:
        return False, None
    _stopped, _value = _redispatch_local_only_prepare(state)
    if _stopped:
        return True, _value
    return _redispatch_local_only_finish(state)


def _redispatch_converge_completed_task(state):
    if not state.task_id or str(state.task_status or "") != "completed":
        return False, None
    _evt_status = str((state.evt or {}).get("status") or "")
    if _evt_status not in ("pending", "running", "dispatched"):
        return False, None
    from src.domains.runtime.engine.service import converge_event_to_task
    _conv = converge_event_to_task(state.task_id)
    if str(_conv.get("status") or "") == "failed":
        raise ev.HTTPException(status_code=500, detail={"code": 500,
            "message": f"重派收敛失败：事件 {state.seq} 仍未终态（关联任务已完成）"})
    _after = str(_conv.get("event_status_after") or "completed")
    ev.log.info(f"[redispatch] seq={state.seq} task={state.task_id} already completed; "
                f"converged event -> {_after} (no task rebuild)")
    return True, ev._redispatch_success(
        state.task_id, state.seq,
        note=f"事件关联任务已完成（{state.task_id}），按任务终态收敛为 {_after}，未重建任务",
        event_status=_after)


def _redispatch_task_dispatch(state):
    if state.task_id and state.task_status in ('dispatched', 'running'):
        _stopped, _value = _redispatch_running_plugin(state)
        if _stopped:
            return True, _value
        return _redispatch_running_after_plugin(state)
    if state.task_id and state.task_status == 'queued':
        return _redispatch_queued_task_reuse(state)
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
    state.is_plugin_mode = is_plugin_mode
    if state.task_id:
        return _redispatch_reuse_task(state)
    return _redispatch_rebuild_without_task(state)


def _redispatch_finalize(state):
    from src.domains.runtime.event_store import reset_event_terminal
    state.reset_event_terminal = reset_event_terminal
    state.reset_event_terminal(state.seq)

    # 2508：人工重派后重签任务级 tk_，不复用旧任务快照 token。
    from src.domains.runtime.engine.service import reissue_task_session_token
    state.reissue_task_session_token = reissue_task_session_token
    state._tok_reissue = state.reissue_task_session_token(state._effective_task_id, clear_on_failure=False)

    try:
        from src.domains.mgmt.public import set_meta_value
        state.set_meta_value = set_meta_value
        import time as _time
        state._time = _time
        state.set_meta_value(f"redispatch:{state.seq}", str(state._time.time()))
    except Exception:
        pass

    ev.log.info(f"[redispatch] seq={state.seq} binding source={state._binding_info.get('binding_source')} "
             f"skill={state._binding_info.get('effective_skill') or '-'} "
             f"engine={state._effective_engine_id or '-'} "
             f"engine_source={state._binding_info.get('engine_source') or '-'} "
             f"degraded={int(bool(state._binding_info.get('binding_degraded')))}")
    ev.log.info(f"[redispatch] seq={state.seq} repo={state.evt['repo_key']} agent={state.evt['agent_type']} task={state._effective_task_id} by={state.user.get('username','')}")
    ev._mark_reissue_success(state.seq)
    # 2547：回执真实——只返回真实任务 id；空则 None（附 note），不再 "(new)" 占位
    if not state._effective_task_id:
        return True, ev._redispatch_success(None, state.seq,
                                   note="重派未产生新 agent 任务（事件级/引导级重建路径）",
                                   token_reissued=bool(state._tok_reissue.get("token")),
                                   token_snapshot=state._tok_reissue.get("snapshot"),
                                   **ev._redispatch_binding_extra(state._binding_info, state._effective_engine_id))
    return True, ev._redispatch_success(state._effective_task_id, state.seq,
                               prior_task=state._prior_task,
                               token_reissued=bool(state._tok_reissue.get("token")),
                               token_snapshot=state._tok_reissue.get("snapshot"),
                               **ev._redispatch_binding_extra(state._binding_info, state._effective_engine_id))


def _redispatch_local_only_prepare(state):
    _evt_lq = _lq_reused = _remote_runtime_ready = _rh = clq = None
    if not state.task_id:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "无关联任务，无法本机重试"})
    state.old = state.get_task(state.task_id)
    if not state.old:
        raise ev.HTTPException(status_code=404, detail={"code": 404,
            "message": "关联任务不存在，无法本机重试"})
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    # 6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    state._orig_rid = state.old.get("runtime_id") or 0
    if not state._orig_rid:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原任务未绑定引擎（runtime_id=0），无法本机重试"})
    _local_repo = state.old.get("repo_key") or state.evt.get("repo_key") or ""
    _local_uid = state.old.get("user_id") or 0
    if _local_repo:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_filter_runtime,
            private_repo_loop_scene,
            repo_is_private,
        )
        if repo_is_private(_local_repo):
            _local_scene, _local_scene_uid, _local_scene_err = private_repo_loop_scene(
                _local_repo, issue_id=state.old.get("issue_id") or "")
            if _local_scene_err:
                ev.log.warning(
                    f"[redispatch] seq={state.seq} local_only private repo {_local_repo} "
                    f"scene resolve failed reason_code={_local_scene_err}")
                raise ev.HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": (f"私有仓库 {_local_repo} 的 Loop 场景解析失败"
                                f"（reason_code={_local_scene_err}），"
                                f"禁止本机重试到未授权引擎"),
                })
            _local_agent = state.old.get("agent_type") or state.evt.get("agent_type") or ""
            state._orig_rid, _local_reason = private_repo_filter_runtime(
                state._orig_rid, _local_repo,
                user_id=_local_uid or _local_scene_uid,
                enforce_loop=True, scene_id=_local_scene,
                agent_type=_local_agent,
                pool_engine_ids=state.old.get("pool_engine_ids") or "",
                pool_selector=state.old.get("pool_selector") or "",
                log_fn=ev.log.warning,
                context=f"[redispatch] seq={state.seq} local_only")
            if _local_reason:
                raise ev.HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": (f"私有仓库 {_local_repo} 的专属 workagent 授权校验失败"
                                f"（reason_code={_local_reason}），"
                                f"禁止本机重试到未授权引擎"),
                })
    from src.domains.runtime.engine.service import runtime_credential_id, _remote_runtime_ready
    state.runtime_credential_id = runtime_credential_id
    try:
        with state.db_lock:
            state.c = state.db.cursor()
            state.c.execute("SELECT status, healthy FROM agent_runtimes WHERE id=?", (state._orig_rid,))
            _rh = state.c.fetchone()
    except Exception:
        _rh = None
    if not _rh or (_rh[0] or "") != "online" or not _rh[1]:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原执行机器不可用（引擎下线或不健康），无法本机重试"})
    state._cid = state.runtime_credential_id(state._orig_rid) or 0
    if state._cid > 0 and not _remote_runtime_ready(state._orig_rid):
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原执行机器不可用（远端引擎失联），无法本机重试"})

    # 521：旧任务仍为 queued → 同事务原子复用原任务行（同机重派不新建副本，
    # 避免"旧 queued 行 + 新 queued 行"双可领取副本）。UPDATE 带 status='queued' 守卫，
    # 窗口期被领取（rowcount=0）则落到下方快照重建分支按新状态处理，不留半状态。
    if (state.old.get("status") or "") == "queued":
        with state.db_lock:
            clq = state.db.cursor()
            clq.execute(
                "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
                "WHERE id=? AND status='queued'",
                (int(state._orig_rid or 0), state.task_id))
            _lq_reused = clq.rowcount > 0
            if _lq_reused:
                ev._apply_refreshed_binding_to_row(clq, state.task_id, state.old, state._binding_info)
            state.db.commit()
        if _lq_reused:
            if state._cid == 0:
                try:
                    from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                    state._execute_agent = _execute_agent
                    state.start_direct_agent = start_direct_agent
                    from src.domains.runtime.engine.engine_select import engine_name as _en
                    state._en = _en
                    from src.kernel.repo_key import from_repo_key as _frk
                    state._frk = _frk
                    state._be = state._en(state._orig_rid) or ""
                    state._rk = state.old.get("repo_key") or ""
                    _evt_lq = {
                        "repo_key": state._rk,
                        "repository": state._frk(state._rk),
                        "source": (state._rk.split(":", 1)[0] if ":" in state._rk else "gitcode"),
                        "issue_id": state.old.get("issue_id") or "",
                        "agent_type": state.old.get("agent_type") or "",
                        "event_type": state._evt_type,
                        "type": state._evt_type,
                        "payload": {},
                    }
                    state.start_direct_agent(state._execute_agent, (
                        state._rk, state.seq, state.old.get("agent_type") or "", state._be, state.old.get("skill") or "",
                        _evt_lq, state._orig_rid, state.task_id,
                    ), name=f"redispatch-{state.seq}")
                    ev.log.info(f"[redispatch] seq={state.seq} local_only: queued reuse direct started on rid={state._orig_rid}")
                except Exception as e:
                    ev.log.warning(f"[redispatch] seq={state.seq} local_only: queued reuse direct failed: {e}")
            from src.domains.runtime.event_store import reset_event_terminal
            state.reset_event_terminal = reset_event_terminal
            state.reset_event_terminal(state.seq)
            from src.domains.runtime.engine.service import reissue_task_session_token
            state.reissue_task_session_token = reissue_task_session_token
            state._tok_reissue = state.reissue_task_session_token(state.task_id, clear_on_failure=False)
            try:
                from src.domains.mgmt.public import set_meta_value
                state.set_meta_value = set_meta_value
                import time as _time
                state._time = _time
                state.set_meta_value(f"redispatch:{state.seq}", str(state._time.time()))
            except Exception:
                pass
            ev.log.info(f"[redispatch] seq={state.seq} local_only: queued task {state.task_id} reused on rid={state._orig_rid} by={state.user.get('username','')}")
            ev._mark_reissue_success(state.seq)
            return True, ev._redispatch_success(state.task_id, state.seq, local_only=True,
                                       token_reissued=bool(state._tok_reissue.get("token")),
                                       token_snapshot=state._tok_reissue.get("snapshot"),
                                       **ev._redispatch_binding_extra(state._binding_info, state._orig_rid))
    return False, None


def _redispatch_local_only_finish(state):


    _is_plugin_mode = _pool_ids_l = _pool_sel_l = None
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _is_plugin_mode
    state._sid = state.old.get("issue_session_id") or ""
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        state.get_agent_workdir = get_agent_workdir
        state._cwd = state.get_agent_workdir(state.old.get("repo_key") or "", state.old.get("agent_type") or "",
                                state.old.get("issue_id") or "", ev._task_pr_number(state.old))
    except Exception:
        state._cwd = state.old.get("cwd") or ""
    state._is_local_direct = (state._cid == 0)
    # 重派丢 env 修复（2026-10-10 事故）：复用正常入队的 env 组装，不再传空 env_extra
    # 427：PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
    # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
    from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
    state._bte = _bte
    # 6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._rebuild_env = state._bte(repo_key=state.old.get("repo_key") or "",
                        agent_type=state.old.get("agent_type") or "",
                        issue_id=state.old.get("issue_id") or "",
                        runtime_id=state._orig_rid,
                        account=state.old.get("account") or "",
                        issue_number=state.old.get("issue_id") or "",
                        scene_id_override=ev._redispatch_scene_override(state.evt),
                        event_type=state._evt_type)
    # [1208 补漏 2026-11-18] 本分支是 local_only「本机重试」，语义就是钉住原引擎、
    # 不换机器，因此池列仍取旧任务快照（按场景改写圈池会与钉住的 runtime_id 打架：
    # 场景切 selector 后原引擎不在标签命中集，bound claim 会被 selector 守卫 fail-closed）。
    # 双池互斥由 enqueue_task 单点收口兜底（见 service.enqueue_task）。
    _pool_ids_l = state.old.get("pool_engine_ids") or ""
    _pool_sel_l = state.old.get("pool_selector") or ""
    # 2547：失败不吞——同机重试入队三段式收口（异常/未入队显式 409/500，
    # 成功回执真实 task_id；字段组装收敛 _build_enqueue_kwargs 单一来源）
    state._new_task_id = ev._enqueue_task_verified(
        state.seq, **ev._build_enqueue_kwargs(
            state.old, runtime_id=state._orig_rid, cwd=state._cwd, env_extra=state._rebuild_env,
            issue_session_id=state._sid, plugin=_is_plugin_mode(),
            pool_agent_type="", pool_engine_ids=_pool_ids_l,
            pool_selector=_pool_sel_l, event_type=state._evt_type))
    if state._is_local_direct and state._new_task_id:
        try:
            from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
            state._execute_agent = _execute_agent
            state.start_direct_agent = start_direct_agent
            from src.domains.runtime.engine.engine_select import engine_name as _en
            state._en = _en
            from src.kernel.repo_key import from_repo_key as _frk
            state._frk = _frk
            state._be = state._en(state._orig_rid) or ""
            state._skill_name = state.old.get("skill") or ""
            state._rk = state.old.get("repo_key") or ""
            state._evt = {
                "repo_key": state._rk,
                "repository": state._frk(state._rk),
                "source": (state._rk.split(":", 1)[0] if ":" in state._rk else "gitcode"),
                "issue_id": state.old.get("issue_id") or "",
                "agent_type": state.old.get("agent_type") or "",
                "event_type": state._evt_type,
                "type": state._evt_type,
                "payload": {},
            }
            state.start_direct_agent(state._execute_agent, (
                state.old.get("repo_key") or "", state.seq, state.old.get("agent_type") or "",
                state._be, state._skill_name, state._evt, state._orig_rid, state._new_task_id,
            ), name=f"redispatch-{state.seq}")
            ev.log.info(f"[redispatch] seq={state.seq} local_only: direct execution started on rid={state._orig_rid}")
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} local_only: direct execution failed: {e}")
    from src.domains.runtime.event_store import reset_event_terminal
    state.reset_event_terminal = reset_event_terminal
    state.reset_event_terminal(state.seq)
    from src.domains.runtime.engine.service import reissue_task_session_token
    state.reissue_task_session_token = reissue_task_session_token
    state._tok_reissue = state.reissue_task_session_token(state._new_task_id, clear_on_failure=False)
    try:
        from src.domains.mgmt.public import set_meta_value
        state.set_meta_value = set_meta_value
        import time as _time
        state._time = _time
        state.set_meta_value(f"redispatch:{state.seq}", str(state._time.time()))
    except Exception:
        pass
    ev.log.info(f"[redispatch] seq={state.seq} local_only: same-machine retry on rid={state._orig_rid} task={state._new_task_id} by={state.user.get('username','')}")
    ev._mark_reissue_success(state.seq)
    return True, ev._redispatch_success(state._new_task_id, state.seq, local_only=True,
                               prior_task=state.old,
                               token_reissued=bool(state._tok_reissue.get("token")),
                               token_snapshot=state._tok_reissue.get("snapshot"),
                               **ev._redispatch_binding_extra(state._binding_info, state._orig_rid))


def _redispatch_running_plugin(state):
    _stopped, _value = _redispatch_running_plugin_mode(state)
    if _stopped:
        return True, _value
    return _redispatch_running_plugin_switch(state)


def _redispatch_running_plugin_mode(state):
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        state.is_plugin_mode = is_plugin_mode
        state._is_plugin = state.is_plugin_mode()
    except Exception:
        state._is_plugin = False
    return False, None


def _redispatch_running_plugin_plan(state, task_repo, task_uid, task_issue,
                                    task_agent, pool_eids):
    """Resolve privacy and Loop pool authorization outside the DB lock."""
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNBOUND,
        private_repo_pool_for_scene,
        repo_is_private,
    )
    task_private = bool(task_repo and repo_is_private(task_repo))
    allowed_eids = list(pool_eids or [])
    priv_reason = ""
    evt_agent = ((getattr(state, "evt", None) or {}).get("agent_type") or "")
    scene, guard_uid, agent_type, scene_err = _redispatch_loop_binding(
        task_repo, task_issue, task_agent or evt_agent, task_uid)
    if task_private:
        allowed_eids, priv_reason, _ = private_repo_pool_for_scene(
            allowed_eids, task_repo, scene_id=scene, scene_uid=guard_uid or task_uid,
            scene_err=scene_err, user_id=task_uid, agent_type=agent_type,
            log_fn=ev.log.warning, context=f"[redispatch] seq={state.seq}")
        if not allowed_eids:
            priv_reason = priv_reason or REASON_PRIVATE_REPO_UNBOUND
    return {"task_private": task_private, "allowed_eids": allowed_eids,
            "priv_reason": priv_reason}


def _redispatch_running_plugin_assign(state, cursor, pool_tag, pool_eids,
                                      task_repo, task_uid, task_issue, task_agent,
                                      hide_local_engine, *, plan=None):
    if plan is None:
        plan = _redispatch_running_plugin_plan(
            state, task_repo, task_uid, task_issue, task_agent, pool_eids)
    task_private = bool(plan.get("task_private"))
    allowed_eids = list(plan.get("allowed_eids") or [])
    priv_reason = plan.get("priv_reason") or ""
    if task_private and not allowed_eids:
        priv_reason = priv_reason or "private_repo_unbound_engine"
        cursor.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (state.task_id,))
        ev.log.warning(
            f"[redispatch] seq={state.seq} private repo {task_repo} has no "
            f"authorized Loop dedicated workagent pool, skip public reassignment "
            f"(reason_code={priv_reason})")
        return 0
    if allowed_eids:
        placeholders = ",".join("?" * len(allowed_eids))
        scope_extra = f" AND ar.id IN ({placeholders})"
        scope_params = list(allowed_eids)
    else:
        repo_bare = task_repo.split(":", 1)[1] if ":" in task_repo else task_repo
        scope_extra, scope_params = ev._engine_scope_extra(repo_bare, task_uid)
    try:
        cursor.execute(
            "SELECT ar.id, ar.credential_id FROM agent_runtimes ar "
            "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
            "AND (ec.tag=? OR ec.tag='all') "
            "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
            "WHERE ar.status='online' AND ar.healthy=1 AND ar.credential_id > 0"
            + scope_extra +
            " ORDER BY ar.busy_slots ASC, ar.id ASC",
            (pool_tag, *scope_params)
        )
        new_rid_row = cursor.fetchone()
        if not new_rid_row and not hide_local_engine and not task_private:
            cursor.execute(
                "SELECT ar.id, ar.credential_id FROM agent_runtimes ar "
                "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                "AND (ec.tag=? OR ec.tag='all') "
                "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                "WHERE ar.status='online' AND ar.healthy=1"
                + scope_extra +
                " ORDER BY ar.busy_slots ASC, ar.id ASC",
                (pool_tag, *scope_params)
            )
            new_rid_row = cursor.fetchone()
    except Exception as _select_err:
        ev.log.warning(f"[redispatch] seq={state.seq} plugin engine selection query failed: "
                       f"{_select_err}")
        return None
    if new_rid_row:
        new_rid = new_rid_row[0]
        cursor.execute("UPDATE agent_tasks SET runtime_id=? WHERE id=?",
                       (new_rid, state.task_id))
        ev.log.info(f"[redispatch] seq={state.seq} plugin: reassigned task "
                    f"{state.task_id} to rid={new_rid} (tag={pool_tag})")
        return new_rid
    cursor.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (state.task_id,))
    if hide_local_engine:
        ev.log.warning(
            f"[redispatch] seq={state.seq} plugin: no remote engine with tag={pool_tag} "
            f"(engine_unavailable); local engine recognition disabled by "
            f"disable_recognize_local_engine, runtime_id=0")
    elif not task_private:
        ev.log.warning(f"[redispatch] seq={state.seq} plugin: no engine with "
                       f"tag={pool_tag}, cleared runtime_id")
    return 0


def _redispatch_plugin_start_direct(state, new_rid):
    if not new_rid:
        return
    try:
        from src.domains.runtime.engine.service import runtime_credential_id
        state.runtime_credential_id = runtime_credential_id
        state._cid = state.runtime_credential_id(new_rid) or 0
        if state._cid != 0:
            return
        from src.domains.runtime.engine.direct_executor import (
            _execute_agent, start_direct_agent,
        )
        state._execute_agent = _execute_agent
        state.start_direct_agent = start_direct_agent
        from src.domains.runtime.engine.engine_select import engine_name
        from src.kernel.repo_key import from_repo_key
        state._be = engine_name(new_rid) or ""
        repo_key = state.evt.get("repo_key", "")
        state._evt = {
            "repo_key": repo_key,
            "repository": from_repo_key(repo_key),
            "source": repo_key.split(":", 1)[0] if ":" in repo_key else "gitcode",
            "issue_id": state.evt.get("issue_id", ""),
            "agent_type": state.evt.get("agent_type", ""),
            "event_type": state.evt.get("event_type", ""),
            "type": state.evt.get("event_type", ""),
            "payload": {},
        }
        state.start_direct_agent(state._execute_agent, (
            state.evt.get("repo_key", ""), state.seq, state.evt.get("agent_type", ""),
            state._be, "", state._evt, new_rid, state.task_id,
        ), name=f"redispatch-{state.seq}")
        ev.log.info(f"[redispatch] seq={state.seq} plugin: direct execution started "
                    f"on rid={new_rid}")
    except Exception as e:
        ev.log.warning(f"[redispatch] seq={state.seq} direct execution trigger failed: {e}")


def _redispatch_running_plugin_switch(state):
    _new_rid = None
    if state._is_plugin:
        _new_rid = 0
        _hide_local_engine = ev._local_engine_switch_on()
        _ptag = ""
        _pool_eids = []
        _psel = ""
        _task_repo = ""
        _task_uid = 0
        _task_issue = ""
        _task_agent = ""
        with state.db_lock:
            c2 = state.db.cursor()
            c2.execute("SELECT pool_tag, pool_engine_ids, pool_selector, repo_key, user_id, "
                       "COALESCE(issue_id,''), COALESCE(agent_type,'') "
                       "FROM agent_tasks WHERE id=?", (state.task_id,))
            _ptag_row = c2.fetchone()
        if _ptag_row:
            _ptag = _ptag_row[0] or ""
            import json as _json_pe
            try:
                _raw_eids = _ptag_row[1] or ""
                if _raw_eids:
                    _pool_eids = [int(x) for x in _json_pe.loads(_raw_eids) if x]
            except Exception:
                pass
            _psel = _ptag_row[2] or ""
            _task_repo = _ptag_row[3] or ""
            _task_uid = _ptag_row[4] or 0
            _task_issue = _ptag_row[5] or ""
            _task_agent = _ptag_row[6] or ""
        _plugin_plan = _redispatch_running_plugin_plan(
            state, _task_repo, _task_uid, _task_issue, _task_agent, _pool_eids)
        with state.db_lock:
            c2 = state.db.cursor()
            from src.domains.runtime.engine.service import _queued_baseline_set_fragment
            _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
            c2.execute("UPDATE agent_tasks SET status='queued', started_at=NULL"
                       + _qbs_sql + " WHERE id=? AND status IN ('dispatched','running')",
                       _qbs_param + (state.task_id,))
            _requeued = c2.rowcount > 0
            if _requeued:
                if state.refresh_binding:
                    _rq_old, state._binding_info = ev._refresh_task_binding(
                        state.get_task(state.task_id), state.evt, state.refresh_binding)
                    ev._apply_refreshed_binding_to_row(c2, state.task_id, _rq_old, state._binding_info)
                c2.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (state.task_id,))
                _old_rid_row = c2.fetchone()
                if _old_rid_row and _old_rid_row[0]:
                    from src.domains.runtime.engine.service import release_busy_slot
                    release_busy_slot(_old_rid_row[0], cursor=c2)
                if _psel:
                    c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (state.task_id,))
                    ev.log.info(f"[redispatch] seq={state.seq} plugin: selector task {state.task_id} "
                             f"kept queued for claim guard (pool_selector present)")
                elif _ptag:
                    _selected = _redispatch_running_plugin_assign(
                        state, c2, _ptag, _pool_eids, _task_repo, _task_uid,
                        _task_issue, _task_agent, _hide_local_engine, plan=_plugin_plan)
                    if _selected is None:
                        state.db.rollback()
                        ev.log.warning(f"[redispatch] seq={state.seq} plugin engine selection failed; "
                                       "rolled back requeue and kept original task binding")
                        raise ev.HTTPException(status_code=500, detail={
                            "code": 500,
                            "message": "重派引擎候选查询失败，已保留原绑定，请稍后重试"})
                    _new_rid = _selected
            state.db.commit()
            state._effective_engine_id = _new_rid or state._effective_engine_id
        if _new_rid and not _hide_local_engine:
            _redispatch_plugin_start_direct(state, _new_rid)
    else:
        state.requeue_task(state.task_id)
    return False, None


def _redispatch_running_after_plugin(state):

    EventDomain = GrapeEvent = _bus = _redispatch_event = get_event_bus = get_node_by_tag = node = scene_id = None
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        state.is_plugin_mode = is_plugin_mode
        if state.is_plugin_mode():
            from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain
            from src.domains.mgmt.pipeline_config import get_node_by_tag
            scene_id = ""
            node = get_node_by_tag(scene_id, state.evt["agent_type"] or "") if scene_id else None
            _bus = get_event_bus()
            _redispatch_event = GrapeEvent(
                domain=EventDomain.PIPELINE,
                type="pipeline/node/requeued",
                repo_key=state.evt["repo_key"],
                issue_id=state.evt["issue_id"],
                agent_type=state.evt["agent_type"],
                seq=state.seq,
                payload={"task_id": state.task_id, "tag": state.evt["agent_type"] or "",
                         "scene_id": scene_id, "node_id": node["id"] if node else state.evt["agent_type"]},
            )
            if ev._emit_redispatch_plugin_event(
                    _bus, _redispatch_event, seq=state.seq, task_id=state.task_id,
                    repo_key=state.evt.get("repo_key") or "",
                    issue_id=state.evt.get("issue_id") or "",
                    agent_type=state.evt.get("agent_type") or ""):
                ev.log.info(f"[redispatch] seq={state.seq} plugin: pipeline/node/requeued emitted, task={state.task_id}, tag={state.evt['agent_type']}")
    except Exception as e:
        ev._plugin_emit_fail("emit_error")
        ev.log.warning(f"[redispatch] plugin event emit failed: {type(e).__name__}: {e} "
                    f"reason=emit_error seq={state.seq} task_id={state.task_id or '-'} "
                    f"repo_key={state.evt.get('repo_key') or '-'} "
                    f"issue_id={state.evt.get('issue_id') or '-'} "
                    f"agent_type={state.evt.get('agent_type') or '-'}")
    return False, None


def _redispatch_queued_task_reuse(state):
    _stopped, _value = _redispatch_queued_task_reuse_rebind(state)
    if _stopped:
        return True, _value
    return _redispatch_queued_task_reuse_direct_trigger(state)


def _redispatch_queued_reuse_plugin_engine(state, pool_tag, repo_key, uid,
                                           agent_type, guard_uid, scene, scene_err,
                                           private):
    import json as _json_q
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNBOUND,
        private_repo_pool_for_scene,
    )
    pool_eids = []
    try:
        raw = state.old.get("pool_engine_ids") or ""
        if raw:
            pool_eids = [int(x) for x in _json_q.loads(raw) if x]
    except Exception:
        pool_eids = []
    priv_reason = ""
    if private:
        pool_eids, priv_reason, _ = private_repo_pool_for_scene(
            pool_eids, repo_key, scene_id=scene, scene_uid=guard_uid or uid,
            scene_err=scene_err, user_id=uid, agent_type=agent_type,
            log_fn=ev.log.warning, context=f"[redispatch] seq={state.seq} queued reuse")
        if not pool_eids:
            ev.log.warning(
                f"[redispatch] seq={state.seq} queued reuse private repo {repo_key} "
                f"has no authorized Loop dedicated workagent, skip public reassignment "
                f"(reason_code={priv_reason or REASON_PRIVATE_REPO_UNBOUND})")
            return 0
    if pool_eids:
        placeholders = ",".join("?" * len(pool_eids))
        scope_extra = f" AND ar.id IN ({placeholders})"
        scope_params = list(pool_eids)
    else:
        repo_bare = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
        scope_extra, scope_params = ev._engine_scope_extra(repo_bare, uid)
    try:
        from src.domains.runtime.engine.service import _rt_read_ctx
        with _rt_read_ctx() as cursor:
            _q_row, _q_sel_info = _redispatch_select_engine_row(
                cursor, pool_tag, scope_extra, scope_params,
                require_remote=True,
                allow_local_fallback=not state._q_hide_local and not private)
            _redispatch_record_selection(state, _q_sel_info)
        if _q_row:
            return _q_row[0]
        if state._q_hide_local:
            ev.log.warning(
                f"[redispatch] seq={state.seq} queued reuse: no remote engine with "
                f"tag={pool_tag} (engine_unavailable); local engine recognition "
                f"disabled by disable_recognize_local_engine, runtime_id=0 "
                f"engine_selection={_q_sel_info!r}")
        return 0
    except Exception as e:
        ev.log.warning(f"[redispatch] seq={state.seq} queued reuse plugin engine "
                       f"select failed: {e}")
        return state._q_rid


def _redispatch_queued_reuse_fallback_engine(state, repo_key, uid, agent_type,
                                             guard_uid, scene, private, scene_err,
                                             is_plugin):
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_filter_runtime,
    )
    rid = state._q_rid
    if scene_err:
        rid = 0
        ev.log.warning(
            f"[redispatch] seq={state.seq} private repo {repo_key} "
            f"loop scene resolve failed reason_code={scene_err}")
    if private and rid:
        rid, _ = private_repo_filter_runtime(
            rid, repo_key, user_id=guard_uid or uid,
            enforce_loop=True, scene_id=scene, agent_type=agent_type,
            log_fn=ev.log.warning,
            context=f"[redispatch] seq={state.seq} queued reuse")
    if not rid and not scene_err:
        try:
            from src.domains.runtime.engine.service import _rt_read_ctx
            with _rt_read_ctx() as cursor:
                cursor.execute(
                    "SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                    (state.old.get("repo_key") or "", state.old.get("agent_type") or ""))
                session_row = cursor.fetchone()
                if session_row and session_row[0]:
                    session_rid, _ = private_repo_filter_runtime(
                        session_row[0], repo_key, user_id=guard_uid or uid,
                        cursor=cursor, enforce_loop=True, scene_id=scene,
                        agent_type=agent_type, log_fn=ev.log.warning,
                        context=f"[redispatch] seq={state.seq} queued reuse session")
                    if session_rid:
                        rid = session_rid
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} queued reuse session engine "
                           f"guard failed: {e}")
    if not scene_err:
        try:
            from src.domains.runtime.engine.engine_select import pick_engine
            state.pick_engine = pick_engine
            if private:
                rid = state.pick_engine(
                    repo_key, state.old.get("agent_type") or agent_type,
                    fallback_runtime_id=rid,
                    scene_id=scene, user_id=guard_uid or uid) or 0
            else:
                rid = state.pick_engine(
                    repo_key, state.old.get("agent_type") or "",
                    fallback_runtime_id=rid) or 0
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} queued reuse pick_engine failed: {e}")
            rid = state.old.get("runtime_id") or 0
            if state._q_hide_local and ev._runtime_is_local_direct(rid):
                rid = 0
    if private and rid:
        rid, _ = private_repo_filter_runtime(
            rid, repo_key, user_id=guard_uid or uid,
            enforce_loop=True, scene_id=scene, agent_type=agent_type,
            log_fn=ev.log.warning,
            context=f"[redispatch] seq={state.seq} queued reuse final")
    if not rid and not is_plugin:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "无可用引擎，无法重派"})
    return rid


def _redispatch_queued_task_reuse_rebind(state):
    _json_q = _q_bare = _q_is_plugin = _q_ph = _q_pool_eids = _q_raw = _q_repo = _q_reused = None
    _q_row = _q_scope_extra = _q_scope_params = _q_sr = _q_uid = cq = cqs = None
    state.old = state.get_task(state.task_id)
    if not state.old:
        raise ev.HTTPException(status_code=404, detail={"code": 404, "message": "关联任务不存在，无法重派"})
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    # 6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        state.is_plugin_mode = is_plugin_mode
        _q_is_plugin = state.is_plugin_mode()
    except Exception:
        _q_is_plugin = False
    state._q_rid = state.old.get("runtime_id") or 0
    # 5294：开关开启时不识别本机直连引擎——旧的本机绑定不再有效（置 0 重新贴证 /
    # 显式失败），池内选台不回退本机，也不触发本地直跑。
    state._q_hide_local = ev._local_engine_switch_on()
    if state._q_hide_local and ev._runtime_is_local_direct(state._q_rid):
        state._q_rid = 0
    from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private
    _q_repo = state.old.get("repo_key") or ""
    _q_uid = state.old.get("user_id") or 0
    _evt_agent_q = ((getattr(state, "evt", None) or {}).get("agent_type") or "")
    _q_agent = state.old.get("agent_type") or _evt_agent_q
    queued_private = bool(_q_repo and repo_is_private(_q_repo))
    _q_scene, _q_guard_uid, _q_agent, _q_scene_err = _redispatch_loop_binding(
        _q_repo, state.old.get("issue_id") or "", _q_agent, _q_uid)
    queued_private_scene_err = _q_scene_err if queued_private else ""
    if _q_is_plugin and (state.old.get("pool_tag") or ""):
        state._q_rid = _redispatch_queued_reuse_plugin_engine(
            state, state.old.get("pool_tag"), _q_repo, _q_uid, _q_agent,
            _q_guard_uid, _q_scene, queued_private_scene_err, queued_private)
    else:
        state._q_rid = _redispatch_queued_reuse_fallback_engine(
            state, _q_repo, _q_uid, _q_agent, _q_guard_uid, _q_scene,
            queued_private, queued_private_scene_err, _q_is_plugin)
    # 原子收敛：单事务校验仍为 queued 并复用原任务行（防领取竞态；被领取 → 409，无半状态）
    with state.db_lock:
        cq = state.db.cursor()
        cq.execute(
            "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
            "WHERE id=? AND status='queued'",
            (int(state._q_rid or 0), state.task_id))
        _q_reused = cq.rowcount > 0
        if _q_reused:
            ev._apply_refreshed_binding_to_row(cq, state.task_id, state.old, state._binding_info)
        state.db.commit()
    if not _q_reused:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "任务刚被引擎领取（状态已流转），请稍后重试重派"})
    return False, None


def _redispatch_queued_task_reuse_direct_trigger(state):
    _q_be = _q_evt = _q_rk = None
    ev.log.info(f"[redispatch] seq={state.seq} queued reuse: task {state.task_id} reassigned rid={state._q_rid}")
    # 本机 direct 引擎（cid=0 且 rid>0）→ 直接触发执行，复用行无需 worker 认领
    # （5294：开关开启时不识别本机直连 → 不触发本地直跑）
    if state._q_rid > 0 and not state._q_hide_local:
        try:
            from src.domains.runtime.engine.service import runtime_credential_id
            state.runtime_credential_id = runtime_credential_id
            if (state.runtime_credential_id(state._q_rid) or 0) == 0:
                from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                state._execute_agent = _execute_agent
                state.start_direct_agent = start_direct_agent
                from src.domains.runtime.engine.engine_select import engine_name as _en
                state._en = _en
                from src.kernel.repo_key import from_repo_key as _frk
                state._frk = _frk
                _q_be = state._en(state._q_rid) or ""
                _q_rk = state.old.get("repo_key") or ""
                _q_evt = {
                    "repo_key": _q_rk,
                    "repository": state._frk(_q_rk),
                    "source": (_q_rk.split(":", 1)[0] if ":" in _q_rk else "gitcode"),
                    "issue_id": state.old.get("issue_id") or "",
                    "agent_type": state.old.get("agent_type") or "",
                    "event_type": state._evt_type,
                    "type": state._evt_type,
                    "payload": {},
                }
                state.start_direct_agent(state._execute_agent, (
                    _q_rk, state.seq, state.old.get("agent_type") or "", _q_be, state.old.get("skill") or "",
                    _q_evt, state._q_rid, state.task_id,
                ), name=f"redispatch-{state.seq}")
                ev.log.info(f"[redispatch] seq={state.seq} queued reuse: direct execution started on rid={state._q_rid}")
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} queued reuse direct trigger failed: {e}")
    state._effective_task_id = state.task_id
    state._effective_engine_id = state._q_rid
    return False, None


def _redispatch_reuse_task(state):
    _stopped, _value = _redispatch_resolve_replay_prompt(state)
    if _stopped:
        return True, _value
    if not state.old:
        raise ev.HTTPException(status_code=404, detail={"code": 404, "message": "关联任务不存在，无法重派"})
    _stopped, _value = _redispatch_reuse_task_pool_binding(state)
    if _stopped:
        return True, _value
    _stopped, _value = _redispatch_reuse_task_plugin_select(state)
    if _stopped:
        return True, _value
    return _redispatch_reuse_task_enqueue_direct(state)


def _redispatch_resolve_replay_prompt(state):
    _history_prompt_lookup = _prior_task_id = None
    state.old = state.get_task(state.task_id)
    state._prompt_source = "snapshot"
    state._fallback_missed_reason = ""
    _prior_task_id = (state.old.get("id") or state.task_id) if state.old else state.task_id
    if state.old and not (state.old.get("prompt") or "").strip():
        def _history_prompt_lookup(_event_seq):
            with state.db_lock:
                c4 = state.db.cursor()
                c4.execute(
                    "SELECT id FROM agent_tasks WHERE event_seq=? AND prompt != '' AND prompt IS NOT NULL "
                    "ORDER BY created_at DESC LIMIT 1",
                    (_event_seq,)
                )
                _good_row = c4.fetchone()
            if not _good_row:
                return None
            return state.get_task(_good_row[0])

        state.old, state._prompt_source, state._fallback_missed_reason = ev._resolve_redispatch_prompt(
            state.evt, state.old, _history_prompt_lookup)
        if state._prompt_source == "event_payload":
            ev.log.info(f"[redispatch] seq={state.seq} rebuilt prompt from event payload "
                     f"(prior_task_id={_prior_task_id}, chars={len(state.old.get('prompt') or '')})")
        elif state._prompt_source == "snapshot":
            ev.log.info(f"[redispatch] seq={state.seq} recovered prompt from historical task "
                     f"(prior_task_id={_prior_task_id})")
        if state._prompt_source == "none":
            ev.log.warning(f"[redispatch] seq={state.seq} prompt rebuild missed "
                        f"(prior_task_id={_prior_task_id}, "
                        f"reason={state._fallback_missed_reason or 'unknown'})")
    return False, None


def _redispatch_reuse_task_pool_binding(state):
    # 5207：终态重建前按 refresh_binding 刷新 skill/prompt 快照。
    _pool_authoritative = _env = _fail_evt_sel = _fail_scene_all_offline = _msg_541 = _pool_log = _pool_only = _loop_scene = None
    _loop_scene_uid = _selector_dead_reason = _sr = scene_dispatch_failure_reason = None
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    state._sid = state.old.get("issue_session_id") or ""
    _env = {}
    # ===== 253 改动1：重派贴证 — 绑定从 issue 场景重读（不抄旧任务快照）=====
    # 终态重建的新任务此前不带 pool_engine_ids：绑定引擎查询瞬时落空 → _rid=0
    # 按「场景现行配置」成对解析——只重读 id 池 + 透传旧快照 selector 会让场景改模式后的
    state._loop_pool_ids_text = ""
    state._loop_pool_authoritative = False
    state._loop_pool_ids, _loop_pool_uids, state._loop_pool_selector, _loop_scene, _loop_scene_uid, _pool_authoritative = \
        ev._redispatch_pool_columns(state.old)
    # 5294：开关开启时不识别本机直连引擎——旧绑定/贴证链不得再把任务
    # 落到 credential_id=0 行并直跑（本机 local_claimer 已停止认领）。
    state._hide_local_engine = ev._local_engine_switch_on()
    if state._loop_pool_ids is None:
        from src.domains.runtime.pipeline.event_pipeline import _fail_scene_all_offline
        _fail_scene_all_offline(state.seq, _loop_scene, state.old.get("agent_type") or "",
                                context="Redispatch", repo_key=state.old.get("repo_key") or "")
        _msg_541 = "场景绑定的引擎全部离线，无法重派（请检查引擎在线状态）"
        try:
            from src.domains.runtime.engine.engine_select import scene_dispatch_failure_reason
            _msg_541 = scene_dispatch_failure_reason(
                _loop_scene, state.old.get("agent_type") or "",
                repo_key=state.old.get("repo_key") or "",
                user_id=_loop_scene_uid) or _msg_541
        except Exception as _reason_e:
            ev.log.warning(f"[redispatch] seq={state.seq} scene failure reason resolve failed: {_reason_e}")
        raise ev.HTTPException(status_code=409, detail={
            "code": 409,
            "message": _msg_541})
    state._loop_pool_ids_text = state._loop_pool_ids or ""
    state._loop_pool_authoritative = _pool_authoritative
    if state.refresh_binding and _pool_authoritative:
        # 5207：场景权威重读成功 → engine 绑定来源标 refreshed。
        state._binding_info["engine_source"] = "refreshed"
    _pool_log = ev._redispatch_pool_log_line(state.old, state._loop_pool_selector, state._loop_pool_ids_text, _loop_scene)
    if _pool_log:
        ev.log.info(f"[redispatch] seq={state.seq} {_pool_log}")
    # selector 轨入队前零命中校验（与首次派发 _scene_pool_gate 同尺）：命中 0 台
    # 健康引擎则不入队、事件立即 failed + 409，而不是 queued 挂到 120s 降级判死。
    if state._loop_pool_selector:
        _selector_dead_reason = ev._redispatch_selector_zero_hit(
            state._loop_pool_selector, state.old.get("agent_type") or "",
            repo_key=state.old.get("repo_key") or "", user_id=_loop_scene_uid,
            scene_id=_loop_scene or "")
        if _selector_dead_reason:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event as _fail_evt_sel
            _fail_evt_sel(state.seq, _selector_dead_reason,
                          diag={"code": "SELECTOR_NO_ENGINE",
                                "target_stage": "redispatch"})
            raise ev.HTTPException(status_code=409, detail={
                "code": 409, "message": _selector_dead_reason})
    # 重派时重新解析路由：旧 task 快照的 runtime_id 可能为 0（120s 超时回收产物）。
    # fallback 链：task.runtime_id → session.runtime_id → 拒派。
    state._rid = state.old.get("runtime_id") or 0
    _task_repo = state.old.get("repo_key") or ""
    _task_uid = state.old.get("user_id") or _loop_scene_uid or 0
    _task_agent = (state.old.get("agent_type")
                   or ((getattr(state, "evt", None) or {}).get("agent_type") or ""))
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_filter_runtime,
        repo_is_private,
    )
    _task_private_repo = bool(_task_repo and repo_is_private(_task_repo))
    if _task_private_repo and state._rid:
        state._rid, _ = private_repo_filter_runtime(
            state._rid, _task_repo, user_id=_task_uid,
            enforce_loop=True, scene_id=_loop_scene or "", agent_type=_task_agent,
            log_fn=ev.log.warning,
            context=f"[redispatch] seq={state.seq} old runtime")
    # 5294：开关开启时旧的本机直连绑定失效（置 0 → 重新贴证 / 显式失败，
    # 绝不把任务交给已停止认领的本机并直跑）。
    if state._hide_local_engine and ev._runtime_is_local_direct(state._rid):
        state._rid = 0
    # [1208 selector 重派修复 2026-11-11 ②贴证旁路] selector 任务跳过贴证链
    # （old.runtime_id→session→pick_engine 全程无视 selector 圈池，实测 selector
    # 任务重派被贴证到本机 global 引擎并直跑，claim 侧 selector 守卫被完全旁路）。
    # _rid=0 = 贴证广播合法结局（521 守卫只入队不直跑），入队后由 claim_by_tag
    # 的 selector 守卫（service._selector_guard_blocks）圈池认领——与首次派发同尺。
    # [1208 补漏第二轮] 贴证闸门一律按**生效池模式**判定（selector 生效 /
    # 场景权威 id 池），不再看旧任务快照 old.get("pool_selector")：
    #   D-1 selector 生效但快照 selector 空 → 旧键放行 session/pick_engine/tag 贴证，

    #       任务被钉在池外引擎（selector 守卫 fail-closed）→ 卡死；
    #   D-2 场景切 id 池且快照 selector 非空 → 旧键让三条闸门全部跳过，沿用旧
    #       runtime_id，旧引擎不在新池内 → 名单守卫 fail-closed → 卡死。
    state._loop_selector_mode = bool((state._loop_pool_selector or "").strip())
    _pool_only = ev._redispatch_claims_by_pool(
        state._loop_pool_selector, state._loop_pool_ids, _pool_authoritative, state.is_plugin_mode())
    if _pool_only:
        state._rid = 0
    # [selector 修复补丁] _rid=0 后不得进 fallback 链（session→pick_engine 会
    # 重新选台无视圈池，实测又贴证到本机 2 直跑）——池任务保持 0 等认领
    if not state._rid and not _pool_only:
        # task runtime_id=0 → 查 session 主引擎
        try:
            _sr_candidate = 0
            with state.db_lock:
                state.c3 = state.db.cursor()
                state.c3.execute("SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                           (state.old.get("repo_key") or "", state.old.get("agent_type") or ""))
                _sr = state.c3.fetchone()
                if _sr and _sr[0]:
                    _sr_candidate = _sr[0]
            if _sr_candidate:
                _sr_rid, _ = private_repo_filter_runtime(
                    _sr_candidate, _task_repo, user_id=_task_uid,
                    enforce_loop=True, scene_id=_loop_scene or "",
                    agent_type=_task_agent,
                    log_fn=ev.log.warning,
                    context=f"[redispatch] seq={state.seq} session runtime")
                if _sr_rid:
                    state._rid = _sr_rid
        except Exception as _session_rid_e:
            ev.log.warning(f"[redispatch] seq={state.seq} session engine lookup failed: {_session_rid_e}")
    # [selector 修复补丁] 无条件 pick_engine 也会覆盖 _rid → selector 任务跳过
    if not _pool_only:
        try:
            from src.domains.runtime.engine.engine_select import pick_engine
            state.pick_engine = pick_engine
            if _task_private_repo:
                state._rid = state.pick_engine(
                    _task_repo, _task_agent,
                    fallback_runtime_id=state._rid,
                    scene_id=_loop_scene or "", user_id=_loop_scene_uid or _task_uid) or 0
            else:
                state._rid = state.pick_engine(
                    _task_repo, state.old.get("agent_type") or "",
                    fallback_runtime_id=state._rid) or 0
        except Exception as _pick_rid_e:
            ev.log.warning(f"[redispatch] seq={state.seq} pick_engine failed: {_pick_rid_e}")
            state._rid = 0
    if _task_private_repo and state._rid:
        state._rid, _ = private_repo_filter_runtime(
            state._rid, _task_repo, user_id=_task_uid,
            enforce_loop=True, scene_id=_loop_scene or "", agent_type=_task_agent,
            log_fn=ev.log.warning,
            context=f"[redispatch] seq={state.seq} final runtime")
    return False, None


def _redispatch_plugin_tagged_engine(state, old_repo, old_uid, old_agent,
                                     guard_uid, scene, scene_err):
    rid = state._rid
    try:
        import json as _json_pool
        from src.domains.runtime.engine.repo_dispatch_policy import (
            REASON_PRIVATE_REPO_UNBOUND,
            private_repo_filter_runtime,
            private_repo_pool_for_scene,
            repo_is_private,
        )
        if state._loop_pool_authoritative:
            pool_eids = ([int(x) for x in _json_pool.loads(state._loop_pool_ids_text) if x]
                         if state._loop_pool_ids_text else [])
        else:
            pool_eids = []
            try:
                raw = state.old.get("pool_engine_ids") or ""
                if raw:
                    pool_eids = [int(x) for x in _json_pool.loads(raw) if x]
            except Exception as e:
                ev.log.warning(f"[redispatch] seq={state.seq} old pool snapshot parse "
                               f"failed: {e}")
        private = bool(old_repo and repo_is_private(old_repo))
        priv_reason = ""
        if private:
            pool_eids, priv_reason, _ = private_repo_pool_for_scene(
                pool_eids, old_repo, scene_id=scene, scene_uid=guard_uid or old_uid,
                scene_err=scene_err, user_id=old_uid, agent_type=old_agent,
                log_fn=ev.log.warning, context=f"[redispatch] seq={state.seq}")
        skip_private = bool(private and not pool_eids)
        if skip_private:
            ev.log.warning(
                f"[redispatch] seq={state.seq} private repo {old_repo} has no "
                f"authorized Loop dedicated engine pool, skip public reassignment "
                f"(reason_code={priv_reason or REASON_PRIVATE_REPO_UNBOUND})")
        if pool_eids:
            placeholders = ",".join("?" * len(pool_eids))
            scope_sql = f" AND ar.id IN ({placeholders})"
            scope_params = list(pool_eids)
        elif not skip_private:
            repo_bare = old_repo.split(":", 1)[1] if ":" in old_repo else old_repo
            scope_sql, scope_params = ev._engine_scope_extra(repo_bare, old_uid)
        else:
            scope_sql, scope_params = "", []
        if not skip_private:
            from src.domains.runtime.engine.service import _rt_read_ctx
            with _rt_read_ctx() as cursor:
                _require_remote = bool(getattr(state, "_hide_local_engine", False) or private)
                _tagged_row, _tagged_info = _redispatch_select_engine_row(
                    cursor, state.old.get("pool_tag"), scope_sql, scope_params,
                    require_remote=_require_remote,
                    allow_local_fallback=not _require_remote)
                _redispatch_record_selection(state, _tagged_info)
                tagged = _tagged_row
                if tagged and private:
                    tagged_gid, _ = private_repo_filter_runtime(
                        tagged[0], old_repo, user_id=guard_uid or old_uid,
                        cursor=cursor, enforce_loop=True, scene_id=scene,
                        agent_type=old_agent, log_fn=ev.log.warning,
                        context=f"[redispatch] seq={state.seq} plugin tagged")
                    tagged = (tagged_gid,) if tagged_gid else None
                if tagged:
                    rid = tagged[0]
    except Exception as e:
        ev.log.warning(f"[redispatch] seq={state.seq} plugin tagged engine "
                       f"select failed: {e}")
    return rid


def _redispatch_plugin_final_guard(state, old_agent):
    if not ((state.old.get("repo_key") or "") and state._rid):
        return state._rid
    try:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_filter_runtime,
            repo_is_private,
        )
        repo_key = state.old.get("repo_key") or ""
        scene, guard_uid, agent, scene_err = _redispatch_loop_binding(
            repo_key, state.old.get("issue_id") or "", old_agent,
            state.old.get("user_id") or 0)
        if repo_key and repo_is_private(repo_key) and scene_err:
            ev.log.warning(
                f"[redispatch] seq={state.seq} private repo {repo_key} "
                f"loop scene resolve failed reason_code={scene_err}")
            return 0
        rid, _ = private_repo_filter_runtime(
            state._rid, repo_key, user_id=guard_uid or 0,
            enforce_loop=True, scene_id=scene, agent_type=agent,
            log_fn=ev.log.warning,
            context=f"[redispatch] seq={state.seq} plugin final")
        return rid
    except Exception as e:
        ev.log.warning(
            f"[redispatch] seq={state.seq} private repo final guard failed: {e}")
        return 0


def _redispatch_reuse_task_plugin_select(state):
    # Plugin mode: prefer an engine that has the matching tag + scope isolation
    # pool_engine_ids 非空 → 限定场景绑定的引擎列表（与首次派发一致）
    # pool_engine_ids 为空 → 加 scope 过滤（与 claim_by_tag 对齐）
    # 253 改动1：重读绑定 authoritative 时以场景为准（快照里的 pool 残值可能已被
    # 撕证/中间代任务写空，以旧快照过滤会回到"凭运气"）；无绑定时才看快照值（兼容空场景）。
    # 场景权威 id 池轨仍走这里（253 本机直跑路径）：下方在 _loop_pool_ids_text 名单内定向
    # 贴证，不会落到池外；selector 轨才整段跳过（保持 _rid=0 由 selector 守卫认领）。
    _old_repo_scope = state.old.get("repo_key") or ""
    _old_uid_scope = state.old.get("user_id") or 0
    _old_agent_scope = (state.old.get("agent_type")
                        or ((getattr(state, "evt", None) or {}).get("agent_type") or ""))
    _old_scene_scope, _old_guard_uid, _old_agent_scope, _old_scene_err = (
        _redispatch_loop_binding(
            _old_repo_scope, state.old.get("issue_id") or "", _old_agent_scope,
            _old_uid_scope))
    if (state.is_plugin_mode() and state.old.get("pool_tag")
            and not getattr(state, "_loop_selector_mode", False)):
        state._rid = _redispatch_plugin_tagged_engine(
            state, _old_repo_scope, _old_uid_scope, _old_agent_scope,
            _old_guard_uid, _old_scene_scope, _old_scene_err)
    state._rid = _redispatch_plugin_final_guard(state, _old_agent_scope)
    if not state._rid and not state.is_plugin_mode():
        raise ev.HTTPException(status_code=409, detail={"code": 409, "message": "无可用引擎，无法重派"})
    try:
        from src.domains.runtime.engine.service import runtime_credential_id
        state.runtime_credential_id = runtime_credential_id
        state._cid = state.runtime_credential_id(state._rid) or 0
    except Exception:
        state._cid = -1
    state._is_local_direct = (state._cid == 0) and not state._hide_local_engine
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        state.get_agent_workdir = get_agent_workdir
        state._cwd = state.get_agent_workdir(state.old.get("repo_key") or "", state.old.get("agent_type") or "",
                                state.old.get("issue_id") or "", ev._task_pr_number(state.old))
    except Exception:
        state._cwd = state.old.get("cwd") or ""

    # Always enqueue (stores full prompt + env), then trigger direct if local
    # 重派丢 env 修复（2026-10-10 事故）：复用正常入队的 env 组装，不再传空 env_extra
    # 427：PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
    # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
    from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
    state._bte = _bte
    # 6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    state._rebuild_env = state._bte(repo_key=state.old.get("repo_key") or "",
                        agent_type=state.old.get("agent_type") or "",
                        issue_id=state.old.get("issue_id") or "",
                        runtime_id=state._rid,
                        account=state.old.get("account") or "",
                        issue_number=state.old.get("issue_id") or "",
                        scene_id_override=ev._redispatch_scene_override(state.evt),
                        event_type=state._evt_type)
    # 5934：把 prompt 来源/兜底失败原因随任务下发，依赖校验在
    # BLOCKED_CONFIG 时据此输出 prompt_source / fallback_missed_reason
    # 诊断（env_extra 值必须是字符串，故用 JSON 文本）。
    try:
        if isinstance(state._rebuild_env, dict):
            state._rebuild_env["_GRAPE_PROMPT_DIAG"] = state._json.dumps({
                "prompt_source": state._prompt_source,
                "fallback_missed_reason": state._fallback_missed_reason,
            }, ensure_ascii=False)
    except Exception as _pde:
        ev.log.warning(f"[redispatch] seq={state.seq} prompt diag inject failed: {_pde}")
    # 2547：失败不吞——终态重建入队三段式收口（异常/未入队显式
    # 409/500 + 后置校验；字段组装收敛 _build_enqueue_kwargs 单一来源）
    # pool 三字段按 [1208 补漏 2026-11-18] 成对解析口径透传
    # （selector 模式=id 池空；id/uid 模式=selector 空），快照 selector
    # 原样透传会让场景改模式后的重派任务互斥死锁或退化成广播。
    state._new_task_id = ev._enqueue_task_verified(
        state.seq, **ev._build_enqueue_kwargs(
            state.old, runtime_id=state._rid, cwd=state._cwd, env_extra=state._rebuild_env,
            issue_session_id=state._sid, plugin=state.is_plugin_mode(),
            pool_engine_ids=state._loop_pool_ids,
            pool_selector=state._loop_pool_selector,
            pool_explicit=(1 if (state._loop_pool_authoritative and state._loop_pool_ids) else None),
            event_type=state._evt_type))
    # 2547 QA Spec-2：出口防御守卫——收口被旁路/契约破坏（返回空）
    # 直落出口时，先于 reset_event_terminal 与幂等时间戳触发 500，事件保持
    # 原终态语义，不再产生「悬挂 running + 500」。
    if not state._new_task_id:
        raise ev.HTTPException(status_code=500, detail={"code": 500,
            "message": f"重派出出口缺少有效任务 id（seq={state.seq}，入队收口被旁路）"})
    state._effective_task_id = state._new_task_id
    state._effective_engine_id = state._rid
    # 4412（QA 第二轮）：旧任务快照交给回执，retry_preview 基于
    # 旧任务生成（historical_attempts / 幂等键不随新任务归零）。
    state._prior_task = state.old
    return False, None


def _redispatch_reuse_task_enqueue_direct(state):
    # 4933：仅当被重派的旧任务**本身带 resume-from-cascade 标记**
    # （即系统 report_missing 级联取消，而非用户主动终止）时，才给新任务
    # 补写同一溯源标记。用户取消的旧任务无标记 → 新任务照常执行但不复活。
    _cr = None
    if (state.task_status or "") == "cancelled":
        try:
            from src.domains.runtime.engine import cascade_resume as _cr
            if _cr.task_has_resume_marker_by_id(state.task_id):
                _cr.mark_resume_from_cascade(
                    state._new_task_id,
                    reason=f"redispatch of cascade-cancelled task {state.task_id}",
                    trigger="events_redispatch", only_cancelled=False)
        except Exception as _cme:
            ev.log.warning(f"[redispatch] seq={state.seq} mark resume-from-cascade failed: {_cme}")
    # If local direct engine, trigger direct execution (no worker will claim)
    # 253 改动1 守卫：_rid=0 时禁止触发直跑。runtime_credential_id(0) 返回 None，
    # None or 0 → _cid=0 → _is_local_direct 误判 True → 空 engine_id=0 直跑。
    # 现贴证广播下 _rid=0 是合法结局（等绑定引擎认领），必须只入队不直跑。
    if state._is_local_direct and state._new_task_id and state._rid > 0:
        try:
            from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
            state._execute_agent = _execute_agent
            state.start_direct_agent = start_direct_agent
            from src.domains.runtime.engine.engine_select import engine_name as _en
            state._en = _en
            from src.kernel.repo_key import from_repo_key as _frk
            state._frk = _frk
            state._be = state._en(state._rid) or ""
            state._skill_name = state.old.get("skill") or ""
            state._rk = state.old.get("repo_key") or ""
            state._evt = {
                "repo_key": state._rk,
                "repository": state._frk(state._rk),
                "source": (state._rk.split(":", 1)[0] if ":" in state._rk else "gitcode"),
                "issue_id": state.old.get("issue_id") or "",
                "agent_type": state.old.get("agent_type") or "",
                "event_type": state._evt_type,
                "type": state._evt_type,
                "payload": {},
            }
            state.start_direct_agent(state._execute_agent, (
                state.old.get("repo_key") or "", state.seq, state.old.get("agent_type") or "",
                state._be, state._skill_name, state._evt, state._rid, state._new_task_id,
            ), name=f"redispatch-{state.seq}")
            ev.log.info(f"[redispatch] seq={state.seq} direct execution started on rid={state._rid}")
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} direct execution failed: {e}")
    return False, None


def _redispatch_rebuild_without_task(state):
    _a2a_res = _dispatch_pr_subscription_redispatch = _event_type = _fake_raw = _header = _header_map = _issue_id = _mark_redisp = None
    _payload = _rp = _rp_result = _scene_id = _tm = None
    _event_type = state.evt.get("event_type", "unknown")


    _issue_id = state.evt.get("issue_id", "") or ""
    _scene_id = state.evt.get("scene_id", "") or ""
    if _event_type == "a2a_event" and _issue_id.startswith("#pr_") and _scene_id:
        try:
            from src.domains.runtime.pipeline.event_pipeline import _dispatch_pr_subscription_redispatch
            state._res = _dispatch_pr_subscription_redispatch(state.evt, state.seq, _scene_id)
            if state._res:
                ev.log.info(f"[redispatch] seq={state.seq} PR subscription re-dispatch ok, scene={_scene_id}")
                try:
                    from src.domains.mgmt.public import set_meta_value as _smv
                    state._smv = _smv
                    import time as _tm
                    state._smv(f"redispatch:{state.seq}", str(_tm.time()))
                except Exception:
                    pass
                from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
                _mark_redisp(state.seq, state.seq)
                return True, ev._redispatch_success(None, state.seq,
                                           note="重派走事件重建（同 seq 重入），无新 agent 任务",
                                           **ev._redispatch_binding_extra(state._binding_info))
            else:
                _pr_fail_msg = "重派失败：PR订阅场景引擎不可用或无QA节点"
                try:
                    from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private
                    if state.evt.get("repo_key") and repo_is_private(state.evt.get("repo_key") or ""):
                        from src.domains.runtime.engine.engine_select import (
                            _repo_user_id, scene_dispatch_failure_reason)
                        _pr_uid = _repo_user_id(state.evt.get("repo_key") or "",
                                                issue_creator=state.evt.get("actor", ""))
                        _pr_fail_msg = scene_dispatch_failure_reason(
                            _scene_id, "qa", repo_key=state.evt.get("repo_key") or "",
                            user_id=_pr_uid, issue_creator=state.evt.get("actor", "")) or _pr_fail_msg
                except Exception as _pr_reason_e:
                    ev.log.warning(f"[redispatch] seq={state.seq} PR subscription failure reason "
                                   f"resolve failed: {_pr_reason_e}")
                raise ev.HTTPException(status_code=409, detail={"code": 409,
                    "message": _pr_fail_msg})
        except ev.HTTPException:
            raise
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} PR subscription re-dispatch failed: {e}")
            raise ev.HTTPException(status_code=500, detail={"code": 500, "message": f"重派异常: {str(e)[:100]}"})

    if _event_type == "a2a_event":
        # 4345：候选探测 + 错误逐档映射已收敛到 _redispatch_a2a_event。
        _a2a_res = ev._redispatch_a2a_event(state.seq, state.evt)
        _a2a_res.update(ev._redispatch_binding_extra(state._binding_info))
        return True, _a2a_res

    try:
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline as _rp
        _payload = state.evt.get("payload_raw") or state.evt.get("payload") or "{}"
        if isinstance(_payload, str):
            try:
                _payload = state._json.loads(_payload)
            except Exception:
                _payload = {}
        _event_type = state.evt.get("event_type", "unknown")
        _fake_raw = state._json.dumps(_payload).encode() if isinstance(_payload, dict) else b"{}"
        _header_map = {"issue_opened": "Issue Hook", "issue_updated": "Issue Hook",
                       "issue_comment": "Note Hook", "pull_request_merged": "Merge Request Hook",
                       "pull_request_opened": "Merge Request Hook", "push": "push"}
        _header = _header_map.get(_event_type, _event_type)
        _rp_result = _rp(_fake_raw, {"X-GitCode-Event": _header},
                         account=state.evt.get("account", ""), repo_key_override=state.evt.get("repo_key", ""),
                         replay=True,
                         self_loop_clear_bypass=(
                             ev._self_loop_replay_bypass(state.evt) if state._clear_authorized else None))
        if _rp_result.get("ok"):
            ev.log.info(f"[redispatch] seq={state.seq} re-run_pipeline ok, new seq={_rp_result.get('seq')}")
            ev._mark_event_redispatched(state.seq, _rp_result.get("seq", 0), "run_pipeline")
            try:
                from src.domains.mgmt.public import set_meta_value as _smv
                state._smv = _smv
                import time as _tm
                state._smv(f"redispatch:{state.seq}", str(_tm.time()))
            except Exception:
                pass
            from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
            _mark_redisp(_rp_result.get("seq", 0) or state.seq, state.seq)
            return True, ev._redispatch_success(None, _rp_result.get("seq", 0), original_seq=state.seq,
                                       note="重派走 run_pipeline 事件重建，无新 agent 任务",
                                       **ev._redispatch_binding_extra(state._binding_info))
        else:
            raise ev.HTTPException(status_code=409, detail={"code": 409,
                "message": f"重派失败：run_pipeline 未成功（{_rp_result.get('event_type', 'unknown')}）"})
    except ev.HTTPException:
        raise
    except Exception as e:
        ev.log.warning(f"[redispatch] seq={state.seq} re-run_pipeline failed: {e}")
        raise ev.HTTPException(status_code=500, detail={"code": 500, "message": f"重派异常: {str(e)[:100]}"})
    return False, None


REDISPATCH_EVENT_STAGE_FUNCS = (
    _redispatch_load_and_authorize,
    _redispatch_self_loop_and_dedup_guards,
    _redispatch_prepare_replay_task,
    _redispatch_local_only_branch,
    _redispatch_converge_completed_task,
    _redispatch_task_dispatch,
    _redispatch_finalize,
)

REDISPATCH_EVENT_STAGE_HELPERS = (
    _redispatch_local_only_prepare,
    _redispatch_local_only_finish,
    _redispatch_running_plugin,
    _redispatch_running_plugin_mode,
    _redispatch_running_plugin_switch,
    _redispatch_running_after_plugin,
    _redispatch_queued_task_reuse,
    _redispatch_queued_task_reuse_rebind,
    _redispatch_queued_task_reuse_direct_trigger,
    _redispatch_reuse_task,
    _redispatch_resolve_replay_prompt,
    _redispatch_reuse_task_pool_binding,
    _redispatch_reuse_task_plugin_select,
    _redispatch_reuse_task_enqueue_direct,
    _redispatch_rebuild_without_task,
)

_REDISPATCH_EVENT_ANNOTATIONS = dict(
    _be=str | None,
    _binding_info=dict | None,
    _bte=Callable | None,
    _cid=int | None,
    _clear_authorized=bool | None,
    _cwd=str | None,
    _effective_engine_id=int | None,
    _effective_task_id=str | None,
    _en=Callable | None,
    _evt=dict | None,
    _evt_row_type=str | None,
    _evt_type=str | None,
    _execute_agent=Callable | None,
    _fallback_missed_reason=str | None,
    _frk=Callable | None,
    _hide_local_engine=bool | None,
    _is_local_direct=bool | None,
    _is_plugin=bool | None,
    _json=object,
    _new_task_id=str | None,
    _orig_rid=int | None,
    _loop_pool_ids_text=str | None,
    _loop_pool_authoritative=bool | None,
    _loop_pool_ids=list | None,
    _prior_task=dict | None,
    _prompt_source=str | None,
    _q_hide_local=bool | None,
    _q_rid=int | None,
    _rebuild_env=dict | None,
    _res=dict | None,
    _rid=int | None,
    _rk=str | None,
    _loop_pool_selector=str | None,
    _loop_selector_mode=bool | None,
    _sid=str | None,
    _skill_name=str | None,
    _smv=Callable | None,
    _time=object,
    _tok_reissue=dict | None,
    c=object,
    c3=object,
    db=object,
    db_lock=object,
    evt=dict | None,
    get_agent_workdir=Callable | None,
    get_task=Callable | None,
    is_plugin_mode=Callable | None,
    old=dict | None,
    pick_engine=Callable | None,
    clear_self_loop=bool | None,
    local_only=bool | None,
    reason=str | None,
    refresh_binding=bool | None,
    skip_debounce=bool | None,
    reissue_task_session_token=Callable | None,
    requeue_task=Callable | None,
    reset_event_terminal=Callable | None,
    runtime_credential_id=Callable | None,
    seq=int,
    set_meta_value=Callable | None,
    start_direct_agent=Callable | None,
    task_id=str | None,
    task_status=str | None,
    user=dict,
)

class RedispatchEventState:
    __slots__ = (
        '_be',
        '_binding_info',
        '_bte',
        '_cid',
        '_clear_authorized',
        '_cwd',
        '_effective_engine_id',
        '_effective_task_id',
        '_en',
        '_evt',
        '_evt_row_type',
        '_evt_type',
        '_execute_agent',
        '_fallback_missed_reason',
        '_frk',
        '_hide_local_engine',
        '_is_local_direct',
        '_is_plugin',
        '_json',
        '_new_task_id',
        '_orig_rid',
        '_loop_pool_ids_text',
        '_loop_pool_authoritative',
        '_loop_pool_ids',
        '_prior_task',
        '_prompt_source',
        '_q_hide_local',
        '_q_rid',
        '_rebuild_env',
        '_res',
        '_rid',
        '_rk',
        '_loop_pool_selector',
        '_loop_selector_mode',
        '_sid',
        '_skill_name',
        '_smv',
        '_time',
        '_tok_reissue',
        'c',
        'c3',
        'db',
        'db_lock',
        'evt',
        'get_agent_workdir',
        'get_task',
        'is_plugin_mode',
        'old',
        'pick_engine',
        'clear_self_loop',
        'local_only',
        'reason',
        'refresh_binding',
        'skip_debounce',
        'reissue_task_session_token',
        'requeue_task',
        'reset_event_terminal',
        'runtime_credential_id',
        'seq',
        'set_meta_value',
        'start_direct_agent',
        'task_id',
        'task_status',
        'user',

    )
    __annotations__ = build_annotations(__slots__, _REDISPATCH_EVENT_ANNOTATIONS)
    __required__ = frozenset({'seq', 'user'})
    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

def redispatch_event_impl(*, seq: int, local_only: bool = False, user: dict,
                      skip_debounce: bool = False, clear_self_loop: bool = False,
                      reason: str = "", refresh_binding: bool = True):
    state = RedispatchEventState(
        seq=seq, local_only=local_only, user=user,
        skip_debounce=skip_debounce, clear_self_loop=clear_self_loop,
        reason=reason, refresh_binding=refresh_binding)
    for _stage in REDISPATCH_EVENT_STAGE_FUNCS:
        _stopped, _value = _stage(state)
        if _stopped:
            return _value


def _first_claimable_engine(cursor, rows):
    from src.domains.runtime.engine.claim_gate import engine_claim_block, runtime_probe_states
    from src.kernel.config import log
    _rows = list(rows or [])
    _capacity_snapshot = {}
    try:
        from src.domains.runtime.public import (
            capacity_device_key, device_capacity_snapshot, log_device_capacity_skip)
        _capacity_snapshot = device_capacity_snapshot(cursor=cursor) or {}
    except Exception as e:
        log.debug(f"[redispatch] device capacity snapshot skipped: {e}")
    _ids = []
    for row in _rows:
        try:
            _ids.append(int(row[0]))
        except (TypeError, ValueError):
            log.debug(f"[redispatch] skip non-numeric engine candidate id {row[0]!r}")
            continue
    try:
        _states = runtime_probe_states(cursor, _ids)
    except Exception as e:
        log.debug(f"[redispatch] batch engine state prefetch failed: {e}")
        _states = {}
    _cap_cache: dict = {}
    for row in _rows:
        try:
            _rid = int(row[0])
        except (TypeError, ValueError):
            log.debug(f"[redispatch] skip non-numeric engine candidate id {row[0]!r}")
            continue
        if _capacity_snapshot:
            try:
                _drow = cursor.execute(
                    "SELECT COALESCE(rc.device_name, ''), COALESCE(ar.credential_id, 0) "
                    "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
                    "ON rc.id=ar.credential_id WHERE ar.id=?", (_rid,)).fetchone()
                _dkey = capacity_device_key(_drow[0], _drow[1]) if _drow else ""
                _dinfo = _capacity_snapshot.get(_dkey)
                if _dinfo is not None and not _dinfo.get("capacity_ok", True):
                    log_device_capacity_skip(_dkey, _dinfo, "redispatch")
                    continue
            except Exception as e:
                log.debug(f"[redispatch] device capacity check failed for {_rid}: {e}")
        try:
            block = engine_claim_block(
                cursor, _rid, include_worker=False, state=_states.get(_rid),
                capacity_cache=_cap_cache)
        except Exception as e:
            log.debug(f"[redispatch] engine gate check failed for {row[0]}: {e}")
            continue
        if block.allowed:
            return row
        log.info(f"[redispatch] engine {row[0]} not claimable ({block.reason}); "
                 f"try next candidate")
    return None
