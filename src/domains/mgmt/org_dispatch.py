"""组织需求跨仓下派编排（Issue #2112）。

职责：下派批次状态机、目标场景解析、子 Issue 建单（复用
``runtime public create_task_via_issue``）、单目标取消/重试、状态汇总 sweeper。

设计约束（见 docs/issue-2112/plan.md）：
- 建单不复制：一律经 ``create_task_via_issue``，内部身份 + 目标仓库 bot token；
- 幂等双保险：``UNIQUE(dispatch_id, repo_key)`` + 建单侧同名 title 查重；
- 状态推进全部条件更新，sweeper 与人工 cancel/retry 可安全并发。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number, is_actionable_issue_number
from src.kernel.repo_key import from_repo_key, parse_repo_key, repo_key_casefold, to_repo_key
from src.kernel.session_manager import db, db_lock
# Issue #4412（QA 第二轮）：任务终态词汇单源（含 blocked）——mgmt 侧子任务
# task_terminal 判定不再留字面量副本，blocked 子任务终态不漏认。
from src.kernel.task_states import TERMINAL_TASK_STATUSES as TASK_TERMINAL_STATUSES
from src.domains.runtime import public as runtime_public
from src.domains.mgmt.org_repo_map_present import ROLE_MAX_CHARS

# <undecided: 下派提示词裁剪容量，沿用历史实现；待下派提示词回归基线后确认>
DISPATCH_CORE_MAX = 5
DISPATCH_OWNS_MAX = 5
DISPATCH_NOT_OWNS_MAX = 6

# dispatch 状态机
DISPATCH_IN_FLIGHT = ("dispatching", "running", "aggregating")
# Issue #2251：dispatch 终态集合（进入终态即触发一次组织聚合收口）
DISPATCH_TERMINAL = ("completed", "needs_review", "partial_failed", "failed", "cancelled")
# target 状态机
TARGET_IN_FLIGHT = ("pending", "creating", "running")
# Issue #2251：target 终态集合（needs_review = 子任务待人工审核，不再无限 running/超时）
TARGET_TERMINAL = ("completed", "needs_review", "failed", "cancelled")

# Issue #2251：完成判定口径
DONE_WHEN_ISSUE_DONE = "issue_done"
DONE_WHEN_PR_MERGED = "pr_merged"
DONE_WHEN_TASK_TERMINAL = "task_terminal"
DONE_WHEN_CHOICES = (DONE_WHEN_ISSUE_DONE, DONE_WHEN_PR_MERGED, DONE_WHEN_TASK_TERMINAL)
# 子任务按 task_terminal 判定时视为「任务已终态」的 agent_tasks.status
# Issue #4412（QA 第二轮）：终态词汇单源 = kernel.task_states（含 blocked），
# mgmt 侧不再各留一份字面量副本导致 blocked 子任务终态漏认。


# 单目标超时（秒）与 sweeper 周期（秒），环境变量可调
def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default) or default))
    except Exception:
        return default


TARGET_TIMEOUT_SECONDS = _env_int("ORG_DISPATCH_TARGET_TIMEOUT", 7200)
SWEEP_INTERVAL_SECONDS = _env_int("ORG_DISPATCH_SWEEP_INTERVAL", 60)
# 单轮 sweep 的处理上限：避免积压时一次性扫全表、长时间占住 mgmt 请求线程
SWEEP_BATCH_LIMIT = _env_int("ORG_DISPATCH_SWEEP_LIMIT", 200)
# 瞬时 A2A 失败的连续次数上限：retry_count 只由瞬时失败递增（同一条失败事件不重复
# 计数），人工重试把它清零并重新给满预算；达到上限转 needs_review 交人工，
# 不把目标永久钉成 failed。
ORG_DISPATCH_TRANSIENT_RETRY_MAX = _env_int(
    "ORG_DISPATCH_TRANSIENT_RETRY_MAX", 3)
# 单条下派结论上下文上限（默认 64KB）：避免多目标 × 多角色的摘要挤占注入预算
DECISION_MAX_BYTES = _env_int("ORG_DECISION_MAX_BYTES", 65536)
MAX_DISPATCH_TARGETS = _env_int("ORG_DISPATCH_MAX_TARGETS", 20)
# 建子 Issue 的并发度：目标仓库 VCS 调用是网络瓶颈；默认 4，避免打爆上游限流
ORG_DISPATCH_CREATE_CONCURRENCY = max(1, min(8, _env_int("ORG_DISPATCH_CREATE_CONCURRENCY", 4)))

_DISPATCH_COLUMNS = (
    "id, org_id, org_issue_number, org_repo_key, scene_id, status, join_policy, "
    "plan_json, context_json, context_hash, revision, created_by, created_at, updated_at"
)
_TARGET_COLUMNS = (
    "id, dispatch_id, repo_key, scene_id, child_issue_number, child_task_id, status, "
    "done_when, pr_number, error, sre_skipped, attempt_no, attempt_started_seq, "
    "outcome, failure_class, evidence_json, retry_count, last_progress_at, "
    "revision, started_at, finished_at, created_at, updated_at"
)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _error(status: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": status, "error_code": error_code, "message": message},
    )


def _row_dict(c, row) -> dict:
    return dict(zip([d[0] for d in c.description], row))


def _db_now(c) -> str:
    """取数据库当前时间字符串。

    必须用 DB 时间做时间窗比较：MySQL 的 datetime('now') 是服务器本地时区，
    SQLite 是 UTC；应用层 datetime.now()/now(UTC) 会与存量列错位 8 小时。
    """
    try:
        row = c.execute("SELECT datetime('now')").fetchone()
        return str((row or [""])[0] or "")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _shift_db_time(value: str, **kw) -> str:
    try:
        base = datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S")
    except Exception:
        base = datetime.now()
    return (base - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_targets(targets: list[str]) -> list[str]:
    out: list[str] = []
    for raw in targets or []:
        key = to_repo_key(str(raw or "").strip())
        if key and key not in out:
            out.append(key)
    return out


def _normalize_target_scenes(raw: dict[str, str] | None, targets: list[str]) -> dict[str, str]:
    """只保留属于本批 targets 的非空场景推荐。"""
    allowed = set(targets)
    out: dict[str, str] = {}
    for key, value in (raw or {}).items():
        repo_key = to_repo_key(str(key or "").strip())
        scene_id = str(value or "").strip()
        if not repo_key or not scene_id:
            continue
        if repo_key not in allowed:
            log.warning(f"org-dispatch: ignore target_scenes for non-target {repo_key}")
            continue
        out[repo_key] = scene_id
    return out


def _normalize_scene_reasons(raw: dict[str, str] | None,
                             targets: list[str]) -> dict[str, str]:
    allowed = set(targets)
    out: dict[str, str] = {}
    for key, value in (raw or {}).items():
        repo_key = to_repo_key(str(key or "").strip())
        reason = str(value or "").strip()
        if repo_key in allowed and reason:
            out[repo_key] = reason[:500]
    return out


def _issue_url(repo_key: str, issue_number) -> str:
    from src.domains.mgmt import repo_web_urls

    return repo_web_urls.issue_url(repo_key, issue_number)


def _normalize_done_when(value: str, *, allow_default: bool = False) -> str:
    """归一 done_when；非法值在入口拒绝，存量空值按 issue_done 兜底。"""
    raw = str(value or "").strip().lower()
    if not raw and allow_default:
        return DONE_WHEN_ISSUE_DONE
    if raw not in DONE_WHEN_CHOICES:
        raise _error(400, "INVALID_DONE_WHEN",
                     f"done_when must be one of {'/'.join(DONE_WHEN_CHOICES)}")
    return raw


def _target_done_when(t: dict) -> str:
    raw = str((t or {}).get("done_when") or "").strip().lower()
    return raw if raw in DONE_WHEN_CHOICES else DONE_WHEN_ISSUE_DONE


def _terminal_status_for(done_when: str, *, issue_status: str, stage: str,
                         task_status: str, merged: bool,
                         sre_skipped: bool = False,
                         task_agent_type: str = "",
                         pr_number: int = 0,
                         timeout: bool = False,
                         qa_completed: bool = False) -> tuple[str, str]:
    """按 done_when + 证据把子任务状态归一到 target 结果。

    返回 ``(status, error)``；status 为空串表示仍在途。纯函数，便于单测与回归。
    组织下派（sre_skipped）的完成信号是「QA 真正完成」，SRE 继续跑但不阻塞；
    超时不再直接判 failed：有 PR/交付证据进 needs_review，否则也保留可重试语义。
    """
    issue_status = (issue_status or "").strip().lower()
    stage = (stage or "").strip().lower()
    task_status = (task_status or "").strip().lower()

    if issue_status == "cancelled":
        return "cancelled", ""
    if issue_status == "awaiting_input":
        return "needs_review", ""
    if done_when == DONE_WHEN_PR_MERGED:
        if merged:
            return "completed", ""
        if issue_status == "completed":
            return "completed", ""
        if timeout:
            return "needs_review", "timeout: 等待合入超时，待人工确认"
        return "", ""

    if done_when == DONE_WHEN_TASK_TERMINAL:
        if task_status in TASK_TERMINAL_STATUSES:
            if task_status == "completed":
                return "completed", ""
            if task_status == "cancelled":
                return "cancelled", ""
            return "failed", f"task_terminal: 子任务状态 {task_status}"
        if issue_status == "completed" or stage == "done":
            return "completed", ""
        if issue_status == "pending_review":
            return "needs_review", ""
        return "", ""

    # issue_done（默认）
    if issue_status == "completed" or stage == "done":
        return "completed", ""
    if timeout:
        if pr_number > 0:
            return "needs_review", "timeout: 子任务有 PR 但 QA 未完成，待人工确认"
        return "failed", "timeout: 超过单目标最长执行时间"
    if sre_skipped:
        # QA 已交棒给 SRE：SRE 成败不阻塞父收口
        if stage in ("sre", "deploy"):
            return "completed", ""
        # 最新任务可能已是 SRE；QA 完成证据不能只看 latest（否则 SRE 先跑就永不收口）
        if qa_completed:
            return "completed", ""
        if task_agent_type == "qa":
            if task_status == "completed":
                return "completed", ""
            if task_status in ("queued", "running", "started", "active"):
                return "", ""
            # QA failed/cancelled：交人工，不伪装成功
            return "needs_review", f"qa_terminal: {task_status}"
        # QA 尚未开始（issue/coding 还在途）
        return "", ""
    if issue_status == "pending_review":
        return "needs_review", ""
    return "", ""


def _extract_pr_number(payload: dict) -> int:
    """从 PR 事件 payload 提取 PR 号（兼容 GitHub/GitCode 结构）。"""
    if not isinstance(payload, dict):
        return 0
    for key in ("pull_request", "merge_request", "object_attributes"):
        obj = payload.get(key)
        if isinstance(obj, dict):
            for nk in ("number", "iid"):
                raw = obj.get(nk)
                try:
                    num = int(raw)
                except Exception:
                    num = 0
                if num > 0:
                    return num
    for nk in ("pr_number", "number"):
        try:
            num = int(payload.get(nk) or 0)
        except Exception:
            num = 0
        if num > 0:
            return num
    return 0


def _latest_task_status(c, repo_key: str, issue_number) -> str:
    """子 Issue 最新一条 agent_tasks.status（无任务返回空串）。"""
    try:
        return runtime_public.latest_task_status(repo_key, f"#{issue_number}")
    except Exception as exc:
        log.warning(f"org-dispatch: read latest task failed {repo_key}"
                    f"#{issue_number}: {exc}")
        return ""


def _pr_evidence(repo_key: str, issue_number,
                 since_seq: int = 0) -> tuple[bool, int]:
    """子 Issue 的 PR 证据：返回 (是否已合入, PR 号)。

    合入判定只看真实 ``pull_request_merged`` 事件（VCS 权威），PR 号取最近一条
    opened/updated/merged 事件里的编号，供组织 Issue 评论展示。
    """
    try:
        rows = runtime_public.query_events_any(
            "seq, event_type, payload",
            "repo_key=? AND issue_id=? AND event_type IN "
            "('pull_request_opened','pull_request_updated','pull_request_merged')",
            (repo_key, f"#{native_issue_number(issue_number)}"),
            "seq DESC", 20,
        )
    except Exception as exc:
        log.warning(f"org-dispatch: read PR events failed {repo_key}#{issue_number}: {exc}")
        return False, 0
    merged = False
    pr_number = 0
    for _seq, event_type, payload_raw in rows:
        if int(_seq or 0) <= int(since_seq or 0):
            continue
        try:
            payload = json.loads(payload_raw or "{}")
        except Exception:
            payload = {}
        num = _extract_pr_number(payload) if isinstance(payload, dict) else 0
        if event_type == "pull_request_merged":
            merged = True
            pr_number = pr_number or num
        else:
            pr_number = pr_number or num
    return merged, pr_number


def _repo_bot_token(repo_key: str) -> str:
    """取目标仓库 bot token（统一入口：provider 由 repo_key 派生、跳过 session 级）。

    不用 provider 二元分支：gitee/gitlab 等卡驱动平台同样能取到；也不走
    get_gitcode_token（第一优先级是 agent session token，scope 可能受限）。
    """
    try:
        from src.domains.mgmt.user.db import get_repo_bot_token

        return get_repo_bot_token(repo_key) or ""
    except Exception as exc:
        log.warning(f"org-dispatch: load bot token failed repo={repo_key}: {exc}")
        return ""


def _audit(event_type: str, actor_id: str, detail: dict) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit(event_type, user_id=actor_id, operator_id=actor_id, detail=detail)
    except Exception as exc:
        log.warning(f"org-dispatch: audit {event_type} failed: {exc}")


# ---------------------------------------------------------------------------
# 收口 revision / 子任务终态评论 outbox
# ---------------------------------------------------------------------------

def _bump_revision(c, dispatch_id: str, target_id: str = "") -> None:
    """同一次 DB 事务内推进 target/dispatch revision（收口幂等与评论去重的键）。

    只有会改变收口结果或需要新通知的事件才 bump：target 终态变化、重试、取消。
    """
    if target_id:
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET revision=revision+1, "
            "updated_at=datetime('now') WHERE id=?",
            (str(target_id),),
        )
    c.execute(
        "UPDATE grape_t_org_dispatch SET revision=revision+1, "
        "updated_at=datetime('now') WHERE id=?",
        (str(dispatch_id),),
    )


_COMMENT_KIND_TARGET = "target_terminal"
# B2 数值依据（明确业务要求）：只补发最近 24h 内进入终态的 target，避免升级/
# 重启时把历史批次一次性刷成过期通知；24h 覆盖跨日组织的正常收口窗口。
_COMMENT_RECENT_HOURS = 24


def _enqueue_terminal_comments(dispatch_id: str, *, recent_hours: int = _COMMENT_RECENT_HOURS) -> int:
    """为最近进入终态的 target 落一条评论 outbox（幂等，失败不影响收口）。

    - 只通知最近 ``recent_hours`` 内 finished_at 的 target，避免升级/重启时给
      历史终态批次补发一批过期通知；
    - 唯一键 ``(kind, dispatch_id, target_id, revision)`` 保证同一 target 同一
      revision 只发一次；retry/late result 会 bump revision，允许新的终态通知；
    - 发送由独立 worker 完成，评论失败不会回滚 target/dispatch 状态。
    """
    inserted = 0
    with db_lock:
        c = db.cursor()
        cutoff = _shift_db_time(_db_now(c), hours=max(1, int(recent_hours)))
        dispatch = _get_dispatch_row(c, dispatch_id)
        if not dispatch:
            return 0
        targets = _get_target_rows(c, dispatch_id)
        org_repo_key = str(dispatch.get("org_repo_key") or "")
        org_issue = native_issue_number(dispatch.get("org_issue_number") or "")
        for t in targets:
            if str(t.get("status") or "") not in TARGET_TERMINAL:
                continue
            finished = str(t.get("finished_at") or "")
            if finished and finished < cutoff:
                continue
            rev = int(t.get("revision") or 1)
            try:
                c.execute(
                    "INSERT OR IGNORE INTO grape_t_org_dispatch_comment_outbox "
                    "(id, dispatch_id, target_id, kind, revision, target_status, "
                    "org_repo_key, org_issue_number, repo_key, child_issue_number, "
                    "pr_number, error, status) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
                    (
                        uuid.uuid4().hex, str(dispatch_id), str(t.get("id") or ""),
                        _COMMENT_KIND_TARGET, rev, str(t.get("status") or ""),
                        org_repo_key, str(org_issue),
                        str(t.get("repo_key") or ""),
                        str(native_issue_number(t.get("child_issue_number") or "")),
                        int(t.get("pr_number") or 0), str(t.get("error") or "")[:500],
                    ),
                )
                inserted += max(0, int(c.rowcount or 0))
            except Exception as exc:  # noqa: BLE001 - 通知失败不阻断状态机
                log.warning(f"org-dispatch: enqueue comment failed dispatch={dispatch_id} "
                            f"target={t.get('id')}: {exc}")
        db.commit()
    return inserted


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _get_dispatch_row(c, dispatch_id: str) -> dict | None:
    c.execute(f"SELECT {_DISPATCH_COLUMNS} FROM grape_t_org_dispatch WHERE id=?", (dispatch_id,))
    row = c.fetchone()
    return _row_dict(c, row) if row else None


def _get_target_rows(c, dispatch_id: str) -> list[dict]:
    c.execute(
        f"SELECT {_TARGET_COLUMNS} FROM grape_t_org_dispatch_target WHERE dispatch_id=? "
        "ORDER BY created_at, repo_key",
        (dispatch_id,),
    )
    return [_row_dict(c, r) for r in c.fetchall()]


def _get_target_row(c, dispatch_id: str, repo_key: str) -> dict | None:
    c.execute(
        f"SELECT {_TARGET_COLUMNS} FROM grape_t_org_dispatch_target "
        "WHERE dispatch_id=? AND repo_key=?",
        (dispatch_id, repo_key),
    )
    row = c.fetchone()
    return _row_dict(c, row) if row else None


def _dispatch_join_policy(d: dict) -> str:
    raw = str((d or {}).get("join_policy") or "qa_all_success").strip().lower()
    return raw if raw in ("qa_all_success", "all_success",
                          "none_failed_min_one_success", "all_terminal") else "qa_all_success"


def _dispatch_payload(d: dict) -> dict:
    plan = {}
    try:
        plan = json.loads(d.get("plan_json") or "{}")
    except Exception:
        plan = {}
    context = {}
    try:
        context = json.loads(d.get("context_json") or "{}")
    except Exception:
        context = {}
    return {
        "dispatch_id": str(d["id"] or ""),
        "id": str(d["id"] or ""),
        "org_id": str(d["org_id"] or ""),
        "org_issue_number": native_issue_number(d["org_issue_number"]),
        "org_repo_key": d["org_repo_key"] or "",
        "scene_id": d["scene_id"] or "",
        "status": d["status"],
        "join_policy": _dispatch_join_policy(d),
        "targets_requested": plan.get("targets") or [],
        "target_scenes": plan.get("target_scenes") or {},
        "scene_reasons": plan.get("scene_reasons") or {},
        "title": plan.get("title") or "",
        "context": context,
        "context_hash": d["context_hash"] or "",
        "revision": int(d.get("revision") or 1),
        "created_by": str(d["created_by"] or ""),
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
    }


def _target_payload(t: dict, dispatch_payload: dict | None = None) -> dict:
    scene_id = t["scene_id"] or ""
    scene_name = ""
    if scene_id:
        try:
            from src.domains.mgmt.pipeline_config import get_pipeline_config

            cfg = get_pipeline_config(scene_id, repo_key=t["repo_key"]) or {}
            scene_name = str(cfg.get("display_name") or cfg.get("name") or "")
        except Exception:
            scene_name = ""
    payload = {
        "repo_key": t["repo_key"],
        "scene_id": scene_id,
        "scene_name": scene_name,
        "child_issue_number": native_issue_number(t["child_issue_number"]),
        "child_task_id": int(t["child_task_id"] or 0),
        "status": t["status"],
        "done_when": t.get("done_when") or DONE_WHEN_ISSUE_DONE,
        "pr_number": int(t["pr_number"] or 0),
        "error": t["error"] or "",
        "sre_skipped": bool(int(t.get("sre_skipped") or 0)),
        "attempt_no": int(t.get("attempt_no") or 1),
        "outcome": t.get("outcome") or "",
        "failure_class": t.get("failure_class") or "",
        "retry_count": int(t.get("retry_count") or 0),
        "last_progress_at": t.get("last_progress_at") or "",
        "revision": int(t.get("revision") or 1),
        "started_at": t["started_at"],
        "finished_at": t["finished_at"],
    }
    if dispatch_payload:
        requested = (dispatch_payload.get("target_scenes") or {}).get(t["repo_key"]) or ""
        reason = (dispatch_payload.get("scene_reasons") or {}).get(t["repo_key"]) or ""
        if requested:
            payload["scene_requested"] = requested
        if reason:
            payload["scene_reason"] = reason
    return payload


def get_dispatch_detail(org_id: str, dispatch_id: str) -> dict:
    with db_lock:
        c = db.cursor()
        d = _get_dispatch_row(c, dispatch_id)
        if not d or str(d["org_id"] or "") != str(org_id):
            raise _error(404, "ORG_REPO_NOT_FOUND", "Dispatch not found")
        targets = _get_target_rows(c, dispatch_id)
    payload = _dispatch_payload(d)
    payload["targets"] = [_target_payload(t, payload) for t in targets]
    return payload


def get_dispatch_creator(org_id: str, dispatch_id: str) -> str:
    """批次创建者 user id（归属事实，供取消/重试的创建者豁免判定）。

    返回空串表示「无所属组织批次」或「批次未记录创建者」——两种情况调用方都
    不得放开创建者豁免，只能按管理员侧权限判定（历史批次无归属事实可依）。
    """
    with db_lock:
        c = db.cursor()
        d = _get_dispatch_row(c, str(dispatch_id))
    if not d or str(d["org_id"] or "") != str(org_id):
        return ""
    return str(d["created_by"] or "")


def get_dispatch_snapshot(dispatch_id: str) -> dict:
    """只读快照（dispatch + targets），供聚合收口/引擎终态钩子复用。"""
    with db_lock:
        c = db.cursor()
        d = _get_dispatch_row(c, str(dispatch_id))
        if not d:
            return {}
        targets = _get_target_rows(c, str(dispatch_id))
    payload = _dispatch_payload(d)
    payload["targets"] = [_target_payload(t, payload) for t in targets]
    return payload


def list_dispatches(org_id: str, limit: int = 50, offset: int = 0,
                    org_issue_number: str = "", org_repo_key: str = "") -> dict:
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    where = "org_id=?"
    params: list = [org_id]
    if str(org_issue_number or "").strip():
        where += " AND org_issue_number=?"
        params.append(str(org_issue_number).strip())
    # 需求详情按「当前仓库 + 当前 issue」双键定位批次：同一组织下不同关联仓库
    # 常有相同的 issue_number，只按编号查会把别仓批次串到本仓需求上。
    # 比较走 repo_key_casefold（与仓库判定的同一口径），精确串匹配会让大小写/前缀
    # 写法差异过滤成 0 条，把有效批次静默显示成「暂无派发记录」。
    if str(org_repo_key or "").strip():
        where += " AND LOWER(org_repo_key)=?"
        params.append(repo_key_casefold(str(org_repo_key).strip()))
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT COUNT(*) FROM grape_t_org_dispatch WHERE {where}", tuple(params))
        total = int((c.fetchone() or [0])[0] or 0)
        c.execute(
            f"SELECT {_DISPATCH_COLUMNS} FROM grape_t_org_dispatch WHERE {where} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset),
        )
        rows = [_row_dict(c, r) for r in c.fetchall()]
    items = []
    counts: dict[str, int] = {}
    if rows:
        ids = [str(d["id"] or "") for d in rows]
        placeholders = ",".join("?" * len(ids))
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT dispatch_id, COUNT(*) FROM grape_t_org_dispatch_target "
                f"WHERE dispatch_id IN ({placeholders}) GROUP BY dispatch_id",
                tuple(ids),
            )
            counts = {str(r[0] or ""): int(r[1] or 0) for r in c.fetchall()}
    for d in rows:
        item = _dispatch_payload(d)
        item["target_count"] = counts.get(str(d["id"] or ""), 0)
        items.append(item)
    return {"items": items, "total": total}


# ---------------------------------------------------------------------------
# 场景解析
# ---------------------------------------------------------------------------

def _dispatch_plan(dispatch: dict) -> dict:
    try:
        plan = json.loads(dispatch.get("plan_json") or "{}")
        return plan if isinstance(plan, dict) else {}
    except Exception:
        return {}


def _requested_target_scene(dispatch: dict, repo_key: str) -> str:
    """单个 target 的显式场景：per-target 优先，批次级 scene_id 兼容兜底。"""
    plan = _dispatch_plan(dispatch)
    target_scenes = plan.get("target_scenes") or {}
    if isinstance(target_scenes, dict):
        picked = str(target_scenes.get(repo_key) or "").strip()
        if picked:
            return picked
    return str(dispatch.get("scene_id") or "").strip()


def _resolve_target_scene_detail(repo_key: str, requested_scene_id: str = "",
                                 *, user: dict | None = None,
                                 skip_terminal_sre: bool = False,
                                 precheck_cache: dict | None = None) -> dict:
    """解析目标仓库场景；显式推荐不可执行时回退默认/唯一场景。"""
    from src.domains.mgmt.org_dispatch_scene import resolve_target_scene_detail

    return resolve_target_scene_detail(
        repo_key, requested_scene_id, user=user,
        skip_terminal_sre=skip_terminal_sre,
        precheck_cache=precheck_cache)


def _resolve_target_scene(repo_key: str, requested_scene_id: str = "",
                          *, user: dict | None = None) -> str:
    """4 档解析目标仓库场景；解析不到返回空串（兼容旧调用方）。"""
    resolved = _resolve_target_scene_detail(repo_key, requested_scene_id, user=user)
    return str(resolved.get("scene_id") or "")


def _is_sre_node(node: dict) -> bool:
    if not isinstance(node, dict):
        return False
    tokens = " ".join(str(node.get(k) or "").lower()
                      for k in ("id", "tag", "skill", "name"))
    return "sre" in tokens or "deploy" in tokens


def _scene_ends_with_sre(repo_key: str, scene_id: str) -> bool:
    """判断场景最后一个节点是否为 SRE/部署节点（不复制场景）。"""
    if not scene_id:
        return False
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config

        cfg = get_pipeline_config(scene_id, repo_key=repo_key, use_cache=False) or {}
        nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]
    except Exception as exc:
        log.warning(f"org-dispatch: inspect scene sre failed repo={repo_key} "
                    f"scene={scene_id}: {exc}")
        return False
    return bool(nodes and _is_sre_node(nodes[-1]))



def _child_issue_org_id(repo_key: str, dispatch_org_id: str = "") -> str:
    """子 Issue 所属组织：目标仓库当前托管组织，缺失时回退 dispatch 归属组织。

    子 Issue 落库的 ``issue.org_id`` 由 ``managed_repos.org_id`` 权威决定；正文内嵌的
    ``org_id`` 必须与之一致，否则 ``grape org dispatches context`` 会因组织不匹配而
    无法读取同一批次快照（Issue #4352）。
    """
    org_id = ""
    try:
        from src.domains.mgmt.user.org_db import get_repo_org_id

        org_id = str(get_repo_org_id(repo_key) or "")
    except Exception as exc:  # noqa: BLE001 - 解析失败回退 dispatch 组织，不阻断建单
        log.warning(f"org-dispatch: resolve child org failed repo={repo_key}: {exc}")
    return org_id or str(dispatch_org_id or "")


def _target_scope_md(org_id: str, repo_key: str) -> str:
    """从仓库地图生成目标仓专属职责段，避免每个子单拿到完全相同的泛化描述。"""
    try:
        from src.domains.mgmt.org_repo_map import get_map

        m = get_map(org_id, repo_key) or {}
    except Exception:
        return ""
    if not m or m.get("status") != "ready":
        return ""
    lines = [
        "",
        "## 本仓职责（仓库地图）",
        f"- 定位：{m.get('purpose') or '（未填写）'}",
    ]
    core = [str(x.get("name") or "").strip() for x in (m.get("core_functions") or [])
            if isinstance(x, dict) and str(x.get("name") or "").strip()]
    if core:
        lines.append("- 核心功能：" + "、".join(core[:DISPATCH_CORE_MAX]))
    responsibilities = m.get("core_responsibilities") or {}
    owns = [str(x) for x in (responsibilities.get("owns") or []) if str(x).strip()]
    not_owns = [str(x) for x in (responsibilities.get("not_owns")
                                 or m.get("not_owns") or []) if str(x).strip()]
    role = str(responsibilities.get("role") or "").strip()
    if owns:
        lines.append("- 负责：" + "、".join(owns[:DISPATCH_OWNS_MAX]))
    if not_owns:
        lines.append("- 不负责：" + "、".join(not_owns[:DISPATCH_NOT_OWNS_MAX]))
    if role:
        lines.append("- 组织角色：" + role[:ROLE_MAX_CHARS])
    lines.append("- 只改本仓职责内的部分；跨仓依赖通过组织上下文协调，不要越界修改其他仓库。")
    return "\n".join(lines)


def _child_description(org_repo_key: str, org_issue_number, org_title: str,
                       description: str, context: dict | str | None, *,
                       org_id: str = "", dispatch_id: str = "") -> str:
    full = from_repo_key(org_repo_key)
    lines = [
        f"组织需求来源：{full}#{native_issue_number(org_issue_number)}",
        _issue_url(org_repo_key, org_issue_number),
    ]
    if org_title:
        lines.append(f"组织需求标题：{org_title}")
    if description:
        lines.extend(["", "## 目标范围", description.strip()])
    if org_id and dispatch_id:
        lines.extend([
            "",
            "## 组织上下文",
            "组织硬规则、组织简介/架构、目标仓库目录、需求 brief、下派计划和验收结论"
            "由服务端生成该批次上下文快照，并通常在任务工作区物化为 `.org-context/`"
            "（该目录存在时优先读取其中的 `rules.md` / `architecture.md` / `repos/`）。",
            "若工作区未生成 `.org-context/`，需要完整内容时执行：",
            "",
            "```bash",
            f'grape org dispatches context --org_id "{org_id}" '
            f"--dispatch_id {dispatch_id} --json-out",
            "```",
            "",
            "命令失败时记录返回的 `request_id`，并读取同批次兄弟仓库 Issue 评论作为替代取证。",
            "",
            "优先级：组织硬规则 > 本次任务明确要求 > 目标仓库目录规则 > "
            "目标仓库仓库级规则 > 组织通用规范 > 组织知识/历史经验。",
            "组织硬规则不可被仓库规则或任务要求覆盖；目标仓库自己的 "
            "project-info / 仓库知识仍然有效。",
        ])
    lines.extend(["", "本 Issue 由组织跨仓下派自动创建。"])
    return "\n".join(lines)


def _terminal_dispatches_pending_aggregate(c, limit: int = 200) -> list[int]:
    """终态批次中尚未完成聚合触发的 dispatch id（幂等键 dispatch_id+terminal_status）。

    除「从未抢占」外，也纳入「已抢占但事件 seq 仍为 0」的台账行：进程若在
    收口/触发之间中断，下一次 sweep 可续做；重复执行仍由事件幂等键与评论
    flag 去重。聚合评论实际发送失败（``comment:`` 前缀 error）的行也纳入补发，
    避免组织 Issue 状态已归一但永久缺聚合评论。
    """
    placeholders = ",".join("?" * len(DISPATCH_TERMINAL))
    c.execute(
        "SELECT d.id FROM grape_t_org_dispatch d "
        "LEFT JOIN grape_t_org_dispatch_aggregate a "
        "  ON a.dispatch_id=d.id AND a.terminal_status=d.status "
        f"WHERE d.status IN ({placeholders}) "
        "AND (a.id IS NULL OR a.seq=0 "
        "     OR (a.comment_posted=0 AND a.error LIKE 'comment:%')) "
        "LIMIT ?",
        (*DISPATCH_TERMINAL, max(1, int(limit))),
    )
    return [str(r[0] or "") for r in c.fetchall()]


def _claim_terminal_aggregate(dispatch_id: str, terminal_status: str) -> bool:
    """抢占 (dispatch_id, terminal_status) 幂等键；唯一索引保证只成功一次。

    已存在但 ``seq=0``（抢占后进程中断，事件尚未落库）时允许续做：事件本身
    仍受 ``org_agg:<dispatch_id>:<status>`` 幂等键保护，评论受 comment_posted
    flag 保护，因此重复进入不会产生第二条事件/评论。聚合评论发送失败
    （``comment:`` 前缀 error）时同样允许续做，只补评论、事件撞幂等键去重。
    """
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT OR IGNORE INTO grape_t_org_dispatch_aggregate "
                "(id, dispatch_id, terminal_status, status) VALUES (?,?,?,'pending')",
                (uuid.uuid4().hex, str(dispatch_id), str(terminal_status)),
            )
            claimed = c.rowcount == 1
            if not claimed:
                row = c.execute(
                    "SELECT seq, comment_posted, error FROM grape_t_org_dispatch_aggregate "
                    "WHERE dispatch_id=? AND terminal_status=?",
                    (str(dispatch_id), str(terminal_status)),
                ).fetchone()
                claimed = bool(row) and (
                    int(row[0] or 0) <= 0
                    or (int(row[1] or 0) == 0
                        and str(row[2] or "").startswith("comment:"))
                )
            db.commit()
        except Exception as exc:
            db.rollback()
            log.warning(f"org-dispatch: claim aggregate failed dispatch={dispatch_id} "
                        f"status={terminal_status}: {exc}")
            return False
    return claimed


def _update_aggregate_record(dispatch_id: str, terminal_status: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [str(dispatch_id), str(terminal_status)]
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"UPDATE grape_t_org_dispatch_aggregate SET {cols}, updated_at=datetime('now') "
                "WHERE dispatch_id=? AND terminal_status=?",
                tuple(values),
            )
            db.commit()
    except Exception as exc:
        log.warning(f"org-dispatch: update aggregate record failed dispatch={dispatch_id}: {exc}")


async def _create_child_issue(dispatch: dict, target: dict, *, title: str,
                              org_title: str = "",
                              description: str, context: dict | str | None,
                              actor_id: str, operator_name: str,
                              snapshot_id: int = 0,
                              actor_user: dict | None = None,
                              scene_cache: dict | None = None) -> dict:
    """为单个目标创建/复用子 Issue，返回更新后的 target 行。"""
    repo_key = target["repo_key"]
    requested_scene = _requested_target_scene(dispatch, repo_key)
    import asyncio
    resolved = await asyncio.to_thread(
        _resolve_target_scene_detail, repo_key, requested_scene,
        user=actor_user, skip_terminal_sre=True,
        precheck_cache=scene_cache)
    scene_id = str(resolved.get("scene_id") or "")
    sre_skipped = _scene_ends_with_sre(repo_key, scene_id)
    if not scene_id:
        _warnings = [str(w) for w in (resolved.get("warnings") or []) if str(w).strip()]
        _detail = "；".join(_warnings[:3])
        _msg = "NO_TARGET_SCENE: Target repository has no available scene"
        if _detail:
            _msg = f"{_msg}（{_detail}）"
        return _mark_target_failed(target["id"], _msg[:500])
    log.info(
        f"org-dispatch: target scene resolved dispatch={dispatch.get('id')} "
        f"repo={repo_key} requested={requested_scene or '-'} scene={scene_id} "
        f"source={resolved.get('source') or '-'}")
    token = _repo_bot_token(repo_key)
    if not token:
        return _mark_target_failed(target["id"], "BOT_TOKEN_MISSING: 目标仓库 Bot Token 未配置")

    child_title = f"[Org #{native_issue_number(dispatch['org_issue_number'])}] {title}"
    dispatch_org_id = str(dispatch.get("org_id") or "")
    context_org_id = _child_issue_org_id(repo_key, dispatch_org_id)
    scope_md = _target_scope_md(dispatch_org_id, repo_key)
    child_description = (description or "")
    if scope_md:
        child_description = child_description.rstrip() + "\n" + scope_md
    _child_desc = _child_description(
        dispatch["org_repo_key"], native_issue_number(dispatch["org_issue_number"]),
        org_title or title, child_description, context,
        org_id=context_org_id,
        dispatch_id=str(dispatch.get("id") or ""))
    if sre_skipped:
        _child_desc = _child_desc.rstrip() + (
            "\n\n> 组织下派策略：本子任务照常执行末尾 SRE/部署节点；"
            "其成功或失败不影响父需求的收口（父需求按 QA 完成收口）。")
    body = {
        "repo_key": repo_key,
        "title": child_title,
        "description": _child_desc,
        "assignee": "",
        "scene_id": scene_id,
        "is_subtask_mode": 0,
        "org_context_snapshot_id": str(snapshot_id or ""),
        # 预检容忍末尾 SRE（部署由组织级负责），但不再写执行跳过标记：
        # 子场景 SRE 照常跑；父收口只按 QA 判定（sre_skipped 仅入 target 行）。
        "skip_terminal_sre": False,
        "precheck_skip_terminal_sre": bool(sre_skipped),
    }
    _, owner, _ = parse_repo_key(repo_key)
    internal_user = {
        "id": actor_id,
        "username": owner or operator_name,
        "token": token,
        "auth_type": "internal",
    }

    created = True
    try:
        from src.kernel.otel import feature_span

        with feature_span("org.dispatch.create_child", {
                "repo_key": repo_key,
                "dispatch_id": str(dispatch.get("id") or ""),
                "org_issue": native_issue_number(dispatch.get("org_issue_number")),
        }):
            result = await runtime_public.create_task_via_issue(body, user=internal_user)
        # gitee 的 issue 标识是字符串（IK...）：保持原生形态，禁止 int() 强转。
        issue_number = native_issue_number(result.get("issue_number"))
        created = bool(result.get("created", True))
        task_id = int(result.get("task_id") or result.get("issue_id") or 0)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        reused = detail.get("issue_number") if exc.status_code == 409 else None
        if not reused:
            msg = detail.get("message") or str(exc.detail or exc)
            return _mark_target_failed(target["id"], f"CREATE_FAILED: {msg}"[:500])
        issue_number = native_issue_number(reused)
        task_id = 0
        created = False
        log.info(f"org-dispatch: reuse child issue #{issue_number} repo={repo_key} "
                 f"(duplicate title guard)")
    except Exception as exc:
        log.warning(f"org-dispatch: create child issue failed repo={repo_key}: {exc}")
        return _mark_target_failed(target["id"], f"CREATE_FAILED: {exc}"[:500])

    if not is_actionable_issue_number(issue_number):
        return _mark_target_failed(target["id"], "CREATE_FAILED: 建单结果缺少 issue_number")

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET scene_id=?, child_issue_number=?, child_task_id=?, "
            "status='running', error='', sre_skipped=?, "
            "started_at=datetime('now'), finished_at=NULL, updated_at=datetime('now') "
            "WHERE id=? AND status IN ('pending','creating','running')",
            (scene_id, issue_number, task_id, 1 if sre_skipped else 0, target["id"]),
        )
        db.commit()
        row = _get_target_row(c, str(dispatch["id"] or ""), repo_key)
        if sre_skipped:
            try:
                from src.kernel import org_metrics
                org_metrics.observe_sre_skip("target", "skipped")
            except Exception:
                pass

    if row and row.get("status") == "cancelled":
        # 并发取消已胜出：刚建出的子单不在下派范围内，best-effort 回滚避免孤儿在途
        try:
            if task_id:
                runtime_public.cancel_issue_core(task_id, user_id=None)
        except Exception as exc:
            log.warning(f"org-dispatch: cancel orphan child {repo_key}#{issue_number} "
                        f"failed: {exc}")
        return row

    # 子单侧可读标记（跨仓权威关联仍在 grape_t_org_dispatch_target）
    try:
        from src.api.session_store import set_parent_issue

        set_parent_issue(repo_key, f"#{issue_number}", f"#{native_issue_number(dispatch['org_issue_number'])}")
    except Exception as exc:
        log.warning(f"org-dispatch: set parent marker failed repo={repo_key} "
                    f"issue=#{issue_number}: {exc}")

    _audit("target_created", actor_id, {
        "org_id": str(dispatch["org_id"] or ""),
        "dispatch_id": str(dispatch["id"] or ""),
        "repo_key": repo_key,
        "scene_id": scene_id,
        "child_issue_number": issue_number,
        "reused": not created,
    })
    return row or target


def _mark_target_failed(target_id: str, error: str) -> dict:
    """把在途 target 置 failed；绝不覆盖已 cancelled/completed 的终态。

    条件 UPDATE + revision bump：创建/取消并发时不会把用户刚取消的 target
    又写回 failed；同时推进 revision 让该次失败产生一条新的终态评论。
    """
    dispatch_id = ""
    changed = False
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='failed', error=?, "
            "revision=revision+1, finished_at=datetime('now'), "
            "updated_at=datetime('now') "
            "WHERE id=? AND status IN ('pending','creating','running')",
            (error, target_id),
        )
        changed = int(c.rowcount or 0) > 0
        row = c.execute(
            f"SELECT {_TARGET_COLUMNS} FROM grape_t_org_dispatch_target WHERE id=?",
            (target_id,),
        ).fetchone()
        data = _row_dict(c, row) if row else {}
        dispatch_id = str(data.get("dispatch_id") or "")
        if changed and dispatch_id:
            _bump_revision(c, dispatch_id)
        db.commit()
    if changed and dispatch_id:
        _enqueue_terminal_comments(dispatch_id)
    return data


# ---------------------------------------------------------------------------
# 创建下派
# ---------------------------------------------------------------------------

def _lookup_org_issue(org_id: str, org_issue_number) -> dict | None:
    """组织需求必须位于该组织关联仓库（org_id 权威来自 managed_repos）。

    组织仓库（``is_org_repo=1``）优先：同一组织下多个关联仓库常见相同
    issue_number（各仓 #1），按 full_name 顺序遍历会先命中子仓库，导致批次
    ``org_repo_key`` 指向子仓库——聚合评论/状态归一就写到子仓 Issue 上。
    """
    from src.domains.mgmt.user.org_db import list_org_repos

    num = native_issue_number(org_issue_number)
    repos = list_org_repos(org_id) or []
    repos.sort(key=lambda r: (
        0 if str(r.get("is_org_repo") or "0") in ("1", "True", "true") else 1,
        str(r.get("full_name") or ""),
    ))
    for repo in repos:
        repo_key = str(repo.get("repo_key") or "")
        if not repo_key:
            continue
        row = runtime_public.issue_brief(repo_key, num)
        if row:
            return row
    return None


def _validate_targets(org_id: str, targets: list[str]) -> None:
    from src.domains.mgmt.user.org_db import get_managed_repo_binding

    for repo_key in targets:
        binding = get_managed_repo_binding(repo_key)
        if not binding or str(binding.get("org_id") or "") != str(org_id):
            raise _error(400, "INVALID_TARGET",
                         f"Target repository is not linked to this organization: {from_repo_key(repo_key)}")


def _idempotency_key(org_id: str, org_issue_number, targets: list[str]) -> str:
    """批次级幂等键：同一组织需求 + 同一目标集合（顺序无关）唯一。"""
    payload = f"{str(org_id)}:{native_issue_number(org_issue_number)}:{','.join(sorted(targets))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _find_dispatch_by_key(c, idempotency_key: str) -> dict | None:
    """按幂等键回查批次（唯一索引冲突后的权威复用路径）。"""
    if not idempotency_key:
        return None
    c.execute(
        f"SELECT {_DISPATCH_COLUMNS} FROM grape_t_org_dispatch "
        "WHERE idempotency_key=? ORDER BY created_at DESC, id DESC LIMIT 1",
        (idempotency_key,),
    )
    row = c.fetchone()
    return _row_dict(c, row) if row else None


def _find_same_dispatch(c, org_id: str, org_issue_number,
                        targets: list[str]) -> dict | None:
    """按目标集合回查既有批次（幂等键为 NULL 的存量数据兼容路径）。"""
    wanted = set(targets)
    c.execute(
        f"SELECT {_DISPATCH_COLUMNS} FROM grape_t_org_dispatch "
        "WHERE org_id=? AND org_issue_number=? ORDER BY created_at DESC, id DESC",
        (str(org_id), native_issue_number(org_issue_number)),
    )
    rows = [_row_dict(c, r) for r in c.fetchall()]
    for row in rows:
        try:
            plan = json.loads(row.get("plan_json") or "{}")
        except Exception:
            continue
        if set(plan.get("targets") or []) == wanted:
            return row
    return None


async def create_dispatch(org_id: str, *, org_issue_number, targets: list[str],
                          context: dict | str | None, title: str, description: str,
                          scene_id: str, user: dict,
                          target_scenes: dict[str, str] | None = None,
                          scene_reasons: dict[str, str] | None = None,
                          done_when: str = DONE_WHEN_ISSUE_DONE,
                          join_policy: str = "qa_all_success") -> tuple[dict, int]:
    """创建下派批次并逐目标建子 Issue。返回 (payload, http_status)。"""
    targets = _normalize_targets(targets)
    org_issue_number = native_issue_number(org_issue_number)
    if not is_actionable_issue_number(org_issue_number):
        raise _error(400, "INVALID_TARGET", "org_issue_number is required")
    if len(targets) > MAX_DISPATCH_TARGETS:
        raise _error(
            400, "TOO_MANY_TARGETS",
            f"targets exceed limit {MAX_DISPATCH_TARGETS}; split the requirement or reduce targets",
        )
    done_when = _normalize_done_when(done_when, allow_default=True)
    if join_policy not in ("qa_all_success", "all_success",
                           "none_failed_min_one_success", "all_terminal"):
        raise _error(400, "INVALID_JOIN_POLICY", f"unsupported join_policy: {join_policy}")

    org_issue = _lookup_org_issue(org_id, org_issue_number)
    if not org_issue:
        raise _error(400, "INVALID_TARGET",
                     f"Organization requirement #{org_issue_number} does not belong to this organization")

    routing = None
    if not targets:
        # 全自动派发：无显式 targets 时按仓库地图召回目标仓库，不等待人工选择。
        from src.domains.mgmt.org_repo_map import DEFAULT_RECALL_LIMIT, recall_targets

        _q = " ".join(str(x or "") for x in (
            title, description, org_issue.get("title"),
            org_issue.get("task_description"),
        )).strip()
        routing = recall_targets(org_id, _q, limit=DEFAULT_RECALL_LIMIT)
        targets = _normalize_targets(routing.get("targets") or [])
        log.info(
            f"org dispatch auto-route org={org_id} issue={org_issue_number} "
            f"targets={targets} fallback={routing.get('fallback')} "
            f"needs_review={routing.get('needs_review')}")
    if not targets:
        _hint = ""
        if routing:
            _names = [
                str(c.get("full_name") or c.get("repo_key") or "")
                for c in (routing.get("candidates") or [])[:3]
                if c.get("full_name") or c.get("repo_key")
            ]
            if _names:
                _hint = "; candidates: " + ", ".join(_names)
        raise _error(
            400, "NO_CONFIDENT_TARGET",
            "No target repository met the confidence threshold; specify targets explicitly or enrich the repository map" + _hint,
        )
    _validate_targets(org_id, targets)
    target_scenes = _normalize_target_scenes(target_scenes, targets)
    scene_reasons = _normalize_scene_reasons(scene_reasons, targets)

    # 一个组织需求同一时刻只允许一个 active 批次：否则第一个批次完成/取消就会
    # 改写父 Issue 状态，而另一个批次还在跑（跨批次收口没有全局 reducer）。
    # 同目标集合的重复请求仍走下面的幂等复用/409 口径。
    with db_lock:
        c = db.cursor()
        _active_rows = c.execute(
            "SELECT plan_json FROM grape_t_org_dispatch "
            "WHERE org_id=? AND org_issue_number=? "
            "AND status IN ('dispatching','running')",
            (str(org_id), native_issue_number(org_issue_number)),
        ).fetchall()
    for (_plan_json,) in _active_rows:
        try:
            _active_targets = set(json.loads(_plan_json or "{}").get("targets") or [])
        except Exception:
            _active_targets = set()
        if _active_targets != set(targets):
            raise _error(
                409, "ORG_DISPATCH_IN_PROGRESS",
                "Another dispatch for this organization issue is still running; "
                "finish or cancel it before creating a different target set",
            )

    actor_id = str((user or {}).get("id") or "")
    operator_name = str((user or {}).get("username") or "")
    org_title = (org_issue.get("title") or "").strip()
    plan_title = (title or org_title or f"组织需求 #{native_issue_number(org_issue_number)}").strip()
    context = context or {}
    context_json = json.dumps(context, ensure_ascii=False, sort_keys=True)
    _plan_obj = {
        "targets": targets,
        "title": plan_title,
        "org_title": org_title,
        "description": description or "",
        "scene_id": scene_id or "",
        "target_scenes": target_scenes,
        "scene_reasons": scene_reasons,
    }
    if routing:
        _plan_obj["routing"] = routing
    plan_json = json.dumps(_plan_obj, ensure_ascii=False, sort_keys=True)
    idem_key = _idempotency_key(org_id, native_issue_number(org_issue_number), targets)

    # 幂等查重建在同一临界区内完成：db_lock 收口同进程 check-then-insert 竞态，
    # idempotency_key 唯一索引兜底跨进程并发（冲突时回滚并回读复用）。
    reused: dict | None = None
    dispatch_id = ""
    with db_lock:
        c = db.cursor()
        existing = _find_dispatch_by_key(c, idem_key) or _find_same_dispatch(
            c, org_id, native_issue_number(org_issue_number), targets)
        if existing:
            reused = existing
        else:
            dispatch_id = uuid.uuid4().hex
            try:
                c.execute(
                    "INSERT INTO grape_t_org_dispatch "
                    "(id, org_id, org_issue_number, org_repo_key, scene_id, "
                    "status, join_policy, plan_json, context_json, context_hash, created_by, idempotency_key) "
                    "VALUES (?,?,?,?,?,'planning',?,?,?,?,?,?)",
                    (dispatch_id, str(org_id), native_issue_number(org_issue_number),
                     org_issue.get("repo_key") or "", scene_id or "", join_policy,
                     plan_json, context_json,
                     hashlib.sha256(context_json.encode("utf-8")).hexdigest(), actor_id,
                     idem_key),
                )
                for repo_key in targets:
                    c.execute(
                        "INSERT INTO grape_t_org_dispatch_target "
                        "(id, dispatch_id, repo_key, status, done_when) "
                        "VALUES (?,?,?,'pending',?)",
                        (uuid.uuid4().hex, dispatch_id, repo_key, done_when),
                    )
                c.execute(
                    "UPDATE grape_t_org_dispatch SET status='dispatching', updated_at=datetime('now') "
                    "WHERE id=?",
                    (dispatch_id,),
                )
                db.commit()
            except Exception as exc:
                # 唯一键冲突（跨进程并发）→ 回滚后按幂等键回读既有批次
                db.rollback()
                existing = _find_dispatch_by_key(c, idem_key) or _find_same_dispatch(
                    c, org_id, native_issue_number(org_issue_number), targets)
                if not existing:
                    raise
                log.info(f"org-dispatch: idempotency key conflict, reuse "
                         f"dispatch #{existing['id']}: {exc}")
                reused = existing

    if reused:
        if reused["status"] in DISPATCH_IN_FLIGHT:
            raise _error(409, "DISPATCH_IN_PROGRESS",
                         "A dispatch with the same target set is already running; check it later")
        log.info(f"org-dispatch: reuse terminal dispatch #{reused['id']} "
                 f"status={reused['status']}")
        from src.kernel import org_metrics
        org_metrics.observe_dispatch("reused", str(reused.get("status") or ""))
        return get_dispatch_detail(org_id, str(reused["id"] or "")), 200

    with db_lock:
        c = db.cursor()
        dispatch = _get_dispatch_row(c, dispatch_id)
        target_rows = _get_target_rows(c, dispatch_id)

    # 先构建组织上下文快照（L0/L1/L2 目录/L3/知识），子任务通过
    # `grape org dispatches context` 按需读取；快照失败不阻断下派。
    try:
        from src.domains.mgmt.org_context_snapshot import build_org_snapshot

        _snap_payload = _dispatch_payload(dispatch or {})
        _snap_payload["targets_requested"] = targets
        _snap_id = build_org_snapshot(org_id, _snap_payload)
        if _snap_id and dispatch is not None:
            dispatch["_snapshot_id"] = _snap_id
    except Exception as _se:
        log.warning(f"org-dispatch: build context snapshot failed dispatch={dispatch_id}: {_se}")

    _audit("dispatch_created", actor_id, {
        "org_id": str(org_id),
        "dispatch_id": dispatch_id,
        "org_issue_number": native_issue_number(org_issue_number),
        "org_repo_key": org_issue.get("repo_key") or "",
        "targets": targets,
        "scene_id": scene_id or "",
        "target_scenes": target_scenes,
    })

    # 子 Issue 建单是有界并发：每个目标的 VCS 建单互不依赖，串行会让 N 目标
    # 变成 N 倍远端时延。失败仍按 target 隔离，最后统一汇总。
    import asyncio

    _scene_cache: dict = {}
    _sem = asyncio.Semaphore(ORG_DISPATCH_CREATE_CONCURRENCY)

    async def _create_one(target: dict) -> None:
        async with _sem:
            try:
                await _create_child_issue(
                    dispatch, target, title=plan_title, org_title=org_title,
                    description=description, context=context, actor_id=actor_id,
                    operator_name=operator_name,
                    snapshot_id=str((dispatch or {}).get("_snapshot_id") or ""),
                    actor_user=user, scene_cache=_scene_cache,
                )
            except Exception as exc:
                log.warning(f"org-dispatch: target {target['repo_key']} failed: {exc}")
                try:
                    _mark_target_failed(str(target["id"] or ""),
                                        f"CREATE_FAILED: {exc}"[:500])
                except Exception as mark_exc:
                    log.warning(f"org-dispatch: mark target failed err "
                                f"target={target['id']}: {mark_exc}")

    await asyncio.gather(*[_create_one(t) for t in target_rows])

    _aggregate_dispatch(dispatch_id, actor_id=actor_id)
    _enqueue_terminal_comments(dispatch_id)
    from src.kernel import org_metrics
    org_metrics.observe_dispatch("created", "dispatching")
    return get_dispatch_detail(org_id, dispatch_id), 201


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def _aggregate_dispatch(dispatch_id: str, *, actor_id: str = "") -> str:
    """按 target 状态汇总 dispatch。

    关键收口语义（Issue #2251 复审）：
    - **仍有 target 在途时，dispatch 不得进入终态**。早先「有 failed 即
      partial_failed」会把批次提前钉死：终态触发一次聚合后，recheck 窗口耗尽/
      target 晚到完成都不会再有新的聚合键，父 Issue 永远不收敛。
    - 因此汇总顺序固定为「in-flight → running」，只有全部 target 终态才计算
      completed / needs_review / partial_failed / failed / cancelled。
    - 状态更新带 ``WHERE status=旧值`` 的条件，避免跨进程 sweeper 与人工
      cancel/retry 互相覆盖。
    """
    with db_lock:
        c = db.cursor()
        dispatch = _get_dispatch_row(c, dispatch_id)
        if not dispatch:
            return ""
        current = dispatch["status"]
        if current == "cancelled":
            return current
        targets = _get_target_rows(c, dispatch_id)
        statuses = [t["status"] for t in targets]
        if not statuses:
            new_status = current
        elif any(s in TARGET_IN_FLIGHT for s in statuses):
            # 只要还有在途目标，批次就不是终态；failed_count 由 target 行展示。
            new_status = "running"
        elif all(s == "completed" for s in statuses):
            new_status = "completed"
        elif _dispatch_join_policy(dispatch) == "all_terminal":
            # 全终态即收口：不等瞬时重试，按终态分布汇总
            if all(s in ("failed", "cancelled") for s in statuses):
                new_status = "failed"
            elif any(s in ("failed", "cancelled") for s in statuses):
                new_status = "partial_failed"
            else:
                new_status = "needs_review"
        elif any(s == "failed" and str(t.get("failure_class") or "") in ("transient", "retryable")
                 for s, t in zip(statuses, targets)):
            # 瞬时派发失败不是终态：保留 running，等下一次证据/重试覆盖
            new_status = "running"
        elif _dispatch_join_policy(dispatch) == "none_failed_min_one_success":
            # LoopForge 式部分成功：至少一个目标完成且没有终态失败即可收口；
            # 其余 needs_review 保留在 target 列表供人工查看。
            if any(s == "completed" for s in statuses) and not any(s == "failed" for s in statuses):
                new_status = "completed"
            elif any(s == "failed" for s in statuses):
                new_status = "failed" if all(s in ("failed", "cancelled") for s in statuses) else "partial_failed"
            else:
                new_status = "needs_review"
        elif all(s == "failed" for s in statuses):
            new_status = "failed"
        elif any(s == "failed" for s in statuses):
            new_status = "partial_failed"
        elif all(s == "cancelled" for s in statuses):
            new_status = "cancelled"
        elif any(s == "cancelled" for s in statuses):
            new_status = "partial_failed"
        elif any(s == "needs_review" for s in statuses):
            new_status = "needs_review"
        else:
            # 未知 target 状态不得静默判完成（否则会提前触发终态聚合收口）：
            # 归 needs_review 交人工确认并告警，同时把 target 行也归一成终态，
            # 避免 dispatch 已 needs_review、target 却永远停在未知值导致 sweep 不再扫到。
            log.warning(f"org-dispatch: unknown target statuses dispatch={dispatch_id} "
                        f"statuses={statuses} → needs_review")
            _norm = [t for t in targets if t["status"] not in TARGET_TERMINAL
                     and t["status"] not in TARGET_IN_FLIGHT]
            for _t in _norm:
                c.execute(
                    "UPDATE grape_t_org_dispatch_target SET status='needs_review', "
                    "error=?, revision=revision+1, "
                    "finished_at=COALESCE(finished_at, datetime('now')), "
                    "updated_at=datetime('now') WHERE id=? AND status=?",
                    (f"unknown target status: {_t['status']}"[:500],
                     str(_t["id"]), str(_t["status"])),
                )
            if _norm:
                _bump_revision(c, dispatch_id)
            new_status = "needs_review"

        if new_status != current:
            c.execute(
                "UPDATE grape_t_org_dispatch SET status=?, updated_at=datetime('now') "
                "WHERE id=? AND status=?",
                (new_status, dispatch_id, current),
            )
            changed = c.rowcount > 0
            db.commit()
            if not changed:
                fresh = _get_dispatch_row(c, dispatch_id)
                return str((fresh or {}).get("status") or current)

    if new_status != current and new_status in ("completed", "partial_failed", "failed"):
        event = "dispatch_completed" if new_status == "completed" else "dispatch_partial_failed"
        _audit(event, actor_id, {
            "org_id": str(dispatch["org_id"] or ""),
            "dispatch_id": str(dispatch_id),
            "status": new_status,
            "targets": {t["repo_key"]: t["status"] for t in targets},
        })
    elif new_status != current and new_status == "needs_review":
        # Issue #2251：待人工审核收口留痕（区别于失败/完成）
        _audit("dispatch_needs_review", actor_id, {
            "org_id": str(dispatch["org_id"] or ""),
            "dispatch_id": str(dispatch_id),
            "status": new_status,
            "targets": {t["repo_key"]: t["status"] for t in targets},
        })
    elif new_status != current and new_status == "cancelled":
        # 子任务在外部被逐个取消时，汇总侧也留痕（内部 cancel 已显式记过，此处不会重复）
        _audit("dispatch_cancelled", actor_id, {
            "org_id": str(dispatch["org_id"] or ""),
            "dispatch_id": str(dispatch_id),
            "status": new_status,
            "targets": {t["repo_key"]: t["status"] for t in targets},
        })
    return new_status


def _target_has_inflight(repo_key: str, issue_id: str) -> bool:
    """目标 Issue 是否仍有在途任务/事件（用于避免把正在重试的目标误判失败）。"""
    try:
        return runtime_public.has_inflight(repo_key, issue_id)
    except Exception:
        return True


def _latest_failed_a2a(repo_key: str, issue_id: str) -> tuple[int, str]:
    """最新事件是 a2a_event 且失败时返回 ``(事件序号, 可读错误)``；否则 ``(0, "")``。

    A2A 派发失败时子 Issue 会停在 processing/issue（没有下游 task），只看 Issue
    状态会让组织批次永久 running。这里把失败事件翻译成 target 失败，让批次能收口。
    失败计数取事件序号字段，不从错误文案反解——文案里可能没有 seq 或混入别处的 seq。
    """
    try:
        event = runtime_public.latest_event_brief(repo_key, issue_id)
    except Exception:
        return 0, ""
    if not event:
        return 0, ""
    if event["event_type"] != "a2a_event" or event["status"] != "failed":
        return 0, ""
    seq = int(event["seq"] or 0)
    text = event["result"].strip() or "A2A dispatch failed"
    return seq, f"A2A_DISPATCH_FAILED(seq={seq}): {text[:300]}"


def _target_recoverable(t: dict) -> bool:
    """失败/待审 target 是否允许按后续新证据重新评估。"""
    status = str(t.get("status") or "")
    if status in TARGET_IN_FLIGHT or status == "needs_review":
        return True
    if status != "failed":
        return False
    fc = str(t.get("failure_class") or "")
    err = str(t.get("error") or "")
    return (fc in ("transient", "retryable", "timeout")
            or err.startswith("A2A_DISPATCH_FAILED")
            or err.startswith("timeout:"))


def _target_timeout_cutoff(c) -> str:
    """单目标超时下界（UTC）。

    基准由参数化 helper 算得，SQL 里不得出现带修饰符的 datetime('now')：
    MySQL 兼容层只翻译无参形态。
    """
    return _shift_db_time(_db_now(c), seconds=TARGET_TIMEOUT_SECONDS)


def _target_timed_out(t: dict, cutoff: str) -> bool:
    """目标已起执行是否越过超时下界；未起步（started/created 皆空）不判超时。"""
    base = str(t.get("started_at") or t.get("created_at") or "")
    return bool(base) and base <= cutoff


def _target_evidence(t: dict, cutoff: str, issue_briefs: dict) -> dict:
    """单个 target 的跨域证据（issue / 任务 / QA / PR），锁外只读。

    ``issue_briefs`` 是 ``issue_brief_many`` 的批量结果，键为
    ``(repo_key, issue_number)``：逐条读会把 sweep 的跨域往返放大成目标数的倍数。
    """
    attempt_seq = int(t.get("attempt_started_seq") or 0)
    repo_key = str(t.get("repo_key") or "")
    issue_number = native_issue_number(t.get("child_issue_number"))
    ev = {
        "attempt_seq": attempt_seq,
        "issue_number": int(issue_number or 0),
        "timed_out": _target_timed_out(t, cutoff),
        "issue_status": "",
        "stage": "",
        "task_status": "",
        "task_agent_type": "",
        "task_seq": 0,
        "qa_done": False,
        "merged": False,
        "pr_number": int(t.get("pr_number") or 0),
        "last_progress": "",
    }
    if not issue_number:
        return ev
    issue = issue_briefs.get((repo_key, int(issue_number))) or {}
    ev["issue_status"] = str(issue.get("status") or "")
    ev["stage"] = str(issue.get("stage") or "")
    meta = runtime_public.latest_task_meta(repo_key, f"#{issue_number}") or {}
    ev["task_status"] = str(meta.get("status") or "")
    ev["task_agent_type"] = str(meta.get("agent_type") or "")
    ev["task_seq"] = int(meta.get("event_seq") or 0)
    ev["last_progress"] = str(meta.get("completed_at") or "")
    if bool(int(t.get("sre_skipped") or 0)):
        try:
            ev["qa_done"] = runtime_public.has_completed_task(
                repo_key, f"#{issue_number}", "qa")
        except Exception as exc:
            log.warning(f"org-dispatch: read qa completion failed {repo_key}"
                        f"#{issue_number}: {exc}")
    merged, pr_seen = _pr_evidence(repo_key, issue_number, since_seq=attempt_seq)
    ev["merged"] = bool(merged)
    ev["pr_number"] = ev["pr_number"] or int(pr_seen or 0)
    # PR 证据兜底：webhook 缺失时从 QA/coding 结论里取 PR 号
    if ev["pr_number"] <= 0 and ev["task_agent_type"] in ("qa", "coding"):
        try:
            _rt = runtime_public.latest_task_result(repo_key, f"#{issue_number}") or ""
            _m = re.search(r"(?:PR|pulls?)\s*#?\s*(\d+)", _rt)
            if _m:
                ev["pr_number"] = int(_m.group(1))
        except Exception as exc:
            log.warning(f"org-dispatch: read PR evidence fallback failed {repo_key}"
                        f"#{issue_number}: {exc}")
    return ev


def _target_decision(t: dict, ev: dict) -> dict | None:
    """按证据判定 target 的下一状态；不需要变更时返回 None。

    A2A 失败/在途两条证据只在「尚未终态」时才读：它们是 events 扫描，
    每目标每轮无条件读会把 sweep 的读频次放大到目标数的倍数。
    """
    old_status = str(t.get("status") or "")
    revision = int(t.get("revision") or 1)
    attempt_seq = int(ev["attempt_seq"] or 0)
    pr_number = int(ev["pr_number"] or 0)
    retry_count = int(t.get("retry_count") or 0)
    issue_number = ev["issue_number"]
    task_seq = int(ev["task_seq"] or 0)
    issue_status = str(ev["issue_status"] or "")
    stage = str(ev["stage"] or "")
    timed_out = bool(ev["timed_out"])
    task_status = str(ev["task_status"] or "")
    task_agent_type = str(ev["task_agent_type"] or "")
    repo_key = str(t.get("repo_key") or "")
    issue_id = f"#{issue_number}"
    base = {
        "id": str(t["id"]), "old": old_status, "revision": revision,
        "repo_key": repo_key,
        "child_issue_number": native_issue_number(t.get("child_issue_number")),
        "pr_number": pr_number, "attempt_started_seq": attempt_seq,
    }
    try:
        _stored_evidence = json.loads(str(t.get("evidence_json") or "") or "{}")
    except Exception:
        _stored_evidence = {}
    a2a_seq = 0
    a2a_err = ""
    if old_status in ("failed", "needs_review"):
        a2a_seq, a2a_err = _latest_failed_a2a(repo_key, issue_id)
    # 同一失败事件不重复计数：只有新事件序号才算一次新的瞬时失败
    a2a_new = a2a_seq > int(_stored_evidence.get("a2a_seq") or 0)
    evidence = {
        "issue_status": issue_status, "stage": stage,
        "task_status": task_status, "task_agent": task_agent_type,
        "task_seq": task_seq, "pr_number": pr_number,
        "merged": bool(ev["merged"]), "timeout": timed_out,
        "qa_completed": bool(ev["qa_done"]),
        "a2a_seq": a2a_seq,
        "attempt": int(t.get("attempt_no") or 1), "retry_count": retry_count,
    }
    if not issue_number:
        if not timed_out or old_status == "failed":
            return None
        return {**base,
                "status": "failed",
                "error": "timeout: 超过单目标最长执行时间",
                "outcome": "failed_retryable", "failure_class": "timeout",
                "evidence": evidence, "last_progress": "",
                "retry_count": retry_count}
    # 没有新证据的失败/待审目标不重复计数（除非超时或出现新的 A2A 失败事件）
    if (old_status in ("failed", "needs_review")
            and task_seq <= attempt_seq and pr_number <= 0
            and not a2a_new
            and not (issue_status == "completed" or stage in ("done", "sre", "deploy"))):
        if not timed_out:
            return None
        # 超时是一次性结论：已在该状态的目标不再重复落库（否则每轮 sweep 都会
        # revision+1、重发评论与重跑聚合收口）。
        timeout_status = "needs_review" if pr_number > 0 else "failed"
        if timeout_status == old_status:
            # 瞬时失败本身不是终态（聚合保持 running 等重试）；没有新失败事件
            # 又越过超时，重试预算视为耗尽，必须转人工，否则批次永远收不了口。
            if (old_status == "failed"
                    and str(t.get("failure_class") or "") in ("transient", "retryable")):
                return {**base,
                        "status": "needs_review",
                        "error": "timeout: 瞬时失败后等待重试超时，待人工确认",
                        "outcome": "needs_review", "failure_class": "retry_exhausted",
                        "evidence": evidence, "last_progress": "",
                        "retry_count": retry_count}
            return None
        return {**base,
                "status": timeout_status,
                "error": ("timeout: 子任务有 PR 但 QA 未完成，待人工确认"
                          if pr_number > 0 else "timeout: 超过单目标最长执行时间"),
                "outcome": ("needs_review" if timeout_status == "needs_review"
                            else "failed_retryable"),
                "failure_class": "timeout",
                "evidence": evidence, "last_progress": "",
                "retry_count": retry_count}
    terminal, error = _terminal_status_for(
        _target_done_when(t),
        issue_status=issue_status, stage=stage,
        task_status=task_status, merged=bool(ev["merged"]),
        sre_skipped=bool(int(t.get("sre_skipped") or 0)),
        task_agent_type=task_agent_type, pr_number=pr_number,
        timeout=timed_out, qa_completed=bool(ev["qa_done"]))
    failure_class = ""
    outcome = ""
    next_attempt_seq = attempt_seq
    if not terminal:
        if not a2a_err:
            a2a_seq, a2a_err = _latest_failed_a2a(repo_key, issue_id)
            evidence["a2a_seq"] = a2a_seq
        if (a2a_err and not _target_has_inflight(repo_key, issue_id)
                and task_seq <= attempt_seq and pr_number <= 0):
            retry_count += 1
            next_attempt_seq = task_seq
            if retry_count >= ORG_DISPATCH_TRANSIENT_RETRY_MAX:
                terminal = "needs_review"
                failure_class = "retry_exhausted"
                error = f"{a2a_err}（transient 重试已耗尽）"
            else:
                terminal = "failed"
                failure_class = "transient"
                error = a2a_err
        elif (task_status in TASK_TERMINAL_STATUSES
              and task_status != "completed"
              and not _target_has_inflight(repo_key, issue_id)):
            terminal = "cancelled" if task_status == "cancelled" else "failed"
            failure_class = "task_failed"
            error = f"task_terminal: 子任务状态 {task_status}"
    if terminal == "completed":
        outcome = "qa_passed" if (task_agent_type == "qa"
                                  and task_status == "completed") else "completed"
    elif terminal == "needs_review":
        failure_class = failure_class or ("timeout" if timed_out else "needs_review")
        outcome = "needs_review"
    elif terminal == "failed":
        failure_class = failure_class or ("timeout" if timed_out else "task_failed")
        outcome = ("failed_retryable" if failure_class in ("transient", "timeout")
                   else "failed_terminal")
    elif terminal == "cancelled":
        outcome = "cancelled"
    if not terminal and old_status in ("failed", "needs_review") and task_seq > attempt_seq:
        terminal = "running"
        error = ""
        failure_class = ""
        outcome = ""
    evidence["retry_count"] = retry_count
    next_status = terminal or "running"
    # 同状态且无新证据 → 不写库：终态目标每轮重写会放大 revision / 评论 / 收口。
    # running 目标保留证据刷新（不改状态）；瞬时失败预算推进（retry_count 增长）
    # 必须落库，否则预算永远耗不尽。
    if next_status == old_status and next_status != "running":
        retry_advanced = retry_count > int(t.get("retry_count") or 0)
        if (task_seq <= attempt_seq and pr_number <= int(t.get("pr_number") or 0)
                and not retry_advanced):
            if bool(ev["merged"]) == bool(_stored_evidence.get("merged")):
                return None
        # 终态同状态且结论未变：只刷新证据，不抬 revision。否则子任务每出一个
        # 新 task_seq，target 就重写一次 → dispatch revision +1 → 新聚合键 →
        # 每分钟重派一次 org_aggregate（recheck 循环）。
        if (bool(ev["merged"]) == bool(_stored_evidence.get("merged"))
                and outcome == str(t.get("outcome") or "")
                and failure_class == str(t.get("failure_class") or "")
                and error == str(t.get("error") or "")
                and pr_number == int(t.get("pr_number") or 0)
                and retry_count == int(t.get("retry_count") or 0)):
            return {**base, "status": next_status, "evidence_only": True,
                    "evidence": evidence,
                    "last_progress": str(ev["last_progress"] or "")}
    return {**base,
            "status": next_status, "error": error,
            "outcome": outcome, "failure_class": failure_class,
            "evidence": evidence,
            "last_progress": str(ev["last_progress"] or ""),
            "retry_count": retry_count, "attempt_started_seq": next_attempt_seq}


def _apply_target_decisions(dispatch_id: str, decisions: list[dict]) -> None:
    """锁内条件写：``status + revision`` 双条件，写不中说明有并发改动，下轮重试。"""
    if not decisions:
        return
    changed = False
    audit_items: list[dict] = []
    with db_lock:
        c = db.cursor()
        for d in decisions:
            if d["old"] == "needs_review" and d["status"] not in ("completed", "cancelled", "needs_review"):
                continue
            if d.get("evidence_only"):
                # 终态同结论：仅刷新证据，不动 attempt_started_seq（PR since_seq
                # 过滤仍锚定旧起点），不抬 revision、不触发收口。
                c.execute(
                    "UPDATE grape_t_org_dispatch_target SET evidence_json=?, "
                    "last_progress_at=COALESCE(?, last_progress_at), "
                    "updated_at=datetime('now') "
                    "WHERE id=? AND status=? AND revision=?",
                    (json.dumps(d["evidence"], ensure_ascii=False), d["last_progress"],
                     d["id"], d["old"], d["revision"]),
                )
                continue
            if d["status"] == "running" and d["old"] not in ("failed", "needs_review"):
                # 在途目标只刷新证据：不抬 revision、不触发收口（否则每轮 sweep
                # 都会放大 dispatch revision 与终态聚合键）。
                c.execute(
                    "UPDATE grape_t_org_dispatch_target SET evidence_json=?, "
                    "last_progress_at=COALESCE(?, last_progress_at), pr_number=?, "
                    "retry_count=?, attempt_started_seq=?, updated_at=datetime('now') "
                    "WHERE id=? AND status=? AND revision=?",
                    (json.dumps(d["evidence"], ensure_ascii=False), d["last_progress"],
                     d["pr_number"], d["retry_count"], d["attempt_started_seq"],
                     d["id"], d["old"], d["revision"]),
                )
                continue
            c.execute(
                "UPDATE grape_t_org_dispatch_target SET status=?, error=?, "
                "pr_number=?, outcome=?, failure_class=?, evidence_json=?, "
                "retry_count=?, attempt_started_seq=?, last_progress_at=COALESCE(?, last_progress_at), "
                "revision=revision+1, finished_at=COALESCE(finished_at, datetime('now')), "
                "updated_at=datetime('now') "
                "WHERE id=? AND status=? AND revision=?",
                (d["status"], d["error"], d["pr_number"], d["outcome"],
                 d["failure_class"], json.dumps(d["evidence"], ensure_ascii=False),
                 d["retry_count"], d["attempt_started_seq"], d["last_progress"],
                 d["id"], d["old"], d["revision"]),
            )
            if int(c.rowcount or 0) > 0:
                changed = True
                if d["status"] != d["old"]:
                    # 证据驱动的目标级收口/重开发生在批次 running 期间：批次终态
                    # 审计覆盖不到，必须留目标级审计，否则事后无法追溯判态依据。
                    # detail 只落状态、结论与证据摘要，不落凭据。
                    audit_items.append({
                        "dispatch_id": dispatch_id,
                        "target_id": d["id"],
                        "repo_key": str(d.get("repo_key") or ""),
                        "child_issue_number": d.get("child_issue_number") or "",
                        "from_status": d["old"],
                        "to_status": d["status"],
                        "outcome": d.get("outcome") or "",
                        "failure_class": d.get("failure_class") or "",
                        "error": str(d.get("error") or "")[:300],
                        "retry_count": int(d.get("retry_count") or 0),
                        "attempt_started_seq": int(d.get("attempt_started_seq") or 0),
                        "evidence": d.get("evidence") or {},
                        "actor": "org_dispatch_sweeper",
                    })
        if changed:
            _bump_revision(c, dispatch_id)
        db.commit()
    for item in audit_items:
        _audit("target_transition", 0, item)
    if changed:
        _enqueue_terminal_comments(dispatch_id)


def _refresh_targets_from_issues(dispatch_id: str) -> None:
    """按子 Issue + 任务 + PR 证据重新评估 target（锁外读、锁内条件写）。

    收口证据：QA 完成 / PR / task 终态 / 超时。attempt_started_seq 过滤旧失败；
    瞬时 A2A 失败按 retry_count 计入重试预算，耗尽转 needs_review，不永久 failed。
    """
    with db_lock:
        c = db.cursor()
        targets = _get_target_rows(c, dispatch_id)
        cutoff = _target_timeout_cutoff(c)
    recoverable = [t for t in targets if _target_recoverable(t)]
    # 批量读：同仓库的子 Issue 一次查询，避免按目标数放大的跨域往返
    numbers_by_repo: dict[str, set] = {}
    for t in recoverable:
        num = native_issue_number(t.get("child_issue_number"))
        if num:
            numbers_by_repo.setdefault(str(t.get("repo_key") or ""), set()).add(int(num))
    issue_briefs: dict[tuple[str, int], dict] = {}
    for repo_key, nums in numbers_by_repo.items():
        for num, brief in (runtime_public.issue_brief_many(repo_key, nums) or {}).items():
            issue_briefs[(repo_key, int(num))] = brief
    decisions: list[dict] = []
    for t in recoverable:
        decision = _target_decision(t, _target_evidence(t, cutoff, issue_briefs))
        if decision:
            decisions.append(decision)
    _apply_target_decisions(dispatch_id, decisions)

def _timeout_targets(dispatch_id: str) -> None:
    """兼容入口：超时不再直接判 failed，统一由 refresh 的证据判定处理。"""
    _refresh_targets_from_issues(dispatch_id)

def _terminal_dispatches_pending_closure(c, limit: int = 200) -> list[tuple[str, int]]:
    """终态批次中尚未完成当前 revision 收口的 (dispatch_id, revision)。

    幂等键是 ``(dispatch_id, revision)``，不是 terminal_status：retry / 晚到结果
    会 bump revision，允许重新收口并刷新评论。
    """
    placeholders = ",".join("?" * len(DISPATCH_TERMINAL))
    c.execute(
        "SELECT d.id, COALESCE(d.revision,1) FROM grape_t_org_dispatch d "
        "LEFT JOIN grape_t_org_dispatch_closure cl "
        "  ON cl.dispatch_id=d.id AND cl.revision=COALESCE(d.revision,1) "
        f"WHERE d.status IN ({placeholders}) "
        "AND (cl.id IS NULL OR cl.status IN ('pending','claimed') "
        "     OR (cl.comment_posted=0 AND cl.error LIKE 'comment:%')) "
        "ORDER BY d.updated_at, d.id LIMIT ?",
        (*DISPATCH_TERMINAL, max(1, int(limit))),
    )
    return [(str(r[0] or ""), int(r[1] or 1)) for r in c.fetchall()]


def _claim_terminal_closure(dispatch_id: str, revision: int, terminal_status: str) -> bool:
    """原子抢占 ``(dispatch_id, revision)`` 收口权；跨进程/重复 sweep 只成功一次。"""
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT OR IGNORE INTO grape_t_org_dispatch_closure "
                "(id, dispatch_id, revision, terminal_status, status) "
                "VALUES (?,?,?,?,'pending')",
                (uuid.uuid4().hex, str(dispatch_id), int(revision), str(terminal_status)),
            )
            claimed = int(c.rowcount or 0) == 1
            if not claimed:
                # 只允许续做「进程中断留下的 pending」和「评论失败可补发」；
                # finalized/skipped 的同一 revision 不再重复收口。
                # B2：5min 是进程崩溃后重抢收口的明确业务窗口；sweep 间隔 60s，
                # 5min 足够覆盖单次重启，又避免把仍在正常发送的批次误抢。
                stale_before = _shift_db_time(_db_now(c), minutes=5)
                c.execute(
                    "UPDATE grape_t_org_dispatch_closure SET status='claimed', "
                    "updated_at=datetime('now') "
                    "WHERE dispatch_id=? AND revision=? AND "
                    "(status='pending' "
                    " OR (status='claimed' AND updated_at<=?) "
                    " OR (comment_posted=0 AND error LIKE 'comment:%'))",
                    (str(dispatch_id), int(revision), stale_before),
                )
                claimed = int(c.rowcount or 0) == 1
            db.commit()
        except Exception as exc:
            db.rollback()
            log.warning(f"org-dispatch: claim closure failed dispatch={dispatch_id} "
                        f"revision={revision}: {exc}")
            return False
    return claimed


def _update_closure_record(dispatch_id: str, revision: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [str(dispatch_id), int(revision)]
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"UPDATE grape_t_org_dispatch_closure SET {cols}, "
                "updated_at=datetime('now') WHERE dispatch_id=? AND revision=?",
                tuple(values),
            )
            db.commit()
    except Exception as exc:
        log.warning(f"org-dispatch: update closure failed dispatch={dispatch_id} "
                    f"revision={revision}: {exc}")


def _maybe_trigger_terminal_aggregate(dispatch_id: str, status: str) -> None:
    """批次进入终态时按 ``(dispatch_id, revision)`` 幂等收口。

    三道保护：
    1. **必须全部 target 终态**才允许收口/触发；有在途 target 时直接返回；
    2. 先写 closure 台账（原子抢占），再服务端确定性收口，最后持久化 org_aggregate
       重排事件；进程中断后下一轮 sweep 可续做；
    3. 评论/事件失败不回滚状态；同一 revision 的 finalized 记录不会重复触发。
    """
    if status not in DISPATCH_TERMINAL:
        return
    with db_lock:
        c = db.cursor()
        dispatch = _get_dispatch_row(c, dispatch_id)
        targets = _get_target_rows(c, dispatch_id) if dispatch else []
    if not dispatch:
        return
    if any(str(t.get("status") or "") not in TARGET_TERMINAL for t in targets):
        # 终态保护：即使调用方拿着一个旧 status 进来，也不得提前收口。
        return
    revision = int(dispatch.get("revision") or 1)
    from src.kernel import org_metrics
    org_metrics.observe_dispatch("terminal", status)
    if not _claim_terminal_closure(dispatch_id, revision, status):
        return
    record = {"status": "pending", "error": ""}
    try:
        finalized = runtime_public.finalize_org_issue_aggregation(dispatch, targets, status)
        record["comment_posted"] = 1 if finalized.get("comment_posted") else 0
        record["issue_status"] = str(finalized.get("issue_status") or "")
        action = str(finalized.get("action") or "finalized")
        record["status"] = action
        # 评论发送失败时记录可重试标记（下一轮 sweep 补发），避免永久缺聚合评论。
        record["error"] = str(finalized.get("comment_error") or "")[:500]
        if action == "pending":
            # target 在收口临界区里又回到在途（极端 race）：保留 pending 让下一轮
            # 重新收口，不触发聚合事件。
            _update_closure_record(dispatch_id, revision, **record)
            return
        if action == "skipped":
            record["status"] = "skipped"
            _update_closure_record(dispatch_id, revision, **record)
            return
    except Exception as exc:
        log.warning(f"org-dispatch: finalize org issue failed dispatch={dispatch_id}: {exc}")
        record["status"] = "pending"
        record["error"] = str(exc)[:500]
        _update_closure_record(dispatch_id, revision, **record)
        return
    try:
        triggered = runtime_public.trigger_org_aggregate(dispatch, targets, status)
        seq = int(triggered.get("seq") or 0)
        if seq:
            record["seq"] = seq
        elif str(triggered.get("status") or "") == "skipped":
            # 没有可派发的聚合节点/组织 Issue：不再每 60s 重试一个永远不会成功的触发。
            record["status"] = "skipped"
        else:
            # 事件未落库（seq=0）→ 保留 pending，下一轮 sweep 续做。
            record["status"] = "pending"
            record["error"] = record.get("error") or "aggregate_event_not_persisted"
    except Exception as exc:
        log.warning(f"org-dispatch: trigger aggregate failed dispatch={dispatch_id}: {exc}")
        record["status"] = "pending"
        record["error"] = (record.get("error") or "") or str(exc)[:500]
    _update_closure_record(dispatch_id, revision, **record)
    if record["status"] == "finalized":
        _record_dispatch_decision(dispatch, targets, status, record)


def _target_task_digests(target: dict) -> list[tuple[dict, dict]]:
    """读取单个目标子任务的结构化产出并提炼为上下文摘要。

    一个子 Issue 常有 coding/qa/sre 多次执行：分别保留「改了什么 / 验证了什么 /
    部署了什么」，只取最新一条会丢掉实现细节。
    """
    from src.kernel.context_digest import build_digest

    t = target or {}
    repo_key = str(t.get("repo_key") or "")
    issue_no = native_issue_number(t.get("child_issue_number"))
    issue_ref = f"#{issue_no}" if issue_no else ""
    memories = runtime_public.get_issue_task_digests(repo_key, issue_ref, limit=3)
    task_ref = str(t.get("child_task_id") or "")
    if task_ref.startswith("t_"):
        selected = runtime_public.get_latest_task_digest(repo_key, "", task_id=task_ref)
        if selected and selected.get("task_id") not in {
                m.get("task_id") for m in memories}:
            memories.insert(0, selected)
    if not memories:
        latest = runtime_public.get_latest_task_digest(repo_key, issue_ref)
        if latest:
            memories = [latest]
    out: list[tuple[dict, dict]] = []
    for memory in memories:
        digest = build_digest(
            memory.get("output"),
            title="",
            agent_type=memory.get("agent_type") or "",
            status=memory.get("status") or str(t.get("status") or ""),
            task_id=memory.get("task_id") or task_ref,
            errors=str(t.get("error") or memory.get("errors") or ""),
        )
        out.append((memory, digest))
    return out


def _digest_pr_refs(digests: list[dict]) -> list[str]:
    """从子任务产物里提取 PR 号（target.pr_number 在合入前可能仍为 0）。"""
    refs: list[str] = []
    for digest in digests:
        for item in digest.get("artifacts") or []:
            for num in re.findall(
                    r"(?i)(?:PR\s*#?|merge_requests?/)(\d+)", str(item)):
                if num not in refs:
                    refs.append(num)
    return refs


def _short_text(value: object, limit: int = 280) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit - 1].rstrip() + "…" if len(text) > limit else text


def _clean_requirement_text(value: object, limit: int = 320) -> str:
    lines: list[str] = []
    for raw in str(value or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("目标仓库（targets）") or line.startswith("只允许下派"):
            continue
        lines.append(line)
    return _short_text(" ".join(lines), limit)


def _record_dispatch_decision(dispatch: dict, targets: list[dict],
                              status: str, record: dict) -> None:
    """下派聚合完成后自动沉淀一条 decision 上下文（Issue #2269）。

    不只记录「是否完成」：从每个目标子任务的结构化产出中提取结论、关键动作、
    验证证据、产物、风险/后续与可复用经验。上下文是有限预算，摘要按字段截断，
    不重放执行日志。幂等 key=dispatch-<id>；失败仅告警，不影响聚合主流程。
    """
    try:
        from src.domains.mgmt import org_context_store as _ocs
        from src.kernel.context_digest import render_digest

        org = dispatch or {}
        org_id = str(org.get("org_id") or "")
        dispatch_id = str(org.get("id") or "")
        if not org_id or not dispatch_id:
            return
        issue_no = native_issue_number(org.get("org_issue_number"))
        title = f"下派 #{dispatch_id} 结论"
        try:
            plan = json.loads(org.get("plan_json") or "{}")
        except Exception:
            plan = {}
        try:
            dispatch_ctx = json.loads(org.get("context_json") or "{}")
        except Exception:
            dispatch_ctx = {}
        if not isinstance(plan, dict):
            plan = {}
        if not isinstance(dispatch_ctx, dict):
            dispatch_ctx = {}

        target_info: list[tuple[dict, list[tuple[dict, dict]]]] = []
        for t in targets or []:
            target_info.append((t, _target_task_digests(t)))

        key_lines: list[str] = []
        req_title = _short_text(plan.get("title") or dispatch_ctx.get("summary") or "")
        if req_title:
            key_lines.append(f"- 需求：{req_title}")
        req_desc = _clean_requirement_text(plan.get("description") or "", 320)
        if req_desc and req_desc != req_title:
            key_lines.append(f"- 需求描述：{req_desc}")
        goal = _short_text(dispatch_ctx.get("summary") or "", 280)
        if goal and goal != req_title:
            key_lines.append(f"- 目标：{goal}")
        acceptance = dispatch_ctx.get("acceptance") or []
        if isinstance(acceptance, str):
            acceptance = [acceptance]
        acceptance = [_short_text(x, 180) for x in acceptance if str(x or "").strip()]
        if acceptance:
            key_lines.append("- 验收：" + "；".join(acceptance[:8]))
        constraints = dispatch_ctx.get("constraints") or []
        if isinstance(constraints, str):
            constraints = [constraints]
        constraints = [_short_text(x, 180) for x in constraints if str(x or "").strip()]
        if constraints:
            key_lines.append("- 约束：" + "；".join(constraints[:8]))
        decisions = dispatch_ctx.get("decisions") or []
        if isinstance(decisions, str):
            decisions = [decisions]
        decisions = [_short_text(x, 180) for x in decisions if str(x or "").strip()]
        if decisions:
            key_lines.append("- 设计决策：" + "；".join(decisions[:8]))
        elif target_info:
            # 下派 context 没带 decisions 时，用 issue 角色的 Spec/范围结论补一条
            # 设计摘要，避免关键信息只剩需求与验收。
            _scope_notes: list[str] = []
            for _t, _memories in target_info:
                for _m, _dg in _memories:
                    if _dg.get("agent_type") == "issue" and _dg.get("conclusion"):
                        _note = _short_text(_dg["conclusion"], 220)
                        if _note and _note not in _scope_notes:
                            _scope_notes.append(_note)
            if _scope_notes:
                key_lines.append("- 设计/范围：" + "；".join(_scope_notes[:2]))

        lines = [f"# 下派 #{dispatch_id} 结论（{status}）", ""]
        if key_lines:
            lines += ["## 关键信息"] + key_lines + [""]
        lines += [
            "## 批次",
            f"- 组织需求：#{issue_no}",
            f"- 组织仓库：`{org.get('org_repo_key') or ''}`",
            f"- 目标仓库数：{len(targets or [])}",
            f"- 聚合状态：{(record or {}).get('status') or '-'}"
            f"；组织 Issue 状态：{(record or {}).get('issue_status') or '-'}",
            f"- 聚合评论：{'已写入' if (record or {}).get('comment_posted') else '未写入'}",
        ]
        if (record or {}).get("error"):
            lines.append(f"- 错误：{(record or {}).get('error')}")
        if targets:
            lines += ["", "## 目标一览",
                      "| 目标仓库 | 子 Issue | PR | 状态 | 错误 |",
                      "|---|---|---|---|---|"]
            for t, memories in target_info:
                _ci = native_issue_number((t or {}).get("child_issue_number"))
                _pr = int((t or {}).get("pr_number") or 0)
                _refs = _digest_pr_refs([d for _m, d in memories])
                _pr_text = (f"#{_pr}" if _pr else
                            (", ".join(f"#{n}" for n in _refs) if _refs else "-"))
                lines.append(
                    f"| `{(t or {}).get('repo_key') or ''}` | "
                    f"{('#' + str(_ci)) if _ci else '-'} | "
                    f"{_pr_text} | "
                    f"{(t or {}).get('status') or '-'} | "
                    f"{((t or {}).get('error') or '').replace('|', '/')[:120]} |")

        lines += ["", "## 目标执行摘要"]
        any_digest = False
        reusable: list[str] = []
        for t, memories in target_info:
            t = t or {}
            repo_key = str(t.get("repo_key") or "")
            _ci = native_issue_number(t.get("child_issue_number"))
            _pr = int(t.get("pr_number") or 0)
            refs = [
                f"子 Issue：{'#' + str(_ci) if _ci else '-'}",
                f"状态：{t.get('status') or '-'}",
            ]
            if _pr:
                refs.append(f"PR：#{_pr}")
            else:
                _refs = _digest_pr_refs([d for _m, d in memories])
                if _refs:
                    refs.append("PR：" + ", ".join(f"#{n}" for n in _refs))
            task_ids = [str(m.get("task_id") or "") for m, _ in memories
                        if m.get("task_id")]
            if task_ids:
                refs.append("任务：" + ", ".join(task_ids[:3]))
            lines += ["", f"### `{repo_key}`", "- " + " / ".join(refs)]
            rendered_any = False
            for idx, (_memory, digest) in enumerate(memories):
                # 历史角色的 next_step（如 issue→a2a_coding）已过期，只在最新
                # 一张卡片保留「执行时后续」，避免把旧动作误当当前风险。
                if idx > 0:
                    digest = dict(digest, next_step="")
                rendered = render_digest(digest, heading_level=4)
                if rendered:
                    rendered_any = True
                    any_digest = True
                    lines += ["", rendered]
                reusable.extend(digest.get("reusable") or [])
            if not rendered_any:
                lines += ["", "（子任务未返回结构化结论，仅保留状态）"]

        if reusable:
            seen: set[str] = set()
            uniq: list[str] = []
            for item in reusable:
                key = item.strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    uniq.append(item.strip())
            lines += ["", "## 跨仓可复用经验"]
            lines += [f"- {item}" for item in uniq[:12]]

        lines += ["", "> 自动沉淀自子任务结构化产出（结论/关键动作/验证/产物/风险）。"]
        content = "\n".join(lines)
        _encoded = content.encode("utf-8")
        if len(_encoded) > DECISION_MAX_BYTES:
            content = _encoded[:DECISION_MAX_BYTES].decode("utf-8", "ignore") \
                + "\n\n> （单条上下文超出上限，已截断；完整记录见子任务与事件）"
        _ocs.upsert_context(
            org_id, "decision", f"dispatch-{dispatch_id}", title, content,
            owner_id="", user_id="")

        # 有真实执行信息时同步沉淀一条组织知识，供后续检索/注入；
        # 只有状态、没有结构化产出的批次不写知识，避免污染知识库。
        if any_digest:
            try:
                from src.domains.mgmt.org_knowledge import upsert_knowledge

                # 知识库只保留「结论 + 可复用经验」，不重复 decision 的动作/产物全量，
                # 避免同一批次在 DB 和仓库镜像里双份膨胀。
                k_lines = [
                    f"# 下派 #{dispatch_id} 经验沉淀（{status}）", "",
                    f"- 组织需求：#{issue_no}", "",
                    "## 目标结论",
                ]
                for t, memories in target_info:
                    repo_key = str((t or {}).get("repo_key") or "")
                    for _memory, digest in memories:
                        concl = (digest.get("conclusion")
                                 or digest.get("issue_summary") or "")
                        if concl:
                            k_lines.append(
                                f"- `{repo_key}` / {digest.get('agent_type') or '-'}: "
                                f"{concl[:240]}")
                if reusable:
                    k_lines += ["", "## 可复用经验"]
                    k_lines += [f"- {item}" for item in reusable[:12]]
                knowledge_content = "\n".join(k_lines).strip()
                if knowledge_content:
                    upsert_knowledge(
                        org_id, org.get("org_repo_key") or "",
                        kind="retrospective",
                        name=f"下派 #{dispatch_id} 经验沉淀",
                        description="组织下派跨仓执行经验（自动沉淀）",
                        content=knowledge_content,
                        tags=["org", "dispatch", "retrospective"],
                        applies_to="org", owner_id="", created_by="",
                        source="agent", publish=False)
            except Exception as ke:
                log.warning(f"record dispatch knowledge failed dispatch={dispatch_id}: {ke}")
        # 防止上下文随运行次数无限增长：热记忆保留最近 N 条，旧的压缩进滚动归档。
        try:
            from src.domains.mgmt.org_context_retention import compact_org_memory

            compact_org_memory(org_id)
        except Exception as ce:
            log.warning(f"compact org memory failed org={org_id}: {ce}")
    except Exception as e:
        log.warning(f"record dispatch decision failed dispatch={(dispatch or {}).get('id')}: {e}")


def sweep_once() -> int:
    """推进所有非终态下派批次；返回处理的 dispatch 数（供测试/运维手动触发）。"""
    with db_lock:
        c = db.cursor()
        # 非终态批次 + 仍有在途目标的批次。现在 partial_failed 只在全部 target
        # 终态后才出现，因此这里不会再出现「已终态但仍在跑」的批次。
        c.execute(
            "SELECT id FROM grape_t_org_dispatch WHERE status IN ('dispatching','running','aggregating') "
            "UNION "
            "SELECT DISTINCT dispatch_id FROM grape_t_org_dispatch_target "
            "WHERE status IN ('pending','creating','running','needs_review') "
            "OR (status='failed' AND COALESCE(failure_class,'') IN ('transient','retryable','timeout')) "
            "LIMIT ?",
            (SWEEP_BATCH_LIMIT,),
        )
        dispatch_ids = [str(r[0] or "") for r in c.fetchall()]
        # 已进入终态但当前 revision 尚未收口 / 收口中断的批次
        pending_closure = _terminal_dispatches_pending_closure(c, SWEEP_BATCH_LIMIT)
    from src.kernel import org_metrics
    org_metrics.set_dispatch_inflight(len(dispatch_ids))
    for dispatch_id in dispatch_ids:
        try:
            _refresh_targets_from_issues(dispatch_id)
            status = _aggregate_dispatch(dispatch_id)
            _enqueue_terminal_comments(dispatch_id)
            _maybe_trigger_terminal_aggregate(dispatch_id, status)
        except Exception as exc:
            log.warning(f"org-dispatch sweep failed dispatch={dispatch_id}: {exc}")
    for dispatch_id, _revision in pending_closure:
        try:
            with db_lock:
                c = db.cursor()
                row = _get_dispatch_row(c, dispatch_id)
            if not row:
                continue
            _maybe_trigger_terminal_aggregate(dispatch_id, row["status"])
        except Exception as exc:
            log.warning(f"org-dispatch aggregate trigger failed dispatch={dispatch_id}: {exc}")
    return len(set(dispatch_ids) | {str(x[0]) for x in pending_closure})


async def org_dispatch_sweep_loop() -> None:
    """Mgmt 进程内周期汇总循环（stop 时被 cancel）。"""
    import asyncio

    log.info(f"Org dispatch sweeper loop started (interval={SWEEP_INTERVAL_SECONDS}s)")
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(sweep_once)
        except Exception as exc:
            log.warning(f"org-dispatch sweep error: {exc}")
        try:
            from src.domains.mgmt.org_retention import maybe_purge_expired_org_records

            await asyncio.to_thread(maybe_purge_expired_org_records)
        except Exception as exc:
            log.warning(f"org-dispatch retention error: {exc}")
        try:
            from src.domains.mgmt.org_provision import retry_pending_branch_provisions

            await asyncio.to_thread(retry_pending_branch_provisions)
        except Exception as exc:
            log.warning(f"org-provision branch retry error: {exc}")
        try:
            # Issue #5231：存量组织仓库清单补全（早已 provision ready 但从未枚举过
            # 组织命名空间的组织，需要一次补全同步才有可关联清单）。
            from src.domains.mgmt.org_repo_inventory import backfill_org_inventories

            await asyncio.to_thread(backfill_org_inventories)
        except Exception as exc:
            log.warning(f"org-repo-inventory backfill error: {exc}")


# ---------------------------------------------------------------------------
# 取消 / 重试
# ---------------------------------------------------------------------------

def cancel_dispatch(org_id: str, dispatch_id: str, *, user: dict) -> dict:
    """取消批次：可取消在途目标；已完成/待审目标视为 unresolved，绝不谎报整批取消。

    与旧实现的关键差异：
    - 不再用 dispatch.status 拦取消，而是看「是否仍有在途 target」——早先
      partial_failed 终态 + 其他 target 仍在跑时无法取消；
    - completed / needs_review 不计入可取消集合，直接 unresolved（防止把已交付
      的子单从父需求里抹掉）；结果取决于真实 target 状态而不是 sweep 时序；
    - 取消成功后立即按真实终态汇总/触发收口，并落 target 终态评论。
    """
    with db_lock:
        c = db.cursor()
        dispatch = _get_dispatch_row(c, dispatch_id)
        if not dispatch or str(dispatch["org_id"] or "") != str(org_id):
            raise _error(404, "ORG_REPO_NOT_FOUND", "Dispatch not found")
        if dispatch["status"] == "cancelled":
            return {"ok": True, "already_cancelled": True,
                    "dispatch_id": dispatch_id, "status": "cancelled"}
        targets = _get_target_rows(c, dispatch_id)
    in_flight = [t for t in targets if t["status"] in TARGET_IN_FLIGHT]
    if not in_flight:
        raise _error(400, "INVALID_TARGET", "Dispatch cannot be cancelled in its current state")

    cancelled = 0
    unresolved: list[str] = []
    for t in targets:
        status = str(t.get("status") or "")
        if status in ("completed", "needs_review"):
            # 已有交付/待审结果：取消不能把它们变成 cancelled，也不谎报整批取消。
            unresolved.append(t["repo_key"])
            continue
        if status == "cancelled":
            continue
        if status not in ("pending", "creating", "running"):
            continue
        has_child = bool(native_issue_number(t["child_issue_number"]))
        task_id = int(t["child_task_id"] or 0)
        if not task_id and has_child:
            _issue = runtime_public.issue_brief(
                t["repo_key"], native_issue_number(t["child_issue_number"])) or {}
            task_id = int(_issue.get("id") or 0)
        if task_id:
            try:
                runtime_public.cancel_issue_core(task_id, user_id=None)
                cancelled += 1
            except HTTPException as exc:
                log.warning(f"org-dispatch: cancel child {t['repo_key']} "
                            f"#{t['child_issue_number']} rejected: {exc.detail}")
                unresolved.append(t["repo_key"])
                continue
            except Exception as exc:
                log.warning(f"org-dispatch: cancel child failed {t['repo_key']}: {exc}")
                unresolved.append(t["repo_key"])
                continue
        elif status in ("creating", "running") and has_child:
            log.warning(f"org-dispatch: no task resolvable for in-flight target "
                        f"{t['repo_key']}#{t['child_issue_number']}")
            unresolved.append(t["repo_key"])
            continue
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_org_dispatch_target SET status='cancelled', "
                "finished_at=datetime('now'), revision=revision+1, "
                "updated_at=datetime('now') "
                "WHERE id=? AND status IN ('pending','creating','running')",
                (t["id"],),
            )
            if int(c.rowcount or 0) > 0:
                _bump_revision(c, dispatch_id)
            db.commit()
    actor_id = str((user or {}).get("id") or "")
    _enqueue_terminal_comments(dispatch_id)
    status = _aggregate_dispatch(dispatch_id, actor_id=actor_id)

    if unresolved:
        # 仍有目标未能取消（子单已完成/待审 / 取消失败 / 任务不可定位）：绝不置
        # cancelled，否则接口谎报已取消、target 与 dispatch 长期漂移。
        _refresh_targets_from_issues(dispatch_id)
        status = _aggregate_dispatch(dispatch_id, actor_id=actor_id)
        _enqueue_terminal_comments(dispatch_id)
        if status in DISPATCH_TERMINAL:
            _maybe_trigger_terminal_aggregate(dispatch_id, status)
        log.warning(f"org-dispatch: cancel #{dispatch_id} held, unresolved={unresolved}")
        return {
            "ok": False,
            "dispatch_id": dispatch_id,
            "status": status,
            "cancelled_children": cancelled,
            "unresolved_targets": unresolved,
        }

    _audit("dispatch_cancelled", actor_id, {
        "org_id": str(org_id),
        "dispatch_id": str(dispatch_id),
        "cancelled_children": cancelled,
        "targets": [t["repo_key"] for t in targets],
    })
    if status in DISPATCH_TERMINAL:
        _maybe_trigger_terminal_aggregate(dispatch_id, status)
    from src.kernel import org_metrics
    org_metrics.observe_dispatch("cancelled", status or "cancelled")
    return {"ok": True, "dispatch_id": dispatch_id, "status": status or "cancelled",
            "cancelled_children": cancelled}


def _cancel_inflight_agents(repo_key: str, issue_number) -> int:
    """终止目标子 Issue 上 queued/dispatched/running 的 agent 任务（不置 issue 取消）。

    重试前调用：先停掉旧执行再重触发，避免「超时但原 agent 仍在跑」时新老两次执行
    并发改同一仓库。语义与 ``cancel_issue_core`` 的 agent 终止段一致，但不标记 Issue
    终态（重试要复用该 Issue）。
    """
    if not native_issue_number(issue_number):
        return 0
    issue_key = f"#{native_issue_number(issue_number)}"
    try:
        running = runtime_public.inflight_tasks(repo_key, issue_key)
    except Exception:
        running = []
    for at_id, at_seq in running:
        try:
            runtime_public.cancel_task(at_id)
        except Exception:
            pass
        try:
            if at_seq:
                runtime_public.cancel_direct_task(at_seq)
        except Exception:
            pass
        try:
            if at_seq:
                runtime_public.update_event_status(at_seq, "cancelled")
        except Exception:
            pass
    if running:
        try:
            runtime_public.cancel_inflight_tasks(repo_key, issue_key)
        except Exception:
            pass
    return len(running)


def _trigger_child_issue(repo_key: str, issue_number, scene_id: str) -> dict:
    """重新触发已存在子 Issue 的目标仓库场景。

    复用 pipeline 入口（issue_opened 原生 payload + 内部触发标记），不新建 Issue；
    先清该 Issue 的活跃守卫，避免重试被旧 running 事件挡住。事件头与载荷按平台卡
    的 `webhook_dialect` 派生（GitHub/GitLab/Gitee 各有自己的事件族），不再按
    provider 二元分支写死 X-GitHub-Event / X-Gitcode-Event。
    """
    provider, owner, name = parse_repo_key(repo_key)
    num = native_issue_number(issue_number)
    try:
        runtime_public.clear_event_active_guard(repo_key, f"#{num}")
    except Exception:
        pass
    card = None
    try:
        from src.domains.runtime.public import get_platform_card

        card = get_platform_card(provider)
    except Exception as exc:  # noqa: BLE001 - 卡缺失按不可触发处理，不误用别家协议
        log.warning(f"org-dispatch: platform card lookup failed provider={provider!r}: {exc}")
    dialect = str(getattr(card, "webhook_dialect", "") or "").strip().lower()
    header_name = str(getattr(card, "event_header", "") or "").strip()
    if not header_name or dialect not in ("github_web", "gitee_v5", "gitlab_v4"):
        log.warning(f"org-dispatch: cannot trigger child issue provider={provider!r} "
                    f"dialect={dialect!r} (platform card missing/unsupported)")
        return {"ok": False, "seq": 0,
                "reason": "platform_card_webhook_dialect_unavailable"}
    if dialect == "github_web":
        payload = {
            "action": "opened",
            "issue": {"number": num, "title": "", "user": {}},
            "repository": {"full_name": f"{owner}/{name}"},
            "sender": {},
            "_grape_internal_trigger": True,
        }
        header_value = "issues"
    elif dialect == "gitlab_v4":
        payload = {
            "object_kind": "issue",
            "object_attributes": {"iid": num, "title": "", "action": "open",
                                  "state": "opened"},
            "project": {"path_with_namespace": f"{owner}/{name}"},
            "user": {},
            "_grape_internal_trigger": True,
        }
        header_value = "Issue Hook"
    else:
        payload = {
            "object_kind": "issue",
            "object_attributes": {"iid": num, "title": "", "action": "open"},
            "project": {"path_with_namespace": f"{owner}/{name}"},
            "user": {},
            "_grape_internal_trigger": True,
        }
        header_value = "issue_opened"
    headers = {"Content-Type": "application/json", header_name: header_value}
    result = runtime_public.run_pipeline(
        json.dumps(payload).encode(), headers,
        account=repo_key, repo_key_override=repo_key)
    return {"ok": bool(result.get("ok")), "seq": int(result.get("seq") or 0)}


def _claim_failed_target_for_retry(target_id: str, next_status: str) -> bool:
    """仅允许一个重试请求抢占失败目标，返回是否由本请求抢占成功。"""
    if next_status not in ("creating", "running"):
        raise ValueError(f"unsupported retry status: {next_status}")
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT dispatch_id, repo_key, child_issue_number "
            "FROM grape_t_org_dispatch_target WHERE id=?",
            (str(target_id),),
        ).fetchone()
        dispatch_id = str(row[0] or "") if row else ""
        repo_key = str(row[1] or "") if row else ""
        child = native_issue_number(row[2]) if row else 0
    # 锁外读跨域证据：runtime 独立库/进程下，持 mgmt 锁等远端会把创建与 sweep 一起拖住。
    attempt_seq = 0
    if repo_key and child:
        try:
            attempt_seq = int((runtime_public.latest_task_meta(
                repo_key, f"#{child}") or {}).get("event_seq") or 0)
        except Exception as exc:
            log.warning(f"org-dispatch: read attempt seq failed "
                        f"{repo_key}#{child}: {exc}")
            attempt_seq = 0
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status=?, error='', "
            "attempt_no=attempt_no+1, attempt_started_seq=?, "
            "outcome='', failure_class='', evidence_json='', "
            "retry_count=0, last_progress_at=NULL, "
            "revision=revision+1, started_at=datetime('now'), finished_at=NULL, "
            "updated_at=datetime('now') "
            "WHERE id=? AND status='failed'",
            (next_status, attempt_seq, str(target_id)),
        )
        claimed = int(c.rowcount or 0) == 1
        if claimed and dispatch_id:
            _bump_revision(c, dispatch_id)
        db.commit()
        return claimed


async def retry_target(org_id: str, dispatch_id: str, repo_key: str, *, user: dict) -> dict:
    """重试单个失败目标；已建子 Issue 一律复用，不新建 Issue。"""
    repo_key = to_repo_key(str(repo_key or "").strip())
    with db_lock:
        c = db.cursor()
        dispatch = _get_dispatch_row(c, dispatch_id)
        if not dispatch or str(dispatch["org_id"] or "") != str(org_id):
            raise _error(404, "ORG_REPO_NOT_FOUND", "Dispatch not found")
        target = _get_target_row(c, dispatch_id, repo_key)
        if not target:
            raise _error(404, "ORG_REPO_NOT_FOUND", "Target repository is not in this dispatch")
    if dispatch["status"] == "cancelled":
        raise _error(400, "INVALID_TARGET", "Cancelled dispatches cannot be retried")
    if target["status"] != "failed":
        raise _error(400, "INVALID_TARGET", "Only failed targets can be retried")

    actor_id = str((user or {}).get("id") or "")
    plan = {}
    try:
        plan = json.loads(dispatch.get("plan_json") or "{}")
    except Exception:
        plan = {}
    context = {}
    try:
        context = json.loads(dispatch.get("context_json") or "{}")
    except Exception:
        context = {}

    if native_issue_number(target["child_issue_number"]):
        issue_number = native_issue_number(target["child_issue_number"])
        scene_id = str(target["scene_id"] or "")
        if not scene_id:
            _requested = _requested_target_scene(dispatch, repo_key)
            import asyncio
            _resolved = await asyncio.to_thread(
                _resolve_target_scene_detail, repo_key, _requested, user=user)
            scene_id = str(_resolved.get("scene_id") or "")
        if not scene_id:
            _mark_target_failed(str(target["id"] or ""), "NO_TARGET_SCENE: Target repository has no available scene")
            _aggregate_dispatch(dispatch_id, actor_id=actor_id)
            raise _error(400, "NO_TARGET_SCENE", "Target repository has no available scene")
        if not _claim_failed_target_for_retry(str(target["id"] or ""), "running"):
            raise _error(409, "TARGET_RETRY_IN_PROGRESS", "Target retry is already in progress")
        # 先终止原在途 agent，避免新老两次执行并发改同一仓库
        _cancel_inflight_agents(repo_key, issue_number)
        _issue = runtime_public.issue_brief(repo_key, issue_number) or {}
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_org_dispatch_target SET scene_id=?, "
                "child_task_id=COALESCE(NULLIF(child_task_id, 0), ?), "
                "updated_at=datetime('now') WHERE id=? AND status='running'",
                (scene_id, int(_issue.get("id") or 0), str(target["id"] or "")),
            )
            db.commit()
        try:
            from src.api.session_store import set_issue_scene

            # Issue #4486: backfill the owner when an org redistribution switches
            # the scene, so the dispatched task is never user_id=0 (unclaimable by
            # a scope=user engine). None keeps the stored value; never write 0.
            _owner_uid = None
            try:
                from src.domains.mgmt import public as _mg_pub

                _creator = _mg_pub.scene_created_by_any(scene_id, repo_key) or ""
                if _creator:
                    _owner_uid = _mg_pub.account_id_by_username_ci_any(_creator) or None
                if not _owner_uid:
                    _owner_uid = _mg_pub.scene_owner_uid_any(scene_id, repo_key) or None
            except Exception:
                _owner_uid = None
            set_issue_scene(repo_key, f"#{issue_number}", scene_id, scene_user_id=_owner_uid)
        except Exception as exc:
            log.warning(f"org-dispatch: retry set scene failed {repo_key}#{issue_number}: {exc}")
        try:
            ret = _trigger_child_issue(repo_key, issue_number, scene_id)
        except Exception as exc:
            log.warning(f"org-dispatch: retrigger child {repo_key}#{issue_number} failed: {exc}")
            _mark_target_failed(str(target["id"] or ""), f"TRIGGER_FAILED: {exc}"[:500])
        else:
            if not (ret or {}).get("ok"):
                log.warning(f"org-dispatch: retrigger child {repo_key}#{issue_number} "
                            f"not accepted: {ret}")
                _mark_target_failed(str(target["id"] or ""),
                                    "TRIGGER_FAILED: 目标仓库流水线未接收触发")
    else:
        # 未建子单（NO_TARGET_SCENE / BOT_TOKEN_MISSING）：重走建单，复用同一 target 行
        if not _claim_failed_target_for_retry(str(target["id"] or ""), "creating"):
            raise _error(409, "TARGET_RETRY_IN_PROGRESS", "Target retry is already in progress")
        claimed_target = dict(target)
        claimed_target["status"] = "creating"
        await _create_child_issue(
            dispatch, claimed_target,
            title=plan.get("title") or f"组织需求 #{native_issue_number(dispatch['org_issue_number'])}",
            org_title=plan.get("org_title") or "",
            description=plan.get("description") or "", context=context,
            actor_id=actor_id,
            operator_name=str((user or {}).get("username") or ""),
            actor_user=user,
        )

    _aggregate_dispatch(dispatch_id, actor_id=actor_id)
    _enqueue_terminal_comments(dispatch_id)
    detail = get_dispatch_detail(org_id, dispatch_id)
    if detail.get("status") in DISPATCH_TERMINAL:
        _maybe_trigger_terminal_aggregate(dispatch_id, str(detail.get("status") or ""))
    refreshed = next((t for t in detail["targets"] if t["repo_key"] == repo_key), None)
    _audit("target_retried", actor_id, {
        "org_id": str(org_id),
        "dispatch_id": str(dispatch_id),
        "repo_key": repo_key,
        "child_issue_number": native_issue_number((refreshed or {}).get("child_issue_number")),
    })
    from src.kernel import org_metrics
    org_metrics.observe_dispatch("retried", str(detail.get("status") or ""))
    return {"ok": True, "target": refreshed, "dispatch_status": detail["status"]}


# 兼容旧入口：server_tasks/外部调用仍从 org_dispatch 导入 outbox worker。
from src.domains.mgmt.org_dispatch_outbox import (  # noqa: E402,F401
    drain_comment_outbox,
    org_dispatch_comment_loop,
)
