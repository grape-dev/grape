from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time

from src.kernel.delivery_mode import (
    DEFAULT_DELIVERY_MODE,
    DELIVERY_MODE_DEFERRED_PR,
    DELIVERY_MODE_DISPATCH_ONLY, DELIVERY_MODE_FIELD,
    DELIVERY_MODE_MANUAL_PUBLISH, DELIVERY_MODE_SOURCE_FIELD,
    DELIVERY_MODE_WORKSPACE_ARTIFACT, load_skill_delivery_declaration,
    normalize_delivery_mode, resolve_delivery_mode,
)

log = logging.getLogger("devops-bot")

DEFAULT_DELIVERY_VERIFY_SKILLS = ("atomcode-bug-fix",)
ENV_DELIVERY_VERIFY_ENABLED = "GRAPE_DELIVERY_VERIFY_ENABLED"
ENV_DELIVERY_VERIFY_SKILLS = "GRAPE_DELIVERY_VERIFY_SKILLS"
ENV_DELIVERY_VERIFY_TIMEOUT = "GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS"
DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS = 15.0

ENV_DELIVERY_VERIFY_ATTEMPTS = "GRAPE_DELIVERY_VERIFY_ATTEMPTS"
ENV_DELIVERY_VERIFY_BACKOFF = "GRAPE_DELIVERY_VERIFY_BACKOFF_SECONDS"
ENV_DELIVERY_VERIFY_TOTAL_BUDGET = "GRAPE_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS"
ENV_DELIVERY_VERIFY_SLOW_QUERY = "GRAPE_DELIVERY_VERIFY_SLOW_QUERY_SECONDS"
DELIVERY_VERIFY_ATTEMPTS = 3
DEFAULT_DELIVERY_VERIFY_ATTEMPTS = DELIVERY_VERIFY_ATTEMPTS
DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS = 1.0
DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS = 60.0
DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS = 15.0
DELIVERY_QUERY_TIMEOUT_MARKER = "PR 查询超时"
DELIVERY_TIMEOUT_ERROR_CODE = "PR_QUERY_TIMEOUT"
DELIVERY_QUERY_RETRYABLE_MARKER = "PR 查询瞬时失败"
DELIVERY_RETRYABLE_ERROR_CODES = frozenset(("upstream_error", "network_error"))
DELIVERY_RECHECK_RESOLVED_CODE = "CODING_DELIVERY_RECHECK_RESOLVED"
# Issue #7639：无 bundle 且无 PR 的待复核达 N 轮后转终态（不再无限 pending）。
DELIVERY_RECHECK_TERMINAL_CODE = "CODING_DELIVERY_RECHECK_TERMINAL"
# 五源：① 代码默认 ② 环境变量 GRAPE_DELIVERY_RECHECK_MAX_ROUNDS ③ 配置文件（未接入）
# ④ CLI flag（未接入）⑤ 运行时覆盖（未接入）
# F8: PLACEHOLDER 3 → None=功能禁用（同 1221-2 B2 终极配方：env 未设=None=禁用+log.info）
# 登记 docs/issue-7639/pending-values.md — 不得作为最终默认，仅占位待决策
DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS: int | None = None  # F8: None=功能禁用，待业务测量定案
ENV_DELIVERY_RECHECK_MAX_ROUNDS = "GRAPE_DELIVERY_RECHECK_MAX_ROUNDS"
if not os.environ.get(ENV_DELIVERY_RECHECK_MAX_ROUNDS):
    log.info("delivery_verify: DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS not set "
             "(env GRAPE_DELIVERY_RECHECK_MAX_ROUNDS); "
             "recheck terminal disabled until value is decided; "
             "see docs/issue-7639/pending-values.md")
RECHECK_TERMINAL_NEXT_STEP = (
    "无归档 worktree.bundle 且仍无关联 PR：确认 coding 工作区是否已提交并推送、"
    "创建关联 PR，或重新派发 coding；有归档 bundle 时用 "
    "POST /api/issues/<id>/workspace/repush 恢复推送后再复核")
# 定向反查的分页扫描上限：与改造前 ``list_prs(state="all")`` 的默认全量路径
# （20 页 × 100）一致——head 命中时早停，未命中时回退扫描覆盖不低于原路径，避免
# 分支已合并/删除或 head 非精确 feat/issue-N 的关联 PR 落在后页被漏判（Issue #6813）。
DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES = 20

DELIVERY_UNVERIFIED_ERROR_CODE = "CODING_DELIVERY_UNVERIFIED"
COMPLETION_GATE_PHASE = "completion_gate"
DELIVERY_UNVERIFIED_ERROR_TYPE = "DeliveryVerificationUnverified"

DISPATCH_ONLY_SKILLS = frozenset({"org-dispatch-cli"})

DELIVERY_NOT_DELIVERED_PREFIX = "Coding 未交付"

DELIVERY_CODE_NO_ISSUE_NUMBER = "no_issue_number"
DELIVERY_CODE_PR_QUERY_FAILED = "pr_query_failed"
DELIVERY_CODE_PR_QUERY_PENDING = "pr_query_pending"
DELIVERY_PENDING_RECHECK_CODE = "CODING_DELIVERY_RECHECK_PENDING"
DELIVERY_CODE_NO_LINKED_PR = "no_linked_pr"
DELIVERY_CODE_ZERO_DELIVERY = "zero_delivery"
DELIVERY_STATUS_VERIFIED = "verified"
DELIVERY_STATUS_UNVERIFIED = "unverified"
DELIVERY_STATUS_NOT_REQUIRED = "not_required"
DELIVERY_STATUS_PENDING_HUMAN_PUBLISH = "pending_human_publish"
DELIVERY_STATUS_DEFERRED = "deferred"
DELIVERY_HANDOFF_PENDING_REVIEW = "pending-review"
WORKSPACE_ARTIFACT_NEXT_STEP = (
    "在工作区产出报告/文档/证据等交付物后重新核验")
MANUAL_PUBLISH_NEXT_STEP = "人工完成 commit/push/PR 后复核交付"
DEFERRED_PR_NEXT_STEP = "pending-review"
DELIVERY_ROOT_CAUSE_ERROR_CODES = frozenset((
    DELIVERY_UNVERIFIED_ERROR_CODE, DELIVERY_TIMEOUT_ERROR_CODE,
    DELIVERY_PENDING_RECHECK_CODE))
A2A_ENTRY_EVENT_TYPE = "a2a_event"
ZERO_DELIVERY_NEXT_STEP = (
    "确认本次改动已提交并推送，且已创建关联 Issue 的 PR；"
    "若工作区无任何提交，重新派发 coding 并核对交付物")
PENDING_RECHECK_NEXT_STEP = (
    "稍后在托管平台复核该 Issue 是否已有开放/已合并 PR；确认存在后结案，"
    "仍超时则记录后择机重试")
NO_LINKED_PR_NEXT_STEP = "补建关联该 Issue 的 PR，或人工复核本次交付是否遗漏推送/建 PR"
QUERY_FAILED_NEXT_STEP = "重试交付核验；仍失败则人工复核托管平台 PR 关联"
DELIVERY_TIMEOUT_SUGGESTED_ACTION = "retry_delivery_verify"

CODEARTS_WRITE_DENIED_CODE = "codearts_write_denied"
CODEARTS_WRITE_DENIED_ERROR_CODE = "CODEARTS_WRITE_DENIED"
CODEARTS_WRITE_DENIED_PREFIX = "codearts 写权限被拒且零产出"
DEFAULT_WRITE_DENIED_MARKERS = (
    "permission requested:",
    "permission.asked",
    "permission denied:",
    "permission denied by policy",
)
ENV_WRITE_DENIED_MARKERS = "GRAPE_CODEARTS_WRITE_DENIED_MARKERS"
CODEARTS_GIT_PROBE_TIMEOUT_SECONDS = 10.0
ENV_GIT_PROBE_TIMEOUT = "GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS"
COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS = 60
ENV_COMMIT_CLOCK_TOLERANCE = "GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS"

_delivery_verify_total = None
try:
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _delivery_verify_total = _PC(
        "grape_runtime_delivery_verify_total",
        "coding delivery verification outcomes by result code (issue #4440)",
        ["outcome"], registry=_obs_public.prometheus_registry())
except Exception as _e:
    _delivery_verify_total = None
    log.warning(f"delivery verify counter unavailable: {type(_e).__name__}: {_e}")


_codearts_write_denied_total = None
try:
    from prometheus_client import Counter as _PC2
    from src.domains.insight import public as _obs_public2
    _codearts_write_denied_total = _PC2(
        "grape_codearts_write_denied_total",
        "codearts tasks demoted from success because writes were denied and the "
        "worktree had no changes (issue #5370)",
        registry=_obs_public2.prometheus_registry())
except Exception as _e2:
    _codearts_write_denied_total = None
    log.warning(f"codearts write-denied counter unavailable: {type(_e2).__name__}: {_e2}")


_delivery_slow_query_total = None
try:
    from prometheus_client import Counter as _PC3
    from src.domains.insight import public as _obs_public3
    _delivery_slow_query_total = _PC3(
        "grape_runtime_delivery_verify_slow_query_total",
        "single delivery PR query attempts exceeding the slow threshold (issue #6917)",
        ["repo"], registry=_obs_public3.prometheus_registry())
except Exception as _e3:
    _delivery_slow_query_total = None
    log.warning(f"delivery slow-query counter unavailable: {type(_e3).__name__}: {_e3}")


def _bump_slow_query_metric(repo_key: str) -> None:
    if _delivery_slow_query_total is None:
        return
    try:
        _delivery_slow_query_total.labels(repo=repo_key or "").inc()
    except Exception:
        log.warning("delivery slow-query metric bump failed")


def _bump_codearts_write_denied_metric() -> None:
    if _codearts_write_denied_total is None:
        return
    try:
        _codearts_write_denied_total.inc()
    except Exception:
        log.warning("codearts write-denied metric bump failed")


def _bump_delivery_verify_metric(result) -> None:
    r = result or {}
    if not _delivery_verify_total or not r.get("applies"):
        return
    outcome = "delivered" if r.get("delivered") else (r.get("code") or "unknown")
    try:
        _delivery_verify_total.labels(outcome=outcome).inc()
    except Exception:
        log.warning("delivery verify metric bump failed")


def _verify_timeout_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_TIMEOUT) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    return val if val > 0 else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS


def _delivery_attempts() -> int:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_ATTEMPTS) or "").strip()
    try:
        val = int(raw) if raw else DELIVERY_VERIFY_ATTEMPTS
    except ValueError:
        val = DELIVERY_VERIFY_ATTEMPTS
    return val if val >= 1 else 1


def _verify_attempts() -> int:
    return _delivery_attempts()


def _pr_numbers(prs) -> list:
    numbers = []
    for p in prs:
        try:
            n = int(p.get("number") or p.get("iid") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            numbers.append(n)
    return numbers


def _delivery_backoff_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_BACKOFF) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS
    return val if val >= 0 else DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS


def _delivery_total_budget_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_TOTAL_BUDGET) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS
    return val if val >= 1 else DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS


def _delivery_slow_query_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_SLOW_QUERY) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS
    return val if val >= 0 else DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS


def is_delivery_unverified(result) -> bool:
    return (bool(result) and result.get("delivered") is False
            and not result.get("pending_recheck"))


def delivery_unverified_error_entry(result, skill: str = "") -> dict:
    r = result or {}
    entry = {"error_code": DELIVERY_UNVERIFIED_ERROR_CODE,
             "phase": COMPLETION_GATE_PHASE,
             "error_type": DELIVERY_UNVERIFIED_ERROR_TYPE,
             "code": r.get("code") or "",
             "message": r.get("reason") or "",
             "next_step": r.get("next_step") or _next_step_for_code(r.get("code")),
             "skill": skill or ""}
    if "retryable" in r:
        entry["retryable"] = bool(r.get("retryable"))
    if r.get("suggested_action"):
        entry["suggested_action"] = r.get("suggested_action")
    return entry


def _next_step_for_code(code) -> str:
    c = str(code or "")
    if c == DELIVERY_CODE_PR_QUERY_PENDING:
        return PENDING_RECHECK_NEXT_STEP
    if c == DELIVERY_CODE_PR_QUERY_FAILED:
        return QUERY_FAILED_NEXT_STEP
    if c in (DELIVERY_CODE_NO_LINKED_PR, DELIVERY_CODE_ZERO_DELIVERY):
        return NO_LINKED_PR_NEXT_STEP
    return ""


def is_delivery_pending(result) -> bool:
    return bool(result) and result.get("delivered") is False \
        and bool(result.get("pending_recheck"))


def pending_recheck_failure_info(result) -> dict:
    r = result or {}
    return {"error_type": "DeliveryVerificationPendingRecheck",
            "error_code": DELIVERY_TIMEOUT_ERROR_CODE,
            "pending_recheck": True,
            "code": r.get("code") or DELIVERY_CODE_PR_QUERY_PENDING,
            "message": r.get("reason") or "",
            "retryable": bool(r.get("retryable", True)),
            "suggested_action": (r.get("suggested_action")
                                 or DELIVERY_TIMEOUT_SUGGESTED_ACTION),
            "next_step": r.get("next_step") or PENDING_RECHECK_NEXT_STEP}


def _delivery_recheck_max_rounds() -> int | None:
    """待复核无 bundle 无 PR 的轮次上限（env 可覆盖，至少 1，非法值回退默认）。

    F8: DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS=None 时返回 None=功能禁用（永不转终态）。
    """
    raw = (os.environ.get(ENV_DELIVERY_RECHECK_MAX_ROUNDS) or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS
    except ValueError:
        val = DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS
    if val is None:
        return None  # F8: None=功能禁用
    return val if val >= 1 else DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS


def _recheck_entry_rounds(entry) -> int:
    r = entry or {}
    try:
        return max(0, int(r.get("recheck_rounds") or 0))
    except (TypeError, ValueError):
        return 0


def _recheck_bundle_path(repo_key: str, issue_number: int, agent_type: str) -> str:
    """待复核自愈用：该 Issue/角色最近归档 bundle 路径（无则空串）。"""
    try:
        from src.domains.runtime.engine import repogit
        return repogit.latest_archived_bundle(
            repo_key, issue_number, agent_type) or ""
    except Exception as e:  # noqa: BLE001 - 探测失败按无 bundle 处理（不阻断复核）
        log.warning(f"delivery verify: bundle lookup failed repo={repo_key} "
                    f"issue=#{issue_number}: {e}")
        return ""


def _recheck_repush_token(repo_key: str) -> str:
    try:
        from src.domains.runtime.vcs.providers.gitcode import bot_token
        return bot_token(repo_key) or ""
    except Exception as e:  # noqa: BLE001 - 凭据不可用按空 token 尝试（本地/桩路径）
        log.warning(f"delivery verify: repush token lookup failed repo={repo_key}: {e}")
        return ""


def _recheck_attempt_repush(repo_key: str, issue_number: int, agent_type: str,
                            origin_task: str = "") -> dict:
    """待复核无 PR 且存在 bundle 时尝试一次自愈重推（幂等由 repush 保证）。"""
    try:
        from src.domains.runtime.engine import repogit
        res = repogit.repush_archived_bundle(
            repo_key, issue_number, agent_type=agent_type,
            token=_recheck_repush_token(repo_key), open_mr=True,
            origin_task=str(origin_task or ""))
        return res if isinstance(res, dict) else {
            "ok": False, "code": "repush_failed", "reason": "invalid repush result"}
    except Exception as e:  # noqa: BLE001 - 重推异常不伪装成功
        return {"ok": False, "code": "repush_error",
                "reason": f"bundle repush failed: {str(e)[:200]}"}


def pending_recheck_entry(result, skill: str = "") -> dict:
    r = result or {}
    return {"error_code": DELIVERY_PENDING_RECHECK_CODE,
            "code": r.get("code") or DELIVERY_CODE_PR_QUERY_PENDING,
            "timeout_error_code": DELIVERY_TIMEOUT_ERROR_CODE,
            "issue": r.get("issue_number") or 0,
            "repo_key": r.get("repo_key") or "",
            "agent_type": r.get("agent_type") or "coding",
            "message": r.get("reason") or "",
            "next_step": r.get("next_step") or PENDING_RECHECK_NEXT_STEP,
            "retryable": bool(r.get("retryable", True)),
            "suggested_action": r.get("suggested_action") or DELIVERY_TIMEOUT_SUGGESTED_ACTION,
            "recheck_rounds": 0,
            "max_rounds": _delivery_recheck_max_rounds(),
            "skill": skill or ""}


def _no_pr_recheck_result(num: int, bundle_path: str, repush_info: dict,
                          repush_attempted: bool, rounds: int, max_rounds: int | None,
                          terminal: bool) -> dict:
    """构造仍无关联 PR 的复核结果（有界轮次与终态的唯一出口）。"""
    res = {"delivered": False, "code": DELIVERY_CODE_NO_LINKED_PR, "prs": [],
           "bundle_path": bundle_path or "",
           "repush_attempted": bool(repush_attempted), "repush": repush_info or {},
           "recheck_rounds": rounds, "max_rounds": max_rounds,
           "terminal": terminal,
           "terminal_code": DELIVERY_RECHECK_TERMINAL_CODE}
    if bundle_path:
        reason = (f"Issue #{num} 复核仍无关联 PR"
                  f"（存在归档 bundle，第 {rounds}/{max_rounds} 轮）")
        if repush_info:
            if repush_info.get("ok"):
                reason += (f"；已凭 bundle 重推分支 "
                           f"{repush_info.get('branch') or '-'}"
                           f"（already={bool(repush_info.get('already'))}）")
            else:
                reason += (f"；bundle 重推失败（"
                           f"{repush_info.get('code') or '-'}: "
                           f"{repush_info.get('reason') or ''}）")
        elif repush_attempted:
            reason += "；已尝试 bundle 重推但未产生可复核结果"
        if terminal:
            next_step = RECHECK_TERMINAL_NEXT_STEP
            reason += f"；已达复核上限，转终态：{next_step}"
        elif repush_info.get("ok"):
            next_step = "确认已重推分支并创建关联 Issue 的 PR"
        else:
            next_step = PENDING_RECHECK_NEXT_STEP
        res.update(reason=reason, next_step=next_step)
        return res
    reason = (f"Issue #{num} 复核仍无关联 PR 且无归档 bundle"
              f"（第 {rounds}/{max_rounds} 轮）")
    next_step = RECHECK_TERMINAL_NEXT_STEP if terminal else PENDING_RECHECK_NEXT_STEP
    if terminal:
        reason += f"；已达复核上限，转终态：{next_step}"
    res.update(reason=reason, next_step=next_step)
    return res


def _recheck_after_repush(repo_key: str, num: int, agent_type: str,
                          entry: dict, bundle_path: str,
                          max_rounds: int | None, origin_task: str = "") -> tuple:
    """存在归档 bundle 时按记录尝试一次 repush；返回 (repush_info, 成功结果或 None)。"""
    repush_info = entry.get("repush_result")
    repush_info = dict(repush_info) if isinstance(repush_info, dict) else {}
    repush_attempted = bool(entry.get("repush_attempted"))
    if not repush_attempted:
        repush_info = _recheck_attempt_repush(
            repo_key, num, agent_type, origin_task=origin_task)
        repush_attempted = True
        if repush_info.get("ok"):
            try:
                prs2, err2 = find_delivery_prs(repo_key, num)
            except Exception:  # noqa: BLE001 - 重推后复查异常不判成功
                prs2, err2 = [], ""
            if not err2 and prs2:
                numbers = _pr_numbers(prs2)
                return repush_info, {
                    "delivered": True, "code": "",
                    "reason": "复核通过（归档 bundle 重推后关联 PR 可见）",
                    "prs": numbers, "bundle_path": bundle_path,
                    "repush_attempted": True, "repush": repush_info,
                    "recheck_rounds": _recheck_entry_rounds(entry),
                    "max_rounds": max_rounds,
                    "terminal": False}
    return repush_info, None


def recheck_pending_delivery(entry, origin_task: str = "") -> dict:
    """复核钩子：按落库的待复核记录重跑 PR 查询。

    ``entry`` 取自 ``agent_tasks.errors`` 中 ``error_code=CODING_DELIVERY_RECHECK_PENDING``
    的项，由清扫调度（``delivery_verify.recheck_pending_deliveries_once``）逐轮调用，
    运维也可按记录手工重跑。``origin_task`` 是归属该记录的当前任务 id，用于重推开
    PR 时的 outbound ledger 归因。返回 ``{"delivered", "code", "reason", "prs"}``：
    ``delivered=True`` 表示关联 PR 已可见、待复核可结案；仍 pending/失败则保留记录
    并给出原因。

    Issue #7639：仍无关联 PR 时，若存在归档 ``worktree.bundle`` 且尚未尝试过 repush，
    调用一次 ``repush_archived_bundle`` 自愈（成功后再查 PR）；无 PR 的每轮复核都
    累计 ``recheck_rounds``，达上限返回 ``terminal=True`` 由清扫侧落终态——bundle
    重推失败（含 403）同样进入有界轮次，不会永久 pending。
    """
    r = entry or {}
    repo_key = str(r.get("repo_key") or "")
    num = _issue_number_of(r.get("issue"))
    agent_type = str(r.get("agent_type") or "coding").strip() or "coding"
    max_rounds = _delivery_recheck_max_rounds()
    prev_rounds = _recheck_entry_rounds(r)
    if not repo_key or not num:
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": "待复核记录缺少 repo_key/issue，无法复核", "prs": [],
                "recheck_rounds": prev_rounds, "max_rounds": max_rounds,
                "terminal": False}
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": f"复核查询异常：{str(e)[:200]}", "prs": [],
                "recheck_rounds": prev_rounds, "max_rounds": max_rounds,
                "terminal": False}
    if err:
        code = (DELIVERY_CODE_PR_QUERY_PENDING
                if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER)
                else DELIVERY_CODE_PR_QUERY_FAILED)
        return {"delivered": False, "code": code, "reason": err, "prs": [],
                "recheck_rounds": prev_rounds, "max_rounds": max_rounds,
                "terminal": False,
                "next_step": PENDING_RECHECK_NEXT_STEP
                if code == DELIVERY_CODE_PR_QUERY_PENDING else QUERY_FAILED_NEXT_STEP}
    if prs:
        return {"delivered": True, "code": "", "reason": "复核通过",
                "prs": _pr_numbers(prs), "recheck_rounds": prev_rounds,
                "max_rounds": max_rounds, "terminal": False}

    bundle_path = _recheck_bundle_path(repo_key, num, agent_type)
    repush_info, delivered = {}, None
    if bundle_path:
        repush_info, delivered = _recheck_after_repush(
            repo_key, num, agent_type, r, bundle_path, max_rounds,
            origin_task=origin_task)
        if delivered:
            return delivered
    repush_attempted = bool(bundle_path) and (
        bool(r.get("repush_attempted")) or bool(repush_info))
    rounds = prev_rounds + 1
    # F8: max_rounds=None 时永不转终态（功能禁用）
    _terminal = bool(max_rounds is not None and rounds >= max_rounds)
    return _no_pr_recheck_result(
        num, bundle_path, repush_info, repush_attempted, rounds,
        max_rounds, _terminal)


@contextlib.contextmanager
def _default_recheck_cursor():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _commit_cursor(cursor, commit=None) -> None:
    try:
        if commit is not None:
            commit()
            return
        _conn = getattr(cursor, "connection", None)
        if _conn is not None:
            _conn.commit()
            return
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.commit()
    except Exception as e:
        log.debug(f"delivery verify: recheck commit failed: {e}")


def _dt_age_minutes(s: str | None, now: float | None = None) -> float | None:
    if not s:
        return None
    from datetime import datetime, timezone
    txt = str(s).strip()
    dt = None
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        dt = None
    if dt is None:
        for _fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(txt, _fmt)
                break
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    _now = now if now is not None else time.time()
    age = (_now - dt.timestamp()) / 60.0
    if age < 0:
        return 0.0
    return age


def _recheck_last_snapshot(it: dict, out: dict, now_iso: str) -> None:
    """把本轮复核的 last_* 观测字段写到待复核记录。"""
    it["recheck_last_at"] = now_iso
    it["recheck_last_code"] = out.get("code") or ""
    it["recheck_last_reason"] = out.get("reason") or ""


def _apply_recheck_outcome(it: dict, out: dict, now_iso: str) -> tuple:
    """把单条复核结果写回待复核记录；返回 (changed, newly_resolved)。"""
    if out.get("delivered"):
        was_pending = it.get("error_code") == DELIVERY_PENDING_RECHECK_CODE
        it["resolved_error_code"] = DELIVERY_RECHECK_RESOLVED_CODE
        it["error_code"] = DELIVERY_RECHECK_RESOLVED_CODE
        it["code"] = ""
        it["resolved_prs"] = out.get("prs") or []
        it["message"] = f"复核通过：关联 PR {out.get('prs') or []}"
        it["recheck_last_at"] = now_iso
        if out.get("bundle_path"):
            it["bundle_path"] = out.get("bundle_path")
        if out.get("repush"):
            it["repush_attempted"] = True
            it["repush_result"] = _recheck_repush_summary(out.get("repush"))
        return True, was_pending
    if out.get("repush_attempted"):
        it["repush_attempted"] = True
        if out.get("repush"):
            it["repush_result"] = _recheck_repush_summary(out.get("repush"))
    if out.get("code") == DELIVERY_CODE_NO_LINKED_PR:
        rounds = int(out.get("recheck_rounds") or 0)
        it["bundle_path"] = out.get("bundle_path") or ""
        it["recheck_rounds"] = rounds
        it["max_rounds"] = out.get("max_rounds") if out.get("max_rounds") is not None else _delivery_recheck_max_rounds()
        _recheck_last_snapshot(it, out, now_iso)
        it["message"] = out.get("reason") or ""
        it["next_step"] = out.get("next_step") or PENDING_RECHECK_NEXT_STEP
        _mr = it["max_rounds"]
        if out.get("terminal") or (_mr is not None and rounds >= int(_mr)):
            it["error_code"] = DELIVERY_RECHECK_TERMINAL_CODE
            it["terminal"] = True
            it["terminal_code"] = DELIVERY_RECHECK_TERMINAL_CODE
            it["terminal_reason"] = out.get("reason") or ""
            it["next_step"] = (out.get("next_step")
                               or RECHECK_TERMINAL_NEXT_STEP)
            it["message"] = out.get("reason") or ""
        return True, False
    changed = bool(out.get("repush_attempted"))
    if out.get("code") in (DELIVERY_CODE_PR_QUERY_PENDING,
                           DELIVERY_CODE_PR_QUERY_FAILED):
        _recheck_last_snapshot(it, out, now_iso)
        if out.get("next_step"):
            it["next_step"] = out["next_step"]
        changed = True
    return changed, False


def _record_recheck_terminal_notice(task_id: str, it: dict) -> None:
    """把待复核终态落成事件，让任务/事件侧可见终态码与可操作下一步。"""
    repo_key = str(it.get("repo_key") or "")
    issue = str(it.get("issue") or "").lstrip("#")
    if not repo_key or not issue:
        return
    reason = str(it.get("terminal_reason") or it.get("message") or "")
    next_step = str(it.get("next_step") or RECHECK_TERMINAL_NEXT_STEP)
    try:
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key, event_type="delivery_recheck_terminal",
            title=f"delivery recheck terminal: issue #{issue} "
                  f"{it.get('agent_type') or ''}".strip(),
            issue_id=f"#{issue}",
            agent_type=str(it.get("agent_type") or ""),
            source="runtime",
            summary=f"{reason}；下一步：{next_step}",
            payload={"error_code": DELIVERY_RECHECK_TERMINAL_CODE,
                     "terminal_code": DELIVERY_RECHECK_TERMINAL_CODE,
                     "terminal_reason": reason,
                     "next_step": next_step,
                     "recheck_rounds": int(it.get("recheck_rounds") or 0),
                     "max_rounds": int(it.get("max_rounds") or 0),
                     "bundle_path": str(it.get("bundle_path") or ""),
                     "repush_result": it.get("repush_result") or {},
                     "task_id": str(task_id or "")},
            idempotency_key=(f"delivery-recheck-terminal:{repo_key}:{issue}:"
                             f"{task_id or '-'}"),
        )
    except Exception as e:  # noqa: BLE001 - 事件记录失败不阻断清扫落库
        log.warning(f"delivery verify: terminal notice failed task={task_id}: {e}")


def recheck_pending_deliveries_once(*, cursor_factory=None, limit: int = 50,
                                   window_hours: int | None = None,
                                   scan_limit: int | None = None,
                                   commit=None) -> int:
    factory = cursor_factory or _default_recheck_cursor
    _scan = int(scan_limit) if scan_limit and scan_limit > 0 else int(limit)
    resolved = 0
    try:
        from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
        with factory() as c:
            rows = c.execute(
                "SELECT id, errors, completed_at FROM agent_tasks WHERE errors LIKE ? "
                "ORDER BY completed_at DESC LIMIT ?",
                (f"%{DELIVERY_PENDING_RECHECK_CODE}%", _scan)).fetchall()
        now = time.time()
        candidates = []
        for tid, raw, _completed_at in (rows or []):
            if window_hours is not None:
                _age = _dt_age_minutes(_completed_at, now)
                if _age is not None and _age > window_hours * 60:
                    continue
            candidates.append((tid, raw))
            if len(candidates) >= limit:
                break
        for tid, raw in candidates:
            changed = False
            newly_resolved = 0
            newly_terminal = []
            try:
                items = parse_task_errors(raw)
                for it in items:
                    if (not isinstance(it, dict)
                            or it.get("error_code") != DELIVERY_PENDING_RECHECK_CODE):
                        continue
                    out = recheck_pending_delivery(it, origin_task=str(tid or ""))
                    changed_item, resolved_item = _apply_recheck_outcome(
                        it, out, _recheck_now_iso())
                    if resolved_item:
                        newly_resolved += 1
                    if it.get("error_code") == DELIVERY_RECHECK_TERMINAL_CODE:
                        newly_terminal.append(dict(it))
                    changed = changed or changed_item
                if not changed:
                    continue
                with factory() as c:
                    c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                              (json.dumps(items, ensure_ascii=False), tid))
                    _commit_cursor(c, commit)
                resolved += 1
                log.info(f"delivery verify: pending recheck resolved task={tid}")
                # F14: record terminal notices on success path (was only in except)
                for term in newly_terminal:
                    _record_recheck_terminal_notice(tid, term)
            except Exception as e:  # noqa: BLE001 - 单行失败不中断整轮
                for term in newly_terminal:
                    _record_recheck_terminal_notice(tid, term)
                log.warning(f"delivery verify: recheck task={tid} failed: {e}")
    except Exception as e:
        log.warning(f"delivery verify: pending recheck sweep failed: {e}")
    return resolved


def _recheck_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _recheck_repush_summary(repush) -> dict:
    """repush 结果裁剪成可落库摘要（不把 runs 全量写进 errors）。"""
    r = repush or {}
    return {k: r.get(k) for k in ("ok", "code", "reason", "branch", "head",
                                  "pushed", "already", "mr") if k in r}


def not_delivered_message(result) -> str:
    r = result or {}
    code = str(r.get("code") or "")
    if code == DELIVERY_CODE_PR_QUERY_PENDING:
        head = f"⚠️ 交付未核验（{DELIVERY_TIMEOUT_ERROR_CODE}）：PR 查询超时"
    elif code in (DELIVERY_CODE_NO_LINKED_PR, DELIVERY_CODE_ZERO_DELIVERY):
        head = "⚠️ 已确认无关联 PR，Coding 未交付"
    else:
        head = f"⚠️ {DELIVERY_NOT_DELIVERED_PREFIX}"
    msg = f"{head}：{r.get('reason') or ''}"
    next_step = str(r.get("next_step") or "").strip()
    if next_step:
        msg += f"（下一步：{next_step}）"
    return msg


def delivery_verify_skills() -> tuple:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_SKILLS) or "").strip()
    if not raw:
        return DEFAULT_DELIVERY_VERIFY_SKILLS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_DELIVERY_VERIFY_SKILLS


def is_a2a_entered(event_type) -> bool:
    return str(event_type or "").strip().lower() == A2A_ENTRY_EVENT_TYPE


def delivery_verify_override() -> bool | None:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_ENABLED) or "").strip().lower()
    if not raw:
        return None
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def delivery_verify_enabled() -> bool:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_ENABLED) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _load_pipeline_delivery_context(repo_key: str, agent_name: str,
                                    scene_id: str, user_id=0) -> tuple:
    pipeline = {}
    node = {}
    if not scene_id:
        return pipeline, node
    try:
        from src.domains.mgmt.public import (
            get_node_by_tag, get_pipeline_config,
        )
        pipeline = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        node = get_node_by_tag(
            scene_id, agent_name, repo_key=repo_key, user_id=user_id or 0) or {}
    except Exception as e:
        log.warning(f"delivery_mode: load pipeline context failed "
                    f"scene={scene_id}: {e}")
    return pipeline, node


def _load_skill_delivery_declaration(skill_name: str = "", skill_id=0, cwd: str = "",
                                     skill_path: str = "") -> dict:
    resolved_path = skill_path
    if skill_id and not resolved_path:
        try:
            from src.domains.mgmt.public import get_skill_path
            resolved_path = get_skill_path(skill_id) or ""
        except Exception as e:
            log.warning(f"delivery_mode: resolve skill path failed "
                        f"skill_id={skill_id}: {e}")
    return load_skill_delivery_declaration(
        skill_name=skill_name, cwd=cwd, skill_path=resolved_path)


def _record_delivery_mode_obs(declared: dict, outcome: str) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_delivery_mode
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        mode = normalize_delivery_mode(
            declared.get(DELIVERY_MODE_FIELD)) or DEFAULT_DELIVERY_MODE
        src = str(declared.get(DELIVERY_MODE_SOURCE_FIELD) or "default")
        with feature_span("delivery_verify.mode_resolved",
                          {"mode": mode, "outcome": outcome, "source": src}):
            with feature_profile({"feature": "delivery_verify",
                                  "operation": "mode_resolved"}):
                record_delivery_mode(mode, outcome)
        log.info(f"delivery_mode resolved mode={mode} outcome={outcome} "
                 f"source={src}")
    except Exception as e:
        log.debug(f"delivery_mode obs record skipped: {e}")


def resolve_dispatch_delivery_mode(payload, *, repo_key: str = "",
                                   agent_name: str = "coding",
                                   scene_id: str = "", user_id=0,
                                   skill_name: str = "", skill_id=0,
                                   skill_path: str = "", cwd: str = "") -> dict:
    declared = resolve_delivery_mode(payload=payload)
    if declared.get(DELIVERY_MODE_SOURCE_FIELD) != "default":
        _record_delivery_mode_obs(declared, "resolved")
        return declared
    pipeline, node = _load_pipeline_delivery_context(
        repo_key, agent_name, scene_id, user_id)
    skill = _load_skill_delivery_declaration(
        skill_name=skill_name, skill_id=skill_id, cwd=cwd, skill_path=skill_path)
    result = resolve_delivery_mode(node=node, pipeline=pipeline, skill=skill)
    _record_delivery_mode_obs(result, "resolved")
    return result


def _event_payload_for_seq(event_seq) -> dict:
    if not event_seq:
        return {}
    try:
        from src.domains.runtime import public as rt_public
        payload = rt_public.event_payload(int(event_seq))
        return payload if isinstance(payload, dict) else {}
    except Exception as e:
        log.warning(f"delivery_mode: load event payload seq={event_seq} failed: {e}")
        return {}


def resolve_delivery_mode_for_task(task, payload=None) -> dict:
    task = task if isinstance(task, dict) else {}
    if not isinstance(payload, dict) or not payload:
        payload = _event_payload_for_seq(task.get("event_seq"))
    declared = resolve_delivery_mode(payload=payload)
    if declared.get(DELIVERY_MODE_SOURCE_FIELD) != "default":
        _record_delivery_mode_obs(declared, "resolved")
        return declared
    scene = ""
    user_id = 0
    repo_key = str(task.get("repo_key") or "")
    issue_id = str(task.get("issue_id") or "")
    if repo_key and issue_id:
        try:
            from src.domains.runtime.issue_query import get_issue_scene
            scene_info = get_issue_scene(repo_key, issue_id)
            if isinstance(scene_info, tuple):
                scene = str(scene_info[0] or "")
                user_id = scene_info[1] or 0
            elif isinstance(scene_info, str):
                scene = scene_info
        except Exception as e:
            log.warning(f"delivery_mode: load issue scene failed "
                        f"repo={repo_key} issue={issue_id}: {e}")
    pipeline, node = _load_pipeline_delivery_context(
        repo_key, str(task.get("agent_type") or "coding"), scene, user_id)
    skill = _load_skill_delivery_declaration(
        skill_name=str(task.get("skill") or payload.get("skill_name") or ""),
        skill_id=payload.get("skill_id") or 0,
        cwd=str(task.get("cwd") or ""))
    result = resolve_delivery_mode(node=node, pipeline=pipeline, skill=skill)
    _record_delivery_mode_obs(result, "resolved")
    return result


def delivery_verify_applies(agent_type: str, skill: str,
                            entered_via_a2a: bool = False,
                            delivery_mode: str = "") -> bool:
    mode = normalize_delivery_mode(delivery_mode) or DEFAULT_DELIVERY_MODE
    if (agent_type or "").strip().lower() != "coding":
        return False
    s = (skill or "").strip().lower()
    if s in DISPATCH_ONLY_SKILLS or mode == DELIVERY_MODE_DISPATCH_ONLY:
        return False
    override = delivery_verify_override()
    if override is False:
        return False
    if entered_via_a2a:
        return True
    if not s:
        log.warning("delivery verify: empty skill for coding task; "
                    "skip verification (fail-open)")
        return False
    if override is True:
        return s in delivery_verify_skills()
    return False


def _effective_delivery_mode(declared: str) -> str:
    return normalize_delivery_mode(declared) or DEFAULT_DELIVERY_MODE


def _issue_text(issue_id) -> str:
    return str(issue_id or "").strip().lstrip("#")


def is_pr_subscription_issue_id(issue_id) -> bool:
    return _issue_text(issue_id).lower().startswith("pr")


def _issue_number_of(issue_id):
    if is_pr_subscription_issue_id(issue_id):
        return 0
    from src.kernel.issue_ident import is_actionable_issue_number, native_issue_number
    num = native_issue_number(_issue_text(issue_id))
    if not is_actionable_issue_number(num):
        return 0
    return num


def _find_delivery_prs_now(repo_key: str, issue_number):
    from src.domains.runtime.issues_center import _pr_related_issue_refs, _pr_vcs_client

    client = _pr_vcs_client(repo_key)
    if client is None:
        return [], "仓库未配置 bot token，无法查询托管平台 PR"
    _lookup = getattr(client, "list_prs_for_issue", None)
    try:
        if callable(_lookup) and isinstance(issue_number, int):
            resp = _lookup(issue_number, head=f"feat/issue-{issue_number}",
                           max_pages=DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES)
        else:
            resp = client.list_prs(state="all")
    except Exception as e:
        return [], f"PR 查询异常：{str(e)[:200]}"
    if isinstance(resp, dict):
        _code = str(resp.get("error_code") or "")
        _detail = str(resp.get("error") or resp)[:200]
        if _code in DELIVERY_RETRYABLE_ERROR_CODES:
            return [], f"{DELIVERY_QUERY_RETRYABLE_MARKER}（{_code}）：{_detail}"
        return [], f"PR 查询失败：{_detail}"
    matched = []
    for pr in (resp or []):
        if isinstance(pr, dict) and issue_number in _pr_related_issue_refs(pr):
            matched.append(pr)
    return matched, ""


def find_delivery_prs(repo_key: str, issue_number):
    timeout = _verify_timeout_seconds()
    attempts = _delivery_attempts()
    base_backoff = _delivery_backoff_seconds()
    budget = _delivery_total_budget_seconds()
    slow_threshold = _delivery_slow_query_seconds()
    started = time.monotonic()
    err = ""
    for attempt in range(1, attempts + 1):
        remaining = budget - (time.monotonic() - started)
        if attempt > 1:
            delay = min(base_backoff * (2 ** (attempt - 2)), max(remaining, 0.0))
            if delay > 0:
                time.sleep(delay)
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                log.warning(f"delivery verify: retry budget exhausted repo={repo_key} "
                            f"issue=#{issue_number} after attempt={attempt - 1}")
                break
        box = {}

        def _run(_box=box):
            try:
                _box["result"] = _find_delivery_prs_now(repo_key, issue_number)
            except Exception as e:
                _box["error"] = e

        attempt_started = time.monotonic()
        t = threading.Thread(target=_run, name="delivery-verify-prs", daemon=True)
        t.start()
        join_for = min(timeout, max(remaining, 0.0))
        t.join(join_for)
        elapsed = time.monotonic() - attempt_started
        if elapsed >= slow_threshold:
            log.warning(f"delivery verify: slow pr lookup repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt} elapsed={elapsed:.1f}s "
                        f"threshold={slow_threshold:g}s")
            _bump_slow_query_metric(repo_key)
        if t.is_alive():
            err = f"{DELIVERY_QUERY_TIMEOUT_MARKER}（>{join_for:g}s，第 {attempt} 次）"
            log.warning(f"delivery verify: pr lookup timeout repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt}/{attempts}")
            if attempt >= attempts:
                break
            t.join(max(budget - (time.monotonic() - started), 0.0))
            if t.is_alive():
                log.warning(f"delivery verify: abandon retries, prior pr lookup still "
                            f"running repo={repo_key} issue=#{issue_number} "
                            f"attempt={attempt}")
                break
            continue
        if "error" in box:
            return [], f"PR 查询异常：{str(box['error'])[:200]}"
        prs, qerr = box.get("result") or ([], "")
        if not qerr:
            return prs, ""
        err = qerr
        if qerr.startswith(DELIVERY_QUERY_RETRYABLE_MARKER) and attempt < attempts:
            log.warning(f"delivery verify: retryable query failure repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt}/{attempts}: {qerr}")
            continue
        return [], qerr
    return [], err


def write_denied_markers() -> tuple:
    raw = (os.environ.get(ENV_WRITE_DENIED_MARKERS) or "").strip()
    if not raw:
        return DEFAULT_WRITE_DENIED_MARKERS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_WRITE_DENIED_MARKERS


def _env_float(name: str, default: float, minimum: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def git_probe_timeout_seconds() -> float:
    return _env_float(ENV_GIT_PROBE_TIMEOUT, CODEARTS_GIT_PROBE_TIMEOUT_SECONDS, 1.0)


def commit_clock_tolerance_seconds() -> int:
    return int(_env_float(ENV_COMMIT_CLOCK_TOLERANCE, COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS, 0.0))


def has_write_denied_evidence(result_text) -> bool:
    text = str(result_text or "").lower()
    if not text:
        return False
    return any(marker in text for marker in write_denied_markers())


def _git_probe(workdir: str, *args) -> tuple:
    import subprocess
    try:
        p = subprocess.run(["git", "-C", workdir, *args], capture_output=True,
                           text=True, timeout=git_probe_timeout_seconds())
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"[:200]
    return p.returncode, (p.stdout or "").strip()


def _iso_to_epoch(value) -> float:
    from datetime import datetime, timezone
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _delivery_platform_dirt() -> tuple:
    from src.domains.runtime.engine import repogit as _rg
    return tuple(_rg._DIRT_IGNORE_NAMES), tuple(_rg._DIRT_IGNORE_PREFIXES)


def _porcelain_paths(line: str) -> list:
    s = (line or "")[3:] if len(line or "") > 3 else ""
    out = []
    for part in s.split(" -> "):
        part = part.strip()
        if not part:
            continue
        if part.startswith('"') and part.endswith('"') and len(part) >= 2:
            part = part[1:-1]
        out.append(part)
    return out


def _filter_platform_artifacts(porcelain_lines) -> list:
    names, prefixes = _delivery_platform_dirt()
    kept = []
    for line in porcelain_lines or []:
        if not isinstance(line, str) or not line.strip():
            continue
        paths = _porcelain_paths(line)
        if not paths:
            kept.append(line)
            continue
        is_platform = False
        for p in paths:
            if p in names or any(p.startswith(pr) for pr in prefixes):
                is_platform = True
                break
        if not is_platform:
            kept.append(line)
    return kept


def workdir_has_delivery_evidence(workdir: str, since: str = "") -> tuple:
    wd = str(workdir or "").strip()
    if not wd or not os.path.isdir(wd):
        return False, f"workdir 不可用（{wd or '<empty>'}）"
    _probe_failures = []
    rc, out = _git_probe(wd, "rev-parse", "--is-inside-work-tree")
    if rc == -1:
        _probe_failures.append(out)
    if rc != 0 or out != "true":
        if _probe_failures:
            return False, f"git 探测失败（{_probe_failures[0][:120]}），无法确认工作区交付状态"
        return False, f"workdir 非 git 仓库（{(out or '')[:80]}）"
    rc, out = _git_probe(wd, "status", "--porcelain")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out:
        _real = _filter_platform_artifacts(out.splitlines())
        if _real:
            return True, f"git status 有 {len(_real)} 条改动（过滤平台物化产物后）"
    since_epoch = _iso_to_epoch(since)
    if since_epoch:
        rc, out = _git_probe(wd, "log", "-1", "--format=%H %ct")
        if rc == -1:
            _probe_failures.append(out)
        else:
            _parts = (out or "").split()
            if rc == 0 and len(_parts) >= 2 and _parts[1].isdigit():
                if int(_parts[1]) >= int(since_epoch) - commit_clock_tolerance_seconds():
                    return True, f"本次执行窗口内有 commit {_parts[0][:12]}"
    rc, out = _git_probe(wd, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out.isdigit() and int(out) > 0:
        return True, f"有 {out} 个未推送 commit"
    if _probe_failures:
        return False, (f"git 探测失败（{_probe_failures[0][:120]}），"
                       f"无法确认工作区交付状态")
    return False, "工作区干净且无本次执行产生的 commit"


def detect_codearts_write_denied(result_text, workdir: str = "", engine: str = "",
                                 since: str = "") -> dict:
    result = {"applies": False, "denied": False, "code": "", "reason": "", "evidence": ""}
    eng = str(engine or "").strip().lower()
    if "codearts" not in eng:
        return result
    if "acp" in eng:
        return result
    if not has_write_denied_evidence(result_text):
        return result
    result["applies"] = True
    result["evidence"] = "permission-denied marker in agent output"
    has_evidence, why = workdir_has_delivery_evidence(workdir, since)
    if has_evidence:
        result["reason"] = f"拒绝写证据存在但工作区已有交付（{why}），不判零产出"
        log.info(f"codearts write-denied: not demoting, worktree has evidence ({why})")
        return result
    if why.startswith("git 探测失败"):
        result["denied"] = False
        result["reason"] = f"拒绝写证据存在但 {why}，不降级（避免把探测故障误归因为白名单缺陷）"
        log.warning(f"codearts write-denied: probe failed, not demoting ({why})")
        return result
    result.update(denied=True, code=CODEARTS_WRITE_DENIED_CODE,
                  reason=("输出含拒绝写证据且工作区无 git 改动/commit"
                          f"（{why}）：per-task 写权限白名单未生效，任务零产出"))
    log.warning(f"codearts write-denied detected: {result['reason']}")
    _bump_codearts_write_denied_metric()
    return result


def codearts_write_denied_result(reason: str = "") -> dict:
    _bump_codearts_write_denied_metric()
    return {
        "applies": True,
        "denied": True,
        "code": CODEARTS_WRITE_DENIED_CODE,
        "reason": reason or (
            "codearts 写权限被拒（permission requested）且工作区无 git 改动/commit"
            "（worker 侧核实）：per-task 写权限白名单未生效，任务零产出"),
        "evidence": "worker-reported write_denied",
    }


def is_codearts_write_denied(result) -> bool:
    return bool(result) and result.get("denied") is True


def codearts_write_denied_error_entry(result, skill: str = "") -> dict:
    r = result or {}
    return {"error_code": CODEARTS_WRITE_DENIED_ERROR_CODE,
            "code": r.get("code") or CODEARTS_WRITE_DENIED_CODE,
            "message": r.get("reason") or "",
            "skill": skill or ""}


def codearts_write_denied_message(result) -> str:
    r = result or {}
    return f"⚠️ {CODEARTS_WRITE_DENIED_PREFIX}（{r.get('code') or CODEARTS_WRITE_DENIED_CODE}）：{r.get('reason') or ''}"


def _verify_workspace_artifact(result: dict, workdir: str, since: str = "") -> dict:
    result["workdir"] = str(workdir or "")
    has_evidence, why = workdir_has_delivery_evidence(workdir, since)
    result["evidence"] = why
    if has_evidence:
        result.update(delivered=True, code="", prs=[],
                      delivery_status=DELIVERY_STATUS_VERIFIED,
                      reason=f"工作区有交付证据：{why}")
        return result
    result.update(delivered=False, code=DELIVERY_CODE_ZERO_DELIVERY, prs=[],
                  delivery_status=DELIVERY_STATUS_UNVERIFIED,
                  reason=f"工作区无交付产物/证据（{why}）",
                  next_step=WORKSPACE_ARTIFACT_NEXT_STEP, retryable=False)
    return result


def _verify_manual_publish(result: dict, workdir: str, since: str = "") -> dict:
    result.update(delivered=True, code=DELIVERY_STATUS_PENDING_HUMAN_PUBLISH,
                  delivery_status=DELIVERY_STATUS_PENDING_HUMAN_PUBLISH,
                  pending_human_publish=True, waiting=True, prs=[],
                  workdir=str(workdir or ""), next_step=MANUAL_PUBLISH_NEXT_STEP,
                  reason="人工发布（no-mr）：等待人工完成发布，不判零交付")
    if workdir:
        result["artifact_path"] = str(workdir)
        has_evidence, why = workdir_has_delivery_evidence(workdir, since)
        result["evidence"] = why
        result["has_delivery_evidence"] = bool(has_evidence)
    return result


def _verify_deferred_pr(result: dict, workdir: str = "") -> dict:
    result.update(delivered=True, code=DELIVERY_MODE_DEFERRED_PR,
                  delivery_status=DELIVERY_STATUS_DEFERRED,
                  deferred=True, waiting=True, prs=[],
                  handoff=DELIVERY_HANDOFF_PENDING_REVIEW,
                  next_step=DEFERRED_PR_NEXT_STEP,
                  workdir=str(workdir or ""),
                  reason="同段竞争延后建 PR：转 pending-review 等待，不判零交付")
    return result


def record_delivery_state(repo_key: str, event_seq, result,
                          delivery_mode_source: str = "") -> None:
    if not event_seq or not isinstance(result, dict) or not result.get("applies"):
        return
    status = result.get("delivery_status") or ""
    fields = {
        DELIVERY_MODE_FIELD: result.get("delivery_mode") or DEFAULT_DELIVERY_MODE,
        DELIVERY_MODE_SOURCE_FIELD: (delivery_mode_source
                                     or result.get(DELIVERY_MODE_SOURCE_FIELD) or ""),
        "delivery_status": status,
        "delivery_code": result.get("code") or "",
        "delivery_reason": result.get("reason") or "",
        "delivery_workdir": result.get("workdir") or "",
        "pending_human_publish": status == DELIVERY_STATUS_PENDING_HUMAN_PUBLISH,
        "deferred_pr": status == DELIVERY_STATUS_DEFERRED,
        "delivery_handoff": result.get("handoff") or "",
    }
    try:
        from src.domains.runtime.event_store import merge_event_payload
        merge_event_payload(int(event_seq), fields)
    except Exception as e:
        log.warning(f"delivery verify: record delivery state failed "
                    f"repo={repo_key} seq={event_seq}: {e}")


def verify_coding_delivery(repo_key: str, issue_id, agent_type: str, skill: str,
                           entered_via_a2a: bool = False, delivery_mode=None,
                           workdir: str = "", since: str = "") -> dict:
    declared = normalize_delivery_mode(delivery_mode) or DEFAULT_DELIVERY_MODE
    result = {"applies": False, "delivered": True, "code": "", "reason": "",
              "next_step": "", "prs": [], "delivery_mode": declared,
              "delivery_status": DELIVERY_STATUS_NOT_REQUIRED}
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a, declared):
        return result
    if is_pr_subscription_issue_id(issue_id):
        log.info(f"delivery verify: skip PR-subscription pseudo issue_id={issue_id!r}")
        return result
    mode = _effective_delivery_mode(declared)
    result["applies"] = True
    result["delivery_mode"] = mode
    result["agent_type"] = agent_type or "coding"
    result["repo_key"] = repo_key
    num = _issue_number_of(issue_id)
    result["issue_number"] = num
    if mode == DELIVERY_MODE_WORKSPACE_ARTIFACT:
        return _verify_workspace_artifact(result, workdir, since)
    if mode == DELIVERY_MODE_MANUAL_PUBLISH:
        return _verify_manual_publish(result, workdir, since)
    if mode == DELIVERY_MODE_DEFERRED_PR:
        return _verify_deferred_pr(result, workdir)
    if not num:
        result.update(delivered=False, code=DELIVERY_CODE_NO_ISSUE_NUMBER,
                      delivery_status=DELIVERY_STATUS_UNVERIFIED,
                      reason="无关联需求编号，无法核实关联 PR",
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=False)
        log.info(f"delivery verify: no issue number for skill={skill} issue_id={issue_id!r}")
        return result
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED,
                      delivery_status=DELIVERY_STATUS_UNVERIFIED,
                      reason=f"交付核实异常：{str(e)[:200]}",
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=True,
                      suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION)
        log.warning(f"delivery verify: query error repo={repo_key} issue=#{num}: {e}")
        return result
    if err:
        if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER):
            result.update(delivered=False, pending_recheck=True,
                          code=DELIVERY_CODE_PR_QUERY_PENDING,
                          delivery_status=DELIVERY_STATUS_UNVERIFIED,
                          error_code=DELIVERY_TIMEOUT_ERROR_CODE,
                          retryable=True,
                          suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION,
                          next_step=PENDING_RECHECK_NEXT_STEP,
                          reason=f"{err}，已重试并转待复核（不计失败），请复核 Issue #{num} 关联 PR")
            log.error(f"delivery verify: query timeout repo={repo_key} issue=#{num} "
                      f"skill={skill} -> pending recheck: {err}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED,
                      delivery_status=DELIVERY_STATUS_UNVERIFIED,
                      reason=err,
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=True,
                      suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION)
        log.error(f"delivery verify: query failed repo={repo_key} issue=#{num}: {err}")
        return result
    if not prs:
        if entered_via_a2a:
            result.update(delivered=False, code=DELIVERY_CODE_ZERO_DELIVERY,
                          delivery_status=DELIVERY_STATUS_UNVERIFIED,
                          reason=f"A2A 进入的 coding 任务在 Issue #{num} 无关联 PR（零交付）",
                          next_step=ZERO_DELIVERY_NEXT_STEP, retryable=False)
            log.warning(f"delivery verify: zero delivery (A2A) repo={repo_key} "
                        f"issue=#{num} skill={skill}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_NO_LINKED_PR,
                      delivery_status=DELIVERY_STATUS_UNVERIFIED,
                      reason=f"Issue #{num} 在托管平台无关联 PR", retryable=False)
        log.warning(f"delivery verify: no linked PR repo={repo_key} issue=#{num} skill={skill}")
        return result
    numbers = _pr_numbers(prs)
    result["prs"] = numbers
    result["delivery_status"] = DELIVERY_STATUS_VERIFIED
    log.info(f"delivery verify: delivered repo={repo_key} issue=#{num} "
             f"prs={numbers} skill={skill}")
    return result


def verify_coding_delivery_safe(repo_key: str, issue_id, agent_type: str, skill: str,
                                entered_via_a2a: bool = False, delivery_mode=None,
                                workdir: str = "", since: str = "") -> dict:
    declared = normalize_delivery_mode(delivery_mode) or DEFAULT_DELIVERY_MODE
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a, declared):
        return {"applies": False, "delivered": True, "code": "", "reason": "",
                "next_step": "", "prs": [], "delivery_mode": declared,
                "delivery_status": DELIVERY_STATUS_NOT_REQUIRED}
    try:
        result = verify_coding_delivery(
            repo_key, issue_id, agent_type, skill, entered_via_a2a,
            delivery_mode=declared, workdir=workdir, since=since)
    except Exception as e:
        log.warning(f"delivery verify: crashed repo={repo_key} issue={issue_id!r} "
                    f"skill={skill} a2a={entered_via_a2a}: {e}")
        result = {"applies": True, "delivered": False,
                  "code": DELIVERY_CODE_PR_QUERY_FAILED,
                  "delivery_mode": declared,
                  "delivery_status": DELIVERY_STATUS_UNVERIFIED,
                  "reason": f"交付核实异常：{str(e)[:200]}",
                  "next_step": QUERY_FAILED_NEXT_STEP, "retryable": True,
                  "suggested_action": DELIVERY_TIMEOUT_SUGGESTED_ACTION, "prs": []}
    _bump_delivery_verify_metric(result)
    return result


def verify_task_delivery(task_id) -> dict | None:
    if not task_id:
        return None
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT repo_key, issue_id, agent_type, skill, event_type, "
                "cwd, started_at, event_seq FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
        if not row:
            return None
        (repo_key, issue_id, agent_type, skill, event_type,
         cwd, started_at, event_seq) = row
        if (agent_type or "").strip().lower() != "coding":
            return None
        task_ctx = {"repo_key": repo_key or "", "issue_id": issue_id or "",
                    "agent_type": agent_type or "coding", "event_seq": event_seq or 0,
                    "skill": skill or "", "cwd": cwd or "",
                    "started_at": started_at or ""}
        mode = resolve_delivery_mode_for_task(task_ctx)
        return verify_coding_delivery_safe(
            repo_key or "", issue_id or "", agent_type, skill or "",
            is_a2a_entered(event_type),
            delivery_mode=mode.get(DELIVERY_MODE_FIELD),
            workdir=cwd or "", since=started_at or "")
    except Exception as e:
        log.warning(f"delivery verify: load task {task_id} failed: {e}")
        return None
