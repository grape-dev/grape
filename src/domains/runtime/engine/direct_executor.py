"""本机 direct 执行器——从 event_pipeline.py 迁移（Issue #699 Phase 3）。

负责本机引擎的 Agent 执行（stream_devops_agent → 结果回写 → 事件更新）。
Event 进程（event_pipeline.run_pipeline）不再直接调 start_direct_agent——
所有分派统一 enqueue_task 入队，由 Worker 进程的 local_claimer 认领后
经本模块的 start_direct_agent/_execute 在有界池内执行（见
docs/weekly-09/grape-unified-implementation-design.md §6）。

执行细节 helper（prompt 物化 / 结果回帖 / 会话同步等）仍留在
src.domains.runtime.pipeline.event_pipeline，本模块以函数级延迟 import
引用，避免 engine ↔ pipeline 模块级环（scripts/check-arch.py R5）。
"""

import json, os, threading

from concurrent.futures import ThreadPoolExecutor, Future

from datetime import datetime, timezone

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock

from src.kernel.token_service import is_auth_401_error

# Issue #4423：QA 交付环境装配的唯一实现在 repogit 交付段（与 _delivery_info /
# align_worktree_to_delivery 同处）。顶层符号导入（而非函数体内 import + 宽 except）：
# 缺符号在 import 期与 tests/test_import_symbol_integrity.py 门禁处直接变红，不再降级成
# 一条 WARNING；worker 路径（agent.py）import 的是同一函数对象，两路径口径不会再分叉。
from src.domains.runtime.engine.repogit import (
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    _build_qa_delivery_env,
    record_qa_delivery_env_build_failed,
)

def _terminal_side_write(fn, *args, **kwargs):
    """Run a terminal side-write; a DB write lock must not turn a finished task
    into a crash. update_task_status journals the terminal task/event write, so
    dropping this payload on a lock loses only logs/config, and the replay still
    converges the event. Non-lock errors keep the existing behavior.
    """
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
    """ISO started_at → 当前耗时毫秒；无法解析返回 None（Issue #6009 失败日志）。"""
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


# 有界并发池（替代无界 threading.Thread，见 engine-selection-design.md §9.3）
from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_max_concurrent

_DIRECT_POOL = ThreadPoolExecutor(
    max_workers=_resolve_max_concurrent(),
    thread_name_prefix="ag-direct",
)

# {event_seq: Future} — 供 sweeper 取消排队中的 direct 任务
_DIRECT_FUTURES: dict[int, Future] = {}

_DIRECT_FUTURES_LOCK = threading.Lock()

def start_direct_agent(fn, args, name=""):
    """提交一个本机 direct 执行任务到有界池（webhook / run_pipeline 共用）。"""
    future = _DIRECT_POOL.submit(fn, *args)
    # 从 args 中提取 seq（约定第一个参数是 repo_key，第二个是 seq）
    seq = args[1] if len(args) > 1 else 0
    if seq:
        with _DIRECT_FUTURES_LOCK:
            _DIRECT_FUTURES[seq] = future
    return future

def _execute_agent(repo_key: str, seq: int, agent_type: str,
                   backend: str, skill_name: str, evt: dict, runtime_id: int = 0,
                   task_id: str = ""):
    """后台执行 Agent：构建 prompt → stream_agent → 更新 event（result/status/agent_log）
    
    顶层 try/except 兜底：防止线程内未捕获异常导致事件永久卡在 running
    （如 runtime_instance_name / skill 加载 / stream_agent 启动前崩溃）。
    """
    from src.domains.runtime.pipeline.event_pipeline import (
        _cleanup_direct_workdir, _update_direct_task, _pr_num_for_evt,
    )
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError
    try:
        _execute_agent_inner(repo_key, seq, agent_type, backend, skill_name, evt, runtime_id, task_id)
    except WorkspaceBaselineError as e:
        # Issue #2514：工作区基线分叉/不可达 = 预置阶段的结构化拒绝，不是执行崩溃。
        # 事件/任务如实标 failed 并保留六要素错误文本，Agent 未启动。
        from datetime import datetime, timezone
        _msg = str(e)
        log.error(f"Exec agent: [Agent:{agent_type}|repo:{repo_key}] "
                  f"workspace baseline blocked before execution: {_msg}")
        # Issue #5981：锚点漂移兜底——无法对齐执行时 pulls head 时回帖双 sha（不产出 finding）。
        # direct 路径无执行链 token，传 "" 由 review_anchor 内部解析 bot 身份 token。
        from src.domains.runtime.engine.review_anchor import post_fallback_for_exception
        _pr_no = ""
        try:
            _pr_no = _pr_num_for_evt(evt)
        except Exception:
            _pr_no = ""
        post_fallback_for_exception(
            e, repo_key, pr_number=_pr_no, token="",
            agent_type=agent_type or "qa", log_prefix="Exec agent: ")
        # Issue #4522：事件终态先行；详写未确认落库时撤标记，由任务终态级联兜底。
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
        # Issue #4522：事件终态先行；详写未确认落库时撤标记，由任务终态级联兜底。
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
        # 清理 Future 记录
        with _DIRECT_FUTURES_LOCK:
            _DIRECT_FUTURES.pop(seq, None)
        # Issue-45 M2：direct 会话结束 → 会话级临时 token 即时失效
        try:
            from src.kernel.auth_sdk.auth_token import revoke_session_token
            revoke_session_token(task_id or f"d_{seq}")
        except Exception as e:
            log.warning(f"Exec agent: revoke session token failed: {e}")
        # 任务级工位清理（direct 端）：轻文件 + worktree 终态清理（Issue #2514 存档后必清）
        try:
            _cleanup_direct_workdir(
                repo_key, agent_type,
                evt.get("issue_id", "") or (evt.get("payload") or {}).get("issue_number", "") or "",
                task_id=task_id,
                pr_number=_pr_num_for_evt(evt),
            )
        except Exception:
            pass
        # Issue #2225：direct 会话结束清理自身暂存目录（回退 mktemp 目录也一并回收）。
        try:
            from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir_by_key
            cleanup_session_tmpdir_by_key(task_id or f"d_{seq}")
        except Exception as e:
            log.warning(f"Exec agent: session tmpdir cleanup failed: {e}")


def _materialize_workdir_and_skill_gate(*, ws: str, repo_key: str, agent_type: str,
                                        skill_name: str, evt: dict, issue_id: str,
                                        prompt: str, engine_name: str, seq: int,
                                        task_id: str, agent_logs: list | None = None) -> tuple:
    """Issue #3482（A）+ Issue #887：工位物化 + 技能一致性硬校验（**建树之后**调用）。

    时序是本次缺陷的第一根因：物化会把 `.skills` / `.project-info` / `.knowledge`
    写进工位目录，若先于 `ensure_issue_worktree` 执行，目标目录就变成「已存在且无
    `.git`」→ `git worktree add` 报 `fatal: '<path>' already exists`。worker 侧被写死为
    「必须先建 worktree 再落地技能」（agent.py `_execute_task`，#711 方案 A），direct 端
    此前顺序相反，本函数把整段物化（含 `_skill_consistency` 校验，它依赖物化结果）
    整体下移到建树之后——不能只移一半。

    Issue #3482 复审（Required，读侧随写侧下移）：#564 物化降级标注与 #887 技能
    来源标注的读取块原在 `_execute_agent_inner` 里、于本函数**之前**执行——
    `evt["_skill_materialize"]` / `evt[SKILL_CONSISTENCY_KEY]` 由物化写入，读侧
    先于写侧执行恒得空值，direct 会话事件 agent_logs 里两行标注静默丢失（worker
    端 agent.py 是物化后上报，两端口径分叉）。因此读侧也搬进本函数、紧跟物化
    之后执行，`agent_logs` 由调用方传入原地追加。

    Returns:
        (prompt, ok)：ok=False 表示技能一致性拒绝执行（任务/事件已置 failed，调用方直接返回）。
    """
    from src.domains.runtime.pipeline.event_pipeline import (
        _materialize_direct_workdir, _fail_event,
    )
    # 直接模式（direct）：组件4 统一物化 project-info / skill / knowledge 到 ws 内
    # （替代旧的「占位符替换为服务端绝对路径：仓库级 project-info 原件 / 全局 SKILLS_DIR」），
    # 使 direct 端与 worker 端 cwd 布局一致，后续 bwrap 锁只需挂 ws。
    prompt = _materialize_direct_workdir(
        ws, repo_key, agent_type, skill_name, evt, issue_id, prompt,
        engine_name=engine_name,
    )
    # 读侧随写侧下移（见 docstring）：物化刚写完 evt 标注，此处读取才有值。
    # Issue #564：技能物化降级标注落入事件 agent_logs（不静默空注入）
    if agent_logs is not None:
        try:
            _sk_mat = evt.get("_skill_materialize") or {}
            if _sk_mat.get("status") in ("fallback", "degraded"):
                agent_logs.append({
                    "time": datetime.utcnow().isoformat(),
                    "type": "skill_materialize",
                    "msg": f"skill materialize {_sk_mat.get('status')}: {_sk_mat.get('detail')}",
                })
        except Exception:
            pass
        # Issue #887：技能来源标注（绑定值 vs 实际值）落入事件 agent_logs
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
                    "time": datetime.utcnow().isoformat(),
                    "type": "skill_source",
                    "msg": ((_sk_line.get("data") or {}).get("text") or ""),
                })
        except Exception:
            pass
    # Issue #887：direct 端执行前一致性硬校验——绑定 skill 未物化而工位本地缓存
    # 存在其它技能时拒绝执行（fail-fast，显式报错，不静默跑错流程）。
    # 契约键缺失（物化异常降级）→ 显式告警后放行，不静默当作通过。
    try:
        from src.domains.runtime.engine.skill_materialize import (SKILL_CONSISTENCY_KEY as _SCK,
                                                    skill_mismatch_error as _sme)
    except Exception:  # noqa: BLE001 - 门禁依赖缺失不得中断执行链
        _SCK = "_skill_consistency"
        def _sme(sv):
            return ("[skill_mismatch] "
                    + str((sv or {}).get("reason") or "skill consistency check failed"))
    _sv_887 = evt.get(_SCK) or {}
    if not _sv_887:
        log.warning(f"Exec agent: seq={seq} skill consistency verdict missing "
                    f"(materialize degraded); degraded pass")
    if _sv_887.get("ok") is False:
        _sv_err = _sme(_sv_887)
        log.error(f"Exec agent: [Agent:{agent_type}|repo:{repo_key}] "
                  f"skill consistency refused: {_sv_err}")
        # Issue #6695：注册源在、本轮工位没落地 —— 属派发途中的错误，按瞬时通道
        # 回队交另一次派发（换引擎/worker，会重新下发取包通道并重新物化）；
        # 重试预算耗尽或绑定非法（无原因码）才落判死，保持 #887 拒执行终态。
        try:
            from src.domains.runtime.engine.skill_materialize import (
                SKILL_REPULL_CAUSE as _REPULL_CAUSE)
        except Exception:
            # 原因码模块不可导入 → 不带码，落既有拒执行终态；不猜字面量（#887 fail-closed）。
            _REPULL_CAUSE = ""
        if (task_id and _REPULL_CAUSE
                and str(_sv_887.get("cause") or "") == _REPULL_CAUSE):
            try:
                from src.domains.runtime.engine.transient_retry import retry_transient_task
                if retry_transient_task(task_id, 1, _sv_err):
                    log.warning(f"Exec agent: seq={seq} skill materialize retryable "
                                f"({_REPULL_CAUSE}); task requeued for another "
                                f"engine/worker dispatch")
                    return prompt, False
            except Exception as _re:
                log.warning(f"Exec agent: seq={seq} skill re-pull retry dispatch "
                            f"failed: {_re}")
        if task_id:
            try:
                from src.kernel.session_manager import db as _sdb, db_lock as _sdl
                with _sdl:
                    _sc = _sdb.cursor()
                    _sc.execute(
                        "UPDATE agent_tasks SET status='failed', exit_code=1, "
                        "result_text=?, errors=?, completed_at=? WHERE id=? "
                        "AND status IN ('running','queued','dispatched')",
                        (_sv_err, _sv_err,
                         datetime.utcnow().isoformat(), task_id))
                    _sdb.commit()
            except Exception as _se:
                log.warning(f"Exec agent: mark task failed failed: {_se}")
        _fail_event(seq, _sv_err, diag={
            "code": "skill_mismatch",
            "skill": _sv_887.get("bound") or skill_name or "",
            "actual": _sv_887.get("actual") or "",
            "agent_type": agent_type, "repo_key": repo_key,
            "reason": (_sv_887.get("reason") or "")[:300],
            "source": _sv_887.get("source") or "",
            # Issue #6862：失败类别与期望目录随结构化诊断落地，事件详情可直接定位现场。
            "category": _sv_887.get("category") or "",
            "expected_dir": _sv_887.get("expected_dir") or "",
            "local_cache": _sv_887.get("local_cache") or [],
            "missing_files": [f"{_sv_887.get('bound') or skill_name or ''}/SKILL.md（绑定技能未物化）"]
                            if (_sv_887.get("bound") or skill_name) else [],
            "recoverable": True})
        return prompt, False
    # Issue #3818：prompt 打点只输出元信息（长度 + 载荷 hash 前缀 + 技能）。
    # 原实现把 prompt 前 2000 字符原文（含 autopilot 指令里的 OBS 预签名 query、root 口令）
    # 写进 INFO/Loki，任何有日志读权限的人都能重放凭据。
    from src.domains.runtime.engine.payload_guard import metadata_for_log as _payload_meta
    log.info(f"Exec agent: prompt built, {_payload_meta(prompt, skill=skill_name or agent_type)}")
    # 回写 prompt 到 agent_tasks（direct 模式创建时 prompt 为空，此处补写）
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
    """Issue #3818：autopilot 执行被拒/降级 failed → 记一次同载荷失败（熔断输入）。

    仅 autopilot 合成 seq 参与（issue/coding 的正常事件任务不应按载荷计数）。
    熔断键优先用 prompt 里的「任务指令」原文重算 hash，与调度侧同键；抽不到回落
    prompt hash（两侧命不中时只损失这一条熔断输入，调度侧载荷审查仍然独立生效）。
    """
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
    except Exception as _e:  # noqa: BLE001 - 台账故障不得影响执行收尾
        log.warning(f"Exec agent: record payload rejection skipped: {_e}")


def _archive_log_message(data) -> str:
    """执行事件 → agent_logs 归档文案（Issue #3819）。

    tool_finish 改 dict 契约（text/tool/tool_call_id）后，归档侧取 text 保持
    「tool_finish: Tool X failed」文案可 grep，避免详情页「处理记录」显示 dict repr；
    非 dict / 无 text 的事件沿用 str(data)。
    """
    if isinstance(data, dict) and data.get("text"):
        return str(data.get("text"))
    return str(data)


def _apply_account_security_blocked(result_text, errors, stderr, seq):
    """direct 收尾的账号安全拦截判定 → (reason, 新 result_text)；未命中返回 (None, 原文本)。

    Issue #6026：与 worker ``service.complete_task`` 同口径——结构化 errors 优先，
    自由文本只认「评论/回帖发布被账号安全策略拦截」强句式（避免讨论该主题的成功任务
    被误置 blocked）。抽成独立函数以便双路径行为可测，且文案构造走 kernel 共享 helper。
    """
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
    reason.setdefault("at", datetime.utcnow().isoformat())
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
    """解析失败分类（error_class）并按需生成分类失败摘要。

    Issue #5068：error_class 透传与摘要生成解耦——即使 result_text 已非空
    （例如执行流自带错误文案），仍需把 transient_retry 记录里的 error_class
    交给 failure_info，避免 direct 路径落成 retryable=false/需人工介入而
    worker 路径判定为可重试。摘要生成仍只在 result_text 为空时进行。

    Issue #6009：摘要生成时附带公共池模型失败分类（额度/上游超时/流式网络
    中断）与失败日志，使 direct 路径与 worker/fail_task 的用户提示同口径。
    """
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
    """把已落库诊断、信号归因条目与重派判定合并成 errors JSON（去重、同一截断口径）。

    归因/判定是结构化 dict，`str()` 去重会失真，只对已转成文本的 ``done_errors``
    截断去重；条数超上限时保留首条与最近几条，避免把最新归因挤出。
    """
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
    # 截断策略：首条（最早归因）+ 最近 (TASK_ERROR_SLOTS - 1) 条（最新演化），
    # 与 transient_retry.TASK_ERROR_SLOTS 对齐，避免不同截断口径导致槽位不一致。
    from src.domains.runtime.engine.transient_retry import TASK_ERROR_SLOTS
    if len(merged) > TASK_ERROR_SLOTS:
        merged = merged[:1] + merged[-(TASK_ERROR_SLOTS - 1):]
    return json.dumps(merged, ensure_ascii=False)


def _execute_agent_inner(repo_key: str, seq: int, agent_type: str,
                         backend: str, skill_name: str, evt: dict, runtime_id: int = 0,
                         task_id: str = ""):
    """_execute_agent 的实际逻辑（被顶层 try/except 包裹）。"""
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        ensure_policy_manager()
    except Exception as _pe:
        log.error("direct executor policy init failed (fail-closed): %s", type(_pe).__name__)
        raise

    # 迁移注记（Phase 3）：本函数自 event_pipeline 原样迁出，执行链依赖的
    # pipeline 侧 helper 在此函数级延迟 import（模块级会成环）。
    from src.domains.runtime.pipeline.event_pipeline import (
        _fail_event, _inject_bot_agent_env, _inject_issue_pr_env, _inject_linked_repo_tokens,
        _inject_scene_env, _inject_task_python_env, _issue_num_from, _post_all_subtasks_done,
        _post_result_to_issue, _post_result_to_pr, _post_subtask_completion_to_parent,
        _read_scene_linked_repos, _redispatch_vod_after_recommend, _submit_direct_linked_prs,
        _sync_issue_comments_to_conversation, _update_direct_task, get_agent_display_name,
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

    # 引擎实例名（`{type}-{device}`，与 UI 同源）；查不到回退类型名
    inst_name = runtime_instance_name(runtime_id) or backend or ""

    # direct 执行开始 → 更新 task status 为 running（direct 路径无 worker task_start 调用）
    if task_id:
        try:
            from src.domains.runtime.engine.service import update_task_status
            update_task_status(task_id, "running")
            log.info(f"direct exec: task {task_id} status -> running")
            # Write back actual runtime_id for plugin broadcast self-run tasks
            # (task created with runtime_id=0 for broadcast, but executed locally)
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

    # Issue #3441 说明：direct 路径不做 workdir-Issue 一致性启动校验。
    # 此处 ws 即由本任务 issue_id 经 get_agent_workdir（与校验器同源）派生，
    # 「校验 ws 与 issue_id 一致」恒真（失败分支不可达）；
    # 真正存在错配风险的入口是 worker 派发（cwd 来自外部 DB 派发记录），
    # 已由 dependency_check 第 6 项 fail-fast 硬拦截统一把关。
    # 此前此处的自校验块已按 QA 审查意见移除（不可达防御 + 无测试覆盖）。

    # 读取上次的 oc_session_id（用于延续对话上下文）——Issue 级执行会话优先，回退 repo 级
    # 注意：有关联 Issue 时只用该 Issue 自己的会话（每 Issue 独立 session，见 vod-agent-hang-rootcause-fix.md 方案 A）；
    #       repo 级 session 仅用于无关联 Issue（push/#0）。
    repo_name = repo_key
    oc_session_id = ""
    issue_session_id = ""
    _has_issue = bool(_issue_num_from(issue_id))
    try:
        if _has_issue:
            from src.api.session_store import get_or_create_issue_session, guard_issue_session_pointer
            # Issue #3375：会话按 PR 维度隔离（同 Issue 多 PR 不共享 oc_session_id）
            _isess = get_or_create_issue_session(repo_key, agent_type, issue_id, _pr_num)
            issue_session_id = _isess.get("id") or ""
            # session 引擎守卫：backend 即本次引擎名，跨引擎指针弃用（防 hermes resume
            # opencode 会话号静默挂死）；引擎未知 → 放行。
            oc_session_id = guard_issue_session_pointer(_isess, backend or "")
        # 无关联 Issue 任务不执行（push 忽略），不再回退读 repo 级 runtime_session_id。
    except Exception:
        pass

    log.info(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] type={agent_type}, backend={inst_name}, skill={skill_name}, oc_session={oc_session_id[:20] if oc_session_id else 'none'}")

    # 获取 bot token（按 provider 分流：GitHub 仓库用 get_github_token，其他用 get_repo_token_with_refresh）
    repo_gitcode_token = ""
    try:
        if repo_key.startswith("github:"):
            from src.domains.mgmt.public import get_github_token  # 跨域走 owner public
            repo_gitcode_token = get_github_token(repo_key=repo_key) or ""
        else:
            from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
            repo_gitcode_token = get_repo_token_with_refresh(repo_key=repo_key) or ""
    except Exception as e:
        log.warning(f"Exec agent: get bot token failed: {e}")
    # provider 从 repo_key 前缀取（原实现二分 github/其余=gitcode，gitee 仓日志会打成 gitcode）
    _prov_log = repo_key.split(":", 1)[0] if ":" in repo_key else ""
    log.info(f"Exec agent: bot_token={'set' if repo_gitcode_token else 'none'} (provider={_prov_log or 'none'})")

    # R20.25.4: 获取 user_token 用于脱敏（路径 B 仓库的 host 用户 token，agent 可能复述）
    _user_token_for_redact = ""
    try:
        from src.domains.mgmt.public import get_host_user_id
        _host_uid = get_host_user_id(repo_key)
        if str(_host_uid or "") not in ("", "0"):
            from src.domains.mgmt.public import get_grape_account_by_id
            _host_acc = get_grape_account_by_id(_host_uid)
            if _host_acc and _host_acc.get("username"):
                # D37/S57：provider 由 repo_key 前缀派生（gitee 不再折叠为 gitcode），
                # K1 分叉包装器已退役（D3），统一走 get_user_token_for_repo
                from src.api.deps import get_user_token_for_repo
                _user_token_for_redact = get_user_token_for_repo(repo_key, _host_acc["username"], str(_host_uid)) or ""
    except Exception:
        pass

    # Agent 显示名（注入 AGENT_NAME 环境变量，skill 中 [$AGENT_NAME] 使用）
    agent_name = get_agent_display_name(agent_type)

    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        # 智能推荐等入队时已构建 prompt 的任务（local_claimer 认领的广播任务）：
        # 优先复用任务行已落库的 prompt，禁止重建——重建会用 skill_name→agent_type
        # fallback 拼出技能 prompt（{{SKILL_DIR}}），把推荐器 prompt 替换掉，
        # 导致 agent 按技能剧本跑而非输出 scene_id JSON，且后置「智能推荐器」
        # prompt 识别条件永远失配（scene_id 落库/VOD 重派全断，2026-10-21 实锤）。
        # 与 worker 执行路径对齐（worker 直接用任务行 prompt）。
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
            # Issue #5999：soul-only 任务不把 agent_type 当技能名，也不产出 Skill 段。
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
    started_at = datetime.utcnow().isoformat()
    log.info(f"Exec agent: [Agent:{agent_type}|repo:{repo_name}] spawning {inst_name}")

    exit_code = -1
    final_text = ""
    new_oc_session_id = ""
    _exec_done_errors = []  # R20.8a.1: done 事件 errors 用于 401 标记
    # Issue #5281: done 事件的 turn/stream 级 error 帧（一手失败证据），收口归因用
    _exec_done_error_frames = []
    _exec_term_attr = None
    _exec_done_stderr = ""
    tool_uses = []
    agent_logs = []
    # （Issue #3482 复审 Required）#564/#887 的 agent_logs 标注读取块已随写侧整体
    # 下移到 `_materialize_workdir_and_skill_gate`（物化之后）执行——此处（物化前）
    # 读取恒为空，属顺序缺陷的第二半。
    # Issue #1660：REPO_OWNER/REPO_NAME 一律由 REPO_FULL_NAME（repository）派生，缺失回退 repo_key；
    # **禁止**用 exec_account（触发人账号/带前缀全名）充当 REPO_OWNER——否则触发人≠仓库 owner 时
    # 会注入 REPO_OWNER=<触发人>、REPO_NAME=""（反馈 2874）。Issue #94 的前缀剥离由派生入口统一处理。
    from src.kernel.repo_key import derive_repo_identity as _derive_env
    _full_name_env, _repo_owner_env, _repo_name_env = _derive_env(repository, repo_key)
    from src.kernel.prompt_builder import resolve_task_server_env
    env_extra = {
        "REPO_FULL_NAME": _full_name_env or repository,
        "REPO_OWNER": _repo_owner_env,
        "REPO_NAME": _repo_name_env,
        # Issue #1668：统一 actor 解析（a2a_event 回退 payload.account/Issue creator），
        # 禁止用 exec_account（仓库全名）冒充个人账号。
        "ACCOUNT": resolve_actor_account(evt, repo_key),
        # Issue #1858：direct 执行同样注入三面基址（与 enqueue/重派/worker 同源）。
        **resolve_task_server_env(runtime_id),
    }
    # Issue #4363（承接 #1660）：仓库身份只认 derive_repo_identity 同源派生结果，
    # **不得**再用 exec_account（触发人账号或带前缀全名）二次 split 覆盖——exec_account
    # 是个人登录名（无 `/`）时 split 得 owner=<触发人>、name=""，正是「REPO_OWNER 有值、
    # REPO_NAME 为空」的派发侧根因。Issue #94 的前缀剥离已由 derive 的 from_repo_key 统一处理。
    # Issue #4087：任务终态带 repo_identity_source（invoked/fallback）让「回退过一次」可见。
    from src.kernel.repo_key import repo_identity_source as _identity_source_env
    env_extra["REPO_IDENTITY_SOURCE"] = _identity_source_env(repository, repo_key)
    # base 侧 #3482-rebase 移植：env 供 agent 复述/脱敏定位（与 worker 口径一致）
    env_extra["REPO_KEY"] = repo_key or repository

    # 注入场景环境变量（scene_id / work_branch / custom_fields；direct 模式同样注入，保持与 worker 模式一致）
    # Issue #427：PR 订阅 direct 派发（evt 带 _pr_sub_scene_id）同样按订阅场景注入
    # Issue #5984：目标场景（TARGET_SCENE_ID/TARGET_SCENE）随 evt 字段注入，与入队路径同口径。
    _inject_scene_env(env_extra, repo_key, issue_id, agent_type,
                      scene_id_override=evt.get("_pr_sub_scene_id", ""),
                      target_scene_id=str(evt.get("_pr_target_scene_id", "") or ""),
                      target_scene_name=str(evt.get("_pr_target_scene_name", "") or ""))
    # Issue #5984 断言：evt 来自 PR 订阅且已解析目标场景时，环境必须实际带上该变量，
    # 防止 direct/worker 口径再次分叉（缺失即告警并留痕，不静默继续）。
    if evt.get("_pr_target_scene_id") and not env_extra.get("TARGET_SCENE_ID"):
        log.warning(f"Exec agent: TARGET_SCENE_ID missing for resolved PR subscription "
                    f"task={task_id or '-'} seq={seq}")
    # Issue #242: 注入关联仓库列表（coding agent 读取后初始化多仓库 worktree）
    # Issue #6101：场景目标实现仓与宿主仓分离时并入 linked_repos 并注入目标仓 env。
    try:
        _linked_repos = _read_scene_linked_repos(repo_key, issue_id)
        # Issue #6101：resolve→augment→inject 收敛到单一 helper（与 webhook /
        # event_pipeline 同源），失败打 GRAPE_TARGET_REPO_DEGRADED 降级标记。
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
            # Issue #466: 关联仓 token 随 env 分发（worker 端本地无库，纯本地解析必为空）
            _inject_linked_repo_tokens(env_extra, env_extra["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    # Issue #573：BOT_USERNAME/AGENT_NAME 注入全部 devops agent（原仅 coding 注 BOT_USERNAME）；
    # direct 路径 agent_name 参数仍同步传 stream_devops_agent（幂等同值）。
    # Issue #3348：BOT_USERNAME 注入前平台校验，来源写入事件 agent_logs。
    _inject_bot_agent_env(env_extra, repo_key, agent_type, agent_logs=agent_logs)
    # 事件级扩展环境变量（如 onboarding 的 ONBOARDING_RESULT / ONBOARDING_TARGET）
    _ext = evt.get("_env_extra") or {}
    if isinstance(_ext, dict):
        env_extra.update(_ext)
    # Issue #4429：a2a payload 的 workspace_strict 透传（请求 > 进程 env > 默认 1）。
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload
        _ws_strict = workspace_strict_from_payload(evt)
        if _ws_strict is not None:
            env_extra["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"Exec agent: workspace_strict resolve failed: {_ws_e}")
    _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
    _inject_task_python_env(env_extra, agent_type)

    # git worktree（coding/qa/sre，direct 模式；见 multi-issue-isolation-design.md §3.4.1）
    # P2（vcs-env-token-boundary-audit）：不再把 GIT_ASKPASS 路径注入 agent env——
    # agent 侧 git 操作统一走 `grape git`（服务端 git-credential 会话凭据），不依赖 askpass env。
    _is_inspector = False
    _wt = ""
    _wt_wanted = False
    _wt_err = ""
    _gnum = 0
    _delivery_info: dict = {}
    # Issue #2514：direct 入口与 worker 同语义——复用闸门依赖 task_id 存档证据，
    # 基线分叉/不可达必须显式上抛（顶层兜底把 event/task 标 failed），不静默复用错基线。
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError as _WsBaselineError
    try:
        from src.domains.runtime.engine import repogit
        _gnum = repogit.issue_num_from(issue_id)
        # Issue #3752：建树门禁只按「git agent + Issue 号」，去掉 `issue_session_id` 依赖。
        # 旧门禁在会话 id 缺失的派发上直接跳过建树 → 目标仓永远没有 feat/issue-<N>
        # worktree；与 worker 侧同源（两入口口径必须一致）。
        _wt_wanted = bool(repogit.is_git_agent(agent_type) and _gnum)
        if _wt_wanted:
            _wb = env_extra.get("GRAPE_WORK_BRANCH", "")
            _is_inspector = repogit.is_inspector_agent(agent_type)
            # Issue #6038：PR 触发的 coding 优化任务同样注入被审 PR head，物化侧据此
            # 把 worktree 同步到 head.sha（不再停留在仅含基线的 PR 维度分支）。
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
                event_seq=seq)
            if _is_inspector and _wt:
                # Issue #1954 / #4423：direct 与 worker 共用 repogit 交付段的唯一装配实现
                # （GRAPE_CASE_DIR / 交付 ref / 交付 sha / 产出方工作区 四键同源同口径）。
                try:
                    env_extra.update(_build_qa_delivery_env(
                        env_extra, repo_key, _gnum, _wt,
                        token=repo_gitcode_token, delivery_info=_delivery_info,
                        task_id=task_id))
                except Exception as e:
                    # 装配失败 = 交付环境缺失（编译期/契约缺陷），定级 ERROR + 结构化指标，
                    # 不再只留一条 WARNING 在日志里长期漂移。
                    log.error(f"Exec agent: build QA delivery env failed: {e} "
                              f"(metric={QA_DELIVERY_ENV_BUILD_FAILED_METRIC}, "
                              f"task={task_id or '-'}, issue=#{_gnum}, agent={agent_type})")
                    record_qa_delivery_env_build_failed(agent_type)
                # Issue #5981：执行时锚点漂移已刷新工作区 → 同步 env 锚点到 live head。
                from src.domains.runtime.engine.review_anchor import sync_env_anchor_logged
                sync_env_anchor_logged(
                    env_extra, _delivery_info,
                    log_prefix=f"Exec agent: task={task_id or '-'} issue=#{_gnum} ")
    except _WsBaselineError:
        raise
    except Exception as e:
        _wt_err = str(e)
        log.warning(f"Exec agent: git worktree ensure failed: {e}")

    # Issue #3482（C）：关闭 fail-open——需要 git 工作区却没建起来，是一条错误，
    # 不是「只读会话」。任务置 failed 并在 completed_reason（result_text/errors）写明
    # workspace 不可用及原因，杜绝「工作区没建起来 → 标只读 → 任务 completed 缺交付物」。
    if _wt_wanted and not _wt:
        # Issue #4353/#5006：真冲突 → WORKSPACE_WORKTREE_CONFLICT；repo_base 网络/
        # 超时失败 → GIT_FETCH_TIMEOUT/GIT_FETCH_NETWORK，二者必须可区分。
        # 未抛异常而是返回 None 时，从失败现场补出 git 原文，避免错误面只剩泛化文案
        # （Issue #5056 复审：与 worktree_failure_error() 同口径，不得只剩泛化占位文案）。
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

    # Issue #6158：建树成功后写入任务提交绑定（与 worker 侧同口径）。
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

    # Issue #5939：git 任务启动自检——git 身份为空/缺键时阻断（fail-closed）。
    # 放在建树成功之后：工作区不可用仍按 workspace_unavailable 语义失败，不被身份检查抢先。
    # 不以 "BOT_USERNAME in env" 作前置：env 缺键也必须检查并阻断，不得 fail-open。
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

    # Issue #3752：建树成功后会话 cwd 收敛到该 worktree（物化/启动/GRAPE_GIT_DIR 同源）；
    # 随后做 CWD ↔ 目标仓归属守卫，不一致时 fail-closed（不在 foreign repo 上跑 git）。
    if _wt and os.path.abspath(_wt) != os.path.abspath(ws):
        log.warning(f"Exec agent: rebind session cwd to issue worktree "
                    f"{ws} -> {_wt} (repo={repo_key or '-'})")
        ws = _wt
    # Issue #5161 QA R2：与 worker 同源，在 claim/执行侧修复活工位缺失的 AGENTS.md
    # （远端工位不共享调度宿主目录；bare 基线按 HEAD 对象库读取）。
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
    # Issue #5241：把 worktree 落盘的 PR head 元数据补进任务 env（payload 未带 head
    # sha、仅 A2A 给 pr_number 时由建树层从 pulls get 解析），供 Agent Step 0 校验
    # 本地 HEAD；不覆盖派发侧已注入的权威值。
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
    # Issue #2136：任务开始事件写入工作区身份（HEAD + submodule 状态），供隔离/过滤
    # 类实验事后核验执行端实际看到的版本，杜绝陈旧快照不可审计。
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

    # Issue #5044：任务进入执行态 → 在工作区写租约（含 .skills 物化期）。巡检/僵尸
    # 回收读取租约，执行期一律跳过；任务终态清理时释放。
    if _wt:
        try:
            repogit.begin_workspace_lease(_wt, task_id=task_id, owner=agent_type)
        except Exception as _lease_e:
            log.warning(f"Exec agent: workspace lease write failed {_wt}: {_lease_e}")
    # Issue #4996：目标实现仓库建树/可写性在技能物化前探测；失败走任务失败，
    # 降级交付方式是 Issue 评论内联补丁。
    # 目标仓为空时关联仓去重仍会读取本变量，故先绑定为空列表（Issue #6692）。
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

    # Issue #3482（A）：物化整体下移到建树之后——`.skills` / `.project-info` /
    # `.knowledge` 与 `_skill_consistency` 校验一并搬（不能只移一半），否则目标目录
    # 先被物化占住 → worktree add 报 already exists。
    # agent_logs 随调用传入：#564/#887 标注在物化之后写入（读侧随写侧，复审 Required）。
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
        _mat_ok = True  # 物化异常降级放行（Issue #564：不静默空注入，已由 _materialize 记日志）
    if not _mat_ok:
        return

    # Issue #1954：direct QA 前置 sha 门禁独立执行，建树/上下文注入异常不得跳过阻断。
    if _is_inspector and _wt:
        try:
            from src.domains.runtime.engine.worktree_guard import check_delivery_alignment
            # #4842：只对「已对齐」的 sha 做严格门禁；只读降级时 delivery_info 仍带
            # 期望 sha 但 aligned=False，不能拿它把降级任务误判为 baseline_mismatch。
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
                                (_msg, _msg, datetime.utcnow().isoformat(), task_id))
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

    # Issue #2041：worktree 重置保全告知（direct 入口与 worker _execute_task 同口径）——
    # 上一轮发生过「归档后重置」时，把机器可读记录注入 env_extra + prompt 提示块，
    # 禁止基于「实现已在本地」的过时自述推进。无记录 → 零改动。
    try:
        from src.domains.runtime.engine.worktree_guard import inject_reset_context
        _task_view = {"repo_key": repo_key, "agent_type": agent_type, "issue_id": issue_id}
        prompt, _reset_notified = inject_reset_context(_task_view, env_extra, prompt)
        if _reset_notified:
            log.warning(f"Exec agent: worktree was reset before this run "
                        f"(issue={issue_id} agent={agent_type}), reset context injected")
    except Exception as _rge:
        log.warning(f"Exec agent: worktree reset context inject failed: {_rge}")
    # Issue #2245（M2）：git 写权限自检——只读会话注入标记与降级提示，避免编码中途失败
    # Issue #4353：日志口径统一走 repogit.describe_git_write_mode——refuse degrade
    # （真冲突，error_code=WORKSPACE_WORKTREE_CONFLICT）与 read-only mode marked
    # 互斥，冲突/缺失路径不再出现 read-only 措辞（杜绝「拒绝降级又标只读继续跑」）。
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

    # Issue #5176：Maven 本地仓库/wrapper home 落会话工作区（可写、跨命令复用），
    # 并从种子缓存预热常用依赖（如 h2）；非 Maven 项目零副作用。
    # Issue #6568：JDK 候选清单一并注入（GRAPE_JAVA_HOME_CANDIDATES / GRAPE_JDK17_HOME），
    # 显式 JAVA_HOME 不被覆盖；无 17 候选时提示会话自行提供。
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
    # Issue #7358：direct 路径同样按架构分目录并清理异架构存量浏览器缓存。
    try:
        from src.domains.runtime.engine.workspace_cache_env import (
            maybe_inject_native_cache_env_logged,
        )
        maybe_inject_native_cache_env_logged(env_extra, ws, log, f"Exec agent: seq={seq}")
    except Exception as _nc_e:
        log.warning(f"Exec agent: seq={seq} native cache env inject failed: {_nc_e}")
    # Issue #5176：工作区/gitdir/Maven 缓存不可写 → 前置显式失败 + 降级指引（fail-closed）。
    try:
        from src.domains.runtime.engine.dependency_check import (
            DependencyError as _WsDepError, validate_workspace_execution_env,
        )
        validate_workspace_execution_env(
            {"id": task_id, "agent_type": agent_type, "issue_id": issue_id,
             "worktree_dir": ws}, env_extra,
            cwd=str(ws or ""))
    except _WsDepError as _wsde:
        _ws_msg = (f"[workspace_unavailable] Issue #{_gnum or '?'} {agent_type} "
                   f"工作区前置检查失败：{_wsde}")
        log.error(f"Exec agent: {_ws_msg}")
        if task_id:
            try:
                from src.domains.runtime.engine.service import fail_task as _fail_ws
                _fail_ws(task_id, _ws_msg, exit_code=1)
            except Exception as _fwe:
                log.warning(f"Exec agent: fail_task for workspace preflight failed: {_fwe}")
        _fail_event(seq, _ws_msg, diag={
            "code": "workspace_unavailable", "agent_type": agent_type,
            "repo_key": repo_key, "issue_number": str(_gnum),
            "reason": str(_wsde)[:300]})
        return
    except Exception as _wsde_e:
        log.warning(f"Exec agent: workspace preflight check skipped: {_wsde_e}")

    # Issue #4507：远程 runtime 的 direct 派发同样校验业务 API 基址——缺失时引擎内
    # `grape` CLI 静默回落 localhost:8000 → 显式失败。本机 runtime（id=0）由服务端
    # 本机业务基址兜底，不在此阻断；仅对确认远程（runtime_id 非 0）缺失 fail-closed。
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
                        _fail_svc(task_id, _svc_msg, exit_code=1)
                    except Exception as _fse:
                        log.warning(f"Exec agent: fail_task for server url missing failed: {_fse}")
                _fail_event(seq, _svc_msg, diag={
                    "code": _svc_code, "agent_type": agent_type,
                    "repo_key": repo_key, "issue_number": str(issue_id)})
                return
        except Exception as _sbe:
            log.warning(f"Exec agent: server base env guard skipped: {_sbe}")

    # Issue #242: 关联仓库 worktree 初始化（direct 模式 coding/sre agent 多仓库并行操作）
    # Issue #242/#4996: 关联仓库 worktree 初始化（direct 模式 coding/sre agent 多仓库并行操作）
    # 与 worker 端 _execute_task 中的逻辑等价：遍历 GRAPE_LINKED_REPOS → ensure_linked_repo_worktrees
    # → 注入 GRAPE_LINKED_WORKTREES（供 _submit_linked_repo_prs 消费 / SRE 构建部署消费）
    # Issue #466: 传 env（含 GRAPE_LINKED_REPO_TOKENS）——direct 端虽连库，但 env 优先口径与 worker 一致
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

    # Issue-45 M2：direct 会话签发会话级临时 token（session_key=task_id 或 d_{seq}）
    # Issue #2267：会话 token 必须携带任务归属用户 id（此前固定 0，
    # 组织接口 _require_member(0, org) 恒 403 → org-intake 无法读取关联仓库/创建下派）。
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
    # #2790 保留诊断口径；#990 改为复用任务快照（有效即复用、失效才轮换并回写
    # agent_tasks.env_extra），不再每次执行前新签一枚覆盖快照。
    from src.domains.runtime.engine.service import reuse_or_issue_session_token_safe
    reuse_or_issue_session_token_safe(
        env_extra, log_scope="Exec agent", session_key=task_id or f"d_{seq}",
        repo_key=repo_key, agent_type=agent_type, user_id=_tk_uid,
        task_id=task_id, scope="direct", context_log_level="error")

    # Issue #2225：direct 模式与 worker 同机执行，直接落会话级唯一暂存目录（缺失回退 mktemp）。
    try:
        from src.domains.runtime.engine.session_tmpdir import (
            SessionTmpdirFallbackError, ensure_session_tmpdir,
            inject_session_tmpdir_env, verify_session_tmpdir)
        # Issue #7320：初始化/切换事件按引擎归属构建。
        env_extra.setdefault("GRAPE_ENGINE_NAME", backend or inst_name or "")
        inject_session_tmpdir_env(env_extra, task_id or f"d_{seq}")
        ensure_session_tmpdir(env_extra, task_id or f"d_{seq}", workspace=ws)
        # Issue #6285 执行前校验：执行前再比一次工作区期望令牌与声明探针，块间清空即回退。
        verify_session_tmpdir(env_extra, workspace=ws)
    except SessionTmpdirFallbackError as _tmp_e:
        # Issue #7320：临时根声明失效且全部回退档不可用——任务无法在可用临时目录上执行。
        # fail-closed 置 failed，不再把已消失/不可写的 TASK_TMPDIR 交给下游工具调用。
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

    # 用量采集（审计 2026-10-17）：DIRECT 模式跑在主控进程里，以前一条 token 都不记；
    # 有 agent_tasks 行 → run_kind='task'，归属自动反查，幂等键与 worker 侧一致。
    from src.domains.insight.public import master_usage_for_task as _master_for_task
    _mu = _master_for_task(task_id, backend, cwd=ws, session_id=oc_session_id, seq=seq,
                           repo_key=repo_key, agent_type=agent_type,
                           engine_id=int(runtime_id or 0))
    _mu.start()

    # Issue #596 P1-P3 审查修复：direct 模式跨进程终止（状态驱动取消）。
    # 三进程拆分后 terminate 请求落在 B 进程，cancel_direct_task 只能操作
    # 本进程 _DIRECT_FUTURES（direct 执行在 C），B 侧 futures 恒为空。
    # 参照 worker 模式的心跳匹配取消：B 侧 fail_task/update_event_status 先落库，
    # C 侧执行流周期性探测 DB，发现任务/事件已被外部置终态（failed/cancelled）
    # 即刻杀引擎子进程并中断流（终态回写有幂等保护，不会翻转状态）。
    import time as _probe_time
    _PROBE_INTERVAL = 10.0
    _last_status_probe = 0.0

    def _external_terminal() -> str:
        """探测本任务/事件是否已被其它进程（terminate/超时等）置为终态。"""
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
            # Issue #5030：取键口径统一 type / event_type，空值会传导成 worker env 的
            # DEVOPS_EVENT_TYPE 缺失（stream_devops_agent 自身另有 issue_opened 兜底）。
            event_type=str(evt.get("type") or evt.get("event_type") or ""),
            event_seq=seq,
            backend_name=backend, account=exec_account, bot_token=repo_gitcode_token,
            agent_name=agent_name,
            agent_label=f"[Agent:{agent_type}|repo:{repo_name}|engine:{inst_name}]",
            env_extra=env_extra,
            repo_key=repo_key,
        ):
            # 写库兜底脱敏：即使上游 executor 已脱敏，此处再防御一次（agent 可能在 text/result 复述 token）。
            # issue #3819：tool_finish 改 dict 契约后，归档侧取 text 保持「Tool X failed」文案可 grep，
            # 避免详情页「处理记录」显示 dict repr（_archive_log_message 单测覆盖）。
            _msg = _archive_log_message(data)[:500]
            # R20.25.2: 脱敏覆盖所有注入的 token 值（repo_gitcode_token + user_token）
            if repo_gitcode_token:
                _msg = _msg.replace(repo_gitcode_token, "[REDACTED]")
            if _user_token_for_redact:
                _msg = _msg.replace(_user_token_for_redact, "[REDACTED]")
            agent_logs.append({"time": datetime.utcnow().isoformat(), "type": evt_type, "msg": _msg})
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
            # 实时推送：direct 模式复用 worker 的 report_messages（落库 task_messages + fanout SSE）
            # 让前端「实时日志」面板在 hermes 执行期间就能看到逐步输出，不用等执行完成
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
                # R20.8a.1: 保存 errors/stderr 用于 401 标记
                _exec_done_errors = d.get("errors") or []
                # Issue #5281：turn/stream 级 error 帧（一手证据）单列保存，收口按它
                # 写 failure_info.message，优先于任务自述的进度叙述。
                _exec_done_error_frames = d.get("error_frames") or []
                # 合成诊断（退出码标注 / OOM / 尾部采集等）以 synthetic 标记保留，
                # 仅作失败原因兜底，不作为一手错误证据。
                _exec_done_diagnostics = d.get("diagnostics") or []
                # Issue #6696：信号终止归因的唯一生产点是 executor，error_frames
                # 由调用方消费。
                _exec_term_attr = d.get("termination_attribution")
                if _exec_done_diagnostics:
                    _exec_done_error_frames = (list(_exec_done_error_frames)
                                               + list(_exec_done_diagnostics))
                _exec_done_stderr = d.get("stderr") or ""
                log.info(f"Agent done: [Agent:{agent_type}|repo:{repo_name}] exit={exit_code}, text_len={len(final_text)}, new_oc_session={new_oc_session_id[:20] if new_oc_session_id else 'none'}")
                # 智能推荐完成处理：解析 scene_id → 持久化 → 重派 VOD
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
                    # 判断是否为智能推荐任务：prompt 含"智能推荐器"且无 {{SKILL_DIR}}
                    if _task_prompt and "智能推荐器" in _task_prompt and "{{SKILL_DIR}}" not in _task_prompt:
                        try:
                            import re as _re
                            _rec_scene = ""
                            # 优先解析 JSON
                            try:
                                from src.domains.runtime.event_store import parse_agent_output_json
                                _scene_out = parse_agent_output_json(final_text) or {}
                                _rec_scene = _scene_out.get("scene_id", "") or ""
                            except Exception:
                                pass
                            # 正则兜底
                            if not _rec_scene:
                                _m_rec = _re.search(r'"scene_id"\s*:\s*"([^"]*)"', final_text)
                                _rec_scene = _m_rec.group(1) if _m_rec else ""
                            if _rec_scene:
                                from src.api.session_store import set_issue_scene
                                from src.domains.runtime.engine.engine_select import _repo_user_id
                                from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
                                # Issue #4486: never write 0 as the owner; None preserves it.
                                _vod_uid = resolve_scene_owner_uid(
                                    repo_key, _rec_scene, candidates=(evt.get("actor", ""),),
                                    preferred_uid=_repo_user_id(repo_key, issue_creator=evt.get("actor", ""))) or None
                                set_issue_scene(repo_key, issue_id, _rec_scene, scene_user_id=_vod_uid)
                                log.info(f"智能推荐完成: scene_id={_rec_scene} set for {issue_id} uid={_vod_uid or 'preserve'}")
                                # 重派 VOD（用匹配场景的 vod 技能）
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
                # issue #3819：tool_finish data 为 dict（text/tool/tool_call_id），
                # 日志保持 "tool_finish: Tool X failed" 文案可 grep（不打印 dict repr）。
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

    # 用量落台账（流结束后）：放 here 是因为引擎进程已退出、账本已落盘；
    # finish 自身幂等 + 吞异常，绝不影响下面的终态/会话回写。
    try:
        _mu.finish(session_id=new_oc_session_id)
    except Exception as _ue:      # 用量是观测数据，任何异常都不该影响任务终态
        log.warning(f"Exec agent: usage finish failed (task={task_id}): {_ue}")

    # 更新 oc_session_id（持久化对话上下文）——仅写回 Issue 级执行会话
    # repo 级 devops_agent_session.runtime_session_id 已废弃（无消费方），不再回写。
    # 同步记录 session_engine（本次执行引擎），供消费端跨引擎守卫比对。
    if new_oc_session_id and new_oc_session_id != oc_session_id:
        try:
            if issue_session_id:
                from src.api.session_store import update_issue_session
                update_issue_session(issue_session_id, runtime_session_id=new_oc_session_id,
                                     session_engine=backend or "")
        except Exception as e:
            log.warning(f"Exec agent: failed to update oc_session_id: {e}")

    # ── 单信号收尾（C，stream-end-finalize-single-signal-design.md）──
    # 引擎流结束即终态触发点；stream_ended 仅作仪器记录，不再按技能类型区分/门控。
    if task_id:
        try:
            from src.domains.runtime.engine.service import set_task_signal
            set_task_signal(task_id, "stream_ended")
        except Exception as _e:
            log.warning(f"Exec agent: set stream_ended failed for {task_id}: {_e}")

    # 判定 Agent 是否有明确答复产出
    has_output, result_text = evaluate_agent_output(agent_type, tool_uses, final_text)
    # R20.25.1: 脱敏覆盖所有注入的 token 值（repo_gitcode_token + user_token）
    if result_text:
        if repo_gitcode_token:
            result_text = result_text.replace(repo_gitcode_token, "[REDACTED]")
        if _user_token_for_redact:
            result_text = result_text.replace(_user_token_for_redact, "[REDACTED]")
    # 若 Agent 已显式 self_report（结构化结论），以其为权威（产物而非闸门）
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
    # Issue #7358：降级跳过预渲染时强制在结果摘要前标注原因与受影响步骤。
    try:
        from src.domains.runtime.engine.prerender_skip import annotate_result_text
        result_text = annotate_result_text(env_extra, result_text or "")
    except Exception as _ann_e:
        log.warning(f"Exec agent: seq={seq} prerender degrade annotation failed: {_ann_e}")
    completed_at = datetime.utcnow().isoformat()
    duration = None
    try:
        s = datetime.fromisoformat(started_at)
        e = datetime.fromisoformat(completed_at)
        duration = round((e - s).total_seconds(), 1)
    except Exception:
        pass

    # 有产出 → 更新该 event（写入配置 + 结果 + 结论 + 执行日志）
    # exit_code < 0 表示进程被信号终止（如 -15=SIGTERM, -9=SIGKILL），
    # 但 has_output=True 说明 Agent 已完成业务产出（PR/测试/评论/结构化 conclusion），
    # 信号终止常发生在引擎完成输出后的进程清理阶段，不应判为失败。
    _fake_completion = False
    _completion_verdict = None
    _post_error = None
    if exit_code == 0 or (has_output and exit_code < 0):
        new_status = "completed"
        if exit_code < 0:
            log.info(f"Exec agent: seq={seq} exit_code={exit_code} but has_output=True, mark completed (signal death after work done)")
        # ── 假完成硬门槛（issue-P5，关卡B）──
        # 引擎 exit 0 不再是成功的充分条件：devops 类任务（issue/coding/qa/sre）还须有
        # 可信产出证据之一，否则降级 failed（防模型流挂死/空 end_turn 静默收场标绿）：
        #   证据1 self_reported==1 且有 result_text —— grape tasks complete 服务端盖章自报；
        #   证据2 执行日志（tool_uses，实际执行过的命令）中有真实写操作：
        #         POST .../comments（评论）/ POST .../pulls（PR）/ POST /api/a2a（A2A交棒）。
        # 注意只看执行证据，不看 agent 文字自述（思考里"打算交棒"不算做过）。
        # vod 等非 devops agent（智能推荐路径）不加门槛，避免误伤。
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
                    # A2A 有两种形态：直接 curl POST /api/a2a，或 grape CLI 的 `grape a2a handoff`
                    # （CLI 内部才发 POST，命令字符串里没有 POST 关键字，须单独匹配）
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
                # Issue #3818：拒绝 → 降级 failed 不能再变成重试放大器。同一 autopilot
                # 载荷累计失败达阈值即进 dead-letter，调度侧下一 tick 直接拒派。
                _record_autopilot_payload_rejection(seq, repo_key, prompt)
    else:
        # 正向非零退出先按完成证据判定，命中则与退出码平权收敛 completed。
        # 负数退出是信号终止，归 termination_redispatch 专链，不在此覆盖。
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
                except Exception as _ce_err:  # noqa: BLE001 - 判定失败退回退出码口径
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
    # R20.8a.1: direct 模式 401 标记——不经过 fail_task，需在此补充标记
    # 基于 done 事件的 errors/stderr 字段判断，不扫 final_text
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
    # Issue #4440：Coding 交付核实（direct 收尾路径）——成功终态写入前按原需求
    # 核实托管平台关联 PR，与远程 Worker 收尾（service.complete_task）共用同一
    # 入口 verify_coding_delivery（禁止两套逻辑分叉）。无 PR / 查询失败 →
    # new_status 改判 failed、result_text 前缀「Coding 未交付」+ 原因，成功路径
    # 钩子（auto-advance/回帖/pending_review）因 status!=completed 全部不触发。
    # skill 未命中核实清单的工作流 applies=False 直接放行，行为零改动。
    # 无 issue_id 不再作为跳过条件（复审高：#4440 模块契约「无需求编号 → 未交付」）。
    _dv_failed = False
    _dv_pending = False
    _dv = {}
    # Issue #7434：交付核实条目先于归因构造，归因侧采信其 phase/error_type。
    _dv_entry = None
    if (new_status == "completed" and agent_type == "coding"
            and not evt.get("_pr_sub_pr_number")):
        from src.domains.runtime.engine.delivery_verify import (
            delivery_unverified_error_entry, is_a2a_entered, is_delivery_unverified,
            not_delivered_message, verify_coding_delivery_safe)
        # safe 入口：未命中清单直接放行；命中清单异常才 fail-closed（不误杀其他工作流）
        # Issue #6390：A2A 进入的 coding 任务同样走核实，无关联 PR 即零交付。
        _dv = verify_coding_delivery_safe(
            repo_key, issue_id, "coding", skill_name,
            is_a2a_entered(evt.get("type")))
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
            # Issue #6813：查询超时不判失败；Issue #6917：事件 result 首行带
            # PR_QUERY_TIMEOUT 分型，并把结构化待复核记录落库供复核钩子消费。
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
    # Issue #5370：codearts 拒绝写 + 零产出（direct 收尾路径）——与 worker 端
    # service.complete_task 共用 delivery_verify 的 fail-closed 结构：判定「输出含拒绝写
    # 证据 ∧ 工作区无 git 改动/commit」同时成立时，成功终态改判 failed + 原因码
    # codearts_write_denied；成功路径钩子（回帖/pending_review/自动推进）因非 completed 不触发。
    _wd_failed = False
    # PR #2879 QA CS5-16：PR 订阅任务（无 Issue / 只回帖交付）与 #4440 门禁同口径
    # 豁免——其工作区天然不产生 commit，按「零产出」判会把正常回帖任务误判 failed。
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
    # Issue #6026：账号安全策略拦截回帖——结论已产出但上游 400 拒绝，任务不得
    # 记为 completed；终态置「需人工处理」(blocked)，errors 结构化落库，事件详情
    # 可见结论/原因/动作，并走降级发布链（机器人身份 → 平台内记录）。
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
    except Exception as _asbe:  # noqa: BLE001 - 分类失败保持既有收尾语义
        _asb_reason = None
        log.warning(f"Exec agent: account security detect failed for seq={seq}: {_asbe}")
    if new_status == "completed" and int(exit_code or 0) == 0:
        from src.domains.runtime.engine.service import (
            _recover_completion_write_error)
        _recovered = _recover_completion_write_error(
            result_text, runtime_id=runtime_id, task_id=task_id or "")
        _post_error = _recovered["post_error"]
        result_text = _recovered["result_text"]
    # R21.7.1: 成功副作用（session status='idle'）必须在交付核实通过后执行——
    # 未交付仍重置会话成功态会误导 session 兜底判定（#4440 Spec）。
    if new_status == "completed":
        _mark_session_idle(repo_key)
    # Issue #6696：信号终止归因在场时由专链判定可恢复性并幂等重派一次；回队成功后
    # 事件已由标准回队入口置回 pending，跳过本次终态写入。结构化失败（交付未核实/
    # 拒绝写/账号安全）已把 exit_code 抬到非负，专链内部据此跳过；退出码符号由专链
    # 判定，此处不前置复检，与 complete_task/fail_task 保持同一守卫集合。
    _term_rd_direct = None
    if new_status == "failed" and task_id:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            from src.domains.runtime.engine.service import get_task as _gt_task
            _term_rd_direct = _trd.handle_task_failure(
                task_id, _gt_task(task_id) or {}, exit_code=exit_code,
                task_errors=_exec_done_error_frames)
            if _term_rd_direct and _term_rd_direct.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Exec agent: seq={seq} termination redispatch "
                         f"{_term_rd_direct.get('action')}, skip terminal write")
                return
        except Exception as _tre:  # noqa: BLE001 - 判定失败退回既有恢复链
            log.warning(f"Exec agent: seq={seq} termination redispatch check failed: {_tre}")
            _term_rd_direct = None
    # Issue #403：瞬时上游抖动自动重试（判定层收口，direct 执行路径）。
    # new_status 判定完成后、终态写入（任务+事件）之前拦截：可重试（瞬时分类
    # ∧ 无写操作证据 ∧ attempts 未耗尽）则退避 requeue 并跳过终态写入。
    # 交付核实未通过（#4440）不是上游抖动，不进瞬时重试，直接判死留痕。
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
        # 瞬时降级被交付核实拒绝：与 worker 同口径落 exit_code=1 + 「Coding 未交付」前缀
        # （否则沿用原 exit_code 且 result 无原因——#4440 复审 Spec 3）。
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
    # Issue #403：耗尽/不可重试判死 → 分类失败摘要写 result_text（区分上游抖动
    # vs 配置错误 + 重试次数 + 原始错误摘要）。非重试场景（无 #403 记录）零变化。
    # Issue #5068：error_class 透传与摘要生成解耦——result_text 非空时仍读取分类，
    # 保证 direct 与 worker 的 failure_info/retryable 口径一致。
    # Issue #6009：公共池模型失败分类（额度/上游超时/流式网络中断）随摘要一并透出。
    if new_status == "failed" and task_id and not _dv_failed:
        result_text, _retry_info = _resolve_failure_retry_info(
            task_id, result_text, exit_code, _exec_done_errors,
            seq=seq, model=str(inst_name or backend or ""),
            elapsed_ms=_elapsed_ms_since(started_at))
    # Issue #494：失败收口归因双写——done 事件的 errors 必须落 agent_tasks.errors
    # （旧路径只写 status/exit_code/result_text，超时失败 errors 与 stderr 双空，
    # 用户只看到 failed/exit_code=-1 无任何原因）。同时 result_text 为空时构造
    # 可读失败摘要透出到事件 result（前端失败原因卡片数据源）。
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
            # 双通道：用户侧/日志侧各用独立副本，互不消费字段；日志侧始终保留原始
            # 摘要（Issue #5454 复审 Standards 2：此前 pop("summary") 让日志也丢了）。
            if _fp.is_new_phrasing_scope():
                log.warning(f"Exec agent: seq={seq} failure phrasing detail:\n"
                            f"{_fp.render_log(dict(_fp_payload))}")
            # 提问即进入等待确认（Issue #5454）：仅三类拒绝需用户判断，未归类不挂起。
            # 落既有 awaiting_input 单源；用户回复后 event_pipeline 的
            # awaiting_input → processing 恢复会按所选分支继续，无需新建单据。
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
        # 合并而非覆盖：保留 #403 transient retry 等已写入的诊断记录。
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
        # Issue #6696：干净信号终止（无 done errors）也必须把归因落 agent_tasks.errors，
        # 否则失败条目无 termination_source、事件详情无从查询；result_text 为空时给
        # 事件 result 一个可读摘要（取自归因，不污染结构化输出）。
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
        # 结构化 errors（error_code 可聚合）合并既有诊断，首条保护式保留原有归因。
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
    # Issue #7434：交付核实条目作为一手归因证据随收尾进入归因，phase_label 由
    # build_failure_info 按 phase 派生。
    _fi_errors = list(_exec_done_errors or [])
    if _dv_entry:
        _fi_errors.append(_dv_entry)
    _failure_info_arg = failure_info_for_stream(
        new_status, _fi_errors, result_text, exit_code,
        fake_completion=_fake_completion, error_frames=_exec_done_error_frames,
        error_class=_retry_info.get("error_class", ""))
    # 完成证据覆盖：completed 终态落完成证据标记（failure_info + errors），
    # status 沿用 completed，不阻断下游。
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
            except Exception as _ce_err:  # noqa: BLE001 - 标记落库失败不阻断收尾
                log.warning(f"Exec agent: seq={seq} completion mark record failed: {_ce_err}")
    if _dv_failed and isinstance(_failure_info_arg, dict):
        # Issue #6917：direct 收尾同样把交付核验根因写进 failure_info 的结构化
        # error_code，二次归因抑制不再只靠「Coding 未交付」文案兜底。
        # Issue #7434：phase/phase_label/message/next_step 与 worker 收尾同源。
        from src.domains.runtime.agents.failure_info import (
            merge_delivery_unverified_failure_info)
        _failure_info_arg = merge_delivery_unverified_failure_info(
            _failure_info_arg, _dv)
    elif _dv_pending:
        # Issue #6917：超时待复核（status 仍 completed）落 PR_QUERY_TIMEOUT failure_info。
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
    # 事件侧账号安全拦截按 failed 归档（任务侧是 blocked「需人工处理」）。
    _event_status = "failed" if new_status in ("failed", "blocked") else new_status
    _category_kw = {}
    if _post_error and new_status == "completed":
        from src.domains.runtime.engine.finish_reason_terms import (
            FINISH_COMPLETED_WITH_ERRORS)
        _category_kw["failure_category"] = FINISH_COMPLETED_WITH_ERRORS
    # Issue #4522：事件终态先行——先详写事件终态（真实 agent_logs/结构化产出 +
    # result），再写任务终态。任务终态先落时 update_task_status 事务内的级联收敛
    # 会把仍活跃的事件提前收敛成「回报丢失补偿」（report_missing=1），随后
    # update_event_complete 被「已终态 → skip overwrite」挡掉，真实 payload 全丢。
    # 事件已终态时级联按既有语义 no-op，正常本地完成零补偿标记。
    from src.domains.runtime.engine.cascade import (
        detailed_terminal_begin, detailed_terminal_end)
    from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES
    _dt_marked = detailed_terminal_begin(task_id) if task_id else False
    try:
        _terminal_side_write(update_event_config, seq, inst_name, skill_name, started_at)
        try:
            _terminal_side_write(update_event_complete, seq, _event_status, exit_code=exit_code,
                                 duration=duration, agent_logs=agent_logs,
                                 completed_at=completed_at, result=result_text,
                                 task_id=task_id or "", failure_info=_failure_info_arg)
        except Exception as _ee:
            log.error(f"Exec agent: event terminal write failed for seq={seq}: {_ee}")
        # update_event_complete 内部吞异常（只记 WARNING），是否真落库须回读确认；
        # 未落库时撤短路标记，由任务终态的级联兜底收敛事件（真实丢报口径）。
        _event_terminal_written = False
        try:
            from src.domains.runtime.event_store import db as _ev_db, db_lock as _ev_lock
            with _ev_lock:
                _ev_row = _ev_db.cursor().execute(
                    "SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
            _event_terminal_written = bool(
                _ev_row and _ev_row[0] in TERMINAL_EVENT_STATUSES)
        except Exception as _re:
            log.warning(f"Exec agent: event terminal readback failed for seq={seq}: {_re}")
        if not _event_terminal_written and _dt_marked:
            detailed_terminal_end(task_id)
            _dt_marked = False
            log.warning(f"Exec agent: seq={seq} event terminal not written, "
                        f"cascade fallback re-armed for task {task_id} (Issue #4522)")
        if task_id:
            from src.domains.runtime.engine.service import update_task_status
            if _fail_errors_json is not None:
                update_task_status(task_id, new_status, exit_code=exit_code,
                                   result_text=result_text, errors=_fail_errors_json,
                                   **_category_kw)
                # Issue #6139：direct 路径终态失败同样触发 error 卡（与 fail_task
                # 的 _notify_terminal_failure 同口径）——此前 direct executor 判死
                # 只落库不通知，用户在 IM 侧看不到任务挂了。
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
                # Issue #6139：exit≠0 的直接失败（无结构化 errors）同样触发终态 error 卡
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
    finally:
        if _dt_marked:
            detailed_terminal_end(task_id)
    log.info(f"Exec agent: seq={seq} -> {new_status}, duration={duration}s, logs={len(agent_logs)}, result={result_text[:80]}\n")

    # Issue #242: coding agent 成功完成后，向关联仓库提交 PR（direct 模式）
    # 遍历 GRAPE_LINKED_WORKTREES，对每个有改动的关联仓库 worktree 执行 push + create_pr_for_repo
    if new_status == "completed" and agent_type == "coding" and env_extra.get("GRAPE_LINKED_WORKTREES"):
        try:
            _submit_direct_linked_prs(env_extra, repo_key, issue_id, repo_gitcode_token,
                                      task_id=task_id or f"d_{seq}")
        except Exception as _le:
            log.warning(f"Exec agent: direct linked PR submit failed: {_le}")

    # 多任务模式：父任务 Issue Agent 完成后 → stage=done（不 A2A coding，子任务由 webhook 自动触发）
    if new_status == "completed" and agent_type == "issue" and issue_id and not _post_error:
        try:
            from src.api.session_store import is_subtask_mode_enabled, set_issue_stage
            if is_subtask_mode_enabled(repo_key, issue_id):
                set_issue_stage(repo_key, issue_id, "pending_review", "issue")
                log.info(f"Multi-task mode: parent issue {issue_id} stage=done (subtasks will trigger independently)")
        except Exception as _e:
            log.warning(f"Multi-task mode stage=done check failed: {_e}")

    # 执行完成 → 自动回帖到 Issue（仅 sre 等有实质产出的 Agent，且有关联 Issue）
    # PR 订阅的伪 issue_id（#pr_123_scene_id）不是真实 Issue，跳过 Issue 回帖
    if (new_status == "completed" or _asb_reason) and result_text and issue_id and not evt.get("_pr_sub_pr_number"):
        # Issue #6026：降级发布文案用「原因 + 结论正文」，不把原始 JSON 泄漏给用户。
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
                # R20.3.2: _post_result_to_issue 失败时 append RESULT_POST_FAILED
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
                                # 首条保护式（同 UC7-3 家族）：头部诊断不被挤掉
                                _errs = _errs[:1] + _errs[1:][-4:] if len(_errs) > 5 else _errs
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs), task_id))
                                db.commit()
                    except Exception:
                        pass
                # R20.3.3: 回帖失败不影响 task 状态（task 仍标记 completed）
    # PR 订阅场景 → 回帖到 PR 评论
    if new_status == "completed" and result_text and evt.get("_pr_sub_pr_number"):
        _pr_num = str(evt["_pr_sub_pr_number"])
        if _pr_num and repo_gitcode_token:
            _post_result_to_pr(repository, _pr_num, result_text, repo_gitcode_token, agent_type, repo_key,
                               agent_result=True, task_id=task_id, seq=seq)

    # SRE 完成后 → 从 result_text 提取部署 URL 并写入 managed_repos.deploy_url
    # Issue #468: 登记逻辑抽为共享函数 register_sre_deploy_url，与远程 worker
    # complete_task() 收尾路径统一调用（根治双路径钩子清单不同步缺陷）
    if new_status == "completed" and agent_type == "sre" and result_text:
        try:
            register_sre_deploy_url(repo_key, result_text)
        except Exception as _e:
            log.warning(f"SRE deploy_url extraction failed: {_e}")
        # Issue #482: 场景级登记——按 issue 绑定 scene_id 更新
        # devops_pipeline_scene.deploy_url（无绑定/失败不影响收尾主流程）
        try:
            register_scene_deploy_url(repo_key, issue_id, result_text)
        except Exception as _e:
            log.warning(f"scene deploy_url register failed: {_e}")

    # Issue #51: SRE（最后节点）完成后 → 设 stage=pending_review 等待开发者审核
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

    # 末节点完成后 → 推进到「待人工确认」（人工闸 2026-11-17：不再自动结单）。
    # 全部节点 completed + 无阻断 → status=stage=pending_review，等人工 confirm-done；
    # failed/QA 阻断同样回退 pending_review 并保留原因标注。
    # 函数自带 stage/末节点守卫，非末节点 noop。
    # （Issue #3482 第四轮 Required：本钩子原在 event_pipeline 旧副本收尾清单内，随
    #   #699 唯一实现迁移搬回此处——与 worker 端 complete_task() 的 pending_review 钩子
    #   同口径，恢复 a2a_dispatch / events(redispatch) / webhook 三入口的人工闸。）
    if new_status == "completed" and issue_id and agent_type and not _post_error:
        try:
            from src.domains.runtime.issues_center import finalize_issue_to_pending_review
            _fin = finalize_issue_to_pending_review(repo_key, issue_id, agent_type, source="exec")
            if _fin not in ("noop:not_last_node", "noop:not_issue", "noop:terminal"):
                log.info(f"Exec agent: last-node finalize result={_fin} issue={issue_id}")
        except Exception as _e:
            log.warning(f"Exec agent: last-node finalize to pending_review failed: {_e}")

    # Issue #2118/#2270：本地 direct 收尾也按场景 next/handoff 自动推进，与远程
    # worker 的 complete_task() 保持同一钩子清单（避免 coding 完成后停在中间节点）。
    if new_status == "completed" and issue_id and agent_type and not _post_error:
        try:
            from src.domains.runtime.engine.service import run_auto_advance_hook
            _adv = run_auto_advance_hook(task_id or "", repo_key, issue_id,
                                         agent_type, seq, result_text or "")
            if _adv.get("action") in ("a2a", "recheck", "pending_review"):
                log.info(f"Exec agent: auto-advance issue={issue_id} agent={agent_type} "
                         f"action={_adv.get('action')} next={_adv.get('next_role')} "
                         f"round={_adv.get('round')} seq={_adv.get('seq')}")
                # 与 pipeline_reconcile 同口径：只有真正新建了事件（seq>0）才算推进；
                # append_event 撞幂等键返回负 seq、recheck 无 seq 都不落审计。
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

    # 子任务 SRE 完成后 → 登记完成情况到父 Issue
    if new_status == "completed" and agent_type == "sre" and issue_id:
        try:
            from src.api.session_store import get_parent_issue, get_subtask_issues
            _parent = get_parent_issue(repo_key, issue_id)
            if _parent and repo_gitcode_token:
                _parent_num = _issue_num_from(_parent)
                _sub_num = _issue_num_from(issue_id)
                if _parent_num and _sub_num:
                    _post_subtask_completion_to_parent(repository, _sub_num, _parent_num, result_text, repo_gitcode_token, repo_key=repo_key)
                    # 检查所有子任务是否全部完成
                    _subs = get_subtask_issues(repo_key, _parent)
                    _all_done = all(s.get("stage") == "done" or s.get("issue_id") == issue_id for s in _subs)
                    if _all_done and len(_subs) > 0:
                        _post_all_subtasks_done(repository, _parent_num, _subs, repo_gitcode_token, repo_key=repo_key)
        except Exception as _e:
            log.warning(f"Subtask completion post failed: {_e}")

    # 执行完成 → 同步 agent 结果到任务会话（用户「去对话」可见 agent 澄清/报告）
    # 独立于 _post_result_to_issue：agent 可能自己用 curl 发了 Issue 评论，
    # 但 task conversation 仍需写入才能在 Chat 页展示。
    if new_status == "completed" and result_text and issue_id:
        _issue_num = _issue_num_from(issue_id)
        if _issue_num:
            try:
                from src.kernel.repo_key import to_repo_key
                from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am
                _rk = to_repo_key(repo_key)
                with _dl:
                    _c = _db.cursor()
                    _c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                               (_rk, _issue_num))
                    _row = _c.fetchone()
                if _row and _row[0]:
                    _am(_row[0], "agent", f"[{agent_type.upper()} Agent] {result_text[:3000]}")
                    log.info(f"Exec agent: synced result to task conversation {_row[0]} (issue #{_issue_num})")
            except Exception as _e:
                log.warning(f"Exec agent: sync to task conversation failed: {_e}")

    # 执行完成 → 从 GitCode Issue 拉取 agent 发的评论，同步到任务会话
    # （agent 通过技能 curl 直接在 Issue 上发的澄清追问等评论，上面 result_text 同步的是
    #   结构化输出摘要，不含 Issue 上的实际评论内容；此处补拉 Issue 评论去重写入会话）
    if new_status == "completed" and issue_id:
        _issue_num = _issue_num_from(issue_id)
        if _issue_num and repo_gitcode_token:
            _sync_issue_comments_to_conversation(repo_key, _issue_num, repo_gitcode_token, agent_type, repository)

import os, threading, traceback

"""本机 direct 执行器——从 event_pipeline.py 迁移（P0, Issue #596）。

负责本机引擎的 Agent 执行（stream_devops_agent → 结果回写 → 事件更新）。
迁移后 event_pipeline.py (B 进程) 只负责入队，不再直接执行；
本模块由 C 进程的 local_claimer 认领后调用。

设计文档：docs/weekly-09/grape-three-process-split-design.md §3
"""


def _mark_session_idle(repo_key: str) -> None:
    """R21.7.1：agent 完成后把会话置 idle（成功副作用，须在交付核实通过后调用）。

    抽出为独立函数便于回归用例断言「未交付不得重置会话成功态」（#4440）。
    """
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
