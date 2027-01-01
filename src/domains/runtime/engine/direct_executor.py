
import json, os, threading, time

from concurrent.futures import ThreadPoolExecutor, Future

from datetime import datetime, timezone

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock

from src.kernel.token_service import is_auth_401_error

from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_max_concurrent

from src.domains.runtime.engine.repogit import (
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    _build_qa_delivery_env,
    record_qa_delivery_env_build_failed,
)

def _inject_session_token_with_retries(env_extra: dict, reuse_fn, kwargs: dict):
    from src.domains.runtime.engine.acp_bootstrap import (
        SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS, SESSION_TOKEN_PREFLIGHT_RETRIES)
    from src.domains.runtime.engine.service import SESSION_TOKEN_CONTEXT_MISSING
    diag = reuse_fn(env_extra, **kwargs)
    for _attempt in range(SESSION_TOKEN_PREFLIGHT_RETRIES):
        code = diag.get("error_code") if isinstance(diag, dict) else ""
        if not code or code == SESSION_TOKEN_CONTEXT_MISSING:
            break
        env_extra.pop("GRAPE_SESSION_TOKEN", None)
        time.sleep(SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS)
        diag = reuse_fn(env_extra, **kwargs)
    if isinstance(diag, dict) and diag.get("error_code"):
        env_extra.pop("GRAPE_SESSION_TOKEN", None)
    return diag


def _terminal_side_write(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        from src.domains.runtime.engine.service import _is_db_locked
        if _is_db_locked(e):
            log.warning(f"Exec agent: terminal side-write skipped on db lock "
                        f"({getattr(fn, '__name__', fn)}): {e}")
            return None
        raise


def _elapsed_ms_since(started_at) -> int | None:
    if not started_at:
        return None
    try:
        _s = datetime.fromisoformat(str(started_at))
        if _s.tzinfo is None:
            _s = _s.replace(tzinfo=timezone.utc)
        _ms = max(0, int((datetime.now(timezone.utc) - _s).total_seconds() * 1000))
        return _ms if _ms <= 24 * 3600 * 1000 else None
    except Exception:
        return None


_DIRECT_POOL = ThreadPoolExecutor(
    max_workers=_resolve_max_concurrent(),
    thread_name_prefix="ag-direct",
)

_DIRECT_FUTURES: dict[int, Future] = {}

_DIRECT_FUTURES_LOCK = threading.Lock()

def start_direct_agent(fn, args, name=""):
    future = _DIRECT_POOL.submit(fn, *args)
    seq = args[1] if len(args) > 1 else 0
    if seq:
        with _DIRECT_FUTURES_LOCK:
            _DIRECT_FUTURES[seq] = future
    return future

def _execute_agent(repo_key: str, seq: int, agent_type: str,
                   backend: str, skill_name: str, evt: dict, runtime_id: int = 0,
                   task_id: str = ""):
    from src.domains.runtime.pipeline.event_pipeline import (
        _cleanup_direct_workdir, _update_direct_task, _pr_num_for_evt,
    )
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError
    try:
        _execute_agent_inner(repo_key, seq, agent_type, backend, skill_name, evt, runtime_id, task_id)
    except WorkspaceBaselineError as e:
        from datetime import datetime, timezone
        _msg = str(e)
        log.error(f"Exec agent: [Agent:{agent_type}|repo:{repo_key}] "
                  f"workspace baseline blocked before execution: {_msg}")
        from src.domains.runtime.engine.review_anchor import post_fallback_for_exception
        _pr_no = ""
        try:
            _pr_no = _pr_num_for_evt(evt)
        except Exception:
            _pr_no = ""
        post_fallback_for_exception(
            e, repo_key, pr_number=_pr_no, token="",
            agent_type=agent_type or "qa", log_prefix="Exec agent: ")
        from src.domains.runtime.event_store import update_event_complete
        from src.domains.runtime.engine.cascade import (
            detailed_terminal_begin, detailed_terminal_end)
        from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES
        _dt_marked = detailed_terminal_begin(task_id) if task_id else False
        try:
            try:
                _terminal_side_write(update_event_complete, seq, "failed", exit_code=1,
                                     completed_at=datetime.now(timezone.utc).isoformat(),
                                     result=_msg)
            except Exception as _fe:
                log.warning(f"Exec agent: baseline block event terminal write failed #{seq}: {_fe}")
            _event_written = False
            try:
                from src.domains.runtime.event_store import db as _ev_db, db_lock as _ev_lock
                with _ev_lock:
                    _ev_row = _ev_db.cursor().execute(
                        "SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
                _event_written = bool(
                    _ev_row and _ev_row[0] in TERMINAL_EVENT_STATUSES)
            except Exception as _re:
                log.warning(f"Exec agent: baseline block event readback failed #{seq}: {_re}")
            if not _event_written and _dt_marked:
                detailed_terminal_end(task_id)
                _dt_marked = False
            if task_id:
                from src.domains.runtime.engine.service import update_task_status
                update_task_status(task_id, "failed", exit_code=1, result_text=_msg)
            else:
                _update_direct_task(seq, "failed", exit_code=1, result_text=_msg)
        except Exception as _fe:
            log.warning(f"Exec agent: report workspace baseline block failed: {_fe}")
        finally:
            if _dt_marked:
                detailed_terminal_end(task_id)
    except Exception as e:
        import traceback
        _tb = traceback.format_exc()
        log.error(f"Exec agent: [Agent:{agent_type}|repo:{repo_key}] UNHANDLED CRASH: {e}\n{_tb}")
        from datetime import datetime, timezone
        _crash_result = f"执行崩溃：{e}"
        from src.domains.runtime.event_store import update_event_complete
        from src.domains.runtime.engine.cascade import (
            detailed_terminal_begin, detailed_terminal_end)
        from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES
        from src.domains.runtime.agents.failure_info import failure_info_from_exception
        _dt_marked = detailed_terminal_begin(task_id) if task_id else False
        try:
            try:
                _terminal_side_write(update_event_complete, seq, "failed", exit_code=1,
                                     completed_at=datetime.now(timezone.utc).isoformat(),
                                     result=_crash_result,
                                     failure_info=failure_info_from_exception(e, _tb))
            except Exception as _ee:
                log.warning(f"Exec agent: crash event terminal write failed #{seq}: {_ee}")
            _event_written = False
            try:
                from src.domains.runtime.event_store import db as _ev_db, db_lock as _ev_lock
                with _ev_lock:
                    _ev_row = _ev_db.cursor().execute(
                        "SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
                _event_written = bool(
                    _ev_row and _ev_row[0] in TERMINAL_EVENT_STATUSES)
            except Exception as _re:
                log.warning(f"Exec agent: crash event readback failed #{seq}: {_re}")
            if not _event_written and _dt_marked:
                detailed_terminal_end(task_id)
                _dt_marked = False
            if task_id:
                from src.domains.runtime.engine.service import update_task_status
                update_task_status(task_id, "failed", exit_code=1, result_text=_crash_result)
            else:
                _update_direct_task(seq, "failed", exit_code=1, result_text=_crash_result)
        except Exception:
            pass
        finally:
            if _dt_marked:
                detailed_terminal_end(task_id)
    finally:
        with _DIRECT_FUTURES_LOCK:
            _DIRECT_FUTURES.pop(seq, None)
        try:
            from src.kernel.auth_sdk.auth_token import revoke_session_token
            revoke_session_token(task_id or f"d_{seq}")
        except Exception as e:
            log.warning(f"Exec agent: revoke session token failed: {e}")
        try:
            from src.domains.runtime.agents.executor import note_task_done
            note_task_done(task_id or f"d_{seq}")
        except Exception:
            pass
        try:
            _cleanup_direct_workdir(
                repo_key, agent_type,
                evt.get("issue_id", "") or (evt.get("payload") or {}).get("issue_number", "") or "",
                task_id=task_id,
                pr_number=_pr_num_for_evt(evt),
            )
        except Exception:
            pass
        try:
            from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir_by_key
            cleanup_session_tmpdir_by_key(task_id or f"d_{seq}")
        except Exception as e:
            log.warning(f"Exec agent: session tmpdir cleanup failed: {e}")


def _refuse_skill_consistency(*, seq: int, task_id: str, agent_type: str,
                              repo_key: str, skill_name: str, verdict: dict,
                              sv_err: str) -> None:
    """技能一致性拒绝执行的收尾：可重派则回队，否则任务与事件置 failed。

    提取自原嵌套分支（CS2-09）：拒绝决定只走这一条早返回路径，调用方不再在
    判定体内继续展开回队、落库与事件写入。

    Issue ：注册源在、本轮工位没落地（带 ``SKILL_REPULL_CAUSE``）属派发
    途中的错误，交另一次派发（换引擎/worker 会重新下发取包通道）；重试预算耗尽
    或绑定非法（无原因码）才落判死，保持  拒执行终态。
    """
    try:
        from src.domains.runtime.engine.skill_materialize import (
            SKILL_REPULL_CAUSE as _REPULL_CAUSE)
    except Exception:
        # 原因码模块不可导入 → 不带码，落既有拒执行终态；不猜字面量（fail-closed）。
        _REPULL_CAUSE = ""
    if (task_id and _REPULL_CAUSE
            and str((verdict or {}).get("cause") or "") == _REPULL_CAUSE):
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(task_id, 1, sv_err):
                log.warning(f"Exec agent: seq={seq} skill materialize retryable "
                            f"({_REPULL_CAUSE}); task requeued for another "
                            f"engine/worker dispatch")
                return
        except Exception as _re:
            log.warning(f"Exec agent: seq={seq} skill re-pull retry dispatch "
                        f"failed: {_re}")
    log.error(f"Exec agent: [Agent:{agent_type}|repo:{repo_key}] "
              f"skill consistency refused: {sv_err}")
    if task_id:
        try:
            from src.kernel.session_manager import db as _sdb, db_lock as _sdl
            with _sdl:
                _sc = _sdb.cursor()
                _sc.execute(
                    "UPDATE agent_tasks SET status='failed', exit_code=1, "
                    "result_text=?, errors=?, completed_at=? WHERE id=? "
                    "AND status IN ('running','queued','dispatched')",
                    (sv_err, sv_err,
                     datetime.now(timezone.utc).isoformat(), task_id))
                _sdb.commit()
        except Exception as _se:
            log.warning(f"Exec agent: mark task failed failed: {_se}")
    from src.domains.runtime.pipeline.event_pipeline import _fail_event
    _fail_event(seq, sv_err, diag={
        "code": "skill_mismatch",
        "skill": (verdict or {}).get("bound") or skill_name or "",
        "actual": (verdict or {}).get("actual") or "",
        "agent_type": agent_type, "repo_key": repo_key,
        "reason": ((verdict or {}).get("reason") or "")[:300],
        "source": (verdict or {}).get("source") or "",
        # 失败类别与期望目录随结构化诊断落地，事件详情可直接定位现场。
        "category": (verdict or {}).get("category") or "",
        "expected_dir": (verdict or {}).get("expected_dir") or "",
        "local_cache": (verdict or {}).get("local_cache") or [],
        "missing_files": [f"{((verdict or {}).get('bound') or skill_name or '')}/SKILL.md（绑定技能未物化）"]
                        if ((verdict or {}).get("bound") or skill_name) else [],
        "recoverable": True})


def _materialize_workdir_and_skill_gate(*, ws: str, repo_key: str, agent_type: str,
                                        skill_name: str, evt: dict, issue_id: str,
                                        prompt: str, engine_name: str, seq: int,
                                        task_id: str, agent_logs: list | None = None) -> tuple:
    from src.domains.runtime.pipeline.event_pipeline import (
        _materialize_direct_workdir, _fail_event,
    )
    prompt = _materialize_direct_workdir(
        ws, repo_key, agent_type, skill_name, evt, issue_id, prompt,
        engine_name=engine_name,
    )
    if agent_logs is not None:
        try:
            _sk_mat = evt.get("_skill_materialize") or {}
            if _sk_mat.get("status") in ("fallback", "degraded"):
                agent_logs.append({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "type": "skill_materialize",
                    "msg": f"skill materialize {_sk_mat.get('status')}: {_sk_mat.get('detail')}",
                })
        except Exception:
            pass
        try:
            from src.domains.runtime.engine.skill_materialize import SKILL_CONSISTENCY_KEY as _SCK2
            _sk_src = evt.get(_SCK2) or {}
            if _sk_src:
                from src.domains.runtime.engine.task_log_stream import build_skill_source_message as _bssm
                _sk_line = _bssm(_sk_src.get("bound") or "", _sk_src.get("actual") or "",
                                 _sk_src.get("source") or "", ok=bool(_sk_src.get("ok")),
                                 reason=_sk_src.get("reason") or "",
                                 source_info=_sk_mat.get("source") or None,
                                 drift=_sk_mat.get("drift") or None)
                agent_logs.append({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "type": "skill_source",
                    "msg": ((_sk_line.get("data") or {}).get("text") or ""),
                })
        except Exception:
            pass
    try:
        from src.domains.runtime.engine.skill_materialize import (SKILL_CONSISTENCY_KEY as _SCK,
                                                    skill_mismatch_error as _sme)
    except Exception:
        _SCK = "_skill_consistency"
        def _sme(sv):
            return ("[skill_mismatch] "
                    + str((sv or {}).get("reason") or "skill consistency check failed"))
    _sv_887 = evt.get(_SCK) or {}
    if not _sv_887:
        log.warning(f"Exec agent: seq={seq} skill consistency verdict missing "
                    f"(materialize degraded); degraded pass")
    if _sv_887.get("ok") is False:
        _refuse_skill_consistency(
            seq=seq, task_id=task_id, agent_type=agent_type, repo_key=repo_key,
            skill_name=skill_name, verdict=_sv_887, sv_err=_sme(_sv_887))
        return prompt, False
    from src.domains.runtime.engine.payload_guard import metadata_for_log as _payload_meta
    log.info(f"Exec agent: prompt built, {_payload_meta(prompt, skill=skill_name or agent_type)}")
    log.info(f"Exec agent: prompt writeback check: task_id={task_id!r}, prompt_len={len(prompt)}")
    if task_id and prompt:
        try:
            from src.kernel.session_manager import db as _wdb, db_lock as _wdl
            with _wdl:
                c = _wdb.cursor()
                c.execute("UPDATE agent_tasks SET prompt=? WHERE id=? AND prompt=''", (prompt, task_id))
                _wdb.commit()
            log.info(f"Exec agent: prompt writeback OK for task={task_id}, rows={c.rowcount}")
        except Exception as _pe:
            log.warning(f"Exec agent: prompt writeback failed for task={task_id}: {_pe}")
    return prompt, True


def _record_autopilot_payload_rejection(seq, repo_key: str, prompt: str) -> None:
    try:
        from src.domains.runtime.engine import payload_dispatch_guard as _ledger
        if not _ledger.is_autopilot_seq(seq):
            return
        from src.domains.runtime.engine import payload_guard as _pg
        _key_text = _pg.instruction_from_autopilot_prompt(prompt) or prompt or ""
        _res = _ledger.record_failure(_pg.payload_hash(_key_text), repo_key=repo_key)
        if _res.get("blocked"):
            log.error(
                f"[autopilot-alert] code=AUTOPILOT_PAYLOAD_BLOCKED seq={seq} "
                f"reason={_res.get('reason')} failure_count={_res.get('failure_count')} "
                f"repo_key={repo_key} payload_hash={_pg.payload_hash_prefix(_key_text)}")
    except Exception as _e:
        log.warning(f"Exec agent: record payload rejection skipped: {_e}")


def _archive_log_message(data) -> str:
    if isinstance(data, dict) and data.get("text"):
        return str(data.get("text"))
    return str(data)


def _apply_account_security_blocked(result_text, errors, stderr, seq):
    from src.kernel.account_security import (
        block_result_text, detect_in_task_text, find_structured_error)
    text = " ".join([
        str(result_text or ""),
        " ".join(str(e) for e in (errors or [])),
        str(stderr or ""),
    ]).strip()
    reason = find_structured_error(errors)
    if not reason:
        reason = detect_in_task_text(text)
    if not reason:
        return None, result_text
    reason.setdefault("at", datetime.now(timezone.utc).isoformat())
    conclusion = ""
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        conclusion = ((parse_agent_output_json(str(result_text or "")) or {})
                      .get("conclusion") or "")
    except Exception:
        conclusion = ""
    return reason, block_result_text(reason, seq, conclusion or result_text or "")
def _resolve_failure_retry_info(task_id: str, result_text: str, exit_code,
                                errors, seq: int = 0, model: str = "",
                                elapsed_ms=None):
    _retry_info = {}
    if not task_id:
        return result_text, _retry_info
    try:
        from src.domains.runtime.engine.service import _task_errors_json
        from src.domains.runtime.engine.transient_retry import (
            format_stream_failure_result, resolve_failure_retry_record)
        _retry_info = resolve_failure_retry_record(
            _task_errors_json(task_id))
        if _retry_info and not (result_text or "").strip():
            _mf = {}
            try:
                from src.domains.runtime.engine.model_failure import (
                    classify_model_failure, log_failure)
                _mf = classify_model_failure(
                    (_retry_info.get("reason") or "") + " " + " ".join(
                        str(e) for e in (errors or [])), exit_code)
                log_failure(
                    _mf, session_id=str(task_id), model=model,
                    elapsed_ms=elapsed_ms,
                    attempts=_retry_info.get("attempts") or 0,
                    source="direct_executor")
            except Exception as _mfe:
                log.warning(f"Exec agent: model failure classify failed for seq={seq}: {_mfe}")
            _retry_info["category"] = _mf.get("category") or ""
            result_text = format_stream_failure_result(
                _retry_info["error_class"], _retry_info["attempts"],
                _retry_info["max"], _retry_info["reason"],
                exit_code=exit_code, errors=errors,
                category=_retry_info["category"],
                upstream_status=_mf.get("upstream_status"),
                elapsed_ms=elapsed_ms, model=model)
    except Exception as _e:
        log.warning(f"Exec agent: failure retry info build failed for task={task_id}: {_e}")
    return result_text, _retry_info


def _merge_failure_errors(*, task_id, done_errors=None, term_attr=None,
                          verdict=None):
    merged = []
    if task_id:
        from src.domains.runtime.engine.service import _task_errors_json
        merged = [e for e in (_task_errors_json(task_id) or []) if str(e).strip()]
    if isinstance(term_attr, dict) and term_attr:
        from src.domains.runtime.agents.termination_attribution import attribution_entry
        entry = attribution_entry(term_attr)
        if entry and entry not in merged:
            merged.insert(0, entry)
    for e in done_errors or []:
        s = str(e).strip()[:500]
        if s and s not in merged:
            merged.append(s)
    if isinstance(verdict, dict) and verdict and verdict not in merged:
        merged.append(verdict)
    if not merged:
        return None
    from src.domains.runtime.engine.transient_retry import TASK_ERROR_SLOTS
    if len(merged) > TASK_ERROR_SLOTS:
        merged = merged[:1] + merged[-(TASK_ERROR_SLOTS - 1):]
    return json.dumps(merged, ensure_ascii=False)


def _execute_agent_inner(repo_key: str, seq: int, agent_type: str,
                         backend: str, skill_name: str, evt: dict, runtime_id: int = 0,
                         task_id: str = ""):
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        ensure_policy_manager()
    except Exception as _pe:
        log.error("direct executor policy init failed (fail-closed): %s", type(_pe).__name__)
        raise

    from src.domains.runtime.pipeline.event_pipeline import (
        _fail_event, _inject_bot_agent_env, _inject_issue_pr_env, _inject_linked_repo_tokens,
        _inject_scene_env, _inject_work_branch_env, _inject_task_python_env,
        _issue_num_from, _post_all_subtasks_done,
        _post_result_to_issue, _post_result_to_pr, _post_subtask_completion_to_parent,
        _read_scene_linked_repos, _redispatch_vod_after_recommend, _submit_direct_linked_prs,
        _persist_event_a2a_baseline_payload, _sync_issue_comments_to_conversation, _update_direct_task, get_agent_display_name,
        resolve_actor_account,
        get_agent_workdir, register_scene_deploy_url, register_sre_deploy_url,
        _pr_num_for_evt,
    )
    from src.domains.runtime.engine.executor import stream_devops_agent
    from src.kernel.prompt_builder import build_devops_agent_prompt
    from src.domains.runtime.event_store import (
        update_event_config, update_event_status, update_event_complete, evaluate_agent_output, _extract_tool_command,
        append_skipped_event,
    )
    from src.domains.runtime.engine.instances import runtime_instance_name

    inst_name = runtime_instance_name(runtime_id) or backend or ""

    if task_id:
        try:
            from src.domains.runtime.engine.service import update_task_status
            update_task_status(task_id, "running")
            log.info(f"direct exec: task {task_id} status -> running")
            if runtime_id and runtime_id > 0:
                from src.kernel.session_manager import db as _sdb, db_lock as _sdl
                with _sdl:
                    c = _sdb.cursor()
                    c.execute("UPDATE agent_tasks SET runtime_id=? WHERE id=? AND (runtime_id IS NULL OR runtime_id=0)", (runtime_id, task_id))
                    _sdb.commit()
                log.info(f"direct exec: task {task_id} runtime_id -> {runtime_id}")
        except Exception as e:
            log.warning(f"direct exec: failed to update task {task_id} to running: {e}")

    from src.kernel.repo_key import from_repo_key
    repository = evt.get("repository", from_repo_key(repo_key))
    issue_id = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "") or ""
    _pr_num = _pr_num_for_evt(evt)
    ws = get_agent_workdir(repo_key, agent_type, issue_id, _pr_num)
    os.makedirs(ws, exist_ok=True)


    repo_name = repo_key
    oc_session_id = ""
    issue_session_id = ""
    _has_issue = bool(_issue_num_from(issue_id))
    try:
        if _has_issue:
            from src.api.session_store import get_or_create_issue_session, guard_issue_session_pointer
            _isess = get_or_create_issue_session(repo_key, agent_type, issue_id, _pr_num)
            issue_session_id = _isess.get("id") or ""
            oc_session_id = guard_issue_session_pointer(_isess, backend or "")
    except Exception:
        pass

    log.info(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] type={agent_type}, backend={inst_name}, skill={skill_name}, oc_session={oc_session_id[:20] if oc_session_id else 'none'}")

    repo_gitcode_token = ""
    try:
        if repo_key.startswith("github:"):
            from src.domains.mgmt.public import get_github_token
            repo_gitcode_token = get_github_token(repo_key=repo_key) or ""
        else:
            from src.domains.mgmt.public import get_repo_token_with_refresh
            repo_gitcode_token = get_repo_token_with_refresh(repo_key=repo_key) or ""
    except Exception as e:
        log.warning(f"Exec agent: get bot token failed: {e}")
    _prov_log = repo_key.split(":", 1)[0] if ":" in repo_key else ""
    log.info(f"Exec agent: bot_token={'set' if repo_gitcode_token else 'none'} (provider={_prov_log or 'none'})")

    _user_token_for_redact = ""
    try:
        from src.domains.mgmt.public import get_host_user_id
        _host_uid = get_host_user_id(repo_key)
        if str(_host_uid or "") not in ("", "0"):
            from src.domains.mgmt.public import get_grape_account_by_id
            _host_acc = get_grape_account_by_id(_host_uid)
            if _host_acc and _host_acc.get("username"):
                from src.api.deps import get_user_token_for_repo
                _user_token_for_redact = get_user_token_for_repo(repo_key, _host_acc["username"], str(_host_uid)) or ""
    except Exception:
        pass

    agent_name = get_agent_display_name(agent_type)

    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        _reused_prompt = ""
        if task_id:
            try:
                from src.kernel.session_manager import db as _pdb, db_lock as _pdl
                with _pdl:
                    c = _pdb.cursor()
                    c.execute("SELECT prompt FROM agent_tasks WHERE id=?", (task_id,))
                    _pr = c.fetchone()
                    _reused_prompt = (_pr[0] or "").strip() if _pr else ""
            except Exception as _pe:
                log.warning(f"Exec agent: read task prompt failed: {_pe}")
        if _reused_prompt:
            prompt = _reused_prompt
            log.info(f"Exec agent: reuse enqueued task prompt ({len(prompt)} chars, task={task_id}), skip rebuild")
        else:
            _soul_text = str(evt.get("_soul") or "").strip()
            _soul_name = str(evt.get("_soul_name") or "").strip()
            _skills_arg = ([skill_name] if skill_name
                           else ([] if _soul_text else [agent_type]))
            prompt = build_devops_agent_prompt(
                evt, [], "", _skills_arg,
                skill_path=evt.get("_skill_path", ""), runtime_id=runtime_id,
                agent_type=agent_type, soul=_soul_text, soul_name=_soul_name)
    except Exception as e:
        log.warning(f"Exec agent: prompt build failed: {e}")
        _prompt_skip_iid = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "")
        if _prompt_skip_iid and not str(_prompt_skip_iid).startswith("#"):
            _prompt_skip_iid = f"#{_prompt_skip_iid}"
        append_skipped_event(repo_key, evt.get("type", ""), "prompt_build_failed", str(e),
                             issue_id=_prompt_skip_iid)
        _fail_event(seq, f"执行失败：prompt 构建异常 {str(e)[:150]}")
        return

    exec_account = evt.get("account") or repository
    if not repo_gitcode_token:
        log.warning(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] no bot token available, agent will fail on API calls")

    # 记录执行配置（执行完成有产出后统一写入 event）
    started_at = datetime.now(timezone.utc).isoformat()
    log.info(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] spawning {inst_name}")

    exit_code = -1
    final_text = ""
    new_oc_session_id = ""
    _exec_done_errors = []
    _exec_done_error_frames = []
    _exec_term_attr = None
    _exec_done_stderr = ""
    # ：引擎协议失败面与证据包随 done 事件透传到 failure_info。
    _exec_done_evidence: dict = {}
    _exec_done_error_code = ""
    _exec_done_error_type = ""
    _exec_done_phase = ""
    _exec_done_runtime_health = ""
    _exec_done_attempt = None
    tool_uses = []
    agent_logs = []
    from src.kernel.repo_key import derive_repo_identity as _derive_env
    _full_name_env, _repo_owner_env, _repo_name_env = _derive_env(repository, repo_key)
    from src.kernel.prompt_builder import resolve_task_server_env
    env_extra = {
        "REPO_FULL_NAME": _full_name_env or repository,
        "REPO_OWNER": _repo_owner_env,
        "REPO_NAME": _repo_name_env,
        "ACCOUNT": resolve_actor_account(evt, repo_key),
        **resolve_task_server_env(runtime_id),
    }
    from src.kernel.repo_key import repo_identity_source as _identity_source_env
    env_extra["REPO_IDENTITY_SOURCE"] = _identity_source_env(repository, repo_key)
    env_extra["REPO_KEY"] = repo_key or repository

    _scene_override_direct = str(evt.get("_pr_sub_scene_id", "") or "").strip()
    _inject_work_branch_env(env_extra, repo_key, issue_id, where="direct",
                            scene_id_override=_scene_override_direct, evt=evt)
    _inject_scene_env(env_extra, repo_key, issue_id, agent_type,
                      scene_id_override=_scene_override_direct,
                      target_scene_id=str(evt.get("_pr_target_scene_id", "") or ""),
                      target_scene_name=str(evt.get("_pr_target_scene_name", "") or ""))
    if evt.get("_pr_target_scene_id") and not env_extra.get("TARGET_SCENE_ID"):
        log.warning(f"Exec agent: TARGET_SCENE_ID missing for resolved PR subscription "
                    f"task={task_id or '-'} seq={seq}")
    try:
        _linked_repos = _read_scene_linked_repos(repo_key, issue_id)
        from src.domains.runtime.engine.target_repo_dispatch import (
            augment_and_inject_target,
        )
        _target_res = augment_and_inject_target(
            repo_key, issue_id, agent_type, env_extra, _linked_repos)
        _linked_repos = _target_res.get("linked_repos") or _linked_repos
        if _target_res.get("degraded"):
            log.warning(f"Exec agent: target repo inject degraded repo={repo_key} "
                        f"seq={seq}: {_target_res['degraded']}")
        if _linked_repos:
            env_extra["GRAPE_LINKED_REPOS"] = json.dumps(_linked_repos, ensure_ascii=False)
            _inject_linked_repo_tokens(env_extra, env_extra["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    _inject_bot_agent_env(env_extra, repo_key, agent_type, agent_logs=agent_logs)
    _ext = evt.get("_env_extra") or {}
    if isinstance(_ext, dict):
        env_extra.update(_ext)
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload
        _ws_strict = workspace_strict_from_payload(evt)
        if _ws_strict is not None:
            env_extra["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"Exec agent: workspace_strict resolve failed: {_ws_e}")
    _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
    _inject_task_python_env(env_extra, agent_type)
    _persist_event_a2a_baseline_payload(env_extra, evt, seq, repo_key)

    _wb_early_block = {}
    if str(agent_type or "").strip().lower() == "coding" and \
            not str(env_extra.get("GRAPE_WORK_BRANCH") or "").strip():
        try:
            from src.domains.runtime.agents import executor as _agents_executor
            _ag_label = f"[Agent:{agent_type}|repo:{repo_name}|engine:{inst_name}] "
            _direct_et = str(evt.get("type") or evt.get("event_type") or "")
            _agents_executor._apply_runtime_env_contract(
                env_extra, event_type=_direct_et, account=exec_account,
                repo_key=repo_key, label=_ag_label,
                backend_name=backend or "", event_seq=seq)
            _wb_early_block = _agents_executor._work_branch_missing_block_payload(
                env_extra, label=_ag_label, backend_name=backend or "",
                event_type=_direct_et, event_seq=seq, repo_key=repo_key) or {}
        except Exception as _wb_check_e:
            log.warning(f"Exec agent: work branch contract check failed: {_wb_check_e}")
    if _wb_early_block:
        _wb_msg = str(_wb_early_block.get("text") or "")
        _wb_entries = [e for e in (_wb_early_block.get("errors") or []) if isinstance(e, dict)]
        _wb_entry = _wb_entries[0] if _wb_entries else {}
        log.warning(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] {_wb_msg}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_wb
                _fail_wb(task_id, _wb_msg, exit_code=1,
                         error_code=str(_wb_early_block.get("error_code") or "WORK_BRANCH_MISSING"),
                         task_errors=_wb_entries)
            except Exception as _fwb_e:
                log.warning(f"Exec agent: fail_task for work branch missing failed: {_fwb_e}")
        _fail_event(seq, _wb_msg, diag={
            "code": "WORK_BRANCH_MISSING", "agent_type": agent_type,
            "repo_key": repo_key, "issue_number": str(issue_id or ""),
            "work_branch_source": _wb_entry.get("work_branch_source") or "missing",
            "work_branch_declared": _wb_entry.get("work_branch_declared", ""),
            "work_branch_injected": _wb_entry.get("work_branch_injected", ""),
            "event_type": _wb_entry.get("event_type") or str(evt.get("type") or evt.get("event_type") or ""),
            "backend": _wb_entry.get("backend") or (backend or "")})
        return

    # ：engine 会话启动前登记——同 task 已有活跃会话先收敛，失败则拒绝启动。
    _engine_session_id = ""
    if task_id:
        try:
            from src.domains.runtime.engine import engine_session as _es_start
            _sess_res = _es_start.start_session_for_task(
                task_id, runtime_id=int(runtime_id or 0),
                runtime_session_id=str(oc_session_id or ""), cwd=ws)
        except Exception as _sess_e:
            _sess_res = {"ok": False, "reason": "session_register_failed",
                         "detail": f"{type(_sess_e).__name__}: {_sess_e}"[:200]}
        if not (_sess_res or {}).get("ok"):
            _sess_reason = (_sess_res or {}).get("reason") or "old_session_active"
            _sess_detail = str((_sess_res or {}).get("detail") or "")
            _sess_msg = (f"[engine_session_conflict] task {task_id} 会话启动被拒绝：{_sess_reason}"
                         + (f" ({_sess_detail})" if _sess_detail else ""))
            log.error(f"Exec agent: {_sess_msg}")
            from src.domains.runtime.agents.failure_info import (
                SESSION_PHASE, session_start_failure_entry_for_reason)
            _sess_entry = session_start_failure_entry_for_reason(
                _sess_reason, _sess_msg)
            _sess_code = _sess_entry["error_code"]
            _sess_msg = _sess_entry["message"]
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_sess
                _fail_sess(task_id, _sess_msg, exit_code=1,
                           error_code=_sess_code, task_errors=[_sess_entry])
            except Exception as _fs_e:
                log.warning(f"Exec agent: fail_task for session conflict failed: {_fs_e}")
            _fail_event(seq, _sess_msg, diag={"code": _sess_code,
                                            "phase": SESSION_PHASE})
            return
        _engine_session_id = str((_sess_res or {}).get("session_id") or "")
        if _engine_session_id:
            env_extra["GRAPE_ENGINE_SESSION_ID"] = _engine_session_id

    # git worktree（coding/qa/sre，direct 模式；见 multi-issue-isolation-design.md §3.4.1）
    # P2（vcs-env-token-boundary-audit）：不再把 GIT_ASKPASS 路径注入 agent env——
    # agent 侧 git 操作统一走 `grape git`（服务端 git-credential 会话凭据），不依赖 askpass env。
    _is_inspector = False
    _wt = ""
    _wt_wanted = False
    _wt_err = ""
    _gnum = 0
    _delivery_info: dict = {}
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError as _WsBaselineError
    try:
        from src.domains.runtime.engine import repogit
        _gnum = repogit.issue_num_from(issue_id)
        _wt_wanted = bool(repogit.is_git_agent(agent_type) and _gnum)
        if _wt_wanted:
            _wb = env_extra.get("GRAPE_WORK_BRANCH", "")
            _is_inspector = repogit.is_inspector_agent(agent_type)
            _delivery_ctx = bool(_is_inspector or agent_type == "coding")
            _wt = repogit.ensure_issue_worktree(
                repo_key, agent_type, _gnum,
                token=repo_gitcode_token, work_branch=_wb,
                task_id=task_id,
                strict_override=env_extra.get("GRAPE_WORKSPACE_STRICT"),
                delivery_branch=f"feat/issue-{_gnum}" if _is_inspector else "",
                delivery_info=_delivery_info if _delivery_ctx else None,
                pr_number=_pr_num,
                delivery_sha=(env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
if (_delivery_ctx or _pr_num) else "",
                delivery_ref=(env_extra.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                if (_delivery_ctx or _pr_num) else "",
                author_pr_head=bool(agent_type == "coding" and _pr_num),
                no_progress_task={"repo_key": repo_key, "skill": skill_name or "",
                                  "env_extra": env_extra},
                event_seq=seq, session_id=_engine_session_id)
            if _is_inspector and _wt:
                try:
                    env_extra.update(_build_qa_delivery_env(
                        env_extra, repo_key, _gnum, _wt,
                        token=repo_gitcode_token, delivery_info=_delivery_info,
                        task_id=task_id))
                except Exception as e:
                    log.error(f"Exec agent: build QA delivery env failed: {e} "
                              f"(metric={QA_DELIVERY_ENV_BUILD_FAILED_METRIC}, "
                              f"task={task_id or '-'}, issue=#{_gnum}, agent={agent_type})")
                    record_qa_delivery_env_build_failed(agent_type)
                from src.domains.runtime.engine.review_anchor import sync_env_anchor_logged
                sync_env_anchor_logged(
                    env_extra, _delivery_info,
                    log_prefix=f"Exec agent: task={task_id or '-'} issue=#{_gnum} ")
    except _WsBaselineError:
        raise
    except Exception as e:
        _wt_err = str(e)
        log.warning(f"Exec agent: git worktree ensure failed: {e}")

    if _wt_wanted and not _wt:
        _wu_code = ""
        _wu_detail = ""
        try:
            from src.domains.runtime.engine import repogit as _rg_code
            _wu_code = _rg_code.worktree_failure_code(
                repo_key, issue_num=_gnum, agent_type=agent_type)
            if not _wt_err:
                _wu_detail = _rg_code.worktree_failure_error(
                    repo_key, issue_num=_gnum, agent_type=agent_type)
        except Exception as _crf:
            log.warning(f"Exec agent: worktree failure detail lookup failed: {_crf}")
        _wu_reason = _wt_err or _wu_detail or "ensure_issue_worktree returned no workspace"
        _wu_msg = (f"[workspace_unavailable] Issue #{_gnum} {agent_type} 工作区不可用："
                   f"git worktree 创建失败（{_wu_reason[:300]}）；任务置 failed，"
                   f"不以只读 completed 收尾"
                   + (f"；error_code={_wu_code}"
                      if _wu_code and f"error_code={_wu_code}" not in _wu_reason
                      else ""))
        log.error(f"Exec agent: {_wu_msg}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_task
                _fail_task(task_id, _wu_msg, exit_code=1)
            except Exception as _fte:
                log.warning(f"Exec agent: fail_task for workspace unavailable failed: {_fte}")
        _diag = {"code": "workspace_unavailable", "phase": "workspace",
                 "agent_type": agent_type, "repo_key": repo_key,
                 "issue_number": str(_gnum), "reason": _wu_reason[:300]}
        if _wu_code:
            _diag["error_code"] = _wu_code
        _fail_event(seq, _wu_msg, diag=_diag)
        return

    if _wt and task_id:
        try:
            from src.domains.runtime.engine.commit_binding import (
                record_commit_binding_from_workspace,
            )
            record_commit_binding_from_workspace(
                task_id=task_id, repo_key=repo_key, workspace_dir=_wt,
                base_ref=env_extra.get("GRAPE_WORK_BRANCH", ""),
                token=repo_gitcode_token, expected_old_sha=None)
        except Exception as _cb_e:
            log.warning(f"Exec agent: record commit binding failed task={task_id}: {_cb_e}")

    try:
        from src.domains.runtime.engine.repogit import is_git_agent as _is_git_agent_d
        from src.domains.runtime.engine.cli_env_guard import check_git_identity as _check_git_identity_d
        if _is_git_agent_d(agent_type):
            _gi = _check_git_identity_d(env=env_extra, log=log.warning)
            if _gi.get("status") == "blocked":
                _gi_msg = f"启动自检阻断：{_gi.get('detail')}"
                log.warning(f"Exec agent: {_gi_msg}")
                try:
                    from src.domains.runtime.engine.service import fail_task as _fail_task_gi
                    _fail_task_gi(task_id, _gi_msg, exit_code=1)
                except Exception as _fte_gi:
                    log.warning(f"Exec agent: fail_task for git identity failed: {_fte_gi}")
                _fail_event(seq, _gi_msg, diag={"git_identity_reasons": _gi.get("reasons")})
                return
    except Exception as _gi_e:
        log.warning(f"Exec agent: git identity self-check skipped: {_gi_e}")

    if _wt and os.path.abspath(_wt) != os.path.abspath(ws):
        log.warning(f"Exec agent: rebind session cwd to issue worktree "
                    f"{ws} -> {_wt} (repo={repo_key or '-'})")
        ws = _wt
    if _wt:
        try:
            from src.domains.runtime.engine import repogit as _rg_agents
            _ag = _rg_agents.ensure_agents_md_present(
                ws, source_dirs=(_rg_agents.repo_base_dir(repo_key),),
                token=repo_gitcode_token)
            if _ag.get("restored"):
                log.info(f"Exec agent: restored AGENTS.md at claim/execution side "
                         f"task={task_id or '-'} source={_ag.get('source') or '-'}")
            elif _ag.get("base_has") and not _ag.get("present"):
                log.warning(f"Exec agent: AGENTS.md missing and restore failed "
                            f"task={task_id or '-'}: {_ag.get('detail') or '-'}")
        except Exception as _ag_e:
            log.warning(f"Exec agent: AGENTS.md claim-side repair failed: {_ag_e}")
    if _wt and _gnum:
        try:
            from src.domains.runtime.engine import repogit as _rg_prh
            _prh = _rg_prh.read_workspace_pr_head(_wt)
            if _prh.get("sha"):
                env_extra.setdefault("GRAPE_PR_HEAD_SHA", _prh["sha"])
                env_extra.setdefault("GRAPE_PR_HEAD_REF", _prh["ref"])
                env_extra.setdefault("GRAPE_REVIEW_HEAD_SHA", _prh["sha"])
                env_extra.setdefault("GRAPE_REVIEW_HEAD_REF", _prh["ref"])
            if _prh.get("head_check"):
                env_extra.setdefault("GRAPE_PR_HEAD_ALIGNED",
                                     "1" if _prh["head_check"] == "verified" else "0")
            if _prh.get("hint"):
                env_extra.setdefault("GRAPE_PR_HEAD_HINT", _prh["hint"])
        except Exception as _prh_e:
            log.debug(f"Exec agent: pr head env inject failed: {_prh_e}")
    if _wt:
        try:
            from src.domains.runtime.engine import repogit as _rg_wi
            from src.domains.runtime.event_store import merge_workspace_identity as _mwi
            _identity = _rg_wi.read_workspace_identity(_wt)
            if not _identity:
                log.warning(f"Exec agent: workspace identity marker missing at {_wt}")
            elif not _mwi(seq, _identity):
                log.warning(f"Exec agent: workspace identity not merged seq={seq}")
        except Exception as _wi_e:
            log.warning(f"Exec agent: workspace identity write failed: {_wi_e}")
    try:
        from src.domains.runtime.engine import repogit as _rg_bind
        _bind_block = _rg_bind.repo_session_mismatch_block(ws, repo_key, agent_type, _gnum)
    except Exception as _bind_e:
        _bind_block = None
        log.warning(f"Exec agent: repo session binding guard failed: {_bind_e}")
    if _bind_block:
        _bind_msg = _bind_block.get("_error") or "repo_session_mismatch"
        log.error(f"Exec agent: {_bind_msg}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_task2
                _fail_task2(task_id, _bind_msg, exit_code=1)
            except Exception as _fte2:
                log.warning(f"Exec agent: fail_task for repo mismatch failed: {_fte2}")
        _fail_event(seq, _bind_msg, diag={
            "code": "repo_session_mismatch",
            "agent_type": agent_type, "repo_key": repo_key,
            "issue_number": str(_gnum), "reason": _bind_msg[:300]})
        return

    if _wt:
        try:
            _lease_ok = repogit.begin_workspace_lease(
                _wt, task_id=task_id, owner=agent_type, session_id=_engine_session_id)
            if not _lease_ok:
                _lease_msg = (f"[workspace_lease_busy] task {task_id} 工作区租约被其它会话持有，"
                              f"拒绝共用 {_wt}")
                log.error(f"Exec agent: {_lease_msg}")
                if task_id:
                    try:
                        from src.domains.runtime.engine.service import fail_task as _fail_lease
                        _fail_lease(task_id, _lease_msg, exit_code=1)
                    except Exception as _fl_e:
                        log.warning(f"Exec agent: fail_task for lease busy failed: {_fl_e}")
                _fail_event(seq, _lease_msg, diag={"code": "WORKSPACE_LEASE_BUSY",
                                                  "phase": "workspace"})
                return
        except Exception as _lease_e:
            log.warning(f"Exec agent: workspace lease write failed {_wt}: {_lease_e}")
    _target_wts = []
    try:
        from src.domains.runtime.engine import repogit as _rg_target
        _targets = _rg_target.target_linked_repos_from_env(env_extra)
        if _targets:
            _target_block, _target_wts = _rg_target.target_repo_writable_block(
                _targets, agent_type, _gnum, env=env_extra, task_id=task_id,
                pr_number=_pr_num)
            if _target_block:
                _target_msg = _target_block.get("_error") or "target_repo_unavailable"
                log.error(f"Exec agent: target repo preflight blocked: {_target_msg}")
                if task_id:
                    try:
                        from src.domains.runtime.engine.service import fail_task as _fail_target
                        _fail_target(task_id, _target_msg, exit_code=1)
                    except Exception as _tf:
                        log.warning(f"Exec agent: fail_task for target repo failed: {_tf}")
                _fail_event(seq, _target_msg, diag={
                    "code": ("target_repo_unresolved"
                             if "[target_repo_unresolved]" in _target_msg
                             else "target_repo_unavailable"),
                    "agent_type": agent_type,
                    "target_repo_key": _target_block.get("target_repo_key") or "",
                    "issue_number": str(_gnum)})
                return
            if _target_wts:
                import json as _json_target
                env_extra["GRAPE_LINKED_WORKTREES"] = _json_target.dumps(
                    [{"repo_key": w["repo_key"], "branch": w.get("branch") or "",
                      "dir": w["worktree_dir"]} for w in _target_wts],
                    ensure_ascii=False)
    except Exception as _target_err:
        _target_msg = f"target_repo_unresolved: {_target_err}"
        log.error(f"Exec agent: target repo preflight failed: {_target_err}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_target2
                _fail_target2(task_id, _target_msg, exit_code=1)
            except Exception as _tf2:
                log.warning(f"Exec agent: fail_task for target repo failed: {_tf2}")
        _fail_event(seq, _target_msg, diag={
                    "code": "target_repo_unresolved", "agent_type": agent_type,
            "issue_number": str(_gnum)})
        return

    try:
        from src.domains.runtime.agents.executor import note_task_active
        note_task_active(task_id or f"d_{seq}", ws)
    except Exception as _na_e:
        log.warning(f"Exec agent: note_task_active failed: {_na_e}")

    try:
        from src.domains.runtime.engine.prerender_skip import apply_skip_prerender_logged
        prompt = apply_skip_prerender_logged(None, env_extra, prompt, log,
                                             f"Exec agent: seq={seq}")
    except Exception as _pre_e:
        log.warning(f"Exec agent: seq={seq} prerender degrade marker skipped: {_pre_e}")
    try:
        prompt, _mat_ok = _materialize_workdir_and_skill_gate(
            ws=ws, repo_key=repo_key, agent_type=agent_type, skill_name=skill_name,
            evt=evt, issue_id=issue_id, prompt=prompt,
            engine_name=inst_name or backend or "", seq=seq, task_id=task_id,
            agent_logs=agent_logs)
    except Exception as _mate:
        log.warning(f"Exec agent: direct workdir materialize failed: {_mate}")
        _mat_ok = True
    if not _mat_ok:
        return

    if _is_inspector and _wt:
        try:
            from src.domains.runtime.engine.worktree_guard import check_delivery_alignment
            _guard_sha = (((_delivery_info.get("sha") or "").strip()
                           if _delivery_info.get("aligned") else "")
                          or (env_extra.get("GRAPE_DELIVERY_SHA") or "").strip())
            _align = check_delivery_alignment(_wt, _guard_sha, token=repo_gitcode_token)
            if not _align.get("ok", True):
                _msg = f"[delivery_baseline] {_align.get('message', '')}"
                log.error(f"Exec agent: delivery baseline guard blocked execution: {_msg}")
                if task_id:
                    try:
                        from src.kernel.session_manager import db as _gdbs, db_lock as _gdl
                        with _gdl:
                            _gc = _gdbs.cursor()
                            _gc.execute(
                                "UPDATE agent_tasks SET status='failed', exit_code=1, "
                                "result_text=?, errors=?, completed_at=? WHERE id=? "
                                "AND status IN ('running','queued','dispatched')",
                                (_msg, _msg, datetime.now(timezone.utc).isoformat(), task_id))
                            _gdbs.commit()
                    except Exception as _ge:
                        log.warning(f"Exec agent: mark delivery guard task failed failed: {_ge}")
                _fail_event(seq, _msg, diag={
                    "code": "delivery_baseline", "phase": "workspace",
                    "head_sha": _align.get("head_sha") or "",
                    "delivery_sha": _align.get("delivery_sha") or "",
                    "agent_type": agent_type, "repo_key": repo_key})
                return
            if _align.get("reason") != "aligned":
                log.warning(f"Exec agent: delivery baseline guard degraded: "
                            f"{_align.get('message', '')}")
        except Exception as e:
            log.warning(f"Exec agent: delivery baseline guard error: {e}")

    try:
        from src.domains.runtime.engine.worktree_guard import inject_reset_context
        _task_view = {"repo_key": repo_key, "agent_type": agent_type, "issue_id": issue_id}
        prompt, _reset_notified = inject_reset_context(_task_view, env_extra, prompt)
        if _reset_notified:
            log.warning(f"Exec agent: worktree was reset before this run "
                        f"(issue={issue_id} agent={agent_type}), reset context injected")
    except Exception as _rge:
        log.warning(f"Exec agent: worktree reset context inject failed: {_rge}")
    try:
        from src.domains.runtime.engine.repogit import (
            describe_git_write_mode, inject_git_write_context,
        )
        _task_view = {"repo_key": repo_key, "agent_type": agent_type,
                      "issue_id": issue_id, "worktree_dir": _wt or "",
                      "task_id": task_id or "", "pr_number": _pr_num or ""}
        prompt, _git_write = inject_git_write_context(
            _task_view, env_extra, prompt, token=repo_gitcode_token)
        if _git_write and not _git_write.get("writable"):
            _gw_level, _gw_msg = describe_git_write_mode(_git_write)
            if _gw_level == "error":
                log.error(f"Exec agent: {_gw_msg} "
                          f"(issue={issue_id} agent={agent_type})")
            else:
                log.warning(f"Exec agent: {_gw_msg} "
                            f"(issue={issue_id} agent={agent_type})")
    except Exception as _gwe:
        log.warning(f"Exec agent: git write context inject failed: {_gwe}")

    try:
        from src.domains.runtime.engine.workspace_cache_env import maybe_inject_maven_env
        _mvn = maybe_inject_maven_env(env_extra, ws)
        if _mvn.get("applicable"):
            log.info(f"Exec agent: maven workspace cache wired "
                     f"repo={_mvn.get('repo_local') or '-'} "
                     f"seeded={(_mvn.get('preseed') or {}).get('copied') or []}")
            if _mvn.get("jdk17_home"):
                log.info(f"Exec agent: jdk17 available: "
                         f"JAVA_HOME={_mvn.get('jdk17_home')} "
                         f"candidates={_mvn.get('jdk_candidates')}")
            elif _mvn.get("jdk_candidates") is not None and not _mvn.get("jdk_java_home_respected"):
                log.warning(f"Exec agent: no JDK>=17 candidate found on this host "
                            f"(jvm root scan empty); target>=17 mvn builds will fail "
                            f"with 'invalid target release' (Issue #6568)")
    except Exception as _mv_e:
        log.warning(f"Exec agent: maven workspace env inject failed: {_mv_e}")
    # ：npm/pnpm/yarn 依赖源覆盖 + 可写缓存 + 按锁文件 seed；不可达时预检告警。
    try:
        from src.domains.runtime.engine.workspace_cache_env import maybe_inject_npm_env
        _npm = maybe_inject_npm_env(env_extra, ws)
        if _npm.get("applicable"):
            log.info(f"Exec agent: npm workspace cache wired "
                     f"cache={_npm.get('cache_dir') or '-'} "
                     f"registry={_npm.get('effective_registry') or '-'} "
                     f"source={_npm.get('registry_source') or '-'}")
            from src.domains.runtime.engine.dependency_check import preflight_npm_registry
            preflight_npm_registry(
                {"id": task_id, "agent_type": agent_type, "issue_id": issue_id,
                 "worktree_dir": ws, "repo_key": repo_key},
                env_extra, workdir=ws)
    except Exception as _npm_e:
        log.warning(f"Exec agent: npm workspace env inject failed: {_npm_e}")
    # ：direct 路径同样按架构分目录并清理异架构存量浏览器缓存。
    try:
        from src.domains.runtime.engine.workspace_cache_env import (
            maybe_inject_native_cache_env_logged,
        )
        maybe_inject_native_cache_env_logged(env_extra, ws, log, f"Exec agent: seq={seq}")
    except Exception as _nc_e:
        log.warning(f"Exec agent: seq={seq} native cache env inject failed: {_nc_e}")
    try:
        from src.domains.runtime.engine.dependency_check import (
            DependencyError as _WsDepError, validate_workspace_execution_env,
            workspace_preflight_failure,
        )
        validate_workspace_execution_env(
            {"id": task_id, "agent_type": agent_type, "issue_id": issue_id,
             "worktree_dir": ws}, env_extra,
            cwd=str(ws or ""))
    except _WsDepError as _wsde:
        _ws_msg = (f"[workspace_unavailable] Issue #{_gnum or '?'} {agent_type} "
                   f"工作区前置检查失败：{_wsde}")
        log.error(f"Exec agent: {_ws_msg}")
        _ws_payload = workspace_preflight_failure(_wsde)
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_ws
                _fail_ws(
                    task_id, _ws_msg, exit_code=1,
                    error_code=str(_ws_payload.get("_error_code") or ""),
                    task_errors=_ws_payload.get("diagnostics") or None)
            except Exception as _fwe:
                log.warning(f"Exec agent: fail_task for workspace preflight failed: {_fwe}")
        _diag = {
            "code": "workspace_unavailable", "agent_type": agent_type,
            "repo_key": repo_key, "issue_number": str(_gnum),
            "reason": str(_wsde)[:300]}
        if _ws_payload.get("workspace_error"):
            _diag["workspace_error"] = _ws_payload["workspace_error"]
        _fail_event(seq, _ws_msg, diag=_diag)
        return
    except Exception as _wsde_e:
        log.warning(f"Exec agent: workspace preflight check skipped: {_wsde_e}")

    if runtime_id:
        try:
            from src.kernel.prompt_builder import (
                ensure_task_business_base_env as _ensure_biz_env,
                is_task_business_base_degraded as _is_biz_degraded,
                SERVER_URL_MISSING_CODE as _SRV_MISSING,
                SERVER_URL_DEGRADED_CODE as _SRV_DEGRADED,
            )
            _svc_ok, _svc_msg = _ensure_biz_env(env_extra, where="direct")
            if not _svc_ok:
                log.error(f"Exec agent: {_svc_msg}")
                _svc_code = (_SRV_DEGRADED if _is_biz_degraded(env_extra)
                             else _SRV_MISSING)
                if task_id:
                    try:
                        from src.domains.runtime.engine.service import fail_task as _fail_svc
                        _fail_svc(task_id, _svc_msg, exit_code=1, error_code=_svc_code)
                    except Exception as _fse:
                        log.warning(f"Exec agent: fail_task for server url missing failed: {_fse}")
                _fail_event(seq, _svc_msg, diag={
                    "code": _svc_code, "agent_type": agent_type,
                    "repo_key": repo_key, "issue_number": str(issue_id)})
                return
        except Exception as _sbe:
            log.warning(f"Exec agent: server base env guard skipped: {_sbe}")

    try:
        from src.domains.runtime.engine import repogit
        _linked_repos_env_dr = env_extra.get("GRAPE_LINKED_REPOS", "")
        if _linked_repos_env_dr and agent_type in ("coding", "sre", "qa"):
            import json as _json_lr_dr
            _linked_repos_list_dr = _json_lr_dr.loads(_linked_repos_env_dr) if _linked_repos_env_dr else []
            if _linked_repos_list_dr:
                _gnum_lr = repogit.issue_num_from(issue_id)
                _wt_list_dr = repogit.ensure_linked_repo_worktrees(
                    _linked_repos_list_dr, agent_type, _gnum_lr,
                    token=repo_gitcode_token, env=env_extra, task_id=task_id,
                    pr_number=_pr_num)
                if _wt_list_dr:
                    env_extra["GRAPE_LINKED_WORKTREES"] = repogit.linked_worktrees_env_value(
                        _wt_list_dr, _target_wts)
                    log.info(f"Exec agent: linked repos: {len(_wt_list_dr)} worktrees initialized for issue={_gnum_lr} agent={agent_type}")
    except Exception as e:
        log.error(f"Exec agent: linked repos worktree init failed: "
                  f"code=LINKED_WORKTREES_INJECT_FAILED repo_key={repo_key} "
                  f"agent_type={agent_type} issue_number={issue_id or ''} reason={e}")
        from src.domains.runtime.engine.transient_retry import record_linked_worktrees_inject_failed
        record_linked_worktrees_inject_failed(
            task_id, repo_key, agent_type, e, issue_number=issue_id or "")

    _tk_uid = 0
    try:
        if isinstance(evt, dict):
            _tk_uid = evt.get("user_id") or (evt.get("payload") or {}).get("user_id") or 0
        if not _tk_uid and task_id:
            from src.kernel.session_manager import db as _sdb, db_lock as _sdl
            with _sdl:
                _r = _sdb.cursor().execute(
                    "SELECT user_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            _tk_uid = (_r[0] if _r else 0) or 0
    except Exception as _uid_e:
        from src.kernel.config import log as _uid_log
        _uid_log.warning(f"session token owner uid resolve failed: {_uid_e}")
    from src.domains.runtime.engine.service import reuse_or_issue_session_token_safe
    _tk_kwargs = dict(
        log_scope="Exec agent", session_key=task_id or f"d_{seq}",
        repo_key=repo_key, agent_type=agent_type, user_id=_tk_uid,
        task_id=task_id, scope="direct", context_log_level="error")
    _tk_diag = _inject_session_token_with_retries(
        env_extra, reuse_or_issue_session_token_safe, _tk_kwargs)
    if isinstance(_tk_diag, dict) and _tk_diag.get("error_code"):
        log.warning(f"Exec agent: session token preflight failed after retries: "
                    f"code={_tk_diag.get('error_code')} task={task_id or seq}")
    elif env_extra.get("GRAPE_SESSION_TOKEN"):
        from src.domains.runtime.engine.acp_bootstrap import preflight_acp_session_token
        from src.kernel.auth_sdk.auth_token import verify_session_token
        _token_pf = preflight_acp_session_token(env_extra, verify=verify_session_token)
        if not _token_pf.get("ok"):
            env_extra.pop("GRAPE_SESSION_TOKEN", None)
            log.warning(f"Exec agent: session token preflight rejected token: "
                        f"code={_token_pf.get('error_code')} task={task_id or seq}")

    try:
        from src.domains.runtime.engine.session_tmpdir import (
            SessionTmpdirFallbackError, ensure_session_tmpdir,
            inject_session_tmpdir_env, verify_session_tmpdir)
        env_extra.setdefault("GRAPE_ENGINE_NAME", backend or inst_name or "")
        inject_session_tmpdir_env(env_extra, task_id or f"d_{seq}")
        ensure_session_tmpdir(env_extra, task_id or f"d_{seq}", workspace=ws)
        verify_session_tmpdir(env_extra, workspace=ws)
    except SessionTmpdirFallbackError as _tmp_e:
        _tmp_msg = (f"[session_tmpdir_unavailable] Issue #{_gnum or '?'} {agent_type} "
                    f"任务临时目录不可用：{_tmp_e}")
        log.error(f"Exec agent: {_tmp_msg}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_tmp
                _fail_tmp(task_id, _tmp_msg, exit_code=1)
            except Exception as _ft_e:
                log.warning(f"Exec agent: fail_task for session tmpdir failed: {_ft_e}")
        _fail_event(seq, _tmp_msg, diag={
            "code": "session_tmpdir_unavailable", "agent_type": agent_type,
            "repo_key": repo_key, "issue_number": str(_gnum),
            "reason": str(_tmp_e)[:300]})
        return
    except Exception as _tmp_e:
        log.warning(f"Exec agent: session tmpdir ensure failed: {_tmp_e}")

    from src.domains.insight.public import master_usage_for_task as _master_for_task
    _mu = _master_for_task(task_id, backend, cwd=ws, session_id=oc_session_id, seq=seq,
                           repo_key=repo_key, agent_type=agent_type,
                           engine_id=int(runtime_id or 0))
    _mu.start()

    import time as _probe_time
    _PROBE_INTERVAL = 10.0
    _last_status_probe = 0.0

    def _external_terminal() -> str:
        try:
            from src.kernel.session_manager import db as _pdb, db_lock as _pdl
            if task_id:
                with _pdl:
                    c = _pdb.cursor()
                    c.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
                    trow = c.fetchone()
                if trow and trow[0] in ("failed", "cancelled"):
                    return f"task:{trow[0]}"
            with _pdl:
                c = _pdb.cursor()
                c.execute("SELECT status FROM events WHERE seq=?", (seq,))
                erow = c.fetchone()
            if erow and erow[0] in ("failed", "cancelled"):
                return f"event:{erow[0]}"
        except Exception as _pe:
            log.debug(f"direct exec status probe failed (seq={seq}): {_pe}")
        return ""

    try:
        for evt_type, data in stream_devops_agent(
            prompt, ws, session_id=oc_session_id,
            event_type=str(evt.get("type") or evt.get("event_type") or ""),
            event_seq=seq,
            backend_name=backend, account=exec_account, bot_token=repo_gitcode_token,
            agent_name=agent_name,
            agent_label=f"[Agent:{agent_type}|repo:{repo_name}|engine:{inst_name}]",
            env_extra=env_extra,
            repo_key=repo_key,
        ):
            _msg = _archive_log_message(data)[:500]
            if repo_gitcode_token:
                _msg = _msg.replace(repo_gitcode_token, "[REDACTED]")
            if _user_token_for_redact:
                _msg = _msg.replace(_user_token_for_redact, "[REDACTED]")
            agent_logs.append({"time": datetime.now(timezone.utc).isoformat(), "type": evt_type, "msg": _msg})
            # 状态驱动取消探测：周期性查库，外部 terminate 已置终态 → 杀引擎并中断流
            if evt_type != "done":
                _now_probe = _probe_time.monotonic()
                if _now_probe - _last_status_probe >= _PROBE_INTERVAL:
                    _last_status_probe = _now_probe
                    _ext_term = _external_terminal()
                    if _ext_term:
                        log.warning(
                            f"Exec agent: seq={seq} externally terminated ({_ext_term}), "
                            f"killing engine subprocess (state-driven cancel)"
                        )
                        try:
                            from src.domains.runtime.engine.agent import _kill_stale_engine
                            _kill_stale_engine({"cwd": ws, "id": task_id}, backend)
                        except Exception as _ke:
                            log.warning(f"Exec agent: state-driven kill failed (seq={seq}): {_ke}")
                        break
            _mu.feed(evt_type, data)
            if task_id and evt_type != "done":
                try:
                    from src.domains.runtime.engine.service import report_messages
                    report_messages(task_id, [{"type": evt_type, "data": data}])
                except Exception as _re:
                    log.warning(f"direct report_messages failed (task={task_id}): {_re}")
            if evt_type == "done":
                d = data
                exit_code = d.get("exit_code", -1)
                final_text = d.get("text", "")
                new_oc_session_id = d.get("oc_session_id", "")
                _exec_done_errors = d.get("errors") or []
                _exec_done_error_frames = d.get("error_frames") or []
                _exec_done_diagnostics = d.get("diagnostics") or []
                _exec_term_attr = d.get("termination_attribution")
                if _exec_done_diagnostics:
                    _exec_done_error_frames = (list(_exec_done_error_frames)
                                               + list(_exec_done_diagnostics))
                _exec_done_stderr = d.get("stderr") or ""
                _exec_done_evidence = d.get("evidence") or {}
                _exec_done_error_code = d.get("error_code") or ""
                _exec_done_error_type = d.get("error_type") or ""
                _exec_done_phase = d.get("phase") or ""
                _exec_done_runtime_health = d.get("runtime_health") or ""
                _exec_done_attempt = d.get("attempt")
                log.info(f"Agent done: [Agent:{agent_type}|repo:{repo_name}] exit={exit_code}, text_len={len(final_text)}, new_oc_session={new_oc_session_id[:20] if new_oc_session_id else 'none'}")
                if agent_type == "vod" and final_text and issue_id:
                    _task_prompt = ""
                    try:
                        from src.kernel.session_manager import db as _rdb, db_lock as _rdb_lock
                        with _rdb_lock:
                            c = _rdb.cursor()
                            c.execute("SELECT prompt FROM agent_tasks WHERE id=?", (task_id,))
                            _trow = c.fetchone()
                            _task_prompt = _trow[0] if _trow else ""
                    except Exception:
                        pass
                    if _task_prompt and "智能推荐器" in _task_prompt and "{{SKILL_DIR}}" not in _task_prompt:
                        try:
                            import re as _re
                            _rec_scene = ""
                            try:
                                from src.domains.runtime.event_store import parse_agent_output_json
                                _scene_out = parse_agent_output_json(final_text) or {}
                                _rec_scene = _scene_out.get("scene_id", "") or ""
                            except Exception:
                                pass
                            if not _rec_scene:
                                _m_rec = _re.search(r'"scene_id"\s*:\s*"([^"]*)"', final_text)
                                _rec_scene = _m_rec.group(1) if _m_rec else ""
                            if _rec_scene:
                                from src.api.session_store import set_issue_scene
                                from src.domains.runtime.engine.engine_select import _repo_user_id
                                from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
                                _vod_uid = resolve_scene_owner_uid(
                                    repo_key, _rec_scene, candidates=(evt.get("actor", ""),),
                                    preferred_uid=_repo_user_id(repo_key, issue_creator=evt.get("actor", ""))) or None
                                set_issue_scene(repo_key, issue_id, _rec_scene, scene_user_id=_vod_uid)
                                log.info(f"智能推荐完成: scene_id={_rec_scene} set for {issue_id} uid={_vod_uid or 'preserve'}")
                                from src.domains.mgmt.pipeline_config import get_first_node, get_pipeline_config
                                _vod_node = get_first_node(_rec_scene, repo_key=repo_key)
                                if not _vod_node:
                                    _pcfg = get_pipeline_config(_rec_scene, repo_key=repo_key)
                                    _nodes = (_pcfg or {}).get("nodes", [])
                                    if _nodes:
                                        _vod_node = _nodes[0]
                                if _vod_node:
                                    _vod_skill = _vod_node.get("skill", "vod")
                                    _role = _redispatch_vod_after_recommend(repo_key, issue_id, _vod_skill, evt, runtime_id)
                                    if _role:
                                        log.info(f"智能推荐完成: redispatch role={_role} for {issue_id}")
                                else:
                                    log.warning(f"智能推荐完成: no vod node for scene={_rec_scene}, skip redispatch")
                            else:
                                log.info(f"智能推荐完成: no scene_id for {issue_id}, pipeline terminated")
                        except Exception as _se:
                            log.warning(f"智能推荐完成处理失败: {_se}")
            elif evt_type == "error":
                log.warning(f"Agent error: [Agent:{agent_type}|repo:{repo_name}] {data}")
            elif evt_type == "step_start":
                log.info(f"[agent {agent_type}|repo:{repo_name}] {data}")
            elif evt_type == "tool_use":
                tool_uses.append(data if isinstance(data, dict) else {})
                log.info(f"[agent {agent_type}|repo:{repo_name}] TOOL: {str(data)[:160]}")
            elif evt_type == "tool_finish":
                _tf_text = data.get("text", "") if isinstance(data, dict) else data
                log.info(f"[agent {agent_type}|repo:{repo_name}] {evt_type}: {str(_tf_text)[:160]}")
            elif evt_type == "text":
                log.info(f"[agent {agent_type}|repo:{repo_name}] TEXT: {str(data)[:160]}")
            elif evt_type == "reasoning":
                log.info(f"[agent {agent_type}|repo:{repo_name}] REASONING: {str(data)[:160]}")
            else:
                log.info(f"[agent {agent_type}|repo:{repo_name}] {evt_type}: {str(data)[:160]}")
    except Exception as e:
        log.warning(f"Exec agent failed: [Agent:{agent_type}|repo:{repo_name}] {e}")

    try:
        _mu.finish(session_id=new_oc_session_id)
    except Exception as _ue:
        log.warning(f"Exec agent: usage finish failed (task={task_id}): {_ue}")

    if new_oc_session_id and new_oc_session_id != oc_session_id:
        try:
            if issue_session_id:
                from src.api.session_store import update_issue_session
                update_issue_session(issue_session_id, runtime_session_id=new_oc_session_id,
                                     session_engine=backend or "")
        except Exception as e:
            log.warning(f"Exec agent: failed to update oc_session_id: {e}")

    if task_id:
        try:
            from src.domains.runtime.engine.service import set_task_signal
            set_task_signal(task_id, "stream_ended")
        except Exception as _e:
            log.warning(f"Exec agent: set stream_ended failed for {task_id}: {_e}")

    has_output, result_text = evaluate_agent_output(agent_type, tool_uses, final_text)
    if result_text:
        if repo_gitcode_token:
            result_text = result_text.replace(repo_gitcode_token, "[REDACTED]")
        if _user_token_for_redact:
            result_text = result_text.replace(_user_token_for_redact, "[REDACTED]")
    if task_id:
        try:
            from src.domains.runtime.engine.service import get_task
            _t = get_task(task_id) or {}
            if _t.get("self_reported") == 1 and _t.get("result_text"):
                import json as _json
                _stored = _t.get("result_text") or ""
                _sd = None
                try:
                    _sd = _json.loads(_stored)
                except Exception:
                    _sd = None
                if _sd and isinstance(_sd, dict) and (_sd.get("actions") or _sd.get("conclusion")):
                    result_text = _stored
        except Exception as _e:
            log.warning(f"Exec agent: self-reported result merge failed for {task_id}: {_e}")
    try:
        from src.domains.runtime.engine.prerender_skip import annotate_result_text
        result_text = annotate_result_text(env_extra, result_text or "")
        from src.domains.runtime.engine.dependency_check import annotate_npm_degrade_text
        result_text = annotate_npm_degrade_text(env_extra, result_text)
    except Exception as _ann_e:
        log.warning(f"Exec agent: seq={seq} prerender degrade annotation failed: {_ann_e}")
    completed_at = datetime.now(timezone.utc).isoformat()
    duration = None
    try:
        s = datetime.fromisoformat(started_at)
        e = datetime.fromisoformat(completed_at)
        duration = round((e - s).total_seconds(), 1)
    except Exception:
        pass

    _fake_completion = False
    _completion_verdict = None
    _post_error = None
    if exit_code == 0 or (has_output and exit_code < 0):
        new_status = "completed"
        if exit_code < 0:
            log.info(f"Exec agent: seq={seq} exit_code={exit_code} but has_output=True, mark completed (signal death after work done)")
        if exit_code == 0 and agent_type in ("issue", "coding", "qa", "sre") and not has_output:
            _self_ok = False
            if task_id:
                try:
                    from src.domains.runtime.engine.service import get_task as _gt
                    _trow = _gt(task_id) or {}
                    _self_ok = (_trow.get("self_reported") == 1 and bool(_trow.get("result_text")))
                except Exception:
                    _self_ok = False
            _write_action = False
            if not _self_ok:
                for _tu in (tool_uses or []):
                    _cmd = _tu.get("cmd", "") if isinstance(_tu, dict) else str(_tu)
                    _cmd = _extract_tool_command(_tu) if (not isinstance(_cmd, str) or "POST" not in _cmd.upper()) else _cmd
                    _up = _cmd.upper()
                    if (("POST" in _up and any(k in _up for k in ("/COMMENTS", "/PULLS", "MERGE_REQUESTS")))
                            or ("A2A HANDOFF" in _up) or ("POST" in _up and "/API/A2A" in _up)):
                        _write_action = True
                        break
            if not (_self_ok or _write_action):
                new_status = "failed"
                _fake_completion = True
                log.warning(f"Exec agent: seq={seq} exit_code=0 but no verified output "
                            f"(self_reported={_self_ok}, write_action={_write_action}), "
                            f"demoting to failed (fake completion guard)")
                _record_autopilot_payload_rejection(seq, repo_key, prompt)
    else:
        if exit_code > 0:
            from src.domains.runtime.event_store import parse_agent_output_json as _parse_ce
            from src.domains.runtime.engine.completion_evidence import (
                evaluate_completion_evidence, COMPLETE, PENDING_VERIFY)
            from src.domains.runtime.engine.service import (
                _has_termination_attribution, get_task as _gt_ce)
            from src.domains.runtime.handoff_guard import (
                check_task_handoff, STATUS_OK as _HG_OK)
            if not _has_termination_attribution(_exec_done_error_frames):
                try:
                    _ce_handoff = ""
                    if task_id:
                        _h = check_task_handoff(_gt_ce(task_id) or {}) or {}
                        if str(_h.get("status") or "") == _HG_OK:
                            _ce_handoff = _HG_OK
                    _completion_verdict = evaluate_completion_evidence(
                        structured_output=_parse_ce(result_text or "") or {},
                        result_text=result_text or "",
                        error_frames=_exec_done_error_frames,
                        handoff_status=_ce_handoff, agent_type=agent_type)
                except Exception as _ce_err:
                    log.warning(f"Exec agent: seq={seq} completion evidence check "
                                f"failed: {_ce_err}")
                    _completion_verdict = None
        if _completion_verdict and _completion_verdict.get("state") in (
                COMPLETE, PENDING_VERIFY):
            new_status = "completed"
            exit_code = 0
            log.info(f"Exec agent: seq={seq} exit_code overridden by completion "
                     f"evidence state={_completion_verdict['state']} "
                     f"evidence={_completion_verdict.get('evidence')}")
        else:
            new_status = "failed"
    if exit_code != 0 and repo_key:
        _exec_err_detail = " ".join(str(e) for e in _exec_done_errors) + " " + str(_exec_done_stderr)
        if _exec_err_detail.strip():
            _err_lower = _exec_err_detail.lower()
            from src.kernel.token_service import is_auth_401_error
            _is_401 = is_auth_401_error(_err_lower)
            if _is_401:
                try:
                    from src.kernel.token_service import detect_and_mark_repo_token_expired
                    _pipeline_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                    if _pipeline_error_code:
                        log.warning(f"Exec agent: token expired during direct exec (error_code={_pipeline_error_code}), repo={repo_key}")
                except Exception as _pe:
                    log.warning(f"Exec agent: post-exec 401 detect failed: {_pe}")
    _dv_failed = False
    _dv_pending = False
    _dv = {}
    _dv_entry = None
    if (new_status == "completed" and agent_type == "coding"
            and not evt.get("_pr_sub_pr_number")):
        from src.domains.runtime.engine.delivery_verify import (
            delivery_unverified_error_entry, is_a2a_entered, is_delivery_unverified,
            not_delivered_message, record_delivery_state,
            resolve_delivery_mode_for_task, verify_coding_delivery_safe)
        _dm = resolve_delivery_mode_for_task(
            {"repo_key": repo_key, "issue_id": issue_id,
             "agent_type": "coding", "event_seq": seq},
            payload=evt.get("payload"))
        _dv = verify_coding_delivery_safe(
            repo_key, issue_id, "coding", skill_name,
            is_a2a_entered(evt.get("type")),
            delivery_mode=_dm.get("delivery_mode"),
            workdir=ws, since=started_at)
        record_delivery_state(
            repo_key, seq, _dv, _dm.get("delivery_mode_source") or "")
        if is_delivery_unverified(_dv):
            _dv_failed = True
            new_status = "failed"
            exit_code = 1
            _dv_msg = not_delivered_message(_dv)
            result_text = (f"{_dv_msg}\n{result_text}" if (result_text or "").strip()
                           else _dv_msg)
            log.warning(f"Exec agent: seq={seq} coding delivery unverified "
                        f"(code={_dv['code']}), demoting to failed")
            _dv_entry = delivery_unverified_error_entry(_dv, skill_name)
            try:
                from src.domains.runtime.engine.transient_retry import _append_task_error
                if task_id:
                    _append_task_error(task_id, _dv_entry)
            except Exception as _dve:
                log.warning(f"Exec agent: delivery error record failed for seq={seq}: {_dve}")
        elif _dv.get("pending_recheck"):
            _dv_pending = True
            _dv_msg = not_delivered_message(_dv)
            result_text = (f"{_dv_msg}\n{result_text}" if (result_text or "").strip()
                           else _dv_msg)
            try:
                from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
                from src.domains.runtime.engine.transient_retry import _append_task_error
                if task_id:
                    _append_task_error(task_id, pending_recheck_entry(_dv, skill_name))
            except Exception as _dve:
                log.warning(f"Exec agent: pending recheck record failed for seq={seq}: {_dve}")
    _wd_failed = False
    if (new_status == "completed" and agent_type == "coding"
            and not evt.get("_pr_sub_pr_number")):
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_error_entry, codearts_write_denied_message,
            detect_codearts_write_denied)
        _wd = detect_codearts_write_denied(result_text, ws, backend, since=started_at)
        if _wd.get("denied"):
            _wd_failed = True
            new_status = "failed"
            exit_code = 1
            _wd_msg = codearts_write_denied_message(_wd)
            result_text = (f"{_wd_msg}\n{result_text}" if (result_text or "").strip()
                           else _wd_msg)
            log.warning(f"Exec agent: seq={seq} codearts write-denied with zero output "
                        f"(code={_wd.get('code')}), demoting to failed")
            try:
                from src.domains.runtime.engine.transient_retry import _append_task_error
                if task_id:
                    _append_task_error(task_id, codearts_write_denied_error_entry(_wd, skill_name))
            except Exception as _wde:
                log.warning(f"Exec agent: write-denied error record failed for seq={seq}: {_wde}")
    _asb_reason = None
    _asb_original_result = result_text
    try:
        _asb_reason, _asb_result_text = _apply_account_security_blocked(
            result_text, _exec_done_errors, _exec_done_stderr, seq)
        if _asb_reason:
            new_status = "blocked"
            exit_code = 1
            result_text = _asb_result_text
            log.warning(f"Exec agent: seq={seq} account security blocked upstream comment "
                        f"(code={_asb_reason.get('error_code')}), demoting to blocked")
    except Exception as _asbe:
        _asb_reason = None
        log.warning(f"Exec agent: account security detect failed for seq={seq}: {_asbe}")
    if new_status == "completed" and int(exit_code or 0) == 0:
        from src.domains.runtime.engine.service import (
            _recover_completion_write_error)
        _recovered = _recover_completion_write_error(
            result_text, runtime_id=runtime_id, task_id=task_id or "")
        _post_error = _recovered["post_error"]
        result_text = _recovered["result_text"]
    if new_status == "completed":
        _mark_session_idle(repo_key)
    _term_rd_direct = None
    if new_status == "failed" and task_id:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            from src.domains.runtime.engine.service import get_task as _gt_task
            _term_rd_direct = _trd.handle_task_failure(
                task_id, _gt_task(task_id) or {}, exit_code=exit_code,
                task_errors=_exec_done_error_frames, result_text=result_text)
            if _term_rd_direct and _term_rd_direct.get("attribution"):
                _exec_term_attr = _term_rd_direct.get("attribution")
            if _term_rd_direct and _term_rd_direct.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Exec agent: seq={seq} termination redispatch "
                         f"{_term_rd_direct.get('action')}, skip terminal write")
                return
        except Exception as _tre:
            log.warning(f"Exec agent: seq={seq} termination redispatch check failed: {_tre}")
            _term_rd_direct = None
    _retry_info = {}
    _dv_transient = {}
    if new_status == "failed" and task_id and not _dv_failed and not _wd_failed:
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            _err_txt = " ".join(str(e) for e in (_exec_done_errors or [])) + " " + str(_exec_done_stderr or "")
            if retry_transient_task(task_id, exit_code, _err_txt, has_output=has_output,
                                    tool_uses=tool_uses, result_text=result_text or "",
                                    delivery_out=_dv_transient,
                                    error_frames=_exec_done_error_frames):
                log.info(f"Exec agent: seq={seq} transient retry scheduled, skip terminal write")
                return
        except Exception as _e:
            log.warning(f"Exec agent: transient retry check failed for seq={seq}: {_e}")
        from src.domains.runtime.engine.delivery_verify import (
            delivery_unverified_error_entry, is_delivery_unverified,
            not_delivered_message)
        if is_delivery_unverified(_dv_transient):
            _dv = _dv_transient
            _dv_failed = True
            exit_code = 1
            _dv_msg = not_delivered_message(_dv)
            result_text = (f"{_dv_msg}\n{result_text}" if (result_text or "").strip()
                           else _dv_msg)
            _dv_entry = delivery_unverified_error_entry(_dv, skill_name)
            log.warning(f"Exec agent: seq={seq} transient degrade blocked by delivery "
                        f"verify (code={_dv_transient.get('code')}), exit_code=1")
    if new_status == "failed" and task_id and not _dv_failed:
        result_text, _retry_info = _resolve_failure_retry_info(
            task_id, result_text, exit_code, _exec_done_errors,
            seq=seq, model=str(inst_name or backend or ""),
            elapsed_ms=_elapsed_ms_since(started_at))
    _fail_errors_json = None
    if new_status == "failed" and _exec_done_errors:
        try:
            from src.domains.runtime.agents.failure_attribution import (
                build_failure_payload, failure_summary)
            from src.domains.runtime.agents import failure_phrasing as _fp
            _fp_payload = build_failure_payload(
                _exec_done_errors, exit_code, stderr=_exec_done_stderr)
            _needs_decision = _fp.needs_user_decision(_fp_payload)
            if not (result_text or "").strip():
                result_text = failure_summary(_exec_done_errors, exit_code,
                                               payload=dict(_fp_payload))
            if _fp.is_new_phrasing_scope():
                log.warning(f"Exec agent: seq={seq} failure phrasing detail:\n"
                            f"{_fp.render_log(dict(_fp_payload))}")
            _declare_num = _issue_num_from(issue_id)
            if (_declare_num and agent_type in ("issue", "coding", "qa", "sre")
                    and not evt.get("_pr_sub_pr_number")
                    and _needs_decision):
                try:
                    from src.domains.runtime.issues_center import declare_issue_awaiting_input
                    _ap = _fp.awaiting_input_payload(dict(_fp_payload))
                    _aw = declare_issue_awaiting_input(
                        repo_key, _declare_num, _ap.get("questions", ""), notify=True)
                    log.info(f"Exec agent: seq={seq} issue #{_declare_num} awaiting_input "
                             f"declared changed={_aw.get('changed')} "
                             f"reason={_aw.get('reason') or 'ok'}")
                except Exception as _ae:
                    log.warning(f"Exec agent: declare awaiting_input failed seq={seq}: {_ae}")
        except Exception as _e:
            log.warning(f"Exec agent: failure attribution summary failed for seq={seq}: {_e}")
            if not (result_text or "").strip():
                result_text = f"任务失败（exit_code={exit_code}）"
        try:
            _fail_errors_json = _merge_failure_errors(
                task_id=task_id, done_errors=_exec_done_errors,
                term_attr=_exec_term_attr,
                verdict=_term_rd_direct.get("entry")
                if isinstance(_term_rd_direct, dict) else None)
        except Exception as _e:
            log.warning(f"Exec agent: errors merge for seq={seq} failed: {_e}")
    elif (new_status == "failed" and isinstance(_exec_term_attr, dict)
            and _exec_term_attr):
        try:
            from src.domains.runtime.agents.termination_attribution import (
                attribution_summary)
            if not (result_text or "").strip():
                result_text = attribution_summary(_exec_term_attr) or result_text
            _fail_errors_json = _merge_failure_errors(
                task_id=task_id, term_attr=_exec_term_attr,
                verdict=_term_rd_direct.get("entry")
                if isinstance(_term_rd_direct, dict) else None)
        except Exception as _e:
            log.warning(f"Exec agent: attribution-only errors for seq={seq} failed: {_e}")
    if _asb_reason:
        try:
            _merged = []
            if task_id:
                from src.domains.runtime.engine.service import _task_errors_json
                _merged = [e for e in (_task_errors_json(task_id) or []) if str(e).strip()]
            _merged.append(_asb_reason)
            _fail_errors_json = json.dumps(
                (_merged[:1] + _merged[1:][-4:]) if len(_merged) > 5 else _merged,
                ensure_ascii=False)
        except Exception as _ase:
            _fail_errors_json = json.dumps([_asb_reason], ensure_ascii=False)
            log.warning(f"Exec agent: account security errors merge failed seq={seq}: {_ase}")
    if _post_error and new_status == "completed":
        from src.domains.runtime.engine.service import (
            _completion_post_error_error_entry, _task_errors_json)
        _post_entry = _completion_post_error_error_entry(_post_error, agent_type)
        try:
            _merged = []
            if task_id:
                _merged = [e for e in (_task_errors_json(task_id) or [])
                           if str(e).strip()]
            _merged.append(_post_entry)
            _fail_errors_json = json.dumps(
                (_merged[:1] + _merged[1:][-4:]) if len(_merged) > 5 else _merged,
                ensure_ascii=False)
        except Exception as _pse:
            _fail_errors_json = json.dumps([_post_entry], ensure_ascii=False)
            log.warning(f"Exec agent: post error merge failed seq={seq}: {_pse}")
    from src.domains.runtime.agents.failure_info import failure_info_for_stream
    _fi_errors = list(_exec_done_errors or [])
    if _dv_entry:
        _fi_errors.append(_dv_entry)
    _failure_info_arg = failure_info_for_stream(
        new_status, _fi_errors, result_text, exit_code,
        fake_completion=_fake_completion, error_frames=_exec_done_error_frames,
        error_class=_retry_info.get("error_class", ""),
        error_code=_exec_done_error_code, error_type=_exec_done_error_type,
        phase=_exec_done_phase, evidence=_exec_done_evidence,
        runtime_health=_exec_done_runtime_health, attempt=_exec_done_attempt)
    try:
        from src.domains.runtime.engine.transient_retry import attach_retry_context
        attach_retry_context(_failure_info_arg, _retry_info)
    except Exception as _rce:
        log.warning(f"Exec agent: attach retry context failed for task={task_id}: {_rce}")
    if new_status == "failed" and isinstance(_exec_term_attr, dict) and _exec_term_attr:
        from src.domains.runtime.agents.failure_info import apply_termination_attribution
        _failure_info_arg = apply_termination_attribution(
            _failure_info_arg, _exec_term_attr)
    if (_completion_verdict and new_status == "completed"
            and int(exit_code or 0) == 0):
        from src.domains.runtime.engine.completion_evidence import (
            completion_error_entry, completion_failure_info)
        _failure_info_arg = completion_failure_info(_completion_verdict)
        _ce_entry = completion_error_entry(_completion_verdict)
        if _ce_entry:
            try:
                from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
                from src.domains.runtime.engine.service import _task_errors_json
                _ce_items = [e for e in parse_task_errors(
                    _task_errors_json(task_id) if task_id else None)
                    if e not in (None, "", [])]
                if _ce_entry not in _ce_items:
                    _ce_items.append(_ce_entry)
                _fail_errors_json = json.dumps(_ce_items, ensure_ascii=False)
            except Exception as _ce_err:
                log.warning(f"Exec agent: seq={seq} completion mark record failed: {_ce_err}")
    if _dv_failed and isinstance(_failure_info_arg, dict):
        from src.domains.runtime.agents.failure_info import (
            merge_delivery_unverified_failure_info)
        _failure_info_arg = merge_delivery_unverified_failure_info(
            _failure_info_arg, _dv)
    elif _dv_pending:
        from src.domains.runtime.engine.delivery_verify import (
            pending_recheck_failure_info)
        _failure_info_arg = pending_recheck_failure_info(_dv)
    if _asb_reason:
        from src.kernel.account_security import block_failure_info
        _failure_info_arg = block_failure_info(_asb_reason, exit_code)
    if _post_error and new_status == "completed":
        from src.domains.runtime.engine.service import (
            _completion_post_error_failure_info, _merge_preserving_failure_info)
        _failure_info_arg = _merge_preserving_failure_info(
            _failure_info_arg, _completion_post_error_failure_info(_post_error))
    _event_status = "failed" if new_status in ("failed", "blocked") else new_status
    _category_kw = {}
    if _post_error and new_status == "completed":
        from src.domains.runtime.engine.finish_reason_terms import (
            FINISH_COMPLETED_WITH_ERRORS)
        _category_kw["failure_category"] = FINISH_COMPLETED_WITH_ERRORS
    if task_id:
        from src.domains.runtime.engine.service import update_task_status
        if _fail_errors_json is not None:
            update_task_status(task_id, new_status, exit_code=exit_code,
                               result_text=result_text, errors=_fail_errors_json,
                               **_category_kw)
            if new_status == "failed":
                try:
                    from src.domains.runtime.engine.service import (
                        _notify_terminal_failure, get_task)
                    _tk = get_task(task_id)
                    if _tk:
                        _notify_terminal_failure(task_id, _tk, result_text,
                                                 exit_code or 1, "", "failed")
                except Exception as _ne:
                    log.debug(f"[im-notify] terminal failure notify (direct) failed task={task_id}: {_ne}")
        else:
            update_task_status(task_id, new_status, exit_code=exit_code,
                               result_text=result_text, **_category_kw)
            if new_status == "failed":
                try:
                    from src.domains.runtime.engine.service import (
                        _notify_terminal_failure, get_task)
                    _tk = get_task(task_id)
                    if _tk:
                        _notify_terminal_failure(task_id, _tk, result_text,
                                                 exit_code or 1, "", "failed")
                except Exception as _ne:
                    log.debug(f"[im-notify] terminal failure notify (direct-exit) failed task={task_id}: {_ne}")
    else:
        _update_direct_task(seq, new_status, exit_code=exit_code,
                            result_text=result_text, errors=_fail_errors_json,
                            failure_category=_category_kw.get("failure_category"))
    _terminal_side_write(update_event_config, seq, inst_name, skill_name, started_at)
    _terminal_side_write(update_event_complete, seq, _event_status, exit_code=exit_code,
                         duration=duration, agent_logs=agent_logs, completed_at=completed_at,
                         result=result_text, task_id=task_id or "",
                         failure_info=_failure_info_arg)
    log.info(f"Exec agent: seq={seq} -> {new_status}, duration={duration}s, logs={len(agent_logs)}, result={result_text[:80]}\n")

    if new_status == "completed" and agent_type == "coding" and env_extra.get("GRAPE_LINKED_WORKTREES"):
        try:
            _submit_direct_linked_prs(env_extra, repo_key, issue_id, repo_gitcode_token,
                                      task_id=task_id or f"d_{seq}")
        except Exception as _le:
            log.warning(f"Exec agent: direct linked PR submit failed: {_le}")

    if new_status == "completed" and agent_type == "issue" and issue_id and not _post_error:
        try:
            from src.api.session_store import is_subtask_mode_enabled, set_issue_stage
            if is_subtask_mode_enabled(repo_key, issue_id):
                set_issue_stage(repo_key, issue_id, "pending_review", "issue")
                log.info(f"Multi-task mode: parent issue {issue_id} stage=done (subtasks will trigger independently)")
        except Exception as _e:
            log.warning(f"Multi-task mode stage=done check failed: {_e}")

    if (new_status == "completed" or _asb_reason) and result_text and issue_id and not evt.get("_pr_sub_pr_number"):
        _post_result_text = result_text
        if _asb_reason:
            _concl = ""
            try:
                from src.domains.runtime.event_store import parse_agent_output_json as _parse_asb_out
                _concl = ((_parse_asb_out(_asb_original_result or "") or {}).get("conclusion")
                          or "")
            except Exception:
                _concl = ""
            from src.kernel.account_security import block_post_text
            _post_result_text = block_post_text(
                _asb_reason, _concl or _asb_original_result or "")
        _issue_num = _issue_num_from(issue_id)
        if _issue_num and repo_gitcode_token:
            try:
                _post_result_to_issue(repository, _issue_num, _post_result_text, repo_gitcode_token, agent_type, repo_key,
                                      agent_result=True, task_id=task_id, seq=seq)
            except Exception as _pe:
                log.warning(f"Exec agent: post result to issue failed: {_pe}")
                if task_id:
                    try:
                        from src.kernel.session_manager import db, db_lock
                        with db_lock:
                            c = db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                            _row = c.fetchone()
                            _errs = []
                            if _row and _row[0]:
                                try:
                                    _errs = json.loads(_row[0])
                                    if not isinstance(_errs, list):
                                        _errs = [str(_errs)]
                                except (json.JSONDecodeError, TypeError):
                                    _errs = [str(_row[0])]
                            _has_rpf = any(isinstance(e, dict) and e.get("error_code") == "RESULT_POST_FAILED" for e in _errs)
                            if not _has_rpf:
                                _errs.append({"error_code": "RESULT_POST_FAILED", "message": "result posted but issue comment failed"})
                                _errs = _errs[:1] + _errs[1:][-4:] if len(_errs) > 5 else _errs
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs), task_id))
                                db.commit()
                    except Exception:
                        pass
    if new_status == "completed" and result_text and evt.get("_pr_sub_pr_number"):
        _pr_num = str(evt["_pr_sub_pr_number"])
        if _pr_num and repo_gitcode_token:
            _post_result_to_pr(repository, _pr_num, result_text, repo_gitcode_token, agent_type, repo_key,
                               agent_result=True, task_id=task_id, seq=seq)

    if new_status == "completed" and agent_type == "sre" and result_text:
        try:
            register_sre_deploy_url(repo_key, result_text)
        except Exception as _e:
            log.warning(f"SRE deploy_url extraction failed: {_e}")
        try:
            register_scene_deploy_url(repo_key, issue_id, result_text)
        except Exception as _e:
            log.warning(f"scene deploy_url register failed: {_e}")

    if new_status == "completed" and agent_type == "sre" and issue_id and not _post_error:
        try:
            from src.api.session_store import get_issue_stage, set_issue_stage
            _st = get_issue_stage(repo_key, issue_id)
            _cur_stage = (_st or {}).get("stage", "") if _st else ""
            if _cur_stage == "sre":
                set_issue_stage(repo_key, issue_id, "pending_review", "sre")
                log.info(f"SRE completed → pending_review (awaiting user review) issue={issue_id}")
        except Exception as _e:
            log.warning(f"SRE → pending_review failed: {_e}")

    _dv_stay_waiting = bool(_dv and _dv.get("waiting")
                            and _dv.get("handoff") != "pending-review")
    if (new_status == "completed" and issue_id and agent_type and not _post_error
            and not _dv_stay_waiting):
        try:
            from src.domains.runtime.issues_center import finalize_issue_to_pending_review
            _fin = finalize_issue_to_pending_review(repo_key, issue_id, agent_type, source="exec")
            if _fin not in ("noop:not_last_node", "noop:not_issue", "noop:terminal"):
                log.info(f"Exec agent: last-node finalize result={_fin} issue={issue_id}")
        except Exception as _e:
            log.warning(f"Exec agent: last-node finalize to pending_review failed: {_e}")

    _dv_waiting = bool(_dv and _dv.get("waiting"))
    if (new_status == "completed" and issue_id and agent_type and not _post_error
            and not _dv_waiting):
        try:
            from src.domains.runtime.engine.service import run_auto_advance_hook
            _adv = run_auto_advance_hook(task_id or "", repo_key, issue_id,
                                         agent_type, seq, result_text or "")
            if _adv.get("action") in ("a2a", "recheck", "pending_review"):
                log.info(f"Exec agent: auto-advance issue={issue_id} agent={agent_type} "
                         f"action={_adv.get('action')} next={_adv.get('next_role')} "
                         f"round={_adv.get('round')} seq={_adv.get('seq')}")
                _adv_seq = int(_adv.get("seq") or 0)
                if _adv.get("action") in ("a2a", "recheck") and _adv_seq > 0:
                    try:
                        from src.domains.mgmt import public as mgmt_public
                        mgmt_public.log_audit(
                            "issue_pipeline_advanced",
                            user_id="0", operator_id="0",
                            detail={"source": "exec", "task_id": task_id or "",
                                    "repo_key": repo_key, "issue_id": issue_id,
                                    "from": agent_type,
                                    "to": _adv.get("next_role") or "",
                                    "action": _adv.get("action") or "",
                                    "seq": _adv_seq},
                        )
                    except Exception as _ae:
                        log.warning(f"Exec agent: auto-advance audit failed issue={issue_id}: {_ae}")
        except Exception as _e:
            log.warning(f"Exec agent: auto-advance failed issue={issue_id}: {_e}")

    if new_status == "completed" and agent_type == "sre" and issue_id:
        try:
            from src.api.session_store import get_parent_issue, get_subtask_issues
            _parent = get_parent_issue(repo_key, issue_id)
            if _parent and repo_gitcode_token:
                _parent_num = _issue_num_from(_parent)
                _sub_num = _issue_num_from(issue_id)
                if _parent_num and _sub_num:
                    _post_subtask_completion_to_parent(repository, _sub_num, _parent_num, result_text, repo_gitcode_token, repo_key=repo_key)
                    _subs = get_subtask_issues(repo_key, _parent)
                    _all_done = all(s.get("stage") == "done" or s.get("issue_id") == issue_id for s in _subs)
                    if _all_done and len(_subs) > 0:
                        _post_all_subtasks_done(repository, _parent_num, _subs, repo_gitcode_token, repo_key=repo_key)
        except Exception as _e:
            log.warning(f"Subtask completion post failed: {_e}")

    if new_status == "completed" and result_text and issue_id:
        _issue_num = _issue_num_from(issue_id)
        if _issue_num:
            try:
                from src.kernel.repo_key import to_repo_key
                from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am
                from src.domains.runtime.engine.result_display import normalize_chat_result
                _rk = to_repo_key(repo_key)
                with _dl:
                    _c = _db.cursor()
                    _c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                               (_rk, _issue_num))
                    _row = _c.fetchone()
                if _row and _row[0]:
                    _display, _structured = normalize_chat_result(result_text)
                    _am(_row[0], "agent", f"[{agent_type.upper()} Agent] {_display[:3000]}",
                        structured_result=_structured)
                    log.info(f"Exec agent: synced result to task conversation {_row[0]} (issue #{_issue_num})")
            except Exception as _e:
                log.warning(f"Exec agent: sync to task conversation failed: {_e}")

    if new_status == "completed" and issue_id:
        _issue_num = _issue_num_from(issue_id)
        if _issue_num and repo_gitcode_token:
            _sync_issue_comments_to_conversation(repo_key, _issue_num, repo_gitcode_token, agent_type, repository)

import os, threading, traceback



def _mark_session_idle(repo_key: str) -> None:
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE devops_agent_session SET status='idle' "
                "WHERE repo_key=? AND status='active'",
                (repo_key,)
            )
            db.commit()
    except Exception:
        pass
