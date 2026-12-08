"""编排收尾自动向下游节点交办（Issue #6092 A）。

## 背景

节点 `completed` 只靠 agent 自己调用 A2A 交棒，实测 5+ 断链（vod→issue→coding→
qa→sre）。`handoff_guard` 只在收尾时「发现缺交接 → 续跑原会话/告警」，仍是把
交棒义务推回给 agent。本模块把交棒提升为**编排收尾统一触发**：

1. 按 Issue 绑定场景节点链解析 `node.next` 下游节点；
2. 以 `issue+target_agent` 作为幂等键创建 `a2a_event`（重复交办直接被拦）；
3. 复用既有入队实现（场景 skill + 引擎池门禁）派发下游任务；
4. 派发失败写结构化失败事件并留痕（不静默断链），由 `handoff_guard` 的续跑/
   升级告警兜底，人工补发通道保持不变。

## 边界

- 仅对「节点交棒义务 = a2a 且 next 非终点」的任务生效（与 handoff_guard 同判据）；
- 不改任务终态、不改 Issue 状态；下游任务由既有 claim/enqueue 链路执行；
- 任一解析/派发失败只返回结构化原因，不抛异常——收尾主流程不可被交办阻断。
"""
from __future__ import annotations

from src.kernel.config import log

STATUS_DISPATCHED = "dispatched"
STATUS_IDEMPOTENT = "idempotent"
STATUS_SKIPPED = "skipped"
STATUS_WAITING = "waiting"
STATUS_FAILED = "failed"


def _issue_ident(issue_id) -> str:
    from src.kernel.issue_ident import is_actionable_issue_number, normalize_issue_ident

    ident = normalize_issue_ident(issue_id)
    if not ident or not is_actionable_issue_number(ident):
        return ""
    return ident


def _issue_row(repo_key: str, ident: str):
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        return db.cursor().execute(
            "SELECT status, scene_id, issue_number, title FROM issue "
            "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, ident),
        ).fetchone()


def _wait_for_dispatch(cur_node: dict, next_node: dict) -> bool:
    """当前节点是否必须等组织下派批次终态后再推进（Issue #2270）。

    语义判定而不是写死 id：组织下派节点、org-dispatch-cli 技能、下一节点是
    组织聚合，或节点显式声明 ``wait_for_dispatch=true``（用户自建需求下派场景
    用该字段与普通场景区分）。
    """
    cur = cur_node or {}
    nxt = next_node or {}
    if cur.get("wait_for_dispatch") or nxt.get("wait_for_dispatch"):
        return True
    return (str(cur.get("id") or "") == "org_dispatch"
            or str(cur.get("skill") or "") == "org-dispatch-cli"
            or str(nxt.get("skill") or "") == "org-aggregate-cli")


def _next_target(repo_key: str, scene_id: str, agent_type: str) -> tuple[str, str]:
    """返回 (下游 agent, 不交办原因)。目标为空即无自动交办义务。"""
    from src.domains.runtime import handoff_guard as hg

    node = hg.resolve_node(repo_key, scene_id, agent_type)
    if not node:
        return "", "node_unresolved"
    target, reason = hg._obligation_of(node)
    return target or "", reason or ""


def idempotency_key(ident: str, target_agent: str) -> str:
    """规范交办幂等键：Issue + 目标 agent（Issue #6092 决策）。"""
    return f"issue:{ident}:auto-handoff:{target_agent}"


def _existing_handoff(repo_key: str, ident: str, target_agent: str,
                      source_seq: int, idem_key: str) -> int:
    """已存在同目标交办事件则返回其 seq（含幂等键命中与 seq 之后的任意交办）。"""
    try:
        from src.domains.runtime.event_store import find_event_by_idempotency_key

        hit = find_event_by_idempotency_key(repo_key, idem_key)
        if hit and int(hit.get("seq") or 0) > 0:
            return int(hit["seq"])
    except Exception as e:  # noqa: BLE001
        log.warning(f"[auto-handoff] idempotency lookup failed {repo_key}#{ident}: {e}")
    try:
        from src.kernel.owner_db import db_pair

        db, lock = db_pair("runtime")
        with lock:
            sql = ("SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                   "AND event_type='a2a_event' AND agent_type=?")
            params = [repo_key, f"#{ident}", target_agent]
            if int(source_seq or 0) > 0:
                sql += " AND seq>?"
                params.append(int(source_seq))
            sql += " ORDER BY seq DESC LIMIT 1"
            row = db.cursor().execute(sql, params).fetchone()
        return int(row[0]) if row else 0
    except Exception as e:  # noqa: BLE001
        log.warning(f"[auto-handoff] handoff event lookup failed {repo_key}#{ident}: {e}")
        return 0


def _resolve_skill(repo_key: str, target_agent: str, scene_id: str,
                   user_id: int) -> tuple[str, int, str]:
    from src.domains.runtime.pipeline.event_pipeline import resolve_skill_from_pipeline

    skill_name = resolve_skill_from_pipeline(
        repo_key, target_agent, scene_id=scene_id, user_id=user_id) or ""
    if not skill_name:
        return "", 0, ""
    skill_id, skill_path = 0, skill_name
    try:
        from src.domains.mgmt.public import resolve_skill_dispatch

        res = resolve_skill_dispatch(
            skill_name, 0, repo_key=repo_key, user_id=user_id,
            scene_id=scene_id, node_tag=target_agent,
            agent_type=target_agent, allow_user=False)
        if res.get("skill_id"):
            skill_id = int(res["skill_id"])
        skill_path = res.get("skill_path") or skill_name
    except Exception as e:  # noqa: BLE001 - 名字降级仍可入队
        log.warning(f"[auto-handoff] skill dispatch resolve failed "
                    f"skill={skill_name} repo={repo_key}: {e}")
    return skill_name, skill_id, skill_path


def _record(task_id: str, *, status: str, target: str, seq: int = 0,
            reason: str = "") -> None:
    try:
        from src.domains.runtime.handoff_guard import record_auto_handoff

        record_auto_handoff(task_id, status=status, target_agent=target,
                            seq=int(seq or 0), reason=reason)
    except Exception as e:  # noqa: BLE001
        log.debug(f"[auto-handoff] record audit skipped task={task_id}: {e}")


def dispatch_next_node(task: dict, *, source: str = "stream_end") -> dict:
    """为已完成任务自动交办下游节点。

    返回 ``{status, target_agent, seq, reason}``：
    - dispatched：已创建并派发下游 a2a_event；
    - idempotent：同 issue+target 已交办（重复调用/续跑轮）；
    - skipped：无交办义务（末节点/无绑定/智能推荐）；
    - failed：可解析出下游但派发失败（调用方走续跑/告警兜底）。
    """
    out = {"status": STATUS_SKIPPED, "target_agent": "", "seq": 0,
           "reason": "", "source": source}
    task = task or {}
    task_id = str(task.get("id") or "")
    repo_key = str(task.get("repo_key") or "").strip()
    agent_type = str(task.get("agent_type") or "").strip()
    ident = _issue_ident(task.get("issue_id"))
    if not repo_key or not agent_type or not ident:
        out["reason"] = "no_issue_binding"
        return out
    out["target_agent"] = ""
    try:
        row = _issue_row(repo_key, ident)
        if not row:
            out["reason"] = "issue_missing"
            return out
        status = str(row[0] or "").strip()
        scene_id = str(row[1] or "").strip()
        if status in ("completed", "cancelled", "failed"):
            out["reason"] = f"issue_terminal:{status}"
            return out
        if status in ("pending_review", "awaiting_input"):
            out["reason"] = f"issue_waiting:{status}"
            return out
        # 合并单次读取（MR !3080 线上清单坏味道修复）：原先 scene 回退与
        # scene_uid 各调一次 get_issue_scene，现取一次复用两个字段。
        try:
            from src.api.session_store import get_issue_scene
            _scene_info = get_issue_scene(repo_key, f"#{ident}")
        except Exception as exc:
            log.warning(f"auto_handoff get_issue_scene failed: "
                        f"repo_key={repo_key} ident={ident}: {exc!r}")
            _scene_info = ("", 0)
        if not scene_id:
            # issue 行场景为空时回退 issue_state 绑定（与派发侧同源）。
            scene_id = (str(_scene_info[0] or "")).strip()
        target, skip_reason = _next_target(repo_key, scene_id, agent_type)
        out["target_agent"] = target
        if not target:
            out["reason"] = skip_reason
            return out

        # Issue #2270：组织下派节点必须等批次所有 target 终态后再推进聚合，
        # 不允许 stream_end 自动交办提前把 qa 建出来。用户自建“需求下派”场景
        # 通过节点字段 wait_for_dispatch=true 声明同语义（与普通场景区分）。
        try:
            from src.api.pipeline_config import get_pipeline_transition

            _tr = get_pipeline_transition(scene_id, agent_type, repo_key=repo_key) or {}
        except Exception as exc:  # noqa: BLE001 - 场景解析失败不阻断后续既有判定
            log.warning(f"[auto-handoff] transition lookup failed "
                        f"repo={repo_key} scene={scene_id} agent={agent_type}: {exc}")
            _tr = {}
        if _wait_for_dispatch(_tr.get("node") or {}, _tr.get("next_node") or {}):
            out.update(status=STATUS_WAITING, target_agent=target,
                       reason="wait_for_dispatch")
            _record(task_id, status=STATUS_WAITING, target=target,
                    reason="wait_for_dispatch")
            log.info(f"[auto-handoff] {repo_key}#{ident} {agent_type} -> {target} "
                     f"waiting for dispatch terminal (scene={scene_id})")
            return out

        source_seq = int(task.get("event_seq") or 0)
        idem_key = idempotency_key(ident, target)
        existing = _existing_handoff(repo_key, ident, target, source_seq, idem_key)
        if existing:
            out.update(status=STATUS_IDEMPOTENT, seq=existing, reason="existing_handoff")
            _record(task_id, status=STATUS_IDEMPOTENT, target=target, seq=existing)
            return out

        from src.domains.runtime.engine.engine_select import (
            _repo_user_id, engine_name, pick_engine,
        )
        from src.domains.runtime.pipeline.event_pipeline import (
            _a2a_actor_for, _enqueue_pipeline_task, _fail_event,
            _land_scene_missing_payload, _scene_pool_gate, is_plugin_mode,
        )
        from src.kernel.repo_key import from_repo_key

        scene_uid = 0
        try:
            scene_uid = int(_scene_info[1] or 0)
        except (TypeError, ValueError) as exc:
            log.warning(f"auto_handoff scene_uid parse failed: "
                        f"repo_key={repo_key} ident={ident}: {exc!r}")
            scene_uid = 0
        if not scene_uid:
            scene_uid = _repo_user_id(repo_key, issue_creator="")

        skill_name, skill_id, skill_path = _resolve_skill(
            repo_key, target, scene_id, scene_uid)
        if not skill_name:
            out.update(status=STATUS_FAILED, reason="skill_unresolved")
            _record(task_id, status=STATUS_FAILED, target=target,
                    reason="skill_unresolved")
            return out

        engine_id = pick_engine(
            repo_key, target, fallback_runtime_id=int(task.get("runtime_id") or 0),
            scene_id=scene_id, user_id=scene_uid)
        if engine_id is None:
            out.update(status=STATUS_FAILED, reason="engine_unavailable")
            _record(task_id, status=STATUS_FAILED, target=target,
                    reason="engine_unavailable")
            return out
        backend = engine_name(engine_id) or ""

        pool_eids, pool_sel, pool_src = "", "", ""
        if is_plugin_mode():
            mode, pool, fail = _scene_pool_gate(
                scene_id, target, repo_key=repo_key, user_id=scene_uid)
            if fail:
                out.update(status=STATUS_FAILED, reason=fail)
                _record(task_id, status=STATUS_FAILED, target=target, reason=fail)
                return out
            pool_eids = (pool or {}).get("pool_engine_ids", "")
            pool_sel = (pool or {}).get("pool_selector", "") if mode == "selector" else ""
            pool_src = (pool or {}).get("pool_engine_source", "")
            if pool_eids is None:
                # 场景引擎全灭：不建死事件，交由续跑/告警与场景健康标记暴露。
                out.update(status=STATUS_FAILED, reason="scene_all_offline")
                _record(task_id, status=STATUS_FAILED, target=target,
                        reason="scene_all_offline")
                return out

        evt = {
            "repository": from_repo_key(repo_key),
            "issue_number": ident,
            "context": (f"编排收尾自动交办：{agent_type} 节点已完成，"
                        f"按场景节点链进入 {target}（source={source}）。"),
            "source_seq": source_seq,
            "ref_seq": source_seq,
            "auto_handoff": True,
            "repo_key": repo_key,
            "issue_id": f"#{ident}",
            "_skill_path": skill_path,
        }
        actor = _a2a_actor_for(evt, f"#{ident}", repo_key)
        evt["account"] = actor
        title = str(row[3] or "").strip() or f"A2A: → {target}"

        from src.api.a2a_dispatch_guard import append_guarded_a2a_event

        payload = {
            "repository": evt["repository"],
            "account": actor,
            "issue_number": ident,
            "context": evt["context"][:500],
            "source_seq": source_seq,
            "ref_seq": source_seq,
            "idempotency_key": idem_key,
            "auto_handoff": True,
        }
        # Issue #6092：enqueue 前 prompt_builder 需要 evt["payload"]（正常 A2A
        # 事件从库里加载自带 payload；自动交办是手工合成 evt，必须显式补齐）。
        evt["payload"] = payload
        kind, value = append_guarded_a2a_event(
            repo_key, ident, target, scene_id,
            title=title,
            summary=f"自动交办: {agent_type} → {target}",
            payload=payload, actor=actor, status="pending",
            idempotency_key=idem_key, exclude_seq=source_seq)
        if kind != "ok":
            # duplicate_key / active_dispatch / cross_channel_active 都代表已有
            # 同目标交办在途，按幂等命中处理，不再落第二条。
            existing_seq = 0
            if isinstance(value, dict):
                existing_seq = int(value.get("seq") or value.get("handoff_seq") or 0)
            out.update(status=STATUS_IDEMPOTENT, seq=existing_seq,
                       reason=kind)
            _record(task_id, status=STATUS_IDEMPOTENT, target=target,
                    seq=existing_seq, reason=kind)
            return out
        seq = int(value or 0)
        if seq <= 0:
            # append_event 撞 idempotency 唯一索引时返回已存在事件的负 seq
            #（event_store._existing_seq_for_idempotency）；负值 = 已有同目标
            # 交办在途，按幂等命中处理；0 = 落库失败。
            if seq < 0:
                existing_seq = -seq
                out.update(status=STATUS_IDEMPOTENT, seq=existing_seq,
                           reason="existing_handoff")
                _record(task_id, status=STATUS_IDEMPOTENT, target=target,
                        seq=existing_seq, reason="existing_handoff")
            else:
                out.update(status=STATUS_FAILED, reason="event_store_failed")
                _record(task_id, status=STATUS_FAILED, target=target,
                        reason="event_store_failed")
            return out

        try:
            if pool_src == "scene_missing":
                _land_scene_missing_payload(seq, repo_key, scene_id, target)
            tid = _enqueue_pipeline_task(
                repo_key, seq, target, backend, skill_name, evt, skill_id,
                skill_path, engine_id, f"#{ident}",
                pool_engine_ids=pool_eids, user_id=scene_uid,
                is_scene_recommend=False, pool_selector=pool_sel,
                pool_engine_source=pool_src, scene_id=scene_id)
        except Exception as enq_err:  # noqa: BLE001
            tid = ""
            log.warning(f"[auto-handoff] enqueue failed seq={seq} target={target}: {enq_err}")
        if not tid:
            _fail_event(
                seq,
                f"编排收尾自动交办入队失败（target={target}, node={agent_type}）",
                diag={"code": "auto_handoff_enqueue_failed",
                      "target_node": target, "phase": "auto_handoff",
                      "ref_seq": source_seq})
            out.update(status=STATUS_FAILED, seq=seq, reason="enqueue_failed")
            _record(task_id, status=STATUS_FAILED, target=target, seq=seq,
                    reason="enqueue_failed")
            return out

        out.update(status=STATUS_DISPATCHED, seq=seq, reason="")
        _record(task_id, status=STATUS_DISPATCHED, target=target, seq=seq)
        log.info(f"[auto-handoff] {repo_key}#{ident} {agent_type} -> {target} "
                 f"dispatched seq={seq} task={tid} source={source}")
        return out
    except Exception as e:  # noqa: BLE001 - 收尾主流程不可被交办异常阻断
        log.warning(f"[auto-handoff] dispatch failed {repo_key}#{ident} "
                    f"{agent_type}: {e}")
        out.update(status=STATUS_FAILED, reason=f"exception:{type(e).__name__}")
        _record(task_id, status=STATUS_FAILED, target=out.get("target_agent") or "",
                reason=out["reason"])
        return out