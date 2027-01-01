
import asyncio

import logging

from typing import Any

from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain

from src.domains.mgmt.pipeline_config import get_pipeline_config, get_node_by_tag, get_next_node, is_node_skipped

from src.kernel.config import log
from src.kernel.db_registry import db_lock_held

_bus = get_event_bus()


async def _enqueue_lock_aware(*args):
    if db_lock_held():
        return _enqueue_via_pipeline(*args)
    return await asyncio.get_running_loop().run_in_executor(
        None, _enqueue_via_pipeline, *args)


async def dispatch_node(
    scene_id: str,
    node_id: str,
    repo_key: str,
    issue_id: str,
    event_seq: int,
    evt: dict,
    skill_name: str = "",
    skill_id: int = 0,
    skill_path: str = "",
    runtime_id: int = 0,
    pool_tag: str = "",
    user_id: str = "",
) -> dict:
    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg:
        return {"status": "failed", "node": node_id, "mode": "none", "error": "no pipeline config"}

    node = None
    from src.domains.runtime.engine.engine_select import node_matches_agent_role
    for n in cfg.get("nodes", []):
        if not isinstance(n, dict):
            continue
        if n.get("id") == node_id or node_matches_agent_role(n, node_id):
            node = n
            break
    if not node:
        return {"status": "failed", "node": node_id, "mode": "none", "error": "node not found"}

    mode = node.get("mode", "emit")
    tag = node.get("tag", node_id)

    from fastapi import HTTPException

    from src.domains.mgmt.public import (
        is_write_repo_agent as _is_write_repo_agent,
        repo_credential_guard_code,
        require_repo_credentials_complete,
    )
    if _is_write_repo_agent(tag):
        try:
            require_repo_credentials_complete(
                repo_key, f"派发节点 {tag}", {"id": user_id} if user_id else None)
        except HTTPException as _cred_exc:
            _detail = _cred_exc.detail
            if (_cred_exc.status_code == 409 and isinstance(_detail, dict)
                    and _detail.get("error_code") == repo_credential_guard_code()):
                return {"status": "blocked", "node": node_id, "mode": mode,
                        "error_code": _detail.get("error_code", ""),
                        "detail": _detail}
            raise

    await _bus.emit(GrapeEvent(
        domain=EventDomain.PIPELINE,
        type="pipeline/node/dispatched",
        repo_key=repo_key,
        issue_id=issue_id,
        agent_type=tag,
        seq=event_seq,
        payload={"node_id": node_id, "mode": mode, "skill": node.get("skill", "")},
    ))

    if mode == "emit":
        return await _dispatch_emit(node, repo_key, issue_id, event_seq, evt,
                                    skill_name, skill_id, skill_path, runtime_id, pool_tag)

    elif mode == "waterfall":
        return await _dispatch_waterfall(node, repo_key, issue_id, event_seq, evt,
                                         skill_name, skill_id, skill_path, runtime_id, pool_tag)

    elif mode == "serial":
        return await _dispatch_serial(node, repo_key, issue_id, event_seq, evt,
                                      skill_name, skill_id, skill_path, runtime_id, pool_tag)

    elif mode == "parallel":
        return await _dispatch_parallel(node, repo_key, issue_id, event_seq, evt,
                                        skill_name, skill_id, skill_path, runtime_id, pool_tag)

    else:
        log.warning(f"Pipeline executor: unknown mode '{mode}' for node {node_id}, falling back to emit")
        return await _dispatch_emit(node, repo_key, issue_id, event_seq, evt,
                                    skill_name, skill_id, skill_path, runtime_id, pool_tag)

async def _dispatch_emit(node, repo_key, issue_id, event_seq, evt,
                         skill_name, skill_id, skill_path, runtime_id, pool_tag):
    tag = node.get("tag", node["id"])
    _pool_tag = pool_tag or tag

    _skill_name, _skill_id, _skill_path = _align_skill_binding(
        node, skill_name, skill_id, skill_path)
    result = await _enqueue_lock_aware(
        repo_key, event_seq, node.get("tag", node["id"]),
        _skill_name, evt, runtime_id, issue_id, _pool_tag,
        _skill_id, _skill_path,
    )
    if result.get("error"):
        await _bus.emit(GrapeEvent(
            domain=EventDomain.PIPELINE, type="pipeline/node/failed",
            repo_key=repo_key, issue_id=issue_id, agent_type=tag, seq=event_seq,
            payload={"node_id": node["id"], "error": result["error"]},
        ))
        return {"status": "failed", "node": node["id"], "mode": "emit", "error": result["error"]}

    await _bus.emit(GrapeEvent(
        domain=EventDomain.PIPELINE, type="pipeline/node/queued",
        repo_key=repo_key, issue_id=issue_id, agent_type=tag, seq=event_seq,
        payload={"node_id": node["id"], "pool_tag": _pool_tag, "task_id": result.get("task_id")},
    ))
    return {"status": "dispatched", "node": node["id"], "mode": "emit", "task_id": result.get("task_id")}

async def _dispatch_waterfall(node, repo_key, issue_id, event_seq, evt,
                              skill_name, skill_id, skill_path, runtime_id, pool_tag):
    tag = node.get("tag", node["id"])
    event = GrapeEvent(
        domain=EventDomain.PIPELINE,
        type="pipeline/node/pre-dispatch",
        repo_key=repo_key, issue_id=issue_id, agent_type=tag, seq=event_seq,
        payload={"node_id": node["id"], "skill": node.get("skill", "")},
    )
    decision = await _bus.waterfall(event, {"block": False})

    if decision and decision.get("block"):
        log.info(f"Pipeline waterfall: node {node['id']} blocked by listener")
        await _bus.emit(GrapeEvent(
            domain=EventDomain.PIPELINE, type="pipeline/node/blocked",
            repo_key=repo_key, issue_id=issue_id, agent_type=tag, seq=event_seq,
            payload={"node_id": node["id"], "reason": decision.get("reason", "blocked")},
        ))
        return {"status": "blocked", "node": node["id"], "mode": "waterfall",
                "reason": decision.get("reason", "blocked")}

    return await _dispatch_emit(node, repo_key, issue_id, event_seq, evt,
                                skill_name, skill_id, skill_path, runtime_id, pool_tag)

async def _dispatch_serial(node, repo_key, issue_id, event_seq, evt,
                           skill_name, skill_id, skill_path, runtime_id, pool_tag):
    tag = node.get("tag", node["id"])
    listeners = node.get("listeners") or [node]

    for listener_config in listeners:
        l_tag = listener_config.get("tag", tag)
        l_skill, l_skill_id, l_skill_path = _align_skill_binding(
            listener_config, skill_name, skill_id, skill_path)
        _pool_tag = pool_tag or l_tag

        result = await _enqueue_lock_aware(
            repo_key, event_seq, l_tag, l_skill, evt, runtime_id, issue_id, _pool_tag,
            l_skill_id, l_skill_path,
        )
        if result.get("error"):
            log.warning(f"Pipeline serial step failed: {result['error']}")
            return {"status": "failed", "node": node["id"], "mode": "serial",
                    "error": result["error"], "failed_listener": l_tag}

    return {"status": "dispatched", "node": node["id"], "mode": "serial"}

async def _dispatch_parallel(node, repo_key, issue_id, event_seq, evt,
                             skill_name, skill_id, skill_path, runtime_id, pool_tag):
    tag = node.get("tag", node["id"])
    listeners = node.get("listeners") or [node]

    async def _dispatch_one(listener_config):
        l_tag = listener_config.get("tag", tag)
        l_skill, l_skill_id, l_skill_path = _align_skill_binding(
            listener_config, skill_name, skill_id, skill_path)
        _pool_tag = pool_tag or l_tag
        return await _enqueue_lock_aware(
            repo_key, event_seq, l_tag, l_skill, evt, runtime_id, issue_id, _pool_tag,
            l_skill_id, l_skill_path,
        )

    results = await asyncio.gather(*[_dispatch_one(lc) for lc in listeners], return_exceptions=True)

    errors = [str(r) for r in results if isinstance(r, Exception) or (isinstance(r, dict) and r.get("error"))]
    if errors:
        return {"status": "failed", "node": node["id"], "mode": "parallel", "errors": errors}

    return {"status": "dispatched", "node": node["id"], "mode": "parallel"}


def _align_skill_binding(node, skill_name, skill_id, skill_path):
    node_skill = str((node or {}).get("skill") or "").strip()
    if not node_skill:
        return skill_name, int(skill_id or 0), skill_path
    return node_skill, int((node or {}).get("skill_id") or 0), node_skill


def _pipeline_private_repo_error(repo_key: str, reason: str, agent_type: str) -> str:
    return (f"私有仓库 {repo_key} 禁止降级公共 worker"
            f"（reason_code={reason}，agent={agent_type}）")


def _pipeline_no_engine_error(repo_key: str, scene_id: str, agent_type: str,
                              user_id: int, issue_creator: str = "") -> dict:
    try:
        from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private
        if repo_key and repo_is_private(repo_key):
            from src.domains.runtime.engine.engine_select import (
                scene_dispatch_failure_reason,
            )
            reason = scene_dispatch_failure_reason(
                scene_id, agent_type, repo_key=repo_key, user_id=user_id,
                issue_creator=issue_creator)
            if reason:
                return {"error": reason}
    except Exception as e:
        log.warning(f"Pipeline emit: private repo failure reason resolve failed: {e}")
    return {"error": "no engine available"}


def _enqueue_via_pipeline(repo_key, seq, agent_type, skill_name, evt,
                          runtime_id, issue_id, pool_tag, skill_id=0, skill_path=""):
    try:
        from src.domains.runtime.pipeline.event_pipeline import _enqueue_pipeline_task, is_plugin_mode
        from src.domains.runtime.engine.engine_select import (
            POOL_SOURCE_DIRECTED, directed_pool_engine_ids, pick_engine,
            resolve_directive_engine, resolve_scene_user_scope,
        )

        _dir_scene, _dir_uid = resolve_scene_user_scope(
            repo_key, issue_id, evt.get("actor", ""))
        try:
            _directive = resolve_directive_engine(
                (evt.get("payload") or {}).get("engine_config"), repo_key, agent_type,
                user_id=_dir_uid, scene_id=_dir_scene)
        except Exception as _dir_e:
            log.warning(f"Pipeline emit: resolve engine_config directive failed: {_dir_e}")
            _directive = None
        if _directive and _directive.get("hit"):
            _dir_rid = _directive["runtime_id"]
            log.info(f"Pipeline emit (directed): engine_config.runtime_id={_dir_rid} "
                     f"({_directive.get('engine_name') or '-'}) locked, pool selection skipped, seq={seq}")
            _dir_uid = resolve_scene_user_scope(
                repo_key, issue_id, evt.get("actor", ""))[1]
            _enqueue_pipeline_task(
                repo_key, seq, agent_type, "", skill_name, evt,
                skill_id, skill_path, _dir_rid, issue_id,
                pool_engine_ids=directed_pool_engine_ids(_dir_rid), user_id=_dir_uid,
                pool_engine_source=POOL_SOURCE_DIRECTED,
            )
            return {"task_id": "enqueued"}

        if runtime_id:
            from src.domains.runtime import public as _runtime_public
            if not _runtime_public.runtime_heartbeat_alive_any(runtime_id):
                log.info(f"Pipeline emit: runtime_id={runtime_id} offline or stale heartbeat, dropping to pool task (agent={agent_type})")
                runtime_id = 0
        if runtime_id and repo_key:
            from src.domains.runtime.engine.repo_dispatch_policy import (
                private_repo_filter_runtime,
                private_repo_loop_scene,
                repo_is_private,
            )
            if repo_is_private(repo_key):
                _priv_scene, _priv_uid, _priv_scene_err = private_repo_loop_scene(
                    repo_key, issue_id=str(issue_id or ""))
                if _priv_scene_err:
                    return {"error": _pipeline_private_repo_error(
                        repo_key, _priv_scene_err, agent_type)}
                runtime_id, _priv_reason = private_repo_filter_runtime(
                    runtime_id, repo_key, user_id=_dir_uid or _priv_uid,
                    enforce_loop=True, scene_id=_priv_scene, agent_type=agent_type,
                    log_fn=log.warning, context=f"Pipeline emit seq={seq}")
                if _priv_reason:
                    return {"error": _pipeline_private_repo_error(
                        repo_key, _priv_reason, agent_type)}

        _pool_eids = ""
        _pool_sel_a2a = ""
        _pool_src_a2a = ""
        _pool_exp_a2a = 0
        _scene_uid = 0
        _scene_id = ""
        from src.domains.runtime.pipeline.event_pipeline import (
            _resolve_transient_dispatch_retry_5098 as _resolve_retry_5098)
        from src.domains.runtime.engine.engine_select import (
            POOL_SOURCE_SCENE_MISSING as _PSM_5098)
        if is_plugin_mode():
            _scene_id, _scene_uid = resolve_scene_user_scope(
                repo_key, issue_id, evt.get("actor", ""))
            _picked = pick_engine(repo_key, agent_type, fallback_runtime_id=0,
                                  scene_id=_scene_id, user_id=_scene_uid,
                                  issue_creator=evt.get("actor", ""))
            _gate_resolved = False
            try:
                from src.domains.runtime.pipeline.event_pipeline import _scene_pool_gate
                _gm_a2a, _gp_a2a, _gf_a2a = _scene_pool_gate(
                    _scene_id, agent_type, repo_key=repo_key, user_id=_scene_uid,
                    issue_creator=evt.get("actor", ""))
                if _gm_a2a == "selector":
                    _pool_sel_a2a = _gp_a2a["pool_selector"]
                    _pool_eids = ""
                    _gate_resolved = True
                elif _gm_a2a == "pool":
                    _pool_eids = _gp_a2a["pool_engine_ids"]
                    _pool_src_a2a = _gp_a2a.get("pool_engine_source", "") or ""
                    _pool_exp_a2a = int(_gp_a2a.get("pool_explicit", 0) or 0)
                    _gate_resolved = True
                elif _gf_a2a:
                    log.warning(f"Pipeline emit: scene={_scene_id} agent={agent_type} "
                                f"selector zero-hit, skip enqueue (Issue #1208): {_gf_a2a}")
                    return {"error": _gf_a2a}
            except Exception as _gate_e:
                log.warning(f"Pipeline emit: selector gate failed (fail-open): {_gate_e}")
            if not _gate_resolved:
                from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids
                _pool_eids = get_scene_pool_engine_ids(
                    _scene_id, agent_type, repo_key=repo_key, user_id=_scene_uid,
                    issue_creator=evt.get("actor", ""))
                try:
                    from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_pe
                    _pool_exp_a2a = _rpe_pe(_pool_eids, "", scene_id=_scene_id)
                except Exception as _rpe_exc:
                    log.warning(f"resolve_pool_explicit fallback failed, defaulting "
                                f"pool_explicit=0 (broadcast semantics): {_rpe_exc}",
                                exc_info=True)
                    _pool_exp_a2a = 0
            _picked, _pool_eids = _resolve_retry_5098(
                _picked, _pool_eids, _scene_id or "", agent_type,
                repo_key or "", _scene_uid, _pool_src_a2a == _PSM_5098)
            if _picked is None:
                return _pipeline_no_engine_error(
                    repo_key, _scene_id, agent_type, _scene_uid,
                    evt.get("actor", ""))
            runtime_id = _picked
            if _pool_eids is None:
                log.warning(f"Pipeline emit: scene={_scene_id} agent={agent_type} engines all offline (Issue #259)")
                _err5208 = f"场景绑定的引擎全部离线（scene={_scene_id}, agent={agent_type}）"
                try:
                    from src.domains.runtime.engine.dispatch_decision import (
                        scene_dispatch_failure_detail, format_dispatch_failure_reason)
                    _d5208 = scene_dispatch_failure_detail(
                        _scene_id, agent_type, repo_key=repo_key or "")
                    _err5208 = format_dispatch_failure_reason(_d5208, _err5208)
                except Exception as _e5208:
                    log.warning(f"Pipeline emit: dispatch detail build failed (Issue #5208): {_e5208}")
                return {"error": _err5208}
        elif not runtime_id:
            _scene_id, _scene_uid = resolve_scene_user_scope(
                repo_key, issue_id, evt.get("actor", ""))
            _picked = pick_engine(repo_key, agent_type, fallback_runtime_id=0,
                                  scene_id=_scene_id, user_id=_scene_uid)
            _picked, _pool_eids = _resolve_retry_5098(
                _picked, None, _scene_id or "", agent_type,
                repo_key or "", _scene_uid, False)
            if _picked is None:
                return _pipeline_no_engine_error(
                    repo_key, _scene_id, agent_type, _scene_uid,
                    evt.get("actor", ""))
            runtime_id = _picked

        _enqueue_pipeline_task(
            repo_key, seq, agent_type, "", skill_name, evt,
            skill_id, skill_path, runtime_id, issue_id,
            pool_engine_ids=_pool_eids, user_id=_scene_uid if is_plugin_mode() else 0,
            pool_selector=_pool_sel_a2a, pool_engine_source=_pool_src_a2a,
            scene_id=_scene_id if is_plugin_mode() else "",
            pool_explicit=_pool_exp_a2a,
        )
        return {"task_id": "enqueued"}
    except Exception as e:
        return {"error": str(e)[:200]}
