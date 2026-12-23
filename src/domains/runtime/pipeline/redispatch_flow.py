"""Runtime redispatch flow business logic (Issue #7755)."""
from __future__ import annotations

from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.domains.runtime.routes import events as ev


def _redispatch_load_and_authorize(state):
    import json as _json
    state._json = _json
    from src.kernel.session_manager import db_lock
    state.db_lock = db_lock
    state.db = ev._rt_db
    from src.domains.runtime.engine.service import requeue_task, get_task, enqueue_task, update_task_status
    state.requeue_task = requeue_task
    state.get_task = get_task
    state.enqueue_task = enqueue_task
    state.update_task_status = update_task_status

    # 1) 幂等：30s 内已重派过则拒绝
    try:
        from src.domains.mgmt.public import get_meta_value, set_meta_value
        state.get_meta_value = get_meta_value
        state.set_meta_value = set_meta_value
        state._last = state.get_meta_value(f"redispatch:{state.seq}") or ""
        if state._last:
            import time as _time
            state._time = _time
            try:
                if state._time.time() - float(state._last) < 30 and not state.skip_debounce:
                    raise ev.HTTPException(status_code=409, detail={"code": 409, "message": "已重新派发过，请 30s 后再试"})
            except ValueError:
                pass
    except ev.HTTPException:
        raise
    except Exception:
        pass

    state.evt = ev._load_event(state.seq)

    # Issue #6190：事件行 event_type 是复派发快照的真值；旧任务行在历史 a2a 复派发中可能为空，
    # 不可用空串覆盖事件行，否则 DEVOPS_EVENT_TYPE 随本机直连/快照重建丢失。
    from src.domains.runtime.pipeline.event_pipeline import event_type_from_evt as _event_type_from_evt
    state._event_type_from_evt = _event_type_from_evt
    state._evt_row_type = state._event_type_from_evt(state.evt)

    from src.api.deps import check_repo_write_access
    state.check_repo_write_access = check_repo_write_access
    state.check_repo_write_access(state.user, state.evt.get("repo_key", "") or "", "repo.task.cancel")

    # Issue #2075：已折叠终结的 Issue 拒绝重派/重放（覆盖人工补发路径）。守卫放在
    # 鉴权之后——未授权请求不得先拿到 409 与承载 PR 信息，也不得先写 skip 审计。
    try:
        from src.domains.runtime.pr_issue_auto_close import (
            check_fold_terminal, fold_terminal_skip_result)
        state.check_fold_terminal = check_fold_terminal
        state.fold_terminal_skip_result = fold_terminal_skip_result
        from src.kernel.issue_ident import native_issue_number
        state.native_issue_number = native_issue_number
        state._fold_num = state.native_issue_number(state.evt.get("issue_id"))
        if state._fold_num:
            state._fold = state.check_fold_terminal(state.evt.get("repo_key", "") or "", state._fold_num,
                                        state.evt.get("agent_type", "") or "",
                                        detail_prefix=f"redispatch seq={state.seq}")
            if state._fold:
                state._fold_detail = state.fold_terminal_skip_result(
                    state._fold, state.evt.get("agent_type", "") or "", seq=state.seq, status="rejected")
                state._fold_detail.update({
                    "code": 409,
                    "message": "该 Issue 已折叠终结（承载 PR 已合入），拒绝重派",
                })
                raise ev.HTTPException(status_code=409, detail=state._fold_detail)
    except ev.HTTPException:
        raise
    except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
        ev.log.warning(f"[redispatch] folded-terminal check failed: {_fold_e}")
    return False, None


def _redispatch_self_loop_and_dedup_guards(state):

    # Issue #5207：无关联任务的路径也带默认绑定信息（有任务时下面按快照刷新）。
    state._, state._binding_info = ev._refresh_task_binding(None, state.evt, state.refresh_binding)

    # Issue #2547：旧版入口审计留痕已移至出口包装（成功 redispatch/失败 redispatch_failed
    # 复用与快照重建、终态重建、无关联任务重触发等分支全部收敛到这一处，避免只在
    # 某个分支加判定而漏掉其余出口（重派会与本地接管会话双写同一 worktree）。

    state._tko_repo_key = state.evt.get("repo_key", "") or ""
    state._tko_issue_raw = state.evt.get("issue_id", "") or ""
    if state._tko_repo_key and state._tko_issue_raw:
        state._tko_issue_id = ""
        state._tko_sess = None
        try:
            from src.domains.runtime.engine.takeover import active_takeover_for
            state.active_takeover_for = active_takeover_for
            from src.domains.runtime.pipeline.event_pipeline import _takeover_issue_id
            state._takeover_issue_id = _takeover_issue_id
            state._tko_issue_id = state._takeover_issue_id(state._tko_issue_raw)
            state._tko_sess = state.active_takeover_for(state._tko_repo_key, state._tko_issue_id) if state._tko_issue_id else None
        except Exception as _tko_e:
            ev.log.warning(f"[redispatch] takeover guard check failed (allow): {_tko_e}")
        if state._tko_sess:
            ev.log.info(f"[redispatch] seq={state.seq} blocked: {state._tko_repo_key}{state._tko_issue_id} "
                     f"under active takeover {state._tko_sess.get('id')} "
                     f"(agent={state._tko_sess.get('agent_type')})")
            raise ev.HTTPException(status_code=409, detail={
                "code": 409,
                "message": "接管进行中，已拦截重派（already_taken_over）",
                "takeover_id": state._tko_sess.get("id") or "",
            })

    # 1.0a）自循环回声禁止经重派复活。
    # 判定按本条事件现算，与首派同源：操作者命中 bot 名单（路径 A）或 user-token 仓里
    # 操作者与主机账号同源且有在跑任务（路径 B）→ 拦；此外内容命中代发台账 → 拦
    # （该内容是我们代发的，与操作者无关）。留痕只在判据此刻不可用时兜底，不因同一
    # Issue 的历史留痕封禁同类型的正常事件。
    #
    # Issue #4965：拦截命中时提供 owner/维护者的受控清除分支
    # （clear_self_loop=True + 必填 reason + 仓库 owner/维护者强校验）。被拦事件无 agent_task，
    # 重派只能走 no-task 的 run_pipeline(replay=True)，故向本次重放传一次性放行坐标打破
    # 「清除等重派成功 / 重派等清除标记」死锁（详见 _self_loop_replay_bypass）；重派成功后
    # 再由 _run_redispatch 调 _finalize_self_loop_clear 清除标记并写审计（失败路径不删标记，
    # 无需补偿，避免「已清除未重派」半完成态）。
    # 未携带清除意图的调用仍 409 拒绝，并在错误体携带自助入口标识。
    state._blk = ev._self_loop_block_info(state.evt)
    # 仅在「确实被拦截 + owner/维护者校验通过 + 原因非空」时才授予一次性放行；
    # 未拦截事件即使携带 clear_self_loop 也不放行（否则普通仓库成员可借清除参数
    # 绕过重放期间的 self-loop/marker 护栏）。
    state._clear_authorized = False
    if state._blk.get("blocked"):
        state._self_service = ev._self_service_detail(state.seq, state.evt, state.user, state._blk)
        if state.clear_self_loop:
            if not state._self_service.get("allowed"):
                raise ev.HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "repo_role_required",
                    "message": "仅该事件所属仓库的 owner/维护者可清除自循环标记并重派",
                    "self_service": state._self_service,
                })
            if not (state.reason or "").strip():
                raise ev.HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "reason_required",
                    "message": "清除自循环标记前必须填写原因",
                    "self_service": state._self_service,
                })
            state._clear_authorized = True
        else:
            state._msg = (("事件操作者为平台账号（" + (state._blk.get("reason") or "") + "），重派会复活自循环"
                     "；仓库 owner/维护者可填原因受控清除后重派")
                    if state._blk.get("source") == "actor" else
                    "事件曾被自循环检测拦截（" + (state._blk.get("reason") or "") + "），重派需管理台人工处置"
                    if state._blk.get("source") == "event_skipped" else
                    "事件内容为系统代发（台账命中），重派会复活自循环，已拒绝")
            raise ev.HTTPException(status_code=409, detail={
                "code": 409, "message": state._msg, "self_service": state._self_service,
            })

    # 1.0b）Issue #4088：评论族事件重派的派发幂等守卫——(repo, agent, comment_id)
    # 命中且 event_seq 不同（跨 seq 重放）→ 拒绝重派并回显命中事件 seq（该评论
    # 已有首派事件，重复重派会再次送达同一 Agent 产生重复回执）；同 seq（本事件
    # 自身恢复）放行。无 cid / 非评论事件不拦截。
    try:
        state._evt_type_4088 = state.evt.get("event_type", "") or ""
        from src.domains.runtime.pipeline.event_pipeline import (
            _COMMENT_EVENT_TYPES as _comment_evt_types_4088,
        )
        state._comment_evt_types_4088 = _comment_evt_types_4088
        if state._evt_type_4088 in state._comment_evt_types_4088:
            state._pl_4088 = state.evt.get("payload") or {}
            if isinstance(state._pl_4088, str):
                try:
                    import json as _pj4088
                    state._pj4088 = _pj4088
                    state._pl_4088 = state._pj4088.loads(state._pl_4088)
                except Exception:
                    state._pl_4088 = {}
            if isinstance(state._pl_4088, dict):
                from src.kernel.repo_key import parse_repo_key as _prk4088
                state._prk4088 = _prk4088
                from src.kernel.outbound_ledger import extract_event_content_id as _xid4088
                state._xid4088 = _xid4088
                from src.domains.runtime.event_store import comment_dispatch_guard_allows_redispatch
                state.comment_dispatch_guard_allows_redispatch = comment_dispatch_guard_allows_redispatch
                state._prov4088 = state._prk4088(state.evt.get("repo_key", "") or "")[0]
                state._cid4088 = state._xid4088(state._prov4088, state._pl_4088)
                if state._cid4088:
                    state._gate4088 = state.comment_dispatch_guard_allows_redispatch(
                        state.evt.get("repo_key", "") or "",
                        state.evt.get("agent_type", "") or "", state._cid4088, state.seq)
                    if not state._gate4088.get("allowed"):
                        state._hit4088 = int(state._gate4088.get("hit_seq") or 0)
                        ev.log.info(f"[redispatch] seq={state.seq} blocked: comment_id={state._cid4088} "
                                 f"already dispatched at seq={state._hit4088} (duplicate_comment_dispatch)")
                        raise ev.HTTPException(status_code=409, detail={"code": 409,
                            "message": f"重复评论派发：comment_id={state._cid4088} 已有派发事件 "
                                       f"seq={state._hit4088}，请改为重派该事件",
                            "idempotent": True, "idempotent_hit_seq": state._hit4088})
    except ev.HTTPException:
        raise
    except Exception as _e4088:
        ev.log.warning(f"[redispatch] comment dispatch guard check failed (allow-through): {_e4088}")
    return False, None


def _redispatch_prepare_replay_task(state):

    # 1.5）onboarding 主事件重派 → 任务级自愈（Issue #46 重构后兼容）：
    #     历史 onboarding_exp/onboarding_explore 事件仍可能被 redispatch；onboarding 后端已改为「按模板创建标准任务」，
    #     旧事件映射到新任务 type（onboarding_exp→experience，onboarding_explore→dev）后走 retry_onboarding_task 补建。
    state._onb_target = (
        "experience" if state.evt.get("event_type") == "onboarding_exp"
        else "dev" if state.evt.get("event_type") == "onboarding_explore" else ""
    )
    if state._onb_target:
        from src.kernel.repo_key import split_owner_repo
        state.split_owner_repo = split_owner_repo
        from src.domains.runtime.onboarding import retry_onboarding_task
        state.retry_onboarding_task = retry_onboarding_task
        state._owner, state._repo = state.split_owner_repo(state.evt.get("repo_key", "") or "")
        ev.log.info(f"[redispatch] seq={state.seq} onboarding {state._onb_target}: task-level retry, repo={state.evt.get('repo_key')}")
        state._res = state.retry_onboarding_task(state.evt.get("repo_key", "") or "", state._owner, state._onb_target)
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
        # Issue #2547：引导重派为任务级自愈（无新 agent 任务）——回执 task_id=None
        # + note 说明，不再用 "(new)" 占位冒充任务 id。
        return True, ev._redispatch_success(None, (state._res or {}).get("seq", 0), original_seq=state.seq,
                                   note="onboarding 重派走任务级自愈重建，不产生新 agent 任务（task_id 为空）",
                                   **ev._redispatch_binding_extra(state._binding_info))

    state.task_id = ""
    with state.db_lock:
        state.c = state.db.cursor()
        state.c.execute("SELECT id, status, runtime_id FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (state.seq,))
        state.tr = state.c.fetchone()
        if state.tr:
            state.task_id, state.task_status, state._orig_rid = state.tr[0], state.tr[1] or "", state.tr[2] or 0
    # Issue #521：回执 task_id 一律返回收敛后实际有效任务（queued 复用=原 ID，终态重建=新 ID）
    state._effective_task_id = state.task_id
    state._effective_engine_id = state._orig_rid if state.tr else 0
    # Issue #4412（QA 第二轮）：终态重建时保存被取代的旧任务快照，供 retry_preview
    # 保留历史 attempt/幂等键（见 _redispatch_success.prior_task）。
    state._prior_task = None

    # 2.5) local_only：本机重试分支 — 强制使用原 runtime_id，跳过 pick_engine，不换机器
    return False, None


def _redispatch_local_only_branch(state):
    if not state.local_only:
        return False, None
    _stopped, _value = _redispatch_local_only_prepare(state)
    if _stopped:
        return True, _value
    return _redispatch_local_only_finish(state)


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
    # 4) 事件状态回写 running（redispatch 语义：重置终态，允许重跑成功后 complete 覆盖）
    from src.domains.runtime.event_store import reset_event_terminal
    state.reset_event_terminal = reset_event_terminal
    state.reset_event_terminal(state.seq)

    # Issue #2508：人工重派后重签任务级 tk_，不复用旧任务快照 token。
    from src.domains.runtime.engine.service import reissue_task_session_token
    state.reissue_task_session_token = reissue_task_session_token
    state._tok_reissue = state.reissue_task_session_token(state._effective_task_id, clear_on_failure=False)

    # 5) 记录幂等时间戳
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
    # Issue #2547：回执真实——只返回真实任务 id；空则 None（附 note），不再 "(new)" 占位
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
    return False, None


def _redispatch_local_only_prepare(state):
    if not state.task_id:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "无关联任务，无法本机重试"})
    state.old = state.get_task(state.task_id)
    if not state.old:
        raise ev.HTTPException(status_code=404, detail={"code": 404,
            "message": "关联任务不存在，无法本机重试"})
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    # Issue #6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    state._orig_rid = state.old.get("runtime_id") or 0
    if not state._orig_rid:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原任务未绑定引擎（runtime_id=0），无法本机重试"})
    from src.domains.runtime.engine.service import runtime_credential_id, _remote_runtime_ready
    state.runtime_credential_id = runtime_credential_id
    state._remote_runtime_ready = _remote_runtime_ready
    try:
        with state.db_lock:
            state.c = state.db.cursor()
            state.c.execute("SELECT status, healthy FROM agent_runtimes WHERE id=?", (state._orig_rid,))
            state._rh = state.c.fetchone()
    except Exception:
        state._rh = None
    if not state._rh or (state._rh[0] or "") != "online" or not state._rh[1]:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原执行机器不可用（引擎下线或不健康），无法本机重试"})
    # 远端引擎额外心跳校验
    state._cid = state.runtime_credential_id(state._orig_rid) or 0
    if state._cid > 0 and not state._remote_runtime_ready(state._orig_rid):
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "原执行机器不可用（远端引擎失联），无法本机重试"})

    # Issue #521：旧任务仍为 queued → 同事务原子复用原任务行（同机重派不新建副本，
    # 避免"旧 queued 行 + 新 queued 行"双可领取副本）。UPDATE 带 status='queued' 守卫，
    # 窗口期被领取（rowcount=0）则落到下方快照重建分支按新状态处理，不留半状态。
    if (state.old.get("status") or "") == "queued":
        with state.db_lock:
            state.clq = state.db.cursor()
            state.clq.execute(
                "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
                "WHERE id=? AND status='queued'",
                (state._orig_rid, state.task_id))
            state._lq_reused = state.clq.rowcount > 0
            if state._lq_reused:
                ev._apply_refreshed_binding_to_row(state.clq, state.task_id, state.old, state._binding_info)
            state.db.commit()
        if state._lq_reused:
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
                    state._evt_lq = {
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
                        state._evt_lq, state._orig_rid, state.task_id,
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


    # 校验通过 → 复用原 task 快照参数 + 原 runtime_id 新建任务（不调 pick_engine）
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _is_plugin_mode
    state._is_plugin_mode = _is_plugin_mode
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
    # Issue #427：PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
    # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
    from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
    state._bte = _bte
    # Issue #6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._rebuild_env = state._bte(repo_key=state.old.get("repo_key") or "",
                        agent_type=state.old.get("agent_type") or "",
                        issue_id=state.old.get("issue_id") or "",
                        runtime_id=state._orig_rid,
                        account=state.old.get("account") or "",
                        issue_number=state.old.get("issue_id") or "",
                        scene_id_override=ev._redispatch_scene_override(state.evt),
                        event_type=state._evt_type)
    # [Issue #1208 补漏 2026-11-18] 本分支是 local_only「本机重试」，语义就是钉住原引擎、
    # 不换机器，因此池列仍取旧任务快照（按场景改写圈池会与钉住的 runtime_id 打架：
    # 场景切 selector 后原引擎不在标签命中集，bound claim 会被 selector 守卫 fail-closed）。
    # 双池互斥由 enqueue_task 单点收口兜底（见 service.enqueue_task）。
    state._pool_ids_l = state.old.get("pool_engine_ids") or ""
    state._pool_sel_l = state.old.get("pool_selector") or ""
    # Issue #2547：失败不吞——同机重试入队三段式收口（异常/未入队显式 409/500，
    # 成功回执真实 task_id；字段组装收敛 _build_enqueue_kwargs 单一来源）
    state._new_task_id = ev._enqueue_task_verified(
        state.seq, **ev._build_enqueue_kwargs(
            state.old, runtime_id=state._orig_rid, cwd=state._cwd, env_extra=state._rebuild_env,
            issue_session_id=state._sid, plugin=state._is_plugin_mode(),
            pool_agent_type="", pool_engine_ids=state._pool_ids_l,
            pool_selector=state._pool_sel_l, event_type=state._evt_type))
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
    # 事件状态回写 running（redispatch 语义：重置终态，允许重跑成功后 complete 覆盖）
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
    return False, None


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


def _redispatch_running_plugin_switch(state):

    if state._is_plugin:
        state._new_rid = 0
        # Issue #5294：开关开启时不识别本机直连引擎——本分支不做本机回退、不触发直跑。
        state._hide_local_engine = ev._local_engine_switch_on()
        with state.db_lock:
            state.c2 = state.db.cursor()
            state.c2.execute("SELECT pool_tag, pool_engine_ids, pool_selector, repo_key, user_id FROM agent_tasks WHERE id=?", (state.task_id,))
            state._ptag_row = state.c2.fetchone()
            state._ptag = ""
            state._pool_eids = []
            state._psel = ""
            state._task_repo = ""
            state._task_uid = 0
            if state._ptag_row:
                state._ptag = state._ptag_row[0] or ""
                import json as _json_pe
                state._json_pe = _json_pe
                try:
                    state._raw_eids = state._ptag_row[1] or ""
                    if state._raw_eids:
                        state._pool_eids = [int(x) for x in state._json_pe.loads(state._raw_eids) if x]
                except Exception:
                    pass
                state._psel = state._ptag_row[2] or ""
                state._task_repo = state._ptag_row[3] or ""
                state._task_uid = state._ptag_row[4] or 0
            # Requeue
            # Issue #3635：手工重派回队同样刷新 900s 硬窗口计时基线（与回收/回炉
            # 各路径一致，防旧 created_at 在下一轮 sweep 立即误判死）。
            from src.domains.runtime.engine.service import _queued_baseline_set_fragment
            state._queued_baseline_set_fragment = _queued_baseline_set_fragment
            state._qbs_sql, state._qbs_param = state._queued_baseline_set_fragment()
            state.c2.execute("UPDATE agent_tasks SET status='queued', started_at=NULL"
                       + state._qbs_sql + " WHERE id=? AND status IN ('dispatched','running')",
                       state._qbs_param + (state.task_id,))
            state._requeued = state.c2.rowcount > 0
            if state._requeued:
                if state.refresh_binding:
                    state._rq_old, state._binding_info = ev._refresh_task_binding(
                        state.get_task(state.task_id), state.evt, state.refresh_binding)
                    ev._apply_refreshed_binding_to_row(state.c2, state.task_id, state._rq_old, state._binding_info)
                state.c2.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (state.task_id,))
                state._old_rid_row = state.c2.fetchone()
                if state._old_rid_row and state._old_rid_row[0]:
                    from src.domains.runtime.engine.service import release_busy_slot
                    state.release_busy_slot = release_busy_slot
                    state.release_busy_slot(state._old_rid_row[0], cursor=state.c2)
                # Reassign to an online engine with the right tag + scope isolation
                # Prefer remote (credential_id > 0) so workers can claim; fall back to local direct
                # pool_engine_ids 非空 → 限定场景绑定的引擎列表（与首次派发一致）
                # pool_engine_ids 为空 → 加 scope 过滤（与 claim_by_tag 对齐）
                # [#1208 selector 重派修复 2026-11-11 ②贴证旁路] selector 任务跳过
                # tag+scope 贴证（该 SQL 无 selector 圈池，会旁路 claim 侧 selector 守卫）；
                # 置 runtime_id=0 → claim_by_tag 的 _selector_guard_blocks 圈池认领。
                if state._psel:
                    state.c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (state.task_id,))
                    ev.log.info(f"[redispatch] seq={state.seq} plugin: selector task {state.task_id} "
                             f"kept queued for claim guard (pool_selector present)")
                elif state._ptag:
                    if state._pool_eids:
                        state._ph = ",".join("?" * len(state._pool_eids))
                        state._scope_extra = f" AND ar.id IN ({state._ph})"
                        state._scope_params = list(state._pool_eids)
                    else:
                        state._repo_bare = state._task_repo.split(":", 1)[1] if ":" in state._task_repo else state._task_repo
                        state._scope_extra, state._scope_params = ev._engine_scope_extra(state._repo_bare, state._task_uid)
                    state.c2.execute(
                        "SELECT ar.id, ar.credential_id FROM agent_runtimes ar "
                        "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                        "AND (ec.tag=? OR ec.tag='all') "
                        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                        "WHERE ar.status='online' AND ar.healthy=1 AND ar.credential_id > 0"
                        + state._scope_extra +
                        " ORDER BY ar.busy_slots ASC LIMIT 1",
                        (state._ptag, *state._scope_params)
                    )
                    state._new_rid_row = state.c2.fetchone()
                    if not state._new_rid_row and not state._hide_local_engine:
                        # No remote engine with this tag, try local direct
                        # （Issue #5294：开关开启时不回退本机直连——见下方 else）
                        state.c2.execute(
                            "SELECT ar.id, ar.credential_id FROM agent_runtimes ar "
                            "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                            "AND (ec.tag=? OR ec.tag='all') "
                            "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                            "WHERE ar.status='online' AND ar.healthy=1"
                            + state._scope_extra +
                            " ORDER BY ar.busy_slots ASC LIMIT 1",
                            (state._ptag, *state._scope_params)
                        )
                        state._new_rid_row = state.c2.fetchone()
                    if state._new_rid_row:
                        state._new_rid = state._new_rid_row[0]
                        state.c2.execute("UPDATE agent_tasks SET runtime_id=? WHERE id=?", (state._new_rid, state.task_id))
                        ev.log.info(f"[redispatch] seq={state.seq} plugin: reassigned task {state.task_id} to rid={state._new_rid} (tag={state._ptag})")
                    else:
                        state.c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (state.task_id,))
                        if state._hide_local_engine:
                            # Issue #5294：本机引擎识别已关闭 → 无远端候选即 engine_unavailable，
                            # 显式点明开关，不再回退本机直跑（runtime_id=0 等远端认领/前端可见）。
                            ev.log.warning(
                                f"[redispatch] seq={state.seq} plugin: no remote engine with tag={state._ptag} "
                                f"(engine_unavailable); local engine recognition disabled by "
                                f"disable_recognize_local_engine, runtime_id=0")
                        else:
                            ev.log.warning(f"[redispatch] seq={state.seq} plugin: no engine with tag={state._ptag}, cleared runtime_id")
            state.db.commit()
            state._effective_engine_id = state._new_rid or state._effective_engine_id

        if state._new_rid and not state._hide_local_engine:
            try:
                from src.domains.runtime.engine.service import runtime_credential_id
                state.runtime_credential_id = runtime_credential_id
                state._cid = state.runtime_credential_id(state._new_rid) or 0
                if state._cid == 0:
                    from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                    state._execute_agent = _execute_agent
                    state.start_direct_agent = start_direct_agent
                    from src.domains.runtime.engine.engine_select import engine_name
                    state.engine_name = engine_name
                    from src.kernel.repo_key import from_repo_key as _frk2
                    state._frk2 = _frk2
                    state._be = state.engine_name(state._new_rid) or ""
                    state._evt = {
                        "repo_key": state.evt.get("repo_key", ""),
                        "repository": state._frk2(state.evt.get("repo_key", "")),
                        "source": (state.evt.get("repo_key", "").split(":", 1)[0] if ":" in state.evt.get("repo_key", "") else "gitcode"),
                        "issue_id": state.evt.get("issue_id", ""),
                        "agent_type": state.evt.get("agent_type", ""),
                        "event_type": state.evt.get("event_type", ""),
                        "type": state.evt.get("event_type", ""),
                        "payload": {},
                    }
                    state.start_direct_agent(state._execute_agent, (
                        state.evt.get("repo_key", ""), state.seq, state.evt.get("agent_type", ""),
                        state._be, "", state._evt, state._new_rid, state.task_id,
                    ), name=f"redispatch-{state.seq}")
                    ev.log.info(f"[redispatch] seq={state.seq} plugin: direct execution started on rid={state._new_rid}")
            except Exception as e:
                ev.log.warning(f"[redispatch] seq={state.seq} direct execution trigger failed: {e}")
    else:
        state.requeue_task(state.task_id)
    return False, None


def _redispatch_running_after_plugin(state):

    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        state.is_plugin_mode = is_plugin_mode
        if state.is_plugin_mode():
            from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain
            state.get_event_bus = get_event_bus
            state.GrapeEvent = GrapeEvent
            state.EventDomain = EventDomain
            from src.domains.mgmt.pipeline_config import get_node_by_tag
            state.get_node_by_tag = get_node_by_tag
            state.scene_id = ""
            state.node = state.get_node_by_tag(state.scene_id, state.evt["agent_type"] or "") if state.scene_id else None
            state._bus = state.get_event_bus()
            state._redispatch_event = state.GrapeEvent(
                domain=state.EventDomain.PIPELINE,
                type="pipeline/node/requeued",
                repo_key=state.evt["repo_key"],
                issue_id=state.evt["issue_id"],
                agent_type=state.evt["agent_type"],
                seq=state.seq,
                payload={"task_id": state.task_id, "tag": state.evt["agent_type"] or "",
                         "scene_id": state.scene_id, "node_id": state.node["id"] if state.node else state.evt["agent_type"]},
            )
            if ev._emit_redispatch_plugin_event(
                    state._bus, state._redispatch_event, seq=state.seq, task_id=state.task_id,
                    repo_key=state.evt.get("repo_key") or "",
                    issue_id=state.evt.get("issue_id") or "",
                    agent_type=state.evt.get("agent_type") or ""):
                ev.log.info(f"[redispatch] seq={state.seq} plugin: pipeline/node/requeued emitted, task={state.task_id}, tag={state.evt['agent_type']}")
    except Exception as e:
        # 事件构造/取总线等前置步骤异常同样不得静默（保持既有 WARNING 前缀，
        # 便于 Loki 既有查询口径继续命中）。
        ev._plugin_emit_fail("emit_error")
        ev.log.warning(f"[redispatch] plugin event emit failed: {type(e).__name__}: {e} "
                    f"reason=emit_error seq={state.seq} task_id={state.task_id or '-'} "
                    f"repo_key={state.evt.get('repo_key') or '-'} "
                    f"issue_id={state.evt.get('issue_id') or '-'} "
                    f"agent_type={state.evt.get('agent_type') or '-'}")
    return False, None


def _redispatch_queued_task_reuse(state):
    _stopped, _value = _redispatch_queued_task_reuse_part_a(state)
    if _stopped:
        return True, _value
    return _redispatch_queued_task_reuse_part_b(state)


def _redispatch_queued_task_reuse_part_a(state):
    # Issue #521：queued 任务重派 → 同一事务内原子复用原任务行（更新 runtime_id 等派发目标字段）。
    # 旧实现把 queued 落入"终态/缺失"分支：enqueue 新任务 + 保留旧 queued 行 → 同一事件两个
    # 可领取副本，且回执仍返回旧 task_id。复用原行天然无双副本、无 ID 漂移；env/prompt/skill/
    # pool 快照保持首次派发原值不动（queued 行尚未执行，无漂移风险）。
    state.old = state.get_task(state.task_id)
    if not state.old:
        raise ev.HTTPException(status_code=404, detail={"code": 404, "message": "关联任务不存在，无法重派"})
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    # Issue #6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        state.is_plugin_mode = is_plugin_mode
        state._q_is_plugin = state.is_plugin_mode()
    except Exception:
        state._q_is_plugin = False
    state._q_rid = state.old.get("runtime_id") or 0
    # Issue #5294：开关开启时不识别本机直连引擎——旧的本机绑定不再有效（置 0 重新贴证 /
    # 显式失败），池内选台不回退本机，也不触发本地直跑。
    state._q_hide_local = ev._local_engine_switch_on()
    if state._q_hide_local and ev._runtime_is_local_direct(state._q_rid):
        state._q_rid = 0
    if state._q_is_plugin and (state.old.get("pool_tag") or ""):
        # 池任务：按 tag+scope 重新选定在线引擎（与 dispatched/running 重派分支口径一致）；
        # 选不到 → runtime_id=0 贴证广播，等池内引擎 claim_by_tag 认领（#253 语义，绑定字段不动）
        state._q_pool_eids = []
        try:
            import json as _json_q
            state._json_q = _json_q
            state._q_raw = state.old.get("pool_engine_ids") or ""
            if state._q_raw:
                state._q_pool_eids = [int(x) for x in state._json_q.loads(state._q_raw) if x]
        except Exception:
            pass
        state._q_repo = state.old.get("repo_key") or ""
        state._q_uid = state.old.get("user_id") or 0
        if state._q_pool_eids:
            state._q_ph = ",".join("?" * len(state._q_pool_eids))
            state._q_scope_extra = f" AND ar.id IN ({state._q_ph})"
            state._q_scope_params = list(state._q_pool_eids)
        else:
            state._q_bare = state._q_repo.split(":", 1)[1] if ":" in state._q_repo else state._q_repo
            state._q_scope_extra, state._q_scope_params = ev._engine_scope_extra(state._q_bare, state._q_uid)
        try:
            with state.db_lock:
                state.cq = state.db.cursor()
                state.cq.execute(
                    "SELECT ar.id FROM agent_runtimes ar "
                    "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                    "AND (ec.tag=? OR ec.tag='all') "
                    "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                    "WHERE ar.status='online' AND ar.healthy=1 AND ar.credential_id > 0"
                    + state._q_scope_extra +
                    " ORDER BY ar.busy_slots ASC LIMIT 1",
                    (state.old.get("pool_tag"), *state._q_scope_params)
                )
                state._q_row = state.cq.fetchone()
                if not state._q_row and not state._q_hide_local:
                    # Issue #5294：开关开启时不回退本机直连（远端无候选即 engine_unavailable）
                    state.cq.execute(
                        "SELECT ar.id FROM agent_runtimes ar "
                        "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                        "AND (ec.tag=? OR ec.tag='all') "
                        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                        "WHERE ar.status='online' AND ar.healthy=1"
                        + state._q_scope_extra +
                        " ORDER BY ar.busy_slots ASC LIMIT 1",
                        (state.old.get("pool_tag"), *state._q_scope_params)
                    )
                    state._q_row = state.cq.fetchone()
            if state._q_row:
                state._q_rid = state._q_row[0]
            else:
                state._q_rid = 0
                if state._q_hide_local:
                    ev.log.warning(
                        f"[redispatch] seq={state.seq} queued reuse: no remote engine with "
                        f"tag={state.old.get('pool_tag')} (engine_unavailable); local engine "
                        f"recognition disabled by disable_recognize_local_engine, runtime_id=0")
        except Exception:
            pass
    else:
        if not state._q_rid:
            try:
                with state.db_lock:
                    state.cqs = state.db.cursor()
                    state.cqs.execute("SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                                (state.old.get("repo_key") or "", state.old.get("agent_type") or ""))
                    state._q_sr = state.cqs.fetchone()
                    if state._q_sr and state._q_sr[0]:
                        state._q_rid = state._q_sr[0]
            except Exception:
                pass
        try:
            from src.domains.runtime.engine.engine_select import pick_engine
            state.pick_engine = pick_engine
            state._q_rid = state.pick_engine(state.old.get("repo_key") or "", state.old.get("agent_type") or "",
                                 fallback_runtime_id=state._q_rid) or 0
        except Exception:
            state._q_rid = state.old.get("runtime_id") or 0
            if state._q_hide_local and ev._runtime_is_local_direct(state._q_rid):
                state._q_rid = 0
        if not state._q_rid and not state._q_is_plugin:
            raise ev.HTTPException(status_code=409, detail={"code": 409, "message": "无可用引擎，无法重派"})
    # 原子收敛：单事务校验仍为 queued 并复用原任务行（防领取竞态；被领取 → 409，无半状态）
    with state.db_lock:
        state.cq = state.db.cursor()
        state.cq.execute(
            "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
            "WHERE id=? AND status='queued'",
            (state._q_rid, state.task_id))
        state._q_reused = state.cq.rowcount > 0
        if state._q_reused:
            ev._apply_refreshed_binding_to_row(state.cq, state.task_id, state.old, state._binding_info)
        state.db.commit()
    if not state._q_reused:
        raise ev.HTTPException(status_code=409, detail={"code": 409,
            "message": "任务刚被引擎领取（状态已流转），请稍后重试重派"})
    return False, None


def _redispatch_queued_task_reuse_part_b(state):
    ev.log.info(f"[redispatch] seq={state.seq} queued reuse: task {state.task_id} reassigned rid={state._q_rid}")
    # 本机 direct 引擎（cid=0 且 rid>0）→ 直接触发执行，复用行无需 worker 认领
    # （Issue #5294：开关开启时不识别本机直连 → 不触发本地直跑）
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
                state._q_be = state._en(state._q_rid) or ""
                state._q_rk = state.old.get("repo_key") or ""
                state._q_evt = {
                    "repo_key": state._q_rk,
                    "repository": state._frk(state._q_rk),
                    "source": (state._q_rk.split(":", 1)[0] if ":" in state._q_rk else "gitcode"),
                    "issue_id": state.old.get("issue_id") or "",
                    "agent_type": state.old.get("agent_type") or "",
                    "event_type": state._evt_type,
                    "type": state._evt_type,
                    "payload": {},
                }
                state.start_direct_agent(state._execute_agent, (
                    state._q_rk, state.seq, state.old.get("agent_type") or "", state._q_be, state.old.get("skill") or "",
                    state._q_evt, state._q_rid, state.task_id,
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
    state.old = state.get_task(state.task_id)
    state._prompt_source = "snapshot"
    state._fallback_missed_reason = ""
    state._prior_task_id = (state.old.get("id") or state.task_id) if state.old else state.task_id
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
        state._history_prompt_lookup = _history_prompt_lookup

        state.old, state._prompt_source, state._fallback_missed_reason = ev._resolve_redispatch_prompt(
            state.evt, state.old, state._history_prompt_lookup)
        if state._prompt_source == "event_payload":
            ev.log.info(f"[redispatch] seq={state.seq} rebuilt prompt from event payload "
                     f"(prior_task_id={state._prior_task_id}, chars={len(state.old.get('prompt') or '')})")
        elif state._prompt_source == "snapshot":
            ev.log.info(f"[redispatch] seq={state.seq} recovered prompt from historical task "
                     f"(prior_task_id={state._prior_task_id})")
        if state._prompt_source == "none":
            ev.log.warning(f"[redispatch] seq={state.seq} prompt rebuild missed "
                        f"(prior_task_id={state._prior_task_id}, "
                        f"reason={state._fallback_missed_reason or 'unknown'})")
    return False, None


def _redispatch_reuse_task_pool_binding(state):
    # Issue #5207：终态重建前按 refresh_binding 刷新 skill/prompt 快照。
    state.old, state._binding_info = ev._refresh_task_binding(state.old, state.evt, state.refresh_binding)
    state._sid = state.old.get("issue_session_id") or ""
    state._env = {}
    # ===== Issue #253 改动1：重派贴证 — 绑定从 issue 场景重读（不抄旧任务快照）=====
    # 终态重建的新任务此前不带 pool_engine_ids：绑定引擎查询瞬时落空 → _rid=0
    # 按「场景现行配置」成对解析——只重读 id 池 + 透传旧快照 selector 会让场景改模式后的
    state._pool_253 = ""
    state._pool_253_authoritative = False
    state._pool_ids_253, state._rp_sel_253, state._scene_253, state._scene_uid_253, state._auth_253 = \
        ev._redispatch_pool_columns(state.old)
    # Issue #5294：开关开启时不识别本机直连引擎——旧绑定/贴证链不得再把任务
    # 落到 credential_id=0 行并直跑（本机 local_claimer 已停止认领）。
    state._hide_local_engine_253 = ev._local_engine_switch_on()
    if state._pool_ids_253 is None:
        from src.domains.runtime.pipeline.event_pipeline import _fail_scene_all_offline
        state._fail_scene_all_offline = _fail_scene_all_offline
        state._fail_scene_all_offline(state.seq, state._scene_253, state.old.get("agent_type") or "",
                                context="Redispatch", repo_key=state.old.get("repo_key") or "")
        state._msg_541 = "场景绑定的引擎全部离线，无法重派（请检查引擎在线状态）"
        try:
            from src.domains.runtime.engine.engine_select import scene_dispatch_failure_reason
            state.scene_dispatch_failure_reason = scene_dispatch_failure_reason
            state._msg_541 = state.scene_dispatch_failure_reason(
                state._scene_253, state.old.get("agent_type") or "",
                repo_key=state.old.get("repo_key") or "",
                user_id=state._scene_uid_253) or state._msg_541
        except Exception:
            pass
        raise ev.HTTPException(status_code=409, detail={
            "code": 409,
            "message": state._msg_541})
    state._pool_253 = state._pool_ids_253 or ""
    state._pool_253_authoritative = state._auth_253
    if state.refresh_binding and state._auth_253:
        # Issue #5207：场景权威重读成功 → engine 绑定来源标 refreshed。
        state._binding_info["engine_source"] = "refreshed"
    state._pool_log_253 = ev._redispatch_pool_log_line(state.old, state._rp_sel_253, state._pool_253, state._scene_253)
    if state._pool_log_253:
        ev.log.info(f"[redispatch] seq={state.seq} {state._pool_log_253}")
    # selector 轨入队前零命中校验（与首次派发 _scene_pool_gate 同尺）：命中 0 台
    # 健康引擎则不入队、事件立即 failed + 409，而不是 queued 挂到 120s 降级判死。
    if state._rp_sel_253:
        state._sel_dead_253 = ev._redispatch_selector_zero_hit(
            state._rp_sel_253, state.old.get("agent_type") or "",
            repo_key=state.old.get("repo_key") or "", user_id=state._scene_uid_253)
        if state._sel_dead_253:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event as _fail_evt_sel
            state._fail_evt_sel = _fail_evt_sel
            state._fail_evt_sel(state.seq, state._sel_dead_253,
                          diag={"code": "SELECTOR_NO_ENGINE",
                                "target_stage": "redispatch"})
            raise ev.HTTPException(status_code=409, detail={
                "code": 409, "message": state._sel_dead_253})
    # 重派时重新解析路由：旧 task 快照的 runtime_id 可能为 0（120s 超时回收产物）。
    # fallback 链：task.runtime_id → session.runtime_id → 拒派。
    state._rid = state.old.get("runtime_id") or 0
    # Issue #5294：开关开启时旧的本机直连绑定失效（置 0 → 重新贴证 / 显式失败，
    # 绝不把任务交给已停止认领的本机并直跑）。
    if state._hide_local_engine_253 and ev._runtime_is_local_direct(state._rid):
        state._rid = 0
    # [#1208 selector 重派修复 2026-11-11 ②贴证旁路] selector 任务跳过贴证链
    # （old.runtime_id→session→pick_engine 全程无视 selector 圈池，实测 selector
    # 任务重派被贴证到本机 global 引擎并直跑，claim 侧 selector 守卫被完全旁路）。
    # _rid=0 = 贴证广播合法结局（#521 守卫只入队不直跑），入队后由 claim_by_tag
    # 的 selector 守卫（service._selector_guard_blocks）圈池认领——与首次派发同尺。
    # [Issue #1208 补漏第二轮] 贴证闸门一律按**生效池模式**判定（selector 生效 /
    # 场景权威 id 池），不再看旧任务快照 old.get("pool_selector")：
    #   D-1 selector 生效但快照 selector 空 → 旧键放行 session/pick_engine/tag 贴证，
    #       任务被钉在池外引擎（selector 守卫 fail-closed）→ 卡死；
    #   D-2 场景切 id 池且快照 selector 非空 → 旧键让三条闸门全部跳过，沿用旧
    #       runtime_id，旧引擎不在新池内 → 名单守卫 fail-closed → 卡死。
    state._sel_mode_253 = bool((state._rp_sel_253 or "").strip())
    state._pool_only_253 = ev._redispatch_claims_by_pool(
        state._rp_sel_253, state._pool_ids_253, state._auth_253, state.is_plugin_mode())
    if state._pool_only_253:
        state._rid = 0
    # [selector 修复补丁] _rid=0 后不得进 fallback 链（session→pick_engine 会
    # 重新选台无视圈池，实测又贴证到本机 2 直跑）——池任务保持 0 等认领
    if not state._rid and not state._pool_only_253:
        # task runtime_id=0 → 查 session 主引擎
        try:
            with state.db_lock:
                state.c3 = state.db.cursor()
                state.c3.execute("SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                           (state.old.get("repo_key") or "", state.old.get("agent_type") or ""))
                state._sr = state.c3.fetchone()
                if state._sr and state._sr[0]:
                    state._rid = state._sr[0]
        except Exception:
            pass
    # [selector 修复补丁] 无条件 pick_engine 也会覆盖 _rid → selector 任务跳过
    if not state._pool_only_253:
        try:
            from src.domains.runtime.engine.engine_select import pick_engine
            state.pick_engine = pick_engine
            state._rid = state.pick_engine(state.old.get("repo_key") or "", state.old.get("agent_type") or "", fallback_runtime_id=state._rid) or 0
        except Exception:
            state._rid = 0
    return False, None


def _redispatch_reuse_task_plugin_select(state):
    # Plugin mode: prefer an engine that has the matching tag + scope isolation
    # pool_engine_ids 非空 → 限定场景绑定的引擎列表（与首次派发一致）
    # pool_engine_ids 为空 → 加 scope 过滤（与 claim_by_tag 对齐）
    # Issue #253 改动1：重读绑定 authoritative 时以场景为准（快照里的 pool 残值可能已被
    # 撕证/中间代任务写空，以旧快照过滤会回到"凭运气"）；无绑定时才看快照值（兼容空场景）。
    # 场景权威 id 池轨仍走这里（#253 本机直跑路径）：下方在 _pool_253 名单内定向
    # 贴证，不会落到池外；selector 轨才整段跳过（保持 _rid=0 由 selector 守卫认领）。
    if state.is_plugin_mode() and state.old.get("pool_tag") and not state._sel_mode_253:
        # [selector 修复补丁] tag-SQL 贴证同样无视圈池 → selector 任务跳过（保持 _rid=0 等认领）
        try:
            state._old_pool_eids = []
            import json as _json_pe2
            state._json_pe2 = _json_pe2
            if state._pool_253_authoritative:
                if state._pool_253:
                    state._old_pool_eids = [int(x) for x in state._json_pe2.loads(state._pool_253) if x]
                else:
                    state._old_pool_eids = []
            else:
                try:
                    state._raw = state.old.get("pool_engine_ids") or ""
                    if state._raw:
                        state._old_pool_eids = [int(x) for x in state._json_pe2.loads(state._raw) if x]
                except Exception:
                    pass
            state._old_repo = state.old.get("repo_key") or ""
            state._old_uid = state.old.get("user_id") or 0
            if state._old_pool_eids:
                state._ph2 = ",".join("?" * len(state._old_pool_eids))
                state._scope_extra2 = f" AND ar.id IN ({state._ph2})"
                state._scope_params2 = list(state._old_pool_eids)
            else:
                state._repo_bare2 = state._old_repo.split(":", 1)[1] if ":" in state._old_repo else state._old_repo
                state._scope_extra2, state._scope_params2 = ev._engine_scope_extra(state._repo_bare2, state._old_uid)
            with state.db_lock:
                state.c3 = state.db.cursor()
                state._cid_guard2 = (" AND ar.credential_id > 0"
                               if state._hide_local_engine_253 else "")
                state.c3.execute(
                    "SELECT ar.id FROM agent_runtimes ar "
                    "JOIN engine_capabilities ec ON ec.runtime_id=ar.id AND ec.enabled=1 "
                    "AND (ec.tag=? OR ec.tag='all') "
                    "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                    "WHERE ar.status='online' AND ar.healthy=1"
                    + state._cid_guard2 + state._scope_extra2 +
                    " ORDER BY ar.busy_slots ASC LIMIT 1",
                    (state.old.get("pool_tag"), *state._scope_params2)
                )
                state._tagged_rid = state.c3.fetchone()
                if state._tagged_rid:
                    state._rid = state._tagged_rid[0]
        except Exception:
            pass
    if not state._rid and not state.is_plugin_mode():
        raise ev.HTTPException(status_code=409, detail={"code": 409, "message": "无可用引擎，无法重派"})
    try:
        from src.domains.runtime.engine.service import runtime_credential_id
        state.runtime_credential_id = runtime_credential_id
        state._cid = state.runtime_credential_id(state._rid) or 0
    except Exception:
        state._cid = -1
    state._is_local_direct = (state._cid == 0) and not state._hide_local_engine_253
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        state.get_agent_workdir = get_agent_workdir
        state._cwd = state.get_agent_workdir(state.old.get("repo_key") or "", state.old.get("agent_type") or "",
                                state.old.get("issue_id") or "", ev._task_pr_number(state.old))
    except Exception:
        state._cwd = state.old.get("cwd") or ""

    # Always enqueue (stores full prompt + env), then trigger direct if local
    # 重派丢 env 修复（2026-10-10 事故）：复用正常入队的 env 组装，不再传空 env_extra
    # Issue #427：PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
    # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
    from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
    state._bte = _bte
    # Issue #6190：旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
    state._evt_type = state._evt_row_type or state.old.get("event_type") or ""
    state._rebuild_env = state._bte(repo_key=state.old.get("repo_key") or "",
                        agent_type=state.old.get("agent_type") or "",
                        issue_id=state.old.get("issue_id") or "",
                        runtime_id=state._rid,
                        account=state.old.get("account") or "",
                        issue_number=state.old.get("issue_id") or "",
                        scene_id_override=ev._redispatch_scene_override(state.evt),
                        event_type=state._evt_type)
    # Issue #5934：把 prompt 来源/兜底失败原因随任务下发，依赖校验在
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
    # Issue #2547：失败不吞——终态重建入队三段式收口（异常/未入队显式
    # 409/500 + 后置校验；字段组装收敛 _build_enqueue_kwargs 单一来源）
    # pool 三字段按 [#1208 补漏 2026-11-18] 成对解析口径透传
    # （selector 模式=id 池空；id/uid 模式=selector 空），快照 selector
    # 原样透传会让场景改模式后的重派任务互斥死锁或退化成广播。
    state._new_task_id = ev._enqueue_task_verified(
        state.seq, **ev._build_enqueue_kwargs(
            state.old, runtime_id=state._rid, cwd=state._cwd, env_extra=state._rebuild_env,
            issue_session_id=state._sid, plugin=state.is_plugin_mode(),
            pool_engine_ids=state._pool_ids_253,
            pool_selector=state._rp_sel_253,
            pool_explicit=(1 if (state._pool_253_authoritative and state._pool_ids_253) else None),
            event_type=state._evt_type))
    # Issue #2547 QA Spec-2：出口防御守卫——收口被旁路/契约破坏（返回空）
    # 直落出口时，先于 reset_event_terminal 与幂等时间戳触发 500，事件保持
    # 原终态语义，不再产生「悬挂 running + 500」。
    if not state._new_task_id:
        raise ev.HTTPException(status_code=500, detail={"code": 500,
            "message": f"重派出出口缺少有效任务 id（seq={state.seq}，入队收口被旁路）"})
    state._effective_task_id = state._new_task_id
    state._effective_engine_id = state._rid
    # Issue #4412（QA 第二轮）：旧任务快照交给回执，retry_preview 基于
    # 旧任务生成（historical_attempts / 幂等键不随新任务归零）。
    state._prior_task = state.old
    return False, None


def _redispatch_reuse_task_enqueue_direct(state):
    # Issue #4933：仅当被重派的旧任务**本身带 resume-from-cascade 标记**
    # （即系统 report_missing 级联取消，而非用户主动终止）时，才给新任务
    # 补写同一溯源标记。用户取消的旧任务无标记 → 新任务照常执行但不复活。
    if (state.task_status or "") == "cancelled":
        try:
            from src.domains.runtime.engine import cascade_resume as _cr
            state._cr = _cr
            if state._cr.task_has_resume_marker_by_id(state.task_id):
                state._cr.mark_resume_from_cascade(
                    state._new_task_id,
                    reason=f"redispatch of cascade-cancelled task {state.task_id}",
                    trigger="events_redispatch", only_cancelled=False)
        except Exception as _cme:  # noqa: BLE001 - 标记失败不阻断重派
            ev.log.warning(f"[redispatch] seq={state.seq} mark resume-from-cascade failed: {_cme}")
    # If local direct engine, trigger direct execution (no worker will claim)
    # Issue #253 改动1 守卫：_rid=0 时禁止触发直跑。runtime_credential_id(0) 返回 None，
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
    # 无关联任务（引擎不可用时未创建 task 快照的历史事件）
    state._event_type = state.evt.get("event_type", "unknown")


    state._issue_id = state.evt.get("issue_id", "") or ""
    state._scene_id = state.evt.get("scene_id", "") or ""
    if state._event_type == "a2a_event" and state._issue_id.startswith("#pr_") and state._scene_id:
        try:
            from src.domains.runtime.pipeline.event_pipeline import _dispatch_pr_subscription_redispatch
            state._dispatch_pr_subscription_redispatch = _dispatch_pr_subscription_redispatch
            state._res = state._dispatch_pr_subscription_redispatch(state.evt, state.seq, state._scene_id)
            if state._res:
                ev.log.info(f"[redispatch] seq={state.seq} PR subscription re-dispatch ok, scene={state._scene_id}")
                try:
                    from src.domains.mgmt.public import set_meta_value as _smv
                    state._smv = _smv
                    import time as _tm
                    state._tm = _tm
                    state._smv(f"redispatch:{state.seq}", str(state._tm.time()))
                except Exception:
                    pass
                from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
                state._mark_redisp = _mark_redisp
                state._mark_redisp(state.seq, state.seq)
                return True, ev._redispatch_success(None, state.seq,
                                           note="重派走事件重建（同 seq 重入），无新 agent 任务",
                                           **ev._redispatch_binding_extra(state._binding_info))
            else:
                raise ev.HTTPException(status_code=409, detail={"code": 409,
                    "message": "重派失败：PR订阅场景引擎不可用或无QA节点"})
        except ev.HTTPException:
            raise
        except Exception as e:
            ev.log.warning(f"[redispatch] seq={state.seq} PR subscription re-dispatch failed: {e}")
            raise ev.HTTPException(status_code=500, detail={"code": 500, "message": f"重派异常: {str(e)[:100]}"})

    if state._event_type == "a2a_event":
        # Issue #4345：候选探测 + 错误逐档映射已收敛到 _redispatch_a2a_event。
        state._a2a_res = ev._redispatch_a2a_event(state.seq, state.evt)
        state._a2a_res.update(ev._redispatch_binding_extra(state._binding_info))
        return True, state._a2a_res

    # 非 A2A 事件：从 events 表恢复参数重走 run_pipeline
    # 构建最小 webhook evt，复用 run_pipeline 路由+引擎选择+入队/执行
    try:
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline as _rp
        state._rp = _rp
        state._payload = state.evt.get("payload_raw") or state.evt.get("payload") or "{}"
        if isinstance(state._payload, str):
            try:
                state._payload = state._json.loads(state._payload)
            except Exception:
                state._payload = {}
        state._event_type = state.evt.get("event_type", "unknown")
        state._fake_raw = state._json.dumps(state._payload).encode() if isinstance(state._payload, dict) else b"{}"
        state._header_map = {"issue_opened": "Issue Hook", "issue_updated": "Issue Hook",
                       "issue_comment": "Note Hook", "pull_request_merged": "Merge Request Hook",
                       "pull_request_opened": "Merge Request Hook", "push": "push"}
        state._header = state._header_map.get(state._event_type, state._event_type)
        state._rp_result = state._rp(state._fake_raw, {"X-GitCode-Event": state._header},
                         account=state.evt.get("account", ""), repo_key_override=state.evt.get("repo_key", ""),
                         replay=True,
                         self_loop_clear_bypass=(
                             ev._self_loop_replay_bypass(state.evt) if state._clear_authorized else None))
        if state._rp_result.get("ok"):
            ev.log.info(f"[redispatch] seq={state.seq} re-run_pipeline ok, new seq={state._rp_result.get('seq')}")
            ev._mark_event_redispatched(state.seq, state._rp_result.get("seq", 0), "run_pipeline")
            try:
                from src.domains.mgmt.public import set_meta_value as _smv
                state._smv = _smv
                import time as _tm
                state._tm = _tm
                state._smv(f"redispatch:{state.seq}", str(state._tm.time()))
            except Exception:
                pass
            from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
            state._mark_redisp = _mark_redisp
            state._mark_redisp(state._rp_result.get("seq", 0) or state.seq, state.seq)
            return True, ev._redispatch_success(None, state._rp_result.get("seq", 0), original_seq=state.seq,
                                       note="重派走 run_pipeline 事件重建，无新 agent 任务",
                                       **ev._redispatch_binding_extra(state._binding_info))
        else:
            raise ev.HTTPException(status_code=409, detail={"code": 409,
                "message": f"重派失败：run_pipeline 未成功（{state._rp_result.get('event_type', 'unknown')}）"})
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
    _redispatch_queued_task_reuse_part_a,
    _redispatch_queued_task_reuse_part_b,
    _redispatch_reuse_task,
    _redispatch_resolve_replay_prompt,
    _redispatch_reuse_task_pool_binding,
    _redispatch_reuse_task_plugin_select,
    _redispatch_reuse_task_enqueue_direct,
    _redispatch_rebuild_without_task,
)

class RedispatchEventState:
    __slots__ = (
        'EventDomain',
        'GrapeEvent',
        '_',
        '_a2a_res',
        '_auth_253',
        '_be',
        '_binding_info',
        '_blk',
        '_bte',
        '_bus',
        '_cid',
        '_cid4088',
        '_cid_guard2',
        '_clear_authorized',
        '_comment_evt_types_4088',
        '_cr',
        '_cwd',
        '_dispatch_pr_subscription_redispatch',
        '_effective_engine_id',
        '_effective_task_id',
        '_en',
        '_env',
        '_event_type',
        '_event_type_from_evt',
        '_evt',
        '_evt_lq',
        '_evt_row_type',
        '_evt_type',
        '_evt_type_4088',
        '_execute_agent',
        '_fail_evt_sel',
        '_fail_scene_all_offline',
        '_fake_raw',
        '_fallback_missed_reason',
        '_fold',
        '_fold_detail',
        '_fold_num',
        '_frk',
        '_frk2',
        '_gate4088',
        '_header',
        '_header_map',
        '_hide_local_engine',
        '_hide_local_engine_253',
        '_history_prompt_lookup',
        '_hit4088',
        '_is_local_direct',
        '_is_plugin',
        '_is_plugin_mode',
        '_issue_id',
        '_json',
        '_json_pe',
        '_json_pe2',
        '_json_q',
        '_last',
        '_lq_reused',
        '_mark_redisp',
        '_msg',
        '_msg_541',
        '_new_rid',
        '_new_rid_row',
        '_new_task_id',
        '_old_pool_eids',
        '_old_repo',
        '_old_rid_row',
        '_old_uid',
        '_onb_target',
        '_orig_rid',
        '_owner',
        '_payload',
        '_ph',
        '_ph2',
        '_pj4088',
        '_pl_4088',
        '_pool_253',
        '_pool_253_authoritative',
        '_pool_eids',
        '_pool_ids_253',
        '_pool_ids_l',
        '_pool_log_253',
        '_pool_only_253',
        '_pool_sel_l',
        '_prior_task',
        '_prior_task_id',
        '_prk4088',
        '_prompt_source',
        '_prov4088',
        '_psel',
        '_ptag',
        '_ptag_row',
        '_q_bare',
        '_q_be',
        '_q_evt',
        '_q_hide_local',
        '_q_is_plugin',
        '_q_ph',
        '_q_pool_eids',
        '_q_raw',
        '_q_repo',
        '_q_reused',
        '_q_rid',
        '_q_rk',
        '_q_row',
        '_q_scope_extra',
        '_q_scope_params',
        '_q_sr',
        '_q_uid',
        '_qbs_param',
        '_qbs_sql',
        '_queued_baseline_set_fragment',
        '_raw',
        '_raw_eids',
        '_rebuild_env',
        '_redispatch_event',
        '_remote_runtime_ready',
        '_repo',
        '_repo_bare',
        '_repo_bare2',
        '_requeued',
        '_res',
        '_rh',
        '_rid',
        '_rk',
        '_rp',
        '_rp_result',
        '_rp_sel_253',
        '_rq_old',
        '_scene_253',
        '_scene_id',
        '_scene_uid_253',
        '_scope_extra',
        '_scope_extra2',
        '_scope_params',
        '_scope_params2',
        '_sel_dead_253',
        '_sel_mode_253',
        '_self_service',
        '_sid',
        '_skill_name',
        '_smv',
        '_sr',
        '_tagged_rid',
        '_takeover_issue_id',
        '_task_repo',
        '_task_uid',
        '_time',
        '_tko_issue_id',
        '_tko_issue_raw',
        '_tko_repo_key',
        '_tko_sess',
        '_tm',
        '_tok_reissue',
        '_xid4088',
        'active_takeover_for',
        'c',
        'c2',
        'c3',
        'check_fold_terminal',
        'check_repo_access',
        'clear_self_loop',
        'clq',
        'comment_dispatch_guard_allows_redispatch',
        'cq',
        'cqs',
        'db',
        'db_lock',
        'engine_name',
        'enqueue_task',
        'evt',
        'fold_terminal_skip_result',
        'get_agent_workdir',
        'get_event_bus',
        'get_meta_value',
        'get_node_by_tag',
        'get_task',
        'is_plugin_mode',
        'local_only',
        'native_issue_number',
        'node',
        'old',
        'pick_engine',
        'reason',
        'refresh_binding',
        'reissue_task_session_token',
        'release_busy_slot',
        'requeue_task',
        'reset_event_terminal',
        'retry_onboarding_task',
        'runtime_credential_id',
        'scene_dispatch_failure_reason',
        'scene_id',
        'seq',
        'set_meta_value',
        'skip_debounce',
        'split_owner_repo',
        'start_direct_agent',
        'task_id',
        'task_status',
        'tr',
        'update_task_status',
        'user',
        'x',
    )
    __annotations__ = build_annotations(__slots__)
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
