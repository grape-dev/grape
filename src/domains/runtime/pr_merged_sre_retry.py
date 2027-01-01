
from __future__ import annotations

import os

import threading

from src.kernel.config import log

_DEFAULT_ATTEMPTS = 6

_DEFAULT_BASE_DELAY = 60

_MAX_DELAY = 300

_scheduled: set = set()

_sched_lock = threading.Lock()

def _cfg_attempts() -> int:
    try:
        return int(os.environ.get("GRAPE_PR_MERGED_SRE_RETRY_ATTEMPTS",
                                  str(_DEFAULT_ATTEMPTS)) or _DEFAULT_ATTEMPTS)
    except Exception:
        return _DEFAULT_ATTEMPTS

def _cfg_base_delay() -> int:
    try:
        return int(os.environ.get("GRAPE_PR_MERGED_SRE_RETRY_DELAY",
                                  str(_DEFAULT_BASE_DELAY)) or _DEFAULT_BASE_DELAY)
    except Exception:
        return _DEFAULT_BASE_DELAY

def _delay_for(n: int) -> int:
    return min(_cfg_base_delay() * (2 ** max(0, n - 1)), _MAX_DELAY)

def _reset_registry() -> None:
    with _sched_lock:
        _scheduled.clear()

def _release_seq(seq: int) -> None:
    with _sched_lock:
        _scheduled.discard(seq)

def _normalize_params(repo_key, seq, agent_type, backend, skill_name, skill_id,
                      skill_path, evt, issue_id="", runtime_id=0,
                      scene_id="", scene_uid: "int | str" = "") -> dict:
    _scene_uid = str(scene_uid or "").strip()
    try:
        from src.kernel.user_ids import has_user_id
        if not has_user_id(_scene_uid):
            from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
            _scene_uid = resolve_scene_owner_uid(
                repo_key, scene_id, candidates=((evt or {}).get("actor", ""),),
                preferred_uid=_scene_uid)
    except Exception:
        pass
    return {
        "repo_key": repo_key or "", "seq": int(seq or 0),
        "agent_type": agent_type or "", "backend": backend or "",
        "skill_name": skill_name or "", "skill_id": int(skill_id or 0),
        "skill_path": skill_path or "", "evt": dict(evt or {}),
        "issue_id": issue_id or "", "runtime_id": int(runtime_id or 0),
        "scene_id": scene_id or "", "scene_uid": _scene_uid,
    }

def schedule_pr_merged_sre_retry(repo_key, seq, agent_type, backend, skill_name,
                                 skill_id, skill_path, evt, issue_id="",
                                 runtime_id=0, scene_id="", scene_uid=0,
                                 attempts=None, base_delay=None) -> bool:
    if not seq or agent_type != "sre":
        return False
    if not scene_id or not skill_name:
        return False
    if (evt or {}).get("type") != "pull_request_merged":
        return False
    with _sched_lock:
        if seq in _scheduled:
            log.info(f"[496-retry] seq={seq} already scheduled, skip duplicate")
            return False
        _scheduled.add(seq)
    p = _normalize_params(repo_key, seq, agent_type, backend, skill_name, skill_id,
                          skill_path, evt, issue_id, runtime_id, scene_id, scene_uid)
    n_attempts = _cfg_attempts() if attempts is None else int(attempts)
    _schedule_attempt(1, p, n_attempts, base_delay)
    log.info(f"[496-retry] scheduled seq={seq} scene={scene_id} "
             f"attempts={n_attempts} base_delay={base_delay if base_delay is not None else _cfg_base_delay()}s")
    return True

def _schedule_attempt(n: int, p: dict, attempts: int, base_delay=None) -> None:
    delay = base_delay if base_delay is not None else _delay_for(n)
    t = threading.Timer(delay, _run_attempt, args=(n, p, attempts, base_delay))
    t.daemon = True
    t.start()

def _pick_ready_engine(p: dict):
    import json as _json
    from src.domains.runtime.engine.engine_select import (
        get_scene_pool_engine_ids, get_scene_engine_selector,
        selector_candidate_engines, pick_engine, repo_is_private,
        private_repo_scene_pool_ids)
    repo_key = p["repo_key"]
    scene_id = p["scene_id"]
    agent_type = p["agent_type"]
    user_id = p["scene_uid"]
    if repo_key and repo_is_private(repo_key):
        _priv_ids, _priv_reason, _ = private_repo_scene_pool_ids(
            scene_id, agent_type, repo_key, user_id=user_id)
        if not _priv_ids:
            return None, None
        pool = _json.dumps(_priv_ids)
        p["_pool_engine_source"] = "private_repo"
        engine_id = pick_engine(repo_key, agent_type,
                                fallback_runtime_id=p["runtime_id"] or 0,
                                scene_id=scene_id, user_id=user_id)
        if engine_id is None or str(engine_id) not in (str(i) for i in _priv_ids):
            return None, None
        return engine_id, pool
    _sel = None
    try:
        _sel = get_scene_engine_selector(scene_id, agent_type,
                                         repo_key=repo_key, user_id=user_id)
    except Exception:
        _sel = None
    if _sel and (_sel.get("tags") or []):
        _matched, _ = selector_candidate_engines(
            _sel, agent_type, repo_key=repo_key, user_id=user_id,
            scene_id=scene_id, enforce_loop=True)
        if not _matched:
            return None, None
        pool = _json.dumps([m["runtime_id"] for m in _matched])
        p["_pool_engine_source"] = "selector"
        engine_id = pick_engine(repo_key, agent_type,
                                fallback_runtime_id=p["runtime_id"] or 0,
                                scene_id=scene_id, user_id=user_id)
        if engine_id is None:
            return None, None
        return engine_id, pool
    _src: dict = {}
    pool = get_scene_pool_engine_ids(scene_id, agent_type,
                                     repo_key=repo_key, user_id=user_id,
                                     source_out=_src)
    p["_pool_engine_source"] = _src.get("pool_engine_source", "") or ""
    if pool is None:
        return None, None
    engine_id = pick_engine(repo_key, agent_type,
                            fallback_runtime_id=p["runtime_id"] or 0,
                            scene_id=scene_id, user_id=user_id)
    if engine_id is None:
        return None, None
    return engine_id, pool

def _run_attempt(n: int, p: dict, attempts: int, base_delay=None) -> None:
    seq = p["seq"]
    try:
        engine_id, pool = _pick_ready_engine(p)
        if engine_id is None:
            if n >= attempts:
                _mark_retry_exhausted(seq, attempts)
            else:
                _schedule_attempt(n + 1, p, attempts, base_delay)
            return
        _redispatch(p, engine_id, pool)
    except Exception as e:
        log.warning(f"[496-retry] attempt {n}/{attempts} seq={seq} error: {e}")
        if n >= attempts:
            _mark_retry_exhausted(seq, attempts, err=e)
        else:
            _schedule_attempt(n + 1, p, attempts, base_delay)

def claim_for_redispatch(seq: int) -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM agent_tasks WHERE event_seq=? "
                      "AND status IN ('queued','running','dispatched')", (seq,))
            if (c.fetchone()[0] or 0) > 0:
                return False
            c.execute(
                "UPDATE events SET status='running', exit_code=NULL, completed_at='', "
                "structured_output=NULL, result='', failure_info='' "
                "WHERE seq=? AND status='failed'",
                (seq,))
            claimed = (c.rowcount or 0) > 0
            db.commit()
        if claimed:
            try:
                with db_lock:
                    row = db.cursor().execute(
                        "SELECT repo_key, issue_id, agent_type FROM events "
                        "WHERE seq=? LIMIT 1", (seq,)).fetchone()
                if row:
                    from src.domains.runtime.event_store import (claim_event_guard,
                                                     update_event_guard_seq)
                    claim_event_guard(row[0], row[1] or "#0", row[2] or "")
                    update_event_guard_seq(row[0], row[1] or "#0", row[2] or "", seq)
            except Exception as ge:
                log.warning(f"[496-retry] guard re-claim seq={seq} failed: {ge}")
        return claimed
    except Exception as e:
        log.warning(f"[496-retry] claim check seq={seq} failed: {e}")
        return False


_claim_for_redispatch = claim_for_redispatch

def _redispatch(p: dict, engine_id: int, pool: str) -> bool:
    seq = p["seq"]
    if not _claim_for_redispatch(seq):
        log.info(f"[496-retry] seq={seq} not in failed-idle state (taken over?), "
                 f"skip auto redispatch")
        _release_seq(seq)
        return True
    try:
        _dispatch_picked(p, engine_id, pool)
        _release_seq(seq)
        log.info(f"[496-retry] seq={seq} auto-redispatched engine={engine_id} pool={pool}")
        return True
    except Exception as e:
        log.warning(f"[496-retry] seq={seq} redispatch failed: {e}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(seq, f"[Issue #496] 引擎恢复后自动重派失败：{str(e)[:150]}")
        except Exception as _fe:
            log.warning(f"[496-retry] seq={seq} fail-close error: {_fe}")
        _release_seq(seq)
        return False

def _dispatch_picked(p: dict, engine_id: int, pool: str) -> None:
    from src.domains.runtime.engine.engine_select import engine_name
    from src.domains.runtime.pipeline.event_pipeline import (
        is_plugin_mode, _enqueue_pipeline_task, _resolve_pool_engine_source)
    seq = p["seq"]
    _src_ctx = dict(p.get("evt") or {})
    if p.get("scene_id") and not (_src_ctx.get("scene_id") or _src_ctx.get("_scene_id")):
        _src_ctx["scene_id"] = p["scene_id"]
    _pool_src = _resolve_pool_engine_source(
        pool, p.get("_pool_engine_source", "") or "", _src_ctx)
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _resolve_pool_exp
        _pool_exp = _resolve_pool_exp(pool, _pool_src, scene_id=p.get("scene_id") or "")
    except Exception as _rpe_exc:
        log.warning(f"resolve_pool_explicit fallback failed, defaulting "
                    f"pool_explicit=0 (broadcast semantics): {_rpe_exc}",
                    exc_info=True)
        _pool_exp = 0
    _be = engine_name(engine_id) or p["backend"] or ""
    if not engine_id and is_plugin_mode():
        _be = _be or "opencode"
        if not p["skill_name"]:
            raise RuntimeError(f"missing dispatch params backend={_be!r} "
                               f"skill={p['skill_name']!r}")
        _enqueue_pipeline_task(p["repo_key"], seq, p["agent_type"], _be,
                               p["skill_name"], p["evt"], p["skill_id"],
                               p["skill_path"], 0, p["issue_id"],
                               pool_engine_ids=pool, user_id=p["scene_uid"],
                               pool_engine_source=_pool_src, pool_explicit=_pool_exp)
        return
    if not _be or not p["skill_name"]:
        raise RuntimeError(f"missing dispatch params backend={_be!r} "
                           f"skill={p['skill_name']!r}")
    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    _kind = runtime_execution_kind(engine_id)
    if _kind != EXEC_MODE_DIRECT:
        _enqueue_pipeline_task(p["repo_key"], seq, p["agent_type"], _be,
                               p["skill_name"], p["evt"], p["skill_id"],
                               p["skill_path"], engine_id, p["issue_id"],
                               pool_engine_ids=pool, user_id=p["scene_uid"],
                               pool_engine_source=_pool_src, pool_explicit=_pool_exp)
        return
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_direct_block_reason,
        repo_is_private,
    )
    if p["repo_key"] and repo_is_private(p["repo_key"]):
        _priv_block = private_repo_direct_block_reason(
            p["repo_key"], scene_id=p.get("scene_id") or "",
            agent_type=p.get("agent_type") or "", user_id=p.get("scene_uid") or 0,
            engine_id=engine_id, pool_engine_ids=pool or "")
        raise RuntimeError(
            f"私有仓库 {p['repo_key']} 禁止本机直跑（reason_code={_priv_block}）")
    from src.domains.runtime.pipeline.event_pipeline import _create_direct_task
    from src.domains.runtime.engine.direct_executor import start_direct_agent, _execute_agent
    tid = _create_direct_task(p["repo_key"], seq, p["agent_type"], _be,
                              p["skill_name"], p["skill_path"], engine_id,
                              p["evt"], p["issue_id"], skill_id=p["skill_id"],
                              pool_engine_ids=pool)
    if not tid:
        raise RuntimeError("create_direct_task returned empty task_id")
    start_direct_agent(_execute_agent,
                       (p["repo_key"], seq, p["agent_type"], _be, p["skill_name"],
                        p["evt"], engine_id, tid),
                       name=f"ag-{p['agent_type']}-{seq}")

def _notify_issue_broken_chain(repo_key: str, issue_id: str, note: str) -> bool:
    num = str(issue_id or "").lstrip("#")
    if not num or num == "0" or num.startswith("pr_"):
        return False
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        from src.kernel.repo_key import from_repo_key
        token = get_repo_token_with_refresh(repo_key) or ""
        repo = from_repo_key(repo_key)
        if not token or not repo:
            log.info(f"[544-broken-chain] no token/repo for {repo_key}, skip issue comment")
            return False
        body = (f"[sre agent] ⚠️ PR 合并收尾（merge→sre）交接链路断链提示：{note}\n"
                f"事件已留痕（含失败原因），可人工重派或在引擎恢复后重试。")
        _post_result_to_issue(repo, num, body, token, "sre", repo_key, agent_result=False)
        log.info(f"[544-broken-chain] issue comment posted for {repo_key}#{num}")
        return True
    except Exception as e:
        log.warning(f"[544-broken-chain] issue comment failed: {e}")
        return False

def _mark_retry_exhausted(seq: int, attempts: int, err=None) -> None:
    _release_seq(seq)
    note = (f"[Issue #496] 场景引擎离线自动重试 {attempts} 次后仍未恢复，自动重试终止，"
            f"请检查引擎在线状态后人工重派")
    if err:
        note += f"（最后一次异常：{str(err)[:120]}）"
    status = ""
    _bk_repo, _bk_issue = "", ""
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, repo_key, issue_id FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
            if not row:
                return
            status = row[0]
            _bk_repo, _bk_issue = row[1] or "", row[2] or ""
            if status == "failed":
                c.execute("UPDATE events SET result=COALESCE(result,'') || ? WHERE seq=?",
                          ("\n" + note, seq))
                db.commit()
    except Exception as e:
        log.warning(f"[496-retry] exhausted mark seq={seq} failed: {e}")
        return
    if status == "running":
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(seq, note)
        except Exception as e:
            log.warning(f"[496-retry] exhausted fail-close seq={seq} error: {e}")
    if status in ("failed", "running"):
        try:
            _notify_issue_broken_chain(_bk_repo, _bk_issue, note)
        except Exception as _ne:
            log.warning(f"[544-broken-chain] notify seq={seq} failed: {_ne}")
    log.info(f"[496-retry] seq={seq} auto retry exhausted after {attempts} attempts")
