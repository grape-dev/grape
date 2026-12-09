"""Issue #5304：coding→QA 自动派发失败时的显式 failed + 重试 + 告警。

背景：coding 完成收尾时若自动推进到 QA 的派发失败（引擎离线/入队失败等），
旧实现只把 QA 事件标 failed、coding 任务已 completed，需求单静默停在
``stage=coding / status=processing``（全板 93 条同签名堆积）。

修复（对照 #4440 delivery verify 的失败分支，两条收尾通道共用同一入口）：
1. 显式落库：在无其它在跑节点时把需求 status 置为 ``failed``（复用 #4238
   ``mark_issue_failed_if_no_active_nodes``，不新增状态）；
2. 重试：按 ``GRAPE_QA_DISPATCH_RETRY_ATTEMPTS``（默认 3）与
   ``GRAPE_QA_DISPATCH_RETRY_DELAY``（默认 60s）退避重派，重派前把 failed
   恢复为 processing（复用 #4238 ``resume_issue_from_failed``）；
3. 告警：首次失败与重试耗尽均向关联 Issue 发可见评论，不再静默。
4. 幂等：进程内按 (repo, issue) 去重，避免重复挂重试链。

失败不得阻断收尾主流程：本模块所有副作用 best-effort，异常只告警。
"""
from __future__ import annotations

import os
import threading

from src.kernel.config import log

QA_DISPATCH_FAILURE_CODE = "QA_DISPATCH_FAILED"

# B2 五源登记（本项目记录）：3 次退避覆盖一次引擎短离线/入队抖动窗口又避免持续
# 故障时长时间 failed↔resume 抖动；60s/300s 与 #496 pr_merged_sre_retry.py:31-35 同口径。
# 出处 + rationale 见 docs/issue-5304/plan.md §数值登记。
_DEFAULT_ATTEMPTS = 3
_DEFAULT_BASE_DELAY = 60
_MAX_DELAY = 300

_scheduled: set = set()
_sched_lock = threading.Lock()


def _cfg_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_QA_DISPATCH_RETRY_ATTEMPTS",
                                         str(_DEFAULT_ATTEMPTS))))
    except Exception:
        return _DEFAULT_ATTEMPTS


def _cfg_base_delay() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_QA_DISPATCH_RETRY_DELAY",
                                         str(_DEFAULT_BASE_DELAY))))
    except Exception:
        return _DEFAULT_BASE_DELAY


def _delay_for(attempt: int) -> int:
    return min(_cfg_base_delay() * (2 ** max(0, attempt - 1)), _MAX_DELAY)


def _release(repo_key: str, issue_id: str) -> None:
    with _sched_lock:
        _scheduled.discard((repo_key, issue_id))


def _notify(repo_key: str, issue_id: str, body: str) -> bool:
    """向关联 Issue 发可见告警评论（无 token/失败只告警，不影响主流程）。"""
    num = str(issue_id or "").strip().lstrip("#")
    if not num or num == "0" or num.startswith("pr_"):
        return False
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        from src.domains.runtime.pipeline.event_pipeline import post_issue_comment_ledgered
        from src.kernel.repo_key import from_repo_key
        token = get_repo_token_with_refresh(repo_key) or ""
        repo = from_repo_key(repo_key) or ""
        if not token or not repo:
            log.info(f"qa dispatch recovery: no token/repo for {repo_key}, skip notify")
            return False
        # 告警文案自带 "[Coding Agent] " 前缀，不能走 _post_result_to_issue：
        # 后者把以 "[" 开头的文本当 JSON 丢弃，且命中既有 agent 评论时按方案 B 跳过。
        # 直投卡驱动评论并以其真实返回值回填 alerted。
        return bool(post_issue_comment_ledgered(
            repo, num, body, token, repo_key=repo_key))
    except Exception as e:
        log.warning(f"qa dispatch recovery: notify failed {repo_key}/#{num}: {e}")
        return False


def _mark_failed(task: dict) -> bool:
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    if not repo_key or not issue_id:
        return False
    try:
        from src.domains.runtime.issues_center import (
            issue_is_failed_without_active_nodes,
            mark_issue_failed_if_no_active_nodes,
        )
        if mark_issue_failed_if_no_active_nodes(repo_key, issue_id, 0):
            return True
        # Issue #5304 复审：派发失败主路径中 _fail_event 会先把 issue.status 置
        # failed，此时条件 UPDATE（仅 active/processing）返回 False；若需求正是
        # failed 且无在跑节点，应视为「已因本次失败置 failed 且可恢复」，继续挂
        # 重试链+可见告警，而不是早退绕过 AC1。
        return bool(issue_is_failed_without_active_nodes(repo_key, issue_id))
    except Exception as e:
        log.warning(f"qa dispatch recovery: mark failed error {repo_key}/{issue_id}: {e}")
        return False


def _resume_failed(task: dict) -> bool:
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    if not repo_key or not issue_id:
        return False
    try:
        from src.domains.runtime.issues_center import resume_issue_from_failed
        return bool(resume_issue_from_failed(repo_key, issue_id))
    except Exception as e:
        log.warning(f"qa dispatch recovery: resume failed error {repo_key}/{issue_id}: {e}")
        return False


def _is_still_failed(task: dict) -> bool:
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    if not repo_key or not issue_id:
        return False
    try:
        # Issue #3857：issue 归 runtime 域，本模块可能被非 runtime 进程加载，
        # 必须走 owner 域连接（db_pair("runtime")），不得用进程库。
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("runtime")
        from src.kernel.issue_ident import card_ident_number
        num = card_ident_number(issue_id)
        if not num:
            return False
        with db_lock:
            row = db.execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, num)).fetchone()
        return bool(row and str(row[0] or "") == "failed")
    except Exception as e:
        # DB 不可读时不能当作「已恢复」而静默停止重试；保留重试链（返回 True），
        # 由后续尝试继续判定，避免误导出的 failed=False 结束整条链。
        log.warning(f"qa dispatch recovery: _is_still_failed db error "
                    f"{repo_key}/{issue_id}: {e}")
        return True


def _schedule(task: dict, result_text: str, attempt: int, attempts: int,
              delay: int | None = None) -> None:
    _d = _delay_for(attempt) if delay is None else max(0, int(delay))
    t = threading.Timer(_d, _run_attempt, args=(dict(task or {}), result_text,
                                                attempt, attempts, delay))
    t.daemon = True
    t.start()
    log.info(f"qa dispatch recovery: retry {attempt}/{attempts} scheduled "
             f"issue={(task or {}).get('issue_id')} delay={_d}s")


def _run_attempt(task: dict, result_text: str, attempt: int, attempts: int,
                 delay: int | None = None) -> None:
    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    # 用户已 resume / 其它路径已收口 → 不再自动重试
    if not _is_still_failed(task):
        log.info(f"qa dispatch recovery: issue={issue_id} no longer failed, stop retry")
        _release(repo_key, issue_id)
        return
    _resume_failed(task)
    try:
        from src.domains.runtime.engine.service import run_auto_advance_hook
        adv = run_auto_advance_hook(
            task.get("id") or "", repo_key, issue_id,
            task.get("agent_type") or "", int(task.get("event_seq") or 0),
            result_text or "", idem_suffix=f":qa-retry:{attempt}",
            retry_attempt=attempt)
    except Exception as e:
        adv = {"action": "none", "reason": f"error: {e}"}
    if adv.get("action") == "a2a" and int(adv.get("seq") or 0) > 0:
        log.info(f"qa dispatch recovery: retry {attempt} succeeded issue={issue_id} "
                 f"seq={adv.get('seq')}")
        _release(repo_key, issue_id)
        return
    # 仍未派发成功 → 保持/重新落 failed，并按尝试次数续排或耗尽告警
    _mark_failed(task)
    if attempt >= attempts:
        _release(repo_key, issue_id)
        _notify(repo_key, issue_id,
                f"[Coding Agent] ⚠️ QA 派发自动重试 {attempts} 次后仍失败，"
                f"需求已置为 failed 待人工处理（原因：{adv.get('reason') or 'dispatch_failed'}）。")
        log.warning(f"qa dispatch recovery: retries exhausted issue={issue_id} "
                    f"attempts={attempts}")
        return
    _schedule(task, result_text, attempt + 1, attempts, delay)


def handle_qa_dispatch_failure(task: dict, reason: str, next_role: str = "qa",
                               result_text: str = "") -> dict:
    """QA 派发**首次**失败的统一收口入口（置 failed + 挂重试链 + 告警）。

    重试链内的再次失败由 :func:`_run_attempt` 自行续排/耗尽告警，不再回流本入口
    ——调用方必须以 ``retry_attempt <= 0`` 守卫，避免重复挂链与重复告警。
    """
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    out = {"failed": False, "scheduled": False, "alerted": False}
    if not repo_key or not issue_id:
        return out
    out["failed"] = _mark_failed(task)
    if not out["failed"]:
        # 落 failed 失败（无 issue 行 / 仍有在跑节点 / 已是终态 / DB 异常）：
        # 挂链后的首次 timer 会因 _is_still_failed=False 静默停止，且在途/终态单
        # 本就不该告警+重试。此处不再告警/挂链，避免「假装已安排重试」的静默。
        log.info(f"qa dispatch recovery: issue={issue_id} not marked failed, "
                 f"skip alert+retry (reason={reason})")
        return out
    attempts = _cfg_attempts()
    # 幂等：同一 (repo, issue) 已有在途重试链时不得再挂第二条（否则重复调用会
    # 叠加多轮 timer，并因 idem 命中负 seq 伪报「重试耗尽」）。查重与加入在同一
    # 锁内完成，避免并发首次失败各挂一条链。
    with _sched_lock:
        _key = (repo_key, issue_id)
        if _key in _scheduled:
            log.info(f"qa dispatch recovery: issue={issue_id} retry chain already "
                     f"scheduled, skip duplicate")
            return out
        _scheduled.add(_key)
    out["alerted"] = _notify(
        repo_key, issue_id,
        f"[Coding Agent] ⚠️ coding 完成后自动派发 {next_role} 失败，"
        f"需求已置为 failed 并安排自动重试（原因：{str(reason)[:150]}）。")
    _schedule(task, result_text, 1, attempts)
    out["scheduled"] = True
    log.warning(f"qa dispatch recovery: first failure issue={issue_id} "
                f"reason={reason} -> failed + retry scheduled")
    return out


def _reset_for_tests() -> None:
    with _sched_lock:
        _scheduled.clear()
