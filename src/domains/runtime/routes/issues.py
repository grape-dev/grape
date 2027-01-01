from src.kernel.audit.decorators import audited
"""Issues 路由：以 Issue 为中心对外整体开放（阶段 + 事件 + pipeline）。

与 /api/tasks、/api/events 不同，本路由按 「Issue 视角」聚合：
- issue 基本信息 + pipeline 阶段（issue_state.stage/owner_agent/scene）+ 任务中心状态（tasks.status）
- 该 Issue 的事件流（events 表，按 issue_id 聚类）
- Issue pipeline 路线图（event.json 结构化链）

认证：`get_current_user_or_api_key`（JWT / tk_ 会话 token / grape_ API Key 三通道）。
- 读类（列表/详情/事件/pipeline/GET status）→ dual 可达。
- 写/操作类（create/start/confirm-done/cancel/resume/PUT status/clarify/attachments 写）→ `require_no_session_token`
  （用户仅限 user_only，`tk_` → 403；避免 Agent 任意改状态干扰 pipeline）。
Design: docs/weekly-02/issues-api-design.md
"""

import os
import inspect

import re

import asyncio

import socket

import copy as _copy_cache
import functools as _ft_cache

from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor
import threading as _th_cache
import time as _time_cache

from fastapi import APIRouter, HTTPException, Depends, Query, File, UploadFile, Request

from pydantic import BaseModel, Field
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.api.auth_caps import (REPO_SESSION, REVIEW_ACTION, TAKEOVER,
                                bound_repo_key, has_capability, has_scope,
                                is_repo_session, is_worker_session,
                                session_can_write_repo)

from src.api.deps import (get_current_user_or_api_key, get_user_or_none,
                          guard_repo_read, check_repo_write_access, check_repo_access,
                          require_no_session_token, require_no_session_token_or_admin, require_org_member)
from src.api.pipeline_constants import DISPATCHABLE_AGENTS as _DEV_OPS_AGENTS

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS
from src.kernel.id_gen import uuid7_str
from src.kernel.issue_ident import (
    SYNTHETIC_CARD_STAGE, native_issue_number, normalize_issue_ident,
    is_actionable_issue_number, is_synthetic_card_ident, synthetic_card_kind,
)
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile
from src.domains.runtime.text_integrity import assert_text_integrity
from src.domains.runtime.search_policy import (
    SearchTimeoutError as _SearchTimeoutError,
    is_search_timeout_error as _is_search_timeout_error,
    run_search as _run_search,
    search_max_results as _search_max_results,
    search_timeout_detail as _search_timeout_detail,
    search_timeout_seconds as _search_timeout_seconds,
)
from src.domains.runtime.search_sql import issue_search_clause as _issue_search_clause
from src.domains.runtime import pr_subscription_summary as _pr_summary


# A13 观测接入（架构守护 BLOCKED#2 整改 2026-11-28）：issues 写路径结果计数。
# 四条新增写路径（评论写入/处置登记/介入建单/repush）各注册 result 维度 counter。
# 注册失败降级 None 不阻断写路径；模式对齐 repogit.py:2066-2086 / delivery_verify.py:110-118。
_issues_write_total = None
_loop_stats_requests_total = None
_loop_stats_duration_seconds = None
_loop_stats_response_bytes = None
_per_page_zero_requests_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC_issues, Histogram as _PH_issues
    from src.domains.insight import public as _obs_public_issues
    _issues_reg = _obs_public_issues.prometheus_registry()
    _issues_write_total = _PC_issues(
        "grape_runtime_issues_write_total",
        "issues write-path outcomes by path and result (A13)",
        ["path", "result"], registry=_issues_reg)
    _loop_stats_requests_total = _PC_issues(
        "grape_runtime_issues_loop_stats_requests_total",
        "issues loop-stats aggregation requests by result",
        ["result"], registry=_issues_reg)
    _loop_stats_duration_seconds = _PH_issues(
        "grape_runtime_issues_loop_stats_duration_seconds",
        "issues loop-stats aggregation latency in seconds",
        ["result"], registry=_issues_reg)
    _loop_stats_response_bytes = _PH_issues(
        "grape_runtime_issues_loop_stats_response_bytes",
        "issues loop-stats aggregation response size in bytes",
        registry=_issues_reg)
    _per_page_zero_requests_total = _PC_issues(
        "grape_runtime_issues_per_page_zero_requests_total",
        "repo issue list per_page=0 requests by outcome",
        ["outcome"], registry=_issues_reg)
except Exception as _e_issues_metrics:  # noqa: BLE001
    _issues_write_total = None
    _loop_stats_requests_total = None
    _loop_stats_duration_seconds = None
    _loop_stats_response_bytes = None
    _per_page_zero_requests_total = None
    log.warning(f"issues metrics unavailable: {type(_e_issues_metrics).__name__}: {_e_issues_metrics}")


_PR_SUMMARY_HISTOGRAM_BUCKETS = (0, 1, 5, 20, 50, 100, 250, 500, 1000, 2500, 5000)
try:
    from prometheus_client import Histogram as _PH_issues
    from src.domains.insight import public as _obs_public_issues
    _issues_pr_summary_rows = _PH_issues(
        "grape_runtime_issues_pr_summary_rows",
        "PR subscription summary rows read per list/query request (Issue #7799)",
        buckets=_PR_SUMMARY_HISTOGRAM_BUCKETS,
        registry=_obs_public_issues.prometheus_registry())
except Exception as _e_pr_rows_metrics:
    _issues_pr_summary_rows = None
    log.warning(f"issues pr summary rows metric unavailable: {type(_e_pr_rows_metrics).__name__}: {_e_pr_rows_metrics}")

def _metrics_write_inc(path: str, result: str) -> None:
    if _issues_write_total is not None:
        try:
            _issues_write_total.labels(path=path, result=result).inc()
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')


def _metrics_loop_stats(result: str, duration: float, response_bytes=None) -> None:
    try:
        if _loop_stats_requests_total is not None:
            _loop_stats_requests_total.labels(result=result).inc()
        if _loop_stats_duration_seconds is not None:
            _loop_stats_duration_seconds.labels(result=result).observe(max(0.0, duration))
        if response_bytes is not None and _loop_stats_response_bytes is not None:
            _loop_stats_response_bytes.observe(max(0, int(response_bytes)))
    except Exception as _exc:
        log.warning(f"issues loop-stats metrics failed result={result}: "
                    f"{type(_exc).__name__}: {_exc}")


def _metrics_per_page_zero_inc(outcome: str) -> None:
    if _per_page_zero_requests_total is not None:
        try:
            _per_page_zero_requests_total.labels(outcome=outcome).inc()
        except Exception as _exc:
            log.warning(f"issues per_page=0 metric failed outcome={outcome}: "
                        f"{type(_exc).__name__}: {_exc}")


class _OwnedCursor:

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _DomainDbProxy:

    def _route(self) -> str | None:
        from src.kernel import db_registry
        try:
            return db_registry.route_of("runtime")
        except db_registry.DomainUnavailable as _e:
            log.debug(f"runtime domain unavailable (no fallback to process db): {_e}")
            return None

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.route_of("runtime") == "domain":
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        _route = self._route()
        if _route != "local":
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        _route = self._route()
        if _route is None:
            return None
        if _route == "domain":
            from src.kernel import db_registry
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_rt_db = _DomainDbProxy()

# 纯读游标：三库自有 DSN 下走独立连接，不陪跑进程级 db_lock（见 db_read.py 说明）。
from src.domains.runtime.db_read import runtime_read


from src.kernel.time_utils import normalize_event_time

from src.domains.runtime.issues_center import (TaskAwaitingInputBody, TaskPendingReviewBody,
                                   _review_pass, _review_reject, _set_issue_pending_review,
                                   _set_issue_pending_review_with_prior,
                                   _decode_review_pass_record,
                                   _read_issue_status, _read_issue_status_by_id,
                                   issue_status_text, read_issue_business_status_by_id,
                                   read_issue_row_by_id,
                                   get_external_sync_status as _get_external_sync_status)

router = APIRouter(prefix="/api/issues", tags=["issues"])

def _num_from_issue_id(issue_id: str) -> str:
    _raw = str(issue_id or "")
    if _raw.startswith("#pr_"):
        return ""
    return normalize_issue_ident(_raw)


# ：PR 订阅伪 id 形态 `#pr_<pr_num>_<scene_id>`（scene 可缺省，兼容历史
# `#pr_<pr_num>`）。仅接受数字 PR 号 + 合法 scene 字符，非法形态由入口继续判 400。
_PR_PSEUDO_RE = re.compile(r"^#?pr_([0-9]+)(?:_([A-Za-z0-9._-]+))?$")


def _parse_pr_pseudo_issue_id(raw) -> dict | None:
    """解析 PR 订阅伪 id（Issue #5246）；非法返回 None。

    返回 `{pr_number, scene_id, issue_number, ref}`：
    - `issue_number` 为落库合成键（`pr_<pr_num>[_<scene>]`，对应 issue.issue_number 列）；
    - `ref` 为对外伪 id（`#pr_<pr_num>[_<scene>]`）。
    """
    t = str(raw or "").strip()
    _m = _PR_PSEUDO_RE.fullmatch(t)
    if not _m:
        return None
    _pr_num = int(_m.group(1))
    if _pr_num <= 0:
        return None
    _scene = (_m.group(2) or "").strip()
    _key = f"pr_{_pr_num}_{_scene}" if _scene else f"pr_{_pr_num}"
    return {"pr_number": _pr_num, "scene_id": _scene,
            "issue_number": _key, "ref": f"#{_key}"}


def _pr_subscription_event_exists(repo_key: str, pr_number: int) -> bool:
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND (issue_id=? OR issue_id LIKE ?) LIMIT 1",
                (repo_key, f"#pr_{pr_number}", f"#pr_{pr_number}_%"))
            return c.fetchone() is not None
    except Exception as _e:
        log.warning(f"issues: PR subscription existence check failed {repo_key}/#{pr_number}: {_e}")
        return True


def _pr_subscription_title(repo_key: str, pr_number: int) -> str:
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                "SELECT title FROM events WHERE repo_key=? AND (issue_id=? OR issue_id LIKE ?) "
                "AND title IS NOT NULL AND title!='' ORDER BY seq DESC LIMIT 1",
                (repo_key, f"#pr_{pr_number}", f"#pr_{pr_number}_%"))
            row = c.fetchone()
        return (row[0] if row else "") or ""
    except Exception:
        return ""


# ：PR 维度审核点无法承载时的官方降级路径（与 runbook 降级分支一致）。
_PR_DEGRADE_HINT = (
    "PR 订阅场景请核对可用票据：CLI（grape 0.3.4 仅收纯数字）用 `--issue_id $PR_NUMBER`，"
    "非 CLI 可直接用 PR 票据 id 或 body.pr_number；若平台未提供该票据，"
    "按官方降级路径一次收尾：在 PR 评论中记录待人工判断项，"
    "并把 PR 链接写入 references 字段（与 #10730 runbook 降级分支一致），不要重复重试本接口。"
)
_PR_FALLBACK_DETAIL = {
    "channel": "pr_comment",
    "references": "PR 链接 + 待人工判断项",
    "runbook": "#10730 降级分支",
}


def _pr_subscription_tickets(repo_key: str, pr_number: int) -> list[dict]:
    if not repo_key or not int(pr_number or 0):
        return []
    from src.kernel.bulk_read import reader
    try:
        with reader("runtime") as c:
            c.execute(
                "SELECT seq, issue_id, scene_id, event_type, agent_type, title, status "
                "FROM events WHERE repo_key=? AND issue_id LIKE ? ORDER BY seq DESC",
                (repo_key, f"#pr_{int(pr_number)}%"))
            rows = c.fetchall()
    except Exception as _e:
        log.warning(f"issues: read PR subscription tickets failed {repo_key}/#{pr_number}: {_e}")
        return []
    _out, _seen = [], set()
    for r in rows:
        _iid = r[1] or ""
        _parsed = _parse_pr_pseudo_issue_id(_iid)
        if _parsed is None or _parsed["pr_number"] != int(pr_number) or _iid in _seen:
            continue
        _seen.add(_iid)
        _scene = r[2] or _parsed["scene_id"]
        _out.append({"seq": r[0], "ticket_id": _iid, "scene_id": _scene,
                     "event_type": r[3] or "", "agent_type": r[4] or "",
                     "title": r[5] or "", "status": r[6] or ""})
    return _out


def _pr_ticket_not_found(pr_number: int, scene_id: str, tickets: list[dict]) -> HTTPException:
    _want = f"pr_{int(pr_number)}" + (f"_{scene_id}" if scene_id else "")
    _ids = [t["ticket_id"].lstrip("#") for t in tickets]
    _msg = f"PR 票据不存在：仓库内没有该 PR 的订阅任务记录（{_want}）。"
    if _ids:
        _msg += "该 PR 可用票据：" + "、".join(_ids) + "。"
    _msg += _PR_DEGRADE_HINT
    return HTTPException(status_code=404, detail={
        "code": 404, "message": _msg, "reason": "pr_subscription_not_found",
        "pr_number": int(pr_number), "scene_id": scene_id,
        "pr_ticket_ids": _ids, "fallback": dict(_PR_FALLBACK_DETAIL),
    })


def _session_pr_ticket(user: dict):
    if user.get("auth_type") != "session_token":
        return None
    _key = str(user.get("session_key") or "")
    if not _key:
        return None
    try:
        from src.kernel.bulk_read import reader
        with reader("runtime") as c:
            c.execute("SELECT issue_id FROM agent_tasks WHERE id=?", (_key,))
            _row = c.fetchone()
    except Exception as _e:
        log.warning(f"issues: read session PR ticket failed ({_key}): {_e}")
        return None
    _parsed = _parse_pr_pseudo_issue_id(_row[0]) if _row and _row[0] else None
    if _parsed is None:
        return None
    return _parsed["pr_number"], _parsed["scene_id"]


def _require_pr_review_scope(pr_number: int, user: dict) -> None:
    if not str(user.get("session_key") or ""):
        return
    _scope = _session_pr_ticket(user)
    if not _scope:
        raise _review_forbidden(
            "pr_review_requires_pr_subscription",
            "PR 维度审核点仅限 PR 订阅任务调用（会话任务 issue_id 非 pr_ 伪票据）",
            "PR 维度置位请使用该 PR 的订阅任务会话；真实 Issue 任务请用数字 issue_id "
            "调用 pending-review。")
    if _scope[0] != int(pr_number):
        raise _review_forbidden(
            "pr_ticket_scope_mismatch",
            f"跨 PR 越权：会话任务属于 PR #{_scope[0]}，不能写 PR #{int(pr_number)}",
            f"改用属于 PR #{int(pr_number)} 的订阅任务会话，或对 PR #{_scope[0]} 置位。",
            pr_number=int(pr_number), session_pr_number=_scope[0])


def _issue_group_key(repo_key: str, ident) -> str:
    _ident = _num_from_issue_id(ident)
    if not _ident:
        return ""
    return f"{_provider_of_repo_key(repo_key or '')}:{_ident}"

# repo_key → provider 前缀的进程内缓存上限。
# 基数依据：本机 dev 库 issue 表实测 distinct repo_key = 1（2 行）；生产按单实例托管仓
# 量级 10^1~10^2 估，provider 前缀仅 gitcode/github/gitee/gitlab 等 5 种以内。
# 成本依据：未命中仅为一次 parse_repo_key 字符串切分（µs 级），命中即返回，非热点路径。
# 取 256（2× 余量、约 20KB 级内存）；待现网基数测量后按需调整（登记于 docs/issue-4341/task.md）。
_PROVIDER_CACHE_MAXSIZE = 256


@_ft_cache.lru_cache(maxsize=_PROVIDER_CACHE_MAXSIZE)
def _provider_of_repo_key(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0]

def _issue_group_keys(repo_keys: list[str], ident) -> list[str]:
    out: list[str] = []
    for rk in repo_keys or []:
        _k = _issue_group_key(rk, ident)
        if _k and _k not in out:
            out.append(_k)
    return out

def _issue_group_events(group_map: dict, repo_keys: list[str], ident) -> list[dict]:
    merged: list[dict] = []
    _seen: set = set()
    for _k in _issue_group_keys(repo_keys, ident):
        for _ev in group_map.get(_k) or []:
            _seq = _ev.get("seq")
            if _seq in _seen:
                continue
            _seen.add(_seq)
            merged.append(_ev)
    if merged:
        merged.sort(key=lambda _e: (_e.get("seq") is None, _e.get("seq") or 0))
    return merged

def _normalize_issue_number(number) -> str:
    num = str(number or "").strip()
    if num[:1] == "#":
        num = num[1:]
    norm = normalize_issue_ident(num)
    if norm:
        num = norm
    return str(int(num)) if num.isdigit() else num

def _enforce_session_repo_scope(user: dict, repo_keys: list[str], *, detail: dict | None = None):
    if not is_repo_session(user):
        return
    _tok_repo = bound_repo_key(user)
    if not _tok_repo:
        if is_worker_session(user):
            return
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "message": "会话 token 未绑定仓库，无权访问该仓库事件"})
    from src.kernel.repo_key import same_repo_key
    if any(same_repo_key(_tok_repo, k) for k in repo_keys if k):
        return
    if is_worker_session(user):
        try:
            from src.api.session_repo_scope import allowed_repo_keys
            _allowed = allowed_repo_keys(user)
        except Exception:
            _allowed = []
        if _allowed and any(same_repo_key(_t, k) for k in repo_keys for _t in _allowed):
            return
    if detail is not None:
        raise HTTPException(status_code=403, detail=detail)
    raise _session_scope_denied(repo_keys)

def _pr_card_review_map(rows: list) -> dict:
    out: dict = {}
    for r in rows or []:
        _key = str(r[1] or "")
        _parts = _key.replace("pr_", "", 1).split("_", 1)
        if not _parts or not _parts[0].isdigit():
            continue
        _pr = int(_parts[0])
        _cand = {"status": (r[2] or "").strip(), "references": r[3] or "",
                 "stage": r[4] or "", "id": r[0]}
        _cur = out.get(_pr)
        if _cur is None:
            out[_pr] = _cand
            continue
        _cur_pending = _cur.get("status") == "pending_review"
        _cand_pending = _cand.get("status") == "pending_review"
        if _cand_pending and not _cur_pending:
            out[_pr] = _cand
    return out


# ：失败事件的判定口径。事件 status 落 `failed`；运行时任务可能先超时
# 再回报 failed，故两份终态都算「失败」，处置登记以 events.seq 为单位。
_PR_FAILURE_STATUSES = ("failed", "timeout_failed")
# 处置动作白名单；建单动作白名单见 `_PR_ISSUE_CREATING_ACTIONS`。
_PR_DISPOSITION_ACTIONS = ("mark_disposed",)
# D1: action codes are stable identifiers; frontend maps to i18n keys
# (pr_intervention.action_<code>).  Server no longer emits localized text.
_PR_ACTION_CODES = (
    "verify_merged", "investigate_schedule", "mark_disposed", "retry", "modify_request",
)
# 走建单/派工的动作：其余动作只登记处置，不产生新需求。
_PR_ISSUE_CREATING_ACTIONS = ("verify_merged", "investigate_schedule", "retry", "modify_request")


def _pr_event_is_failure(ev: dict) -> bool:
    return str(ev.get("status") or "") in _PR_FAILURE_STATUSES


def _pr_failure_reason(ev: dict) -> str:
    _reason = ""
    _fi = ev.get("failure_info") or {}
    if isinstance(_fi, dict):
        for _k in ("reason", "message", "error", "detail", "summary"):
            _v = _fi.get(_k)
            if _v:
                _reason = str(_v)[:500]
                break
    if not _reason:
        _raw = str(ev.get("result") or "").strip()
        if not _raw:
            return ""
        try:
            import json as _json
            _obj = _json.loads(_raw)
            if isinstance(_obj, dict):
                for _k in ("conclusion", "reason", "message", "error", "summary"):
                    if _obj.get(_k):
                        _reason = str(_obj[_k])[:500]
                        break
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
        if not _reason:
            _reason = _raw[:500]
    try:
        from src.domains.insight.public import redact_issue_text
        return redact_issue_text(_reason, 500)
    except Exception:
        return "<redacted>"


def _pr_json_dict(raw) -> dict:
    """把事件 payload/result 的 JSON 文本解析成 dict；非 JSON/非对象返回空 dict。"""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        import json as _json
        _obj = _json.loads(raw) if isinstance(raw, str) else raw
        return _obj if isinstance(_obj, dict) else {}
    except Exception:
        return {}


def _pr_versions_from_event(payload, result, summary="") -> dict:
    """从事件 payload/result/summary 提取目标版本与受审版本（head sha 口径）。

    目标版本 = 该事件实际派发/待验证的 PR head，受审版本 = QA 实际审过的 head。
    派发锚点以 `_review_head_sha`（QA 派发落库的被审 head）与 `head_sha` /
    `delivery_sha` 为准，QA 完成回写的 `reviewed_head_sha` 优先作为受审版本；
    PR 生命周期事件的 `pull_request.head.sha` 兜底。均缺失时返回空串，由调用方
    标未知，不臆造版本。
    """
    _p = _pr_json_dict(payload)
    _r = _pr_json_dict(result)
    _pr_obj = _p.get("pull_request") or _p.get("merge_request") or {}
    _pr_head = ""
    if isinstance(_pr_obj, dict):
        _head_obj = _pr_obj.get("head") if isinstance(_pr_obj.get("head"), dict) else {}
        _pr_head = str(_head_obj.get("sha") or _pr_obj.get("sha") or "")
    _target = (_p.get("head_sha") or _p.get("delivery_sha") or _p.get("_review_head_sha")
               or _p.get("review_head_sha") or _p.get("_qa_verdict_head_sha")
               or _p.get("target_version") or _p.get("_qa_verdict_live_head_sha")
               or _pr_head or _r.get("target_version") or _r.get("head_sha") or "")
    _reviewed = (_p.get("reviewed_head_sha") or _p.get("_reviewed_head_sha")
                 or _p.get("_qa_verdict_head_sha") or _p.get("reviewed_version")
                 or _r.get("reviewed_version") or _r.get("reviewed_head_sha") or "")
    if not _target and not _reviewed:
        _from_text = _pr_versions_from_text(summary, result)
        _target = _from_text
    return {"target_version": str(_target or ""), "reviewed_version": str(_reviewed or "")}


def _pr_versions_from_text(*texts) -> str:
    """从结论文本提取 head sha（兜底：事件无结构化版本字段时）。"""
    import re as _re
    _pat = _re.compile(
        r"\b(?:commit|head(?:\s*sha)?|sha|被审\s*head)\s*[:=]?\s*([0-9a-f]{7,64})\b",
        _re.IGNORECASE)
    for _t in texts:
        if not _t:
            continue
        _m = _pat.search(str(_t))
        if _m:
            return _m.group(1)
    return ""


def _pr_event_version(ev: dict) -> str:
    _v = (ev or {}).get("_ver") or {}
    return str(_v.get("target_version") or _v.get("reviewed_version") or "").strip()


def _same_commit(left: str, right: str) -> bool:
    from src.kernel.sha_snapshot import same_commit
    return same_commit(left, right)


def _pr_event_pr_state(history: list[dict]) -> str:
    _types = {str(e.get("event_type") or "").lower() for e in history}
    if _types & {"pull_request_merged", "merge_request_merged"}:
        return "merged"
    if _types & {"pull_request_closed", "merge_request_closed"}:
        return "closed"
    if any(t.startswith(("pull_request", "merge_request")) for t in _types):
        return "open"
    return ""


def _pr_failure_diagnosis(history: list[dict], task_map: dict, dispositions: list[dict],
                          tickets: dict, intervention_info: dict, scene_name_fn,
                          scene_filter: str = "", event_seq: int = 0) -> dict:
    return _pr_diagnosis_from_inputs(
        history, [e for e in history if _pr_event_is_failure(e)],
        task_map, dispositions, tickets, intervention_info, scene_name_fn,
        scene_filter=scene_filter, event_seq=event_seq)


def _pr_event_scene(ev: dict) -> str:
    """事件所属场景：伪 issue_id 优先，其次事件 scene_id。"""
    _parsed = _parse_pr_pseudo_issue_id((ev or {}).get("issue_id"))
    return (_parsed or {}).get("scene_id") or str((ev or {}).get("scene_id") or "")


def _pr_diagnosis_summary(facts: dict) -> dict:
    _st = facts.get("pr_status") or "unknown"
    _started = facts.get("task_started")
    _rounds = facts.get("failure_rounds") or 0
    if not _rounds:
        return {"code": "no_failures", "pr_status": _st,
                "task_started": _started, "failure_rounds": 0,
                "has_undisposed": False}
    return {"code": "has_failures", "pr_status": _st,
            "task_started": _started, "failure_rounds": _rounds,
            "has_undisposed": bool(facts.get("undisposed_event_seqs"))}


def _pr_diagnosis_suggestions(facts: dict) -> list[dict]:
    _st = facts.get("pr_status") or "unknown"
    _scene = facts.get("scene_id") or ""
    _started = facts.get("task_started")
    _blocked_retry = ""
    _blocked_modify = ""
    if _st == "merged":
        _blocked_retry = "pr_merged"
    elif _st == "closed":
        _blocked_retry = "pr_closed"
        _blocked_modify = "pr_closed_modify"
    elif _st == "unknown":
        _blocked_retry = "pr_unknown"
        _blocked_modify = "pr_unknown_modify"
    elif facts.get("version_changed"):
        _blocked_retry = "version_changed"
        _blocked_modify = "version_changed_modify"
    out = []

    def _add(action, creates_issue, dispatches, blocked=""):
        out.append({
            "action": action,
            "target": "merged_version" if action in ("verify_merged", "retry") else "failure_events",
            "scene_id": _scene, "creates_issue": creates_issue,
            "dispatches": dispatches, "blocked": bool(blocked),
            "blocked_reason": blocked,
        })

    if _st == "merged" and _started in (False, None):
        _add("verify_merged", True, True)
        _add("investigate_schedule", True, True)
    elif _st == "unknown":
        _why = "pr_unknown_verify"
        _add("verify_merged", True, True, _why)
        _add("investigate_schedule", True, True, _why)
    _add("retry", True, True, _blocked_retry)
    _add("mark_disposed", False, False)
    _add("modify_request", True, True, _blocked_modify)
    return out


def _env_float(name: str, default: float) -> float:
    _raw = os.environ.get(name)
    if _raw is None or str(_raw).strip() == "":
        return default
    try:
        return float(_raw)
    except (TypeError, ValueError):
        log.warning(f"{name}={_raw!r} 不是数值，回退默认 {default}（PR 订阅伪卡片缓存）")
        return default


_PR_SUB_CACHE_TTL = _env_float("GRAPE_PR_SUB_CACHE_TTL", 30.0)
_PR_SUMMARY_REVIEW_QUERY_MAX_PRS = 100
_PR_SUMMARY_DETAIL_QUERY_MAX_PRS = 200
_PR_SUMMARY_SINGLE_FLIGHT_WAIT_SECONDS = _env_float(
    "GRAPE_PR_SUMMARY_FLIGHT_TIMEOUT", 5.0)
_ATTACH_FLIGHT_WAIT_SECONDS = _env_float("GRAPE_ISSUE_ATTACH_FLIGHT_TIMEOUT", 5.0)
_PR_SUB_CACHE_MAX_KEYS = 64
_PR_SUB_CACHE: dict = {}
_PR_SUB_CACHE_LOCK = _th_cache.Lock()
_PR_SUB_EPOCH = 0
_PR_LIST_TOKEN_CACHE: dict = {}
_PR_LIST_TOKEN_CACHE_MAX = 64


def _pr_sub_cache_clear() -> None:
    global _PR_SUB_EPOCH
    _PR_SUB_EPOCH += 1
    with _PR_SUB_CACHE_LOCK:
        _PR_SUB_CACHE.clear()
        _PR_LIST_TOKEN_CACHE.clear()


_pr_summary.register_cache_invalidator(_pr_sub_cache_clear)


def _pr_list_cache_token(args, kwargs) -> tuple:
    _owner = args[0] if len(args) > 0 else kwargs.get("owner")
    _repo = args[1] if len(args) > 1 else kwargs.get("repo")
    if not isinstance(_owner, str) or not isinstance(_repo, str):
        return (_PR_SUB_EPOCH, None, None)
    try:
        repo_keys = _repo_keys_of(_owner, _repo)
    except Exception as exc:
        log.warning(f"issues: PR summary cache token repo lookup failed: {exc}")
        return (_PR_SUB_EPOCH, None, None)
    cache_key = (_PR_SUB_EPOCH, tuple(repo_keys))
    now = _time_cache.time()
    cached = _PR_LIST_TOKEN_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _PR_SUB_CACHE_TTL:
        return cached[1]
    try:
        with runtime_read(_rt_db) as c:
            state = _pr_summary.cache_state(c, repo_keys)
        dirty = bool(state.get("dirty") or not state.get("initialized"))
        token = (_PR_SUB_EPOCH, dirty, int(state.get("generation") or 0))
    except Exception as exc:
        log.warning(f"issues: PR summary cache token failed: {exc}")
        return (_PR_SUB_EPOCH, None, None)
    if len(_PR_LIST_TOKEN_CACHE) >= _PR_LIST_TOKEN_CACHE_MAX:
        _PR_LIST_TOKEN_CACHE.clear()
    _PR_LIST_TOKEN_CACHE[cache_key] = (now, token)
    return token


_PR_SUB_FLIGHTS: dict = {}
_PR_SUMMARY_WINDOW_ENABLED = True


def _pr_failure_diagnosis_from_summary(meta: dict, task_map: dict, dispositions: list[dict],
                                       tickets: dict, intervention_info: dict, scene_name_fn,
                                       scene_filter: str = "", event_seq: int = 0) -> dict:
    return _pr_diagnosis_from_inputs(
        [], list(meta.get("failures") or []), task_map, dispositions, tickets,
        intervention_info, scene_name_fn, scene_filter=scene_filter, event_seq=event_seq,
        state=str(meta.get("pr_state") or ""),
        related=str(meta.get("related_issue") or ""),
        completed_map=meta.get("completed") or {},
        current_version=str(meta.get("current_version") or ""))





def _build_pr_cards_from_summary(rows: list, repo_keys: list[str],
                                 scene_filter: str = "", event_seq: int = 0):
    if not rows:
        return [], False
    placeholders = ",".join("?" * len(repo_keys))
    metas: list[tuple] = []
    pr_numbers: list[int] = []
    all_seqs: list[int] = []
    for r in rows:
        try:
            meta = _pr_json_dict(r[8])
        except Exception:
            meta = {}
        if not isinstance(meta, dict) or not meta.get("latest"):
            continue
        pr_num = int(r[1])
        pr_numbers.append(pr_num)
        metas.append((r, meta))
        for _f in (meta.get("failures") or []):
            if _f.get("seq") is not None:
                all_seqs.append(int(_f.get("seq") or 0))
        if meta.get("latest", {}).get("seq") is not None:
            all_seqs.append(int(meta["latest"].get("seq") or 0))
    if not metas:
        return [], False
    _review_rows: list = []
    _disp_rows: list = []
    _ticket_rows: list = []
    _intervention_rows: list = []
    _task_rows: list = []
    degraded = False
    with runtime_read(_rt_db) as c:
        try:
            if len(pr_numbers) <= _PR_SUMMARY_REVIEW_QUERY_MAX_PRS:
                ors = []
                args: list = []
                for _n in pr_numbers:
                    ors.append("(issue_number=? OR issue_number LIKE ? ESCAPE '|')")
                    args.extend([f"pr_{_n}", f"pr|_{_n}|_%"])
                c.execute(
                    f"SELECT id, issue_number, status, review_refs, stage FROM issue "
                    f"WHERE repo_key IN ({placeholders}) AND (" + " OR ".join(ors) + ") "
                    f"ORDER BY id ASC", (*repo_keys, *args))
            else:
                c.execute(
                    f"SELECT id, issue_number, status, review_refs, stage FROM issue "
                    f"WHERE repo_key IN ({placeholders}) AND issue_number LIKE 'pr_%' "
                    f"ORDER BY id ASC", repo_keys)
            _review_rows = c.fetchall()
        except Exception:
            log.warning("issues: PR review rows query failed", exc_info=True)
            degraded = True
        try:
            if len(pr_numbers) <= _PR_SUMMARY_DETAIL_QUERY_MAX_PRS:
                _ph = ",".join("?" * len(pr_numbers))
                c.execute(
                    f"SELECT pr_number, event_seq, action, reason, evidence, actor, created_at "
                    f"FROM grape_t_pr_failure_disposition WHERE repo_key IN ({placeholders}) "
                    f"AND pr_number IN ({_ph})", (*repo_keys, *pr_numbers))
                _disp_rows = c.fetchall()
                c.execute(
                    f"SELECT pr_number, event_seq, issue_number, action, created_at "
                    f"FROM grape_t_pr_intervention_ticket WHERE repo_key IN ({placeholders}) "
                    f"AND pr_number IN ({_ph})", (*repo_keys, *pr_numbers))
                _ticket_rows = c.fetchall()
            else:
                c.execute(
                    f"SELECT pr_number, event_seq, action, reason, evidence, actor, created_at "
                    f"FROM grape_t_pr_failure_disposition WHERE repo_key IN ({placeholders})", repo_keys)
                _disp_rows = c.fetchall()
                c.execute(
                    f"SELECT pr_number, event_seq, issue_number, action, created_at "
                    f"FROM grape_t_pr_intervention_ticket WHERE repo_key IN ({placeholders})", repo_keys)
                _ticket_rows = c.fetchall()
            _iv_nums = sorted({str(_t[2]) for _t in _ticket_rows if _t[2]})
            if _iv_nums:
                _iv_ph = ",".join("?" * len(_iv_nums))
                c.execute(
                    f"SELECT issue_id, status, result FROM events WHERE repo_key IN ({placeholders}) "
                    f"AND issue_id IN ({_iv_ph}) ORDER BY seq DESC",
                    (*repo_keys, *[f"#{_n}" for _n in _iv_nums]))
                _intervention_rows = c.fetchall()
        except Exception:
            log.warning("issues: PR failure disposition/ticket query failed", exc_info=True)
            degraded = True
            _disp_rows, _ticket_rows, _intervention_rows = [], [], []
        if all_seqs:
            try:
                from src.domains.runtime.event_status import latest_task_status_map
                _task_rows = list(latest_task_status_map(c, sorted(set(all_seqs))).items())
            except Exception as _exc:
                log.warning(f"issues: PR task status query failed: {_exc}", exc_info=True)
                degraded = True
                _task_rows = []
    _task_map = {}
    for _seq, _info in _task_rows:
        if isinstance(_info, dict):
            _task_map[int(_seq)] = _info
    _disp_by_pr: dict = {}
    for _d in _disp_rows:
        _disp_by_pr.setdefault(int(_d[0]), []).append({
            "event_seq": int(_d[1]), "action": _d[2] or "", "reason": _d[3] or "",
            "evidence": _d[4] or "", "actor": _d[5] or "", "created_at": _d[6] or ""})
    _ticket_by_pr: dict = {}
    for _t in _ticket_rows:
        _ticket_by_pr.setdefault(int(_t[0]), {})[int(_t[1])] = {
            "issue_number": _t[2] or "", "action": _t[3] or "", "created_at": _t[4] or ""}
    _intervention_info: dict = {}
    for _iv in _intervention_rows:
        _iv_num = str(_iv[0] or "").lstrip("#")
        if not _iv_num or _iv_num in _intervention_info:
            continue
        _iv_obj = _pr_json_dict(_iv[2])
        _intervention_info[_iv_num] = {
            "status": _iv[1] or "",
            "conclusion": str(_iv_obj.get("conclusion") or _iv_obj.get("summary") or ""),
            "evidence": str(_iv_obj.get("evidence") or _iv_obj.get("references") or ""),
        }
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    _scene_name_cache = {}
    def _get_scene_name(sid):
        if not sid:
            return ""
        if sid not in _scene_name_cache:
            cfg = get_pipeline_config(sid, repo_key=repo_keys[0] if repo_keys else "")
            _scene_name_cache[sid] = (cfg or {}).get("display_name") or (cfg or {}).get("name", sid)
        return _scene_name_cache[sid]
    from src.domains.runtime.pipeline_status import derive_review_status as _derive_review_status
    _review_map = _pr_card_review_map(_review_rows)
    from src.domains.runtime.issues_center import _nicknames_by_usernames
    _actors = [str((m.get("latest") or {}).get("actor") or "") for _, m in metas]
    _actor_nick_map = _nicknames_by_usernames(_actors)
    items: list[dict] = []
    for r, meta in metas:
        pr_num = int(r[1])
        ev = meta.get("latest") or {}
        _status = ev.get("status")
        if _status == "running":
            _task_status = "processing"
        elif _status == "completed":
            _task_status = "completed"
        elif _status == "failed":
            _task_status = "failed"
        else:
            _task_status = "pending"
        _rev = _review_map.get(pr_num) or {}
        _carrier_status = (_rev.get("status") or "").strip()
        _in_place = _carrier_status == "pending_review"
        _review_status = (_derive_review_status(_rev.get("stage") or "", _carrier_status)
                          if _rev else _derive_review_status("", _task_status))
        _qa_hist = list(meta.get("recent") or [])[:_pr_summary.RECENT_HISTORY_LIMIT]
        _diag = _pr_failure_diagnosis_from_summary(
            meta, _task_map, _disp_by_pr.get(pr_num, []),
            _ticket_by_pr.get(pr_num, {}), _intervention_info, _get_scene_name,
            scene_filter=scene_filter, event_seq=event_seq)
        if _task_status == "failed" and _diag.get("disposed"):
            _task_status = "disposed"
        items.append(_pr_subscription_card(
            pr_num, ev, task_status=_task_status,
            repo_key=repo_keys[0] if repo_keys else "",
            event_counts={str(pr_num): int(r[7] or 0)},
            qa_history=[{**qa, "scene_name": _get_scene_name(qa.get("scene_id", ""))} for qa in _qa_hist],
            assignee_nickname=_actor_nick_map.get(str(ev.get("actor") or "").strip().lower(), ""),
            review_point={
                "status": "pending_review" if _in_place else "",
                "references": (_rev.get("references") or "") if _in_place else "",
            },
            review_status=_review_status,
            diagnosis=_diag,
            disposed=bool(_diag.get("disposed")),
            failure_events=_diag.get("failure_events", []),
        ))
    return items, degraded


def _pr_summary_order_sql(mode: str, sort_order: str) -> str:
    _dir = "DESC" if sort_order == "desc" else "ASC"
    if mode != "time":
        return f"{_status_order_sql('card_status')} ASC, latest_created_at {_dir}"
    return f"latest_created_at {_dir}"


_PR_SUMMARY_LIST_FLIGHTS: dict = {}


def _pr_summary_single_flight(key, fn, copy_result: bool = False):
    with _PR_SUB_CACHE_LOCK:
        flight = _PR_SUMMARY_LIST_FLIGHTS.get(key)
        if flight is None:
            flight = {"event": _th_cache.Event(), "result": None, "error": None}
            _PR_SUMMARY_LIST_FLIGHTS[key] = flight
            leader = True
        else:
            leader = False
    if not leader:
        flight["event"].wait(timeout=_PR_SUMMARY_SINGLE_FLIGHT_WAIT_SECONDS)
        if flight.get("error") is not None:
            raise flight["error"]
        if flight.get("result") is None:
            raise RuntimeError("PR summary list query single-flight timed out")
        return _copy_cache.deepcopy(flight["result"]) if copy_result else flight["result"]
    try:
        res = fn()
        flight["result"] = res
        return _copy_cache.deepcopy(res) if copy_result else res
    except Exception as exc:
        flight["error"] = exc
        raise
    finally:
        with _PR_SUB_CACHE_LOCK:
            _PR_SUMMARY_LIST_FLIGHTS.pop(key, None)
        flight["event"].set()


def _pr_summary_ready(repo_keys: list[str]) -> bool:
    try:
        with runtime_read(_rt_db) as c:
            state = _pr_summary.cache_state(c, repo_keys)
    except Exception as exc:
        log.warning(f"issues: PR summary state probe failed: {exc}")
        return False
    if not state.get("initialized"):
        _pr_summary.enqueue_pr_summary_scopes(repo_keys)
        return False
    if state.get("dirty"):
        _pr_summary.wake_pr_summary_maintenance()
    return True


class _PrSummaryNotReady(RuntimeError):
    pass


def _pr_summary_ready_query(repo_keys: list[str], fn):
    with feature_span("pr_summary.read", {"operation": "ready_query"}), \
            feature_profile({"feature": "pr_summary", "operation": "read"}):
        if not _pr_summary_ready(repo_keys):
            raise _PrSummaryNotReady("PR summary not initialized")
        with runtime_read(_rt_db) as c:
            return fn(c, _pr_summary)


def _load_pr_summary_light_window(repo_keys: list[str], q: str, statuses_set: set,
                                  limit: int | None, offset: int, mode: str,
                                  sort_order: str) -> tuple[int, list[tuple]]:
    _key = ("light", _PR_SUB_EPOCH, tuple(sorted(set(str(k) for k in repo_keys if k))),
            str(q or ""), tuple(sorted(statuses_set or ())), limit, int(offset),
            str(mode), str(sort_order))

    def _go():
        def _query(c, _sum):
            total = _sum.count_light_rows(c, repo_keys, 0, statuses_set or None, q)
            rows = _sum.fetch_light_rows(
                c, repo_keys, 0, statuses_set or None, q,
                limit, offset, _pr_summary_order_sql(mode, sort_order))
            _observe_pr_summary_rows(len(rows))
            return total, rows
        return _pr_summary_ready_query(repo_keys, _query)
    return _pr_summary_single_flight(_key, _go)


def _hydrate_pr_cards_by_numbers(repo_keys: list[str], pr_numbers: list[int],
                                 scene_filter: str = "", event_seq: int = 0) -> dict[int, dict]:
    if not pr_numbers:
        return {}
    _prs = sorted({int(n) for n in pr_numbers if int(n or 0) > 0})
    if not _prs:
        return {}
    _key = ("hydrate", _PR_SUB_EPOCH,
            tuple(sorted(set(str(k) for k in repo_keys if k))),
            tuple(_prs), str(scene_filter or ""), int(event_seq or 0))

    def _go():
        def _query(c, _sum):
            rows = _sum.fetch_rows_by_pr_numbers(c, repo_keys, _prs)
            _observe_pr_summary_rows(len(rows))
            return rows
        rows = _pr_summary_ready_query(repo_keys, _query)
        cards, _degraded = _build_pr_cards_from_summary(
            rows, repo_keys, scene_filter, event_seq)
        out: dict[int, dict] = {}
        for card in cards:
            out[int(card.get("number") or 0)] = card
        return out
    return _pr_summary_single_flight(_key, _go, copy_result=True)


def _finalize_pr_page_cards(stubs: list[dict], repo_keys: list[str], basic: bool) -> list[dict]:
    if basic:
        out: list[dict] = []
        for stub in stubs:
            status = stub.get("status") or ""
            out.append({
                "number": int(stub.get("issue_number") or 0),
                "title": stub.get("title") or "",
                "state": "closed" if status in ("completed", "cancelled", "disposed") else "open",
                "status": status,
                "is_pr_event": True,
            })
        return out
    card_map = _hydrate_pr_cards_by_numbers(
        repo_keys, [int(it.get("issue_number") or 0) for it in stubs])
    out = []
    for stub in stubs:
        num = int(stub.get("issue_number") or 0)
        card = card_map.get(num)
        if card is None:
            raise RuntimeError(f"summary hydrate missing PR #{num}")
        card.setdefault("attachments", [])
        card.setdefault("creator", "")
        out.append(card)
    return out


def _query_pr_subscription_events_via_summary(repo_keys: list[str], scene_filter: str = "",
                                              event_seq: int = 0, pr_number: int = 0,
                                              cache: bool = False):
    with feature_span("pr_summary.read", {"operation": "full"}), \
            feature_profile({"feature": "pr_summary", "operation": "read"}):
        return _query_pr_subscription_events_via_summary_impl(
            repo_keys, scene_filter=scene_filter, event_seq=event_seq,
            pr_number=pr_number, cache=cache)


def _query_pr_subscription_events_via_summary_impl(repo_keys: list[str], scene_filter: str = "",
                                              event_seq: int = 0, pr_number: int = 0,
                                              cache: bool = False):
    if not repo_keys:
        return [], True
    _cache_ttl = _PR_SUB_CACHE_TTL if cache else 0
    _cache_key = None
    _flight = None
    _leader = False
    if _cache_ttl > 0:
        _cache_key = (tuple(dict.fromkeys(str(k) for k in repo_keys if k)), scene_filter,
                      int(event_seq), int(pr_number))
        if not _cache_key[0]:
            return [], True
        _now = _time_cache.time()
        with _PR_SUB_CACHE_LOCK:
            _hit = _PR_SUB_CACHE.get(_cache_key)
            if _hit is not None and (_now - _hit[0]) < _cache_ttl:
                return [dict(it) for it in _hit[1]], True
            _flight = _PR_SUB_FLIGHTS.get(_cache_key)
            if _flight is None:
                _flight = {"event": _th_cache.Event(), "result": None}
                _PR_SUB_FLIGHTS[_cache_key] = _flight
                _leader = True
        if not _leader:
            _flight["event"].wait(timeout=_PR_SUMMARY_SINGLE_FLIGHT_WAIT_SECONDS)
            if _flight.get("result") is None:
                return None, False
            return [dict(it) for it in _flight["result"]], True
    try:
        if not _pr_summary_ready(repo_keys):
            return None, False
        with runtime_read(_rt_db) as c:
            rows = _pr_summary.fetch_full_rows(c, repo_keys, int(pr_number or 0))
            _observe_pr_summary_rows(len(rows))
        items, _degraded = _build_pr_cards_from_summary(rows, repo_keys, scene_filter, event_seq)
        if _cache_key is not None and items and not _degraded:
            with _PR_SUB_CACHE_LOCK:
                _PR_SUB_CACHE[_cache_key] = (_time_cache.time(), items)
                if len(_PR_SUB_CACHE) > _PR_SUB_CACHE_MAX_KEYS:
                    for _k in list(_PR_SUB_CACHE)[:-_PR_SUB_CACHE_MAX_KEYS]:
                        _PR_SUB_CACHE.pop(_k, None)
        if _flight is not None and _leader:
            _flight["result"] = [dict(it) for it in items]
        return items, True
    except Exception:
        log.warning("issues: PR subscription summary read failed, falling back to legacy scan",
                    exc_info=True)
        return None, False
    finally:
        if _flight is not None and _leader:
            with _PR_SUB_CACHE_LOCK:
                _PR_SUB_FLIGHTS.pop(_cache_key, None)
            _flight["event"].set()


def _pr_subscription_card(pr_num: int, ev: dict, *, task_status: str,
                          repo_key: str, event_counts: dict, qa_history: list,
                          assignee_nickname: str, review_point: dict,
                          review_status: str, diagnosis: dict,
                          disposed: bool, failure_events: list) -> dict:
    return {
        "id": -pr_num,
        "issue_number": pr_num,
        "number": pr_num,
        "state": "closed" if task_status in ("completed", "cancelled", "disposed") else "open",
        "incomplete": False,
        "title": ev.get("title") or "",
        "task_description": "",
        "conversation_id": "",
        "status": task_status,
        "completed_reason": "",
        "created_at": ev.get("created_at") or "",
        "completed_at": "",
        "is_subtask_mode": 0,
        "parent_issue_number": 0,
        "parent_issue_id": "",
        "scene_id": "",
        "scene_name": "",
        "scene_source": "",
        "stage": "",
        "is_running": ev.get("status") == "running",
        "agent_statuses": [],
        "repo_key": repo_key,
        "is_pr_event": True,
        "pr_seq": ev.get("seq"),
        "qa_history": qa_history,
        "events_count": event_counts.get(str(pr_num), 0),
        "latest_event": {"seq": ev.get("seq"), "status": ev.get("status"),
                         "title": ev.get("title") or "", "created_at": ev.get("created_at") or ""},
        "assignee": ev.get("actor") or "",
        "assignee_nickname": assignee_nickname,
        "review_point": review_point,
        "review_status": review_status,
        "diagnosis": diagnosis,
        "disposed": disposed,
        "failure_events": failure_events,
    }




def _query_pr_subscription_events(repo_keys: list[str], scene_filter: str = "",
                                  event_seq: int = 0,
                                  cache: bool = False,
                                  light: bool = False,
                                  pr_numbers: "list[int] | None" = None,
                                  pr_number: int = 0) -> list[dict]:
    """查 PR 订阅事件（issue_id LIKE '#pr_%'），按 PR 号聚合为伪卡片。

    `scene_filter` / `event_seq` 只在诊断端点按所选失败轮次收窄事实；看板卡片
    始终用缺省（最新失败）口径。

    `pr_numbers` 给定时把过滤下推到 SQL（issue_id = '#pr_{n}' OR issue_id LIKE
    '#pr|_{n}|_%' ESCAPE '|'），只取目标 PR 的轮次——诊断/处置端点与分页回填
    不再全仓 IN 扫描（A4 #2403）。  CS4-03：LIKE 中 `_` 是单字符通配符，
    `#pr_11_%` 会误匹配 `#pr_110_scene`（`_` 吃掉 `0`）；用 ESCAPE '|' 转义
    字面下划线（mysql_compat 规则 3）。空列表明确返回空，不退化成全仓扫描。

    `light=True`（Issue #7789）：跳过 result/failure_info/payload 读取、补偿归因、
    审核点/介入票据/任务状态与失败诊断组装，只返回排序/过滤/查重所需的轻量卡片；
    卡片状态仍按处置登记推导 disposed，排序与过滤口径不变。

    结果可按入参元组做进程内缓存（`cache=True`，`GRAPE_PR_SUB_CACHE_TTL` 可调，<=0 关闭），
    只给列表页这类「高频轮询 + 短 TTL 内卡片本来就允许滞后」的读路径开；处置/诊断端点
    必须拿库里的最新轮次（同一请求里刚标记完就要看 remaining），一律走缺省不缓存。
    空结果不缓存——读失败会落成空列表，缓存它会把一次瞬时故障放大成整个 TTL 的空白卡片。
    命中时返回逐卡浅拷贝：调用方给卡片补 attachments/creator 之类的顶层键不会回写缓存，
    卡片里的事件列表按只读使用。
    """
    _narrowed_nums: list[int] = []
    if pr_numbers is not None:
        _narrowed_nums = sorted({int(n) for n in pr_numbers if int(n or 0) > 0})
        if not _narrowed_nums:
            return []
        _pr_number_eff = _narrowed_nums[0] if len(_narrowed_nums) == 1 else 0
    else:
        _pr_number_eff = int(pr_number or 0)
        if _pr_number_eff > 0:
            _narrowed_nums = [_pr_number_eff]
    _narrowed = bool(_narrowed_nums)
    if not light and len(_narrowed_nums) <= 1:
        _sum_items, _sum_handled = _query_pr_subscription_events_via_summary(
            repo_keys, scene_filter=scene_filter, event_seq=event_seq,
            pr_number=_pr_number_eff, cache=cache)
        if _sum_handled:
            return _sum_items
    _cache_ttl = _PR_SUB_CACHE_TTL if cache else 0
    _cache_key = None
    if _cache_ttl > 0:
        _cache_key = (tuple(dict.fromkeys(str(k) for k in repo_keys if k)), scene_filter,
                      int(event_seq),
                      tuple(_narrowed_nums) if _narrowed_nums else None,
                      bool(light))
        if not _cache_key[0]:
            return []
        _now = _time_cache.time()
        with _PR_SUB_CACHE_LOCK:
            _hit = _PR_SUB_CACHE.get(_cache_key)
            if _hit is not None and (_now - _hit[0]) < _cache_ttl:
                return [dict(it) for it in _hit[1]]
    items = []
    _degraded = False
    placeholders = ",".join("?" * len(repo_keys))
    # 纯读出锁：PR 订阅事件是全仓扫描（实测 7k 行 + display_meta），原实现整段
    # 持进程级 db_lock 2~4.5s，是本机所有路由排队的主因（见 db_read.py）。
    # A4 收窄：pr_numbers 给定时 SQL 只取目标 PR 行，不再全仓 LIKE '#pr_%'。
    # CS4-03：LIKE 下划线转义——`#pr|_11|_%` ESCAPE '|' 只匹配字面 `#pr_11_*`，
    # 不再误命中 `#pr_110_*` 等前缀相同的兄弟 PR（mysql_compat 规则 3：ESCAPE '|' 双方言安全）。
    if _narrowed:
        _ev_cond = " OR ".join("(issue_id=? OR issue_id LIKE ? ESCAPE '|')" for _ in _narrowed_nums)
        _ev_params: list = []
        for _n in _narrowed_nums:
            _ev_params.extend([f"#pr_{_n}", f"#pr|_{_n}|_%"])
    else:
        _ev_cond = "issue_id LIKE ?"
        _ev_params = ["#pr_%"]
    _review_rows: list = []
    _task_rows: list = []
    _disposition_rows: list = []
    _ticket_rows: list = []
    _intervention_rows: list = []
    with runtime_read(_rt_db) as c:
        try:
            if light:
                _result_select = "'' AS result"
                _fi_select = "'' AS failure_info"
                _payload_select = "'' AS payload"
            else:
                from src.domains.runtime.event_store import _events_column_exists
                _result_select = "result"
                _fi_select = ("failure_info" if _events_column_exists(c, "failure_info")
                              else "'' AS failure_info")
                _payload_select = "payload"
            c.execute(
                f"SELECT seq, issue_id, event_type, agent_type, title, actor, summary, status, "
                f"created_at, {_result_select}, scene_id, {_fi_select}, exit_code, started_at, "
                f"completed_at, {_payload_select} "
                f"FROM events WHERE repo_key IN ({placeholders}) AND ({_ev_cond}) ORDER BY seq DESC",
                (*repo_keys, *_ev_params))
            rows = c.fetchall()
            _observe_pr_summary_rows(len(rows))
            # Issue #1938：补偿归因（PR 订阅卡片同口径标注「系统补偿，原始回报丢失」）
            _cascade_map = {}
            if rows and not light:
                from src.domains.runtime.engine import cascade as _cascade
                _cascade_map = _cascade.fetch_display_meta(
                    c, [r[0] for r in rows], {r[0]: (r[9] or "") for r in rows})
            # Issue #5246：复用同一持锁块取 PR 订阅审核点载体行（不新增持锁查询）。
            # A4 收窄：pr_numbers 给定时只取目标 PR 的载体行。
            # CS3-08：issue_number 有两形态——锚点 `pr_{n}` 和载体 `pr_{n}_{scene}`；
            # `issue_number=?` 只匹配锚点会漏载体行。改用 LIKE 'pr|_{n}|_%' ESCAPE
            # '|' 同时匹配两种，且不误命中 `pr_{n}0_*` 等兄弟 PR（mysql_compat 规则 3）。
            if not light:
                try:
                    if _narrowed:
                        _iv_cond = " OR ".join(
                            "(issue_number=? OR issue_number LIKE ? ESCAPE '|')"
                            for _ in _narrowed_nums)
                        _iv_params: list = []
                        for _n in _narrowed_nums:
                            _iv_params.extend([f"pr_{_n}", f"pr|_{_n}|_%"])
                    else:
                        _iv_cond = "issue_number LIKE 'pr_%'"
                        _iv_params = []
                    c.execute(
                        f"SELECT id, issue_number, status, review_refs, stage FROM issue "
                        f"WHERE repo_key IN ({placeholders}) AND ({_iv_cond}) "
                        f"ORDER BY id ASC",
                        (*repo_keys, *_iv_params))
                    _review_rows = c.fetchall()
                except Exception:
                    # 审核点载体行读失败 → 卡片 review_point 为空，属降级结果：
                    # 打标后不进缓存，避免这次瞬时故障被放大成整个 TTL（NR 条件 2）。
                    _degraded = True
                    _review_rows = []
            # Issue #6789：失败处置与介入建单票据。两张表只服务诊断，读失败只降级
            # 诊断事实，不得清空 PR 订阅卡片（与上方事件查询分开守卫）。
            # A4 收窄：pr_numbers 给定时只取目标 PR 的处置/票据行。
            try:
                if _narrowed:
                    _pr_in = f" AND pr_number IN ({','.join('?' * len(_narrowed_nums))})"
                else:
                    _pr_in = ""
                c.execute(
                    f"SELECT pr_number, event_seq, action, reason, evidence, actor, created_at "
                    f"FROM grape_t_pr_failure_disposition WHERE repo_key IN ({placeholders}){_pr_in}",
                    (*repo_keys, *(_narrowed_nums if _narrowed else [])))
                _disposition_rows = c.fetchall()
                if not light:
                    c.execute(
                        f"SELECT pr_number, event_seq, issue_number, action, created_at "
                        f"FROM grape_t_pr_intervention_ticket WHERE repo_key IN ({placeholders}){_pr_in}",
                        (*repo_keys, *(_narrowed_nums if _narrowed else [])))
                    _ticket_rows = c.fetchall()
                    # 关联介入单结论/证据：按介入单号取该单最近完成事件，供办结后自动带出。
                    _iv_nums = sorted({str(_t[2]) for _t in _ticket_rows if _t[2]})
                    if _iv_nums:
                        _iv_ph = ",".join("?" * len(_iv_nums))
                        c.execute(
                            f"SELECT issue_id, status, result FROM events WHERE repo_key IN ({placeholders}) "
                            f"AND issue_id IN ({_iv_ph}) ORDER BY seq DESC",
                            (*repo_keys, *[f"#{_n}" for _n in _iv_nums]))
                        _intervention_rows = c.fetchall()
            except Exception:
                log.warning("issues: PR failure disposition/ticket query failed", exc_info=True)
                _degraded = True
                _disposition_rows, _ticket_rows, _intervention_rows = [], [], []
            # 任务是否实际启动：只读 agent_tasks 的 started_at/status，按事件 seq 归属。
            if not light:
                _seqs = [int(r[0]) for r in rows] if rows else []
                if _seqs:
                    try:
                        from src.domains.runtime.event_status import latest_task_status_map
                        _task_rows = list(latest_task_status_map(c, _seqs).items())
                    except Exception:
                        _degraded = True
                        _task_rows = []
        except Exception:
            log.warning("issues: PR subscription events query failed", exc_info=True)
            rows = []
            _cascade_map = {}
    if not rows:
        return items
    _task_map = {}
    for _seq, _info in _task_rows:
        if isinstance(_info, dict):
            _task_map[int(_seq)] = _info
    _disp_by_pr: dict = {}
    for _d in _disposition_rows:
        _disp_by_pr.setdefault(int(_d[0]), []).append({
            "event_seq": int(_d[1]), "action": _d[2] or "", "reason": _d[3] or "",
            "evidence": _d[4] or "", "actor": _d[5] or "", "created_at": _d[6] or ""})
    _ticket_by_pr: dict = {}
    for _t in _ticket_rows:
        _ticket_by_pr.setdefault(int(_t[0]), {})[int(_t[1])] = {
            "issue_number": _t[2] or "", "action": _t[3] or "", "created_at": _t[4] or ""}
    _intervention_info: dict = {}
    for _iv in _intervention_rows:
        _iv_num = str(_iv[0] or "").lstrip("#")
        if not _iv_num or _iv_num in _intervention_info:
            continue
        _iv_obj = _pr_json_dict(_iv[2])
        _intervention_info[_iv_num] = {
            "status": _iv[1] or "",
            "conclusion": str(_iv_obj.get("conclusion") or _iv_obj.get("summary") or ""),
            "evidence": str(_iv_obj.get("evidence") or _iv_obj.get("references") or ""),
        }
    _pr_map = {}
    _pr_history = {}
    _pr_counts = {}
    for r in rows:
        iid = r[1] or ""
        parts = iid.replace("#pr_", "").split("_", 1)
        if not (parts and parts[0].isdigit()):
            continue
        pr_num = int(parts[0])
        if not pr_num:
            continue
        _pr_counts[parts[0]] = _pr_counts.get(parts[0], 0) + 1
        _ev = {
            "seq": r[0], "issue_id": iid, "event_type": r[2],
            "agent_type": r[3] or "", "title": r[4] or "",
            "actor": r[5] or "", "summary": r[6] or "",
            "status": r[7], "created_at": normalize_event_time(r[8]),
            "result": r[9] or "",
            "scene_id": r[10] if len(r) > 10 else "",
            "failure_info": r[11] if len(r) > 11 else "",
            "exit_code": r[12] if len(r) > 12 else None,
            "started_at": normalize_event_time(r[13]) if len(r) > 13 and r[13] else "",
            "completed_at": normalize_event_time(r[14]) if len(r) > 14 and r[14] else "",
        }
        if not light:
            if isinstance(_ev["failure_info"], str):
                try:
                    from src.domains.runtime.agents.failure_info import (
                        failure_info_for_status)
                    _ev["failure_info"] = failure_info_for_status(
                        _ev.get("status"), _ev["failure_info"])
                except Exception:
                    _ev["failure_info"] = {}
            elif not isinstance(_ev["failure_info"], dict):
                _ev["failure_info"] = {}
            # Issue #6789：从 payload/result 提取目标/受审版本，供版本变化判定；payload
            # 只在本函数内解析，不写入事件字典，避免随 qa_history 下发撑大响应。
            _ev["_ver"] = _pr_versions_from_event(
                r[15] if len(r) > 15 else "", _ev.get("result"), _ev.get("summary"))
        else:
            _ev["failure_info"] = {}
            _ev["_ver"] = {}
        # Issue #1938：补偿记录显式标注，不计入 Agent 答复结论口径
        _cm = _cascade_map.get(r[0]) or {}
        _ev["cascade"] = _cm
        _ev["result_kind"] = _cm.get("result_kind", "agent")
        _ev["is_agent_conclusion"] = _cm.get("is_agent_conclusion", True)
        if pr_num not in _pr_map:
            _pr_map[pr_num] = _ev
        _pr_history.setdefault(pr_num, []).append(_ev)
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    _scene_name_cache = {}
    def _get_scene_name(sid):
        if not sid:
            return ""
        if sid not in _scene_name_cache:
            cfg = get_pipeline_config(sid, repo_key=repo_keys[0] if repo_keys else "")
            _scene_name_cache[sid] = (cfg or {}).get("display_name") or (cfg or {}).get("name", sid)
        return _scene_name_cache[sid]

    from src.domains.runtime.pipeline_status import derive_review_status as _derive_review_status
    _review_map = _pr_card_review_map(_review_rows)
    # Issue #6441：触发人昵称按 actor 集合一次批量查（与 _query_tasks 同口径）；
    # 无账号/无昵称为空串，前端回退账号名。详情路径经 _attach_person_nicknames 已有同源昵称。
    if light:
        _actor_nick_map = {}
    else:
        from src.domains.runtime.issues_center import _nicknames_by_usernames
        _actor_nick_map = _nicknames_by_usernames([ev["actor"] for ev in _pr_map.values()])
    for pr_num, ev in _pr_map.items():
        _status = ev["status"]
        if _status == "running":
            _task_status = "processing"
        elif _status == "completed":
            _task_status = "completed"
        elif _status == "failed":
            _task_status = "failed"
        else:
            _task_status = "pending"
        if light:
            _failed_evs = [e for e in _pr_history.get(pr_num, []) if _pr_event_is_failure(e)]
            _disposed_seqs = {int(d.get("event_seq") or 0)
                              for d in _disp_by_pr.get(pr_num, [])}
            _disposed = _pr_failed_disposed(_failed_evs, _disposed_seqs)
            if _task_status == "failed" and _disposed:
                _task_status = "disposed"
            items.append(_pr_subscription_card(
                pr_num, ev, task_status=_task_status,
                repo_key=repo_keys[0] if repo_keys else "",
                event_counts=_pr_counts, qa_history=[],
                assignee_nickname=_actor_nick_map.get((ev["actor"] or "").strip().lower(), ""),
                review_point={"status": "", "references": ""},
                review_status="", diagnosis={}, disposed=_disposed, failure_events=[]))
            continue
        _rev = _review_map.get(pr_num) or {}
        _carrier_status = (_rev.get("status") or "").strip()
        _in_place = _carrier_status == "pending_review"
        _review_status = (_derive_review_status(_rev.get("stage") or "", _carrier_status)
                          if _rev else _derive_review_status("", _task_status))
        _qa_hist = _pr_history.get(pr_num, [])[:50]
        _diag = _pr_failure_diagnosis(
            _pr_history.get(pr_num, []), _task_map, _disp_by_pr.get(pr_num, []),
            _ticket_by_pr.get(pr_num, {}), _intervention_info, _get_scene_name,
            scene_filter=scene_filter, event_seq=event_seq)
        if _task_status == "failed" and _diag.get("disposed"):
            _task_status = "disposed"
        items.append(_pr_subscription_card(
            pr_num, ev, task_status=_task_status,
            repo_key=repo_keys[0] if repo_keys else "",
            event_counts=_pr_counts,
            qa_history=[{**qa, "scene_name": _get_scene_name(qa.get("scene_id", ""))} for qa in _qa_hist],
            assignee_nickname=_actor_nick_map.get((ev["actor"] or "").strip().lower(), ""),
            review_point={
                "status": "pending_review" if _in_place else "",
                "references": (_rev.get("references") or "") if _in_place else "",
            },
            review_status=_review_status,
            diagnosis=_diag,
            disposed=bool(_diag.get("disposed")),
            failure_events=_diag.get("failure_events", [])))
    if _cache_key is not None:
        if items and not _degraded:
            with _PR_SUB_CACHE_LOCK:
                _PR_SUB_CACHE[_cache_key] = (_now, items)
                if len(_PR_SUB_CACHE) > _PR_SUB_CACHE_MAX_KEYS:
                    for _k in list(_PR_SUB_CACHE)[:-_PR_SUB_CACHE_MAX_KEYS]:
                        _PR_SUB_CACHE.pop(_k, None)
        return [dict(it) for it in items]
    return items


class _PrDispositionBody(BaseModel):
    event_seq: int = Field(0, ge=0, description="被处置的失败事件 seq（必填）")
    action: str = Field("mark_disposed", description="处置动作（mark_disposed）")
    reason: str = Field("", description="处置原因（handler 校验：空值返回 400）")
    evidence: str = Field("", description="处置证据/补验链接（可选）")
    scene_id: str = Field("", description="失败事件所属场景（可选，用于消歧）")
    intervention_issue: str = Field("", description="补关联已办结的介入单号（可选）")


def _actor_of(user: dict) -> str:
    for _k in ("username", "login", "name"):
        _v = (user or {}).get(_k)
        if _v:
            return str(_v)
    return str((user or {}).get("id") or "")


def _user_can_manage_repo(repo_keys: list[str], user: dict) -> bool:
    _uid = (user or {}).get("id")
    if not _uid:
        return False
    try:
        from src.domains.mgmt.public import has_user_repo_row
        return any(has_user_repo_row(str(_uid), _rk) for _rk in repo_keys)
    except Exception as _e:
        log.warning(f"issues: disposition permission check failed: {_e}")
        return False


def _pr_failed_event_row(repo_keys: list[str], pr_number: int, event_seq: int):
    placeholders = ",".join("?" * len(repo_keys))
    with runtime_read(_rt_db) as c:
        c.execute(
            f"SELECT seq, issue_id, status, scene_id FROM events "
            f"WHERE repo_key IN ({placeholders}) AND seq=? AND "
            f"(issue_id=? OR issue_id LIKE ?) LIMIT 1",
            (*repo_keys, int(event_seq), f"#pr_{int(pr_number)}", f"#pr_{int(pr_number)}_%"))
        row = c.fetchone()
    if not row:
        return None
    if str(row[2] or "") not in _PR_FAILURE_STATUSES:
        return None
    return row


def _link_intervention_ticket(c, repo_key: str, repo_keys: list[str], pr_number: int,
                              event_seq: int, scene_id: str, action: str,
                              issue_number, actor: str) -> str:
    _num = str(issue_number or "").lstrip("#").strip()
    if not _num:
        return ""
    _keys = list(repo_keys or [repo_key])
    _ph = ",".join("?" * len(_keys))
    c.execute(
        f"SELECT repo_key FROM grape_t_pr_intervention_ticket WHERE repo_key IN ({_ph}) "
        f"AND pr_number=? AND event_seq=? LIMIT 1",
        (*_keys, int(pr_number), int(event_seq)))
    _hit = c.fetchone()
    _tk = str(_hit[0]) if _hit else repo_key
    _params = (int(pr_number), int(event_seq), _tk)
    c.execute(
        "UPDATE grape_t_pr_intervention_ticket SET issue_number=?, "
        "scene_id=CASE WHEN scene_id='' THEN ? ELSE scene_id END, "
        "action=CASE WHEN action='' THEN ? ELSE action END "
        "WHERE pr_number=? AND event_seq=? AND repo_key=? "
        "AND (issue_number IS NULL OR issue_number='')",
        (_num, scene_id or "", action or "", *_params))
    if not c.rowcount:
        c.execute(
            "INSERT OR IGNORE INTO grape_t_pr_intervention_ticket "
            "(id, repo_key, pr_number, event_seq, scene_id, action, issue_number, actor) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uuid7_str(), _tk, int(pr_number), int(event_seq), scene_id or "", action or "",
             _num, actor or ""))
    _pr_summary.mark_pr_subscription_dirty(c, _tk, f"#pr_{int(pr_number)}")
    c.execute(
        "SELECT issue_number FROM grape_t_pr_intervention_ticket "
        "WHERE pr_number=? AND event_seq=? AND repo_key=? LIMIT 1", _params)
    _row = c.fetchone()
    return str(_row[0]) if _row and _row[0] else ""


def _validate_intervention_link(repo_keys: list[str], pr_number: int, issue_number) -> str:
    _num = str(issue_number or "").lstrip("#").strip()
    if not _num:
        return ""
    if not _num.isdigit():
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_issue_invalid",
            "message": "补关联的介入单号必须是本仓库的需求编号"})
    _ph = ",".join("?" * len(repo_keys))
    with runtime_read(_rt_db) as c:
        c.execute(
            f"SELECT task_description, status FROM issue WHERE repo_key IN ({_ph}) "
            f"AND issue_number=? ORDER BY id ASC LIMIT 1",
            (*repo_keys, int(_num)))
        _row = c.fetchone()
        if not _row:
            raise HTTPException(status_code=400, detail={
                "code": 400, "reason": "intervention_issue_not_found",
                "message": f"需求 #{_num} 不在本仓库，不能补关联为该 PR 的介入单"})
        _desc = str(_row[0] or "")
        _issue_status = str(_row[1] or "")
        _ref = re.compile(
            rf"(原\s*PR\s*[:：]?\s*#{int(pr_number)}\b)|(/pull/{int(pr_number)}\b)")
        if not _ref.search(_desc):
            raise HTTPException(status_code=400, detail={
                "code": 400, "reason": "intervention_issue_not_owned",
                "message": f"需求 #{_num} 未关联 PR #{int(pr_number)}，不能作为该 PR 的介入单"})
        c.execute(
            f"SELECT status FROM events WHERE repo_key IN ({_ph}) AND issue_id=? "
            f"ORDER BY seq DESC LIMIT 1", (*repo_keys, f"#{_num}"))
        _ev = c.fetchone()
    if str((_ev or [""])[0] or "") != "completed" and _issue_status not in ("completed", "done"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_issue_not_closed",
            "message": f"需求 #{_num} 尚未办结，不能作为已完成的介入证据"})
    return _num


def _intervention_link_facts(repo_keys: list[str], pr_number: int, issue_number) -> dict:
    _num = str(issue_number or "").lstrip("#").strip()
    if not _num:
        return {}
    try:
        _num = _validate_intervention_link(repo_keys, pr_number, _num)
    except HTTPException as _e:
        _d = _e.detail if isinstance(_e.detail, dict) else {}
        return {"issue_number": _num, "error": _d.get("message") or "介入单校验失败"}
    _ph = ",".join("?" * len(repo_keys))
    with runtime_read(_rt_db) as c:
        c.execute(
            f"SELECT result, status FROM events WHERE repo_key IN ({_ph}) AND issue_id=? "
            f"ORDER BY seq DESC LIMIT 1", (*repo_keys, f"#{_num}"))
        _row = c.fetchone()
    _obj = _pr_json_dict((_row or [""])[0])
    return {
        "issue_number": _num,
        "status": str((_row or ["", ""])[1] or ""),
        "conclusion": str(_obj.get("conclusion") or _obj.get("summary") or ""),
        "evidence": str(_obj.get("evidence") or _obj.get("references") or ""),
    }


def _attach_cache_clear() -> None:
    with _ATTACH_LOCK:
        _ATTACH_CACHE.clear()



def _attach_issue_visible_skipped(out: dict, repo_keys: list[str], num) -> None:
    try:
        from src.domains.runtime.event_store import get_issue_visible_skipped
        rows: list[dict] = []
        seen: set[tuple] = set()
        for _rk in repo_keys or []:
            for _row in get_issue_visible_skipped(_rk, f"#{num}"):
                _key = (_row.get("reason"), _row.get("event_type"),
                        _row.get("detail"), _row.get("created_at"))
                if _key in seen:
                    continue
                seen.add(_key)
                rows.append(_row)
        rows.sort(key=lambda r: str(r.get("created_at") or ""))
        out["skipped_events"] = rows
    except Exception as e:
        log.warning(f"issues detail visible skipped attach failed #{num}: {e}")
        out["skipped_events"] = []


_SEQ_DOMAIN_CHOICES = ("auto", "live", "archive", "merged")
_SEQ_DOMAIN_QUERY_DESC = (
    "Issue #5378 readout domain: auto (default, cross-domain merge when "
    "live+archive coexist) / live / archive / merged")
_SUMMARY_QUERY_DESC = (
    "Issue #7840 compact readout: when true, events keep "
    "seq/event_type/status/conclusion/failure_info.error_code (result body "
    "omitted), segments keep summary with task_ref/result_ref (actions, "
    "artifacts, logs and progress bodies omitted), and progress long strings "
    "are trimmed. Default false keeps the full response unchanged")
_FIELDS_QUERY_DESC = (
    "Issue #7840 optional comma-separated field allowlist for events/segments, "
    "using events.<field> or segments.<field> (nested paths allowed, e.g. "
    "events.seq,events.status,segments.output.conclusion). Unknown fields "
    "return 400 INVALID_FIELDS")

@router.get("/{owner}/{repo}/loop-stats", operation_id="issues_loop_stats",
            summary="Repo scene loop stats (aggregated)",
            description="Read-only per-scene aggregation for Dashboard loop cards, Issue #7924. "
                        "Returns {scene_id: {total, closed, rate}} from one GROUP BY over real issues "
                        "(PR subscription carrier rows, synthetic cards and confirmed-deleted cards excluded; "
                        "empty issue scene falls back to the repo default scene; closed means status=completed; "
                        "rate is rounded half-up percentage). Reuses the repo read guard and session scope checks.")
def repo_loop_stats(owner: str, repo: str,
                    user: dict = Depends(require_org_member)):
    from fastapi.responses import JSONResponse
    started = _time_cache.perf_counter()
    try:
        repo_keys = _repo_keys_of(owner, repo)
        _enforce_session_repo_scope(user, repo_keys)
        guard_repo_read(user, "repo.issue.read", f"{owner}/{repo}")
        out = _repo_loop_stats(repo_keys)
        resp = JSONResponse(out)
        _metrics_loop_stats("ok", _time_cache.perf_counter() - started, len(resp.body))
        return resp
    except HTTPException:
        _metrics_loop_stats("error", _time_cache.perf_counter() - started)
        raise
    except Exception as e:
        _metrics_loop_stats("error", _time_cache.perf_counter() - started)
        log.warning(f"loop-stats failed repo={owner}/{repo}: {e}")
        raise HTTPException(status_code=503, detail={
            "code": 503,
            "error_code": "LOOP_STATS_UNAVAILABLE",
            "message": "场景统计暂时不可用，请稍后重试",
        }) from e



@router.get("/{owner}/{repo}/{number}", operation_id="issues_detail", summary="Issue detail (stage+events+pipeline)", description="Single issue detail: base fields + events (seq asc) + pipeline segments + read-only `review_point` (Issue #4063: `review_point.status`/`review_point.references`; status is a projection of the authoritative `issue.status`, identical to `task_status` and `issues status get.status` — no separate review-point state column). Response carries `id`/`issue_number` aliases aligned with `issues status get` (`id` = internal card id, `issue_number` = platform issue number; `number`/`issue_id` kept for compatibility, Issue #4063 In Scope 3 / #3981). D105 string-ident: `number` accepts numeric idents and platform string idents (gitee IK*, # prefix tolerated). Issue #5378: top-level `seq_source`/`as_of`/`latest_seq` label the current readout (live when live events exist, otherwise the selected/archive domain); `pipeline` carries `seq_source` (`live`/`archive`/`merged`)/`seq_sources`/`as_of`/`latest_seq`; optional query `seq_domain` (auto/live/archive/merged) selects the readout domain, and `seq_domain_mismatch`/`seq_domain_mismatch_reasons` is set when the chosen domain excludes existing live events. Issue #7088: top-level `priority`/`issue_type` are the VCS issue values read back through the same channel as `state`/`labels` (degraded to null/empty when the VCS read is unavailable). Issue #7840: optional query `summary` (default false) returns a compact events/segments projection without duplicate result bodies or long progress strings, and `fields` accepts a comma-separated events.<field>/segments.<field> allowlist; invalid fields return 400 INVALID_FIELDS.")
def get_issue_detail(owner: str, repo: str, number: str,
                     seq_domain: str = Query("auto", description=_SEQ_DOMAIN_QUERY_DESC),
                     summary: bool = Query(False, description=_SUMMARY_QUERY_DESC),
                     fields: str = Query("", description=_FIELDS_QUERY_DESC),
                     user: dict = Depends(get_current_user_or_api_key)):
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    guard_repo_read(user, "repo.issue.read", repo_keys[0])
    plain_summary, field_selector = _issue_view_options(summary, fields)
    # 与 VCS 兜底之前快速失败，避免把「未托管」误报成误导性的 404「GitCode 侧无此
    # Issue」。已托管仓不受影响，404 issue_not_found 语义保持。
    if not _repo_is_hosted(owner, repo):
        raise _detail_repo_not_managed(owner, repo)
    num = _normalize_issue_number(number)
    _nums = [num] if num else None
    stage_map = _issue_stage_map(repo_keys, _nums, include_detail=True)
    status_map = _task_status_map(repo_keys, _nums)
    group_map = _group_events_by_issue(repo_keys, _nums)
    title_map = _issue_title_map(repo_keys, _nums)
    _resolved = _resolve_issue_presence(
        owner, repo, repo_keys, number, user,
        stage_map=stage_map, status_map=status_map, group_map=group_map, backfill=True)
    _external_sync = None
    for _rk in repo_keys or []:
        try:
            _external_sync = _get_external_sync_status(_rk, num)
        except Exception:
            _external_sync = None
        if _external_sync is not None:
            break
    if _resolved["vcs"] is not None:
        _vi = _resolved["vcs"]
        _asg = _vi.get("assignee") or ""
        if isinstance(_asg, dict):
            _asg = _asg.get("login") or _asg.get("username") or ""
        _vcs_user = _vi.get("user") or {}
        _vcs_creator = (_vcs_user.get("login") or _vcs_user.get("username") or "") if isinstance(_vcs_user, dict) else ""
        _fb_native_num = native_issue_number(number)
        _fb_group_map = group_map
        _fb_read_error = False
        if _group_read_failed(group_map):
            _fb_group_map = _group_events_by_issue(repo_keys, numbers=[num])
            if _group_read_failed(_fb_group_map):
                _fb_group_map = IssueEventGroups()
                _fb_read_error = True
        # Issue #6621：detail 出口才补任务状态投影（其余聚合出口不查 agent_tasks）。
        # pipeline 段状态权威 = 原始 events.status，任务兜底只服务 detail 的 events[]，
        # 不得反灌 pipeline（否则 detail 内嵌段与 /pipeline 同 seq 状态分裂）。
        _fb_pipeline_events = [dict(_ev) for _ev in
                               _issue_group_events(_fb_group_map, repo_keys, num)
                               if isinstance(_ev, dict)]
        _attach_event_task_status(_fb_group_map)
        _fb_events = _issue_group_events(_fb_group_map, repo_keys, num) or []
        for _ev in _fb_events:
            if isinstance(_ev, dict):
                _ev.setdefault("seq_source", "live")
        _fb_pipeline = _pipeline_readout(repo_keys, num, _fb_events, seq_domain=seq_domain)
        # Issue #5378：VCS 兜底出口与主出口共用读数域组装口径（含显式 seq_domain）。
        _fb_pipeline = _pipeline_readout(repo_keys, num, _fb_pipeline_events,
                                         seq_domain=seq_domain)
        _fb_latest = _fb_events[-1] if _fb_events else None
        from src.kernel.data_scope import data_scope
        _fb_out = {
            "number": _fb_native_num,
            "issue_id": None,
            "id": None,
            "issue_number": _fb_native_num,
            "title": (_vi.get("title") or f"Issue #{number}"),
            "body": str(_vi.get("body") or _vi.get("description") or ""),
            "task_description": str(_vi.get("body") or _vi.get("description") or ""),
            "stage": "vod",
            "task_status": "",
            "status": "",
            "owner_agent": "vod",
            "scene_id": "",
            "assignee": _asg,
            "creator": _vcs_creator,
            "is_subtask_mode": 0,
            "parent_issue_id": "",
            "events_count": len(_fb_events),
            "attachments_count": 0,
            "latest_event": _fb_events[-1] if _fb_events else None,
            "events": _fb_events,
            "pipeline": _fb_pipeline,
            "source": "vcs",
            "vcs_provider": _resolved["vcs_provider"],
            "vcs_id": _vi.get("id"),
            "vcs_check": "ok",
            "vcs_exists": True,
            "vcs_checked_at": "",
            "state": str(_vi.get("state") or "").strip(),
            "labels": _state_labels_from_issue(_vi)[1] if _vi else [],
            "review_point": {"status": "", "references": ""},
            "data_scope": data_scope(),
        }
        _attach_detail_readout(_fb_out, _fb_pipeline, _fb_latest)
        _attach_person_nicknames(_fb_out)
        _fb_out.update(_requirement_card_absence(num, "vcs"))
        if _fb_read_error:
            _fb_out["events_read_error"] = True
        if _external_sync is not None:
            _fb_out["external_sync"] = _external_sync
        _attach_issue_visible_skipped(_fb_out, repo_keys, num)
        return _apply_issue_view(_fb_out, plain_summary, field_selector)
    if _resolved["state"] != "exists":
        if _external_sync is not None and _external_sync.get("status") != "synced":
            _pending_pipeline = _pipeline_readout(repo_keys, num, [], seq_domain=seq_domain)
            return _apply_issue_view({
                "number": num,
                "issue_id": None,
                "id": None,
                "issue_number": num,
                "title": "",
                "body": "",
                "task_description": "",
                "stage": "created",
                "task_status": "pending",
                "status": "pending",
                "owner_agent": "",
                "scene_id": "",
                "assignee": "",
                "creator": "",
                "is_subtask_mode": 0,
                "parent_issue_id": "",
                "events_count": 0,
                "attachments_count": 0,
                "latest_event": None,
                "events": [],
                "pipeline": _pending_pipeline,
                "source": "external_sync",
                "external_sync": _external_sync,
                "review_point": {"status": "", "references": ""},
            }, plain_summary, field_selector)
        # 语义区分 404（不存在 vs 内部缺行且无法核实）
        raise _detail_404("issue_not_found" if _resolved["state"] == "missing" else "internal_sync_missing", number)
    if _resolved["synced"]:
        stage_map = _issue_stage_map(repo_keys, _nums, include_detail=True)
        status_map = _task_status_map(repo_keys, _nums)
        group_map = _group_events_by_issue(repo_keys, _nums)
        title_map = _issue_title_map(repo_keys, _nums)
    base = _assemble_issue(repo_keys, num, stage_map, status_map, group_map, title_map)
    base.update(_issue_sync_fields(
        owner, repo, repo_keys, num,
        known_exists=bool(_resolved.get("synced"))))
    _attach_person_nicknames(base)
    _pr_info = _parse_pr_pseudo_issue_id(number)
    if _pr_info is not None:
        base["is_pr_event"] = True
        base["pr_number"] = _pr_info["pr_number"]
        if not title_map.get(num):
            for _rk in repo_keys:
                _pt = _pr_subscription_title(_rk, _pr_info["pr_number"])
                if _pt:
                    base["title"] = _pt
                    break
    try:
        _att_batch = _issue_attachments_batch(repo_keys)
        base["attachments_count"] = len(_att_batch.get(str(num), []))
    except Exception as _att_e:
        log.warning(f"issues: detail attachments count failed #{num}: {_att_e}")
        base["attachments_count"] = 0
    if _resolved["synced"]:
        base["synced_by_fallback"] = True
    base["review_point"] = _review_point_readonly(repo_keys, num)
    # Issue #7616：pipeline 段状态权威 = 原始 events.status，任务兜底只服务 detail 的 events[]，
    # 不得反灌 pipeline。先建 pipeline 再附 task status。
    _raw_events = _issue_group_events(group_map, repo_keys, num)
    pipeline = _pipeline_readout(repo_keys, num, _raw_events, seq_domain=seq_domain)
    _attach_event_task_status(group_map)
    events = _issue_group_events(group_map, repo_keys, num)
    # Issue #5378：detail 与 /pipeline 共用读数域组装——不再 archive 短路覆盖 live。
    # Issue #7616：pipeline 已从 raw events 构建，不重 建（避免 task status 反灌）。
    # Issue #539：详情内嵌 pipeline 同步叠加需求级业务状态与任务/结果引用
    from src.domains.runtime.pipeline_status import (load_issue_business_status, load_segment_task_refs,
                                         enrich_pipeline_business_status, _pipeline_segment_seqs)
    _biz_stage, _biz_status = load_issue_business_status(repo_keys, num)
    _canonical_id = _issue_internal_id_by_number(repo_keys, num)
    _id_pair = _issue_stage_status_by_id(_canonical_id)
    if _id_pair is not None:
        _id_stage, _id_status = _id_pair
        _biz_stage, _biz_status = _id_stage, _id_status
        base["issue_id"] = _canonical_id
        base["task_status"] = _id_status
        base["review_point"] = _review_point_readonly(repo_keys, num, _canonical_id)
        base["stage"] = _id_stage or "vod"
    if base.get("issue_id"):
        _found, _by_id_stage, _by_id_status = read_issue_row_by_id(base["issue_id"])
        if _found:
            _biz_stage = _by_id_stage or _biz_stage
            _biz_status = _by_id_status
    # Issue #4092/#7088：顶层补 state/labels/priority/issue_type（与 git-repo issues get
    # 同数据源、同口径原值）——消费方单次 issues detail 即可复核状态/标签/字段落地，
    # 不必再补 git-repo issues get。VCS 通道不可用时降级空值，键恒存在。
    # Issue #5361：提前取值，把 Issue 原生终态（closed/cancelled）喂给停滞/诊断判定。
    _vcs_readback = _issue_vcs_readback(owner, repo, num, user)
    _state, _labels = _vcs_readback["state"], _vcs_readback["labels"]
    _seg_seqs = _pipeline_segment_seqs(pipeline)
    enrich_pipeline_business_status(
        pipeline, _biz_stage, _biz_status,
        load_segment_task_refs(repo_keys, _seg_seqs) if _seg_seqs else {},
        issue_state=_state)
    for _ev in events:
        if isinstance(_ev, dict):
            _ev.setdefault("seq_source", "live")
    try:
        from src.domains.runtime.pipeline_status import attach_observability
        attach_observability(pipeline, repo_keys, events,
                             issue_state=_state, stage=_biz_stage,
                             task_status=_biz_status)
    except Exception as _obs_e:
        log.warning(f"issue detail observability attach failed: {_obs_e}")
    _out = {**base, "state": _state, "labels": _labels,
            "priority": _vcs_readback["priority"],
            "issue_type": _vcs_readback["issue_type"],
            "events": events, "pipeline": pipeline}
    if _external_sync is not None:
        _out["external_sync"] = _external_sync
    _attach_detail_readout(_out, pipeline, events[-1] if events else None)
    _attach_issue_visible_skipped(_out, repo_keys, num)
    if _group_read_failed(group_map):
        _out["events_read_error"] = True
    if not _out.get("issue_id"):
        _out.update(_requirement_card_absence(num, "ledger"))
    return _apply_issue_view(_out, plain_summary, field_selector)

def _events_filter(repo_keys: list[str], numbers: "list[str] | None" = None):
    if numbers is not None and not numbers:
        return None
    if numbers is not None:
        from src.kernel.issue_ident import issue_id_candidates
        _iids: list = []
        for _n in numbers:
            _iids.extend(c for c in issue_id_candidates(_n) if c not in _iids)
        if not _iids:
            return None
        _num_clause = f" AND issue_id IN ({','.join('?' * len(_iids))})"
        _num_params = _iids
    else:
        _num_clause = ""
        _num_params = []
    placeholders = ",".join("?" * len(repo_keys))
    where = f"repo_key IN ({placeholders}) AND issue_id!=''{_num_clause} ORDER BY seq ASC"
    return where, list(repo_keys) + _num_params

def _fetch_event_rows(repo_keys: list[str], numbers: "list[str] | None",
                      select_fn, log_label: str, on_rows=None):
    built = _events_filter(repo_keys, numbers)
    if built is None:
        return None
    where_sql, params = built
    rows: list = []
    read_failed = False
    ctx: dict = {}
    with runtime_read(_rt_db) as c:
        try:
            c.execute(f"SELECT {select_fn(c)} FROM events WHERE {where_sql}", params)
            rows = c.fetchall()
            if on_rows is not None:
                ctx = on_rows(c, rows) or {}
        except Exception as _db_err:
            rows = []
            read_failed = True
            log.warning(f"{log_label} (repo_keys={repo_keys}): {_db_err}")
    return rows, read_failed, ctx



def _group_event_rows(rows: list, repo_keys: list[str], item_mapper) -> "IssueEventGroups":
    out = IssueEventGroups()
    for r in rows:
        mapped = item_mapper(r)
        if mapped is None:
            continue
        _entity_type, _row_repo_key, _iid, item = mapped
        if _entity_type == "pull_request":
            continue
        n = _issue_group_key(_row_repo_key or (repo_keys[0] if repo_keys else ""), _iid)
        if not n:
            continue
        out.setdefault(n, []).append(item)
    return out



def _issue_stage_by_ids(ids: list[int]) -> dict:
    return {i: _snapshot_stage(v) for i, v in _issue_state_by_ids(ids).items()}



def _issue_status_by_ids(ids: list[int]) -> dict:
    return {i: _snapshot_status(v) for i, v in _issue_state_by_ids(ids).items()}



def _list_attach_prefix(storage, prefix: str) -> list[dict]:
    items: list[dict] = []
    cursor: str | None = ""
    while cursor is not None:
        page, cursor = storage.list_objects_with_meta(prefix, cursor=cursor, limit=1000)
        items.extend(page or [])
    return items



def _observe_pr_summary_rows(count: int) -> None:
    if _issues_pr_summary_rows is not None:
        try:
            _issues_pr_summary_rows.observe(max(0, int(count)))
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')



def _pr_diagnosis_from_inputs(history: list[dict], failed: list[dict],
                              task_map: dict, dispositions: list[dict],
                              tickets: dict, intervention_info: dict, scene_name_fn,
                              scene_filter: str = "", event_seq: int = 0,
                              state=None, related=None, completed_map=None,
                              current_version=None) -> dict:
    _failed = sorted(list(failed or []), key=lambda e: e.get("seq") or 0)
    _history = history or []
    _selected = None
    if event_seq:
        _selected = next((e for e in _failed if int(e.get("seq") or 0) == int(event_seq)), None)
    if _selected is None and scene_filter:
        _scene_failed = [e for e in _failed if _pr_event_scene(e) == scene_filter]
        if _scene_failed:
            _selected = _scene_failed[-1]
    if _selected is None:
        _selected = _failed[-1] if _failed else None
    _latest = _selected
    _seq = int(_latest.get("seq") or 0) if _latest else 0
    _disposed_seqs = {int(d.get("event_seq") or 0) for d in dispositions}
    _undisposed = [e for e in _failed if int(e.get("seq") or 0) not in _disposed_seqs]
    _task = (task_map.get(_seq) or {}) if _seq else {}
    _started = None
    if _task:
        _started = bool(str(_task.get("started_at") or "").strip())
    _state = _pr_event_pr_state(_history) if state is None else str(state or "")
    _related = ""
    if related is None:
        for e in _history:
            _iss = str(e.get("issue_id") or "")
            if _iss and not _iss.startswith("#pr_"):
                _related = _iss.lstrip("#")
                break
    else:
        _related = str(related or "")
    _ticket = tickets.get(_seq) or {}
    _ticket_issue = str(_ticket.get("issue_number") or "")
    _iv = intervention_info.get(_ticket_issue) or {}
    _disposed_here = [d for d in dispositions if int(d.get("event_seq") or 0) == _seq]
    _scene = _pr_event_scene(_latest) if _latest else ""
    if _ticket_issue:
        _has_verification = True
    elif completed_map is not None:
        if _scene:
            _has_verification = int(completed_map.get(_scene) or 0) > _seq
        else:
            _has_verification = int(completed_map.get("") or 0) > _seq
    else:
        _has_verification = any(
            int(e.get("seq") or 0) > _seq and str(e.get("status") or "") == "completed"
            and (not _scene or _pr_event_scene(e) == _scene)
            for e in _history)
    _failed_version = _pr_event_version(_latest) if _latest else ""
    if current_version is None:
        _current_version = ""
        for e in sorted(_history, key=lambda x: int(x.get("seq") or 0), reverse=True):
            _current_version = _pr_event_version(e)
            if _current_version:
                break
    else:
        _current_version = str(current_version or "")
    _version_changed = bool(
        _failed_version and _current_version
        and not _same_commit(_failed_version, _current_version))
    _unknown = []
    if not _state:
        _unknown.append("pr_status")
    if not _related:
        _unknown.append("related_issue_number")
    if _started is None:
        _unknown.append("task_started")
    if not _latest:
        _unknown.append("failure")
    if not _failed_version:
        _unknown.append("failed_version")
    if not _current_version:
        _unknown.append("current_version")
    _facts = {
        "pr_status": _state or "unknown",
        "failed_version": _failed_version,
        "current_version": _current_version,
        "version_changed": _version_changed,
        "related_issue_number": _related,
        "failure_rounds": len(_failed),
        "scene_id": _scene,
        "scene_name": scene_name_fn(_scene) if _scene else "",
        "event_seq": _seq,
        "task_started": _started,
        "failure_reason": _pr_failure_reason(_latest) if _latest else "",
        "has_successful_verification": _has_verification,
        "existing_disposition": (_disposed_here[0] if _disposed_here else None),
        "existing_intervention_issue": _ticket_issue,
        "existing_intervention_status": _iv.get("status") or "",
        "existing_intervention_conclusion": _iv.get("conclusion") or "",
        "existing_intervention_evidence": _iv.get("evidence") or "",
        "undisposed_event_seqs": [int(e.get("seq") or 0) for e in _undisposed],
        "failed_event_seqs": [int(e.get("seq") or 0) for e in _failed],
    }
    _suggestions = _pr_diagnosis_suggestions(_facts)
    _summary = _pr_diagnosis_summary(_facts)
    return {"facts": _facts, "unknown": _unknown, "summary": _summary,
            "suggestions": _suggestions,
            "disposed": _pr_failed_disposed(_failed, _disposed_seqs),
            "failure_events": [{
                "seq": int(e.get("seq") or 0), "status": e.get("status"),
                "title": e.get("title") or "", "created_at": e.get("created_at") or "",
                "reason": _pr_failure_reason(e),
                "disposed": int(e.get("seq") or 0) in _disposed_seqs,
            } for e in _failed]}



def _pr_failed_disposed(failed_events: list[dict], disposed_seqs: set[int]) -> bool:
    return bool(failed_events) and all(
        int(e.get("seq") or 0) in disposed_seqs for e in failed_events)



def _requirement_card_absence(number, source: str) -> dict:
    return {
        "code": "not_requirement_card",
        "requirement_card": {
            "exists": False,
            "issue_number": native_issue_number(number),
            "source": source,
        },
    }



def _review_owner_mismatch_detail(owner: str, agent_type: str, issue_number="") -> dict:
    """Issue #7223：节点 owner 越权调用的结构化 403。

    `code` 保持平台既有语义，`error_code` 给调用方稳定判据；`owner` 与
    `suggested_actions` 让调用方无需猜「该由谁做、我能做什么」——非 owner 的
    审查参与方改走 `review-points` 只登记质疑，不做 review 决策。
    """
    _owner = str(owner or "").strip().lower()
    _agent = str(agent_type or "").strip().lower()
    return _review_forbidden(
        "review_owner_mismatch",
        f"review 决策必须由当前待审核节点 owner={_owner} 执行，token agent_type={_agent}",
        f"由当前节点 owner={_owner} 的会话调用 review-pass/review-reject；"
        "非 owner 的审查参与方改用 grape issues review-points 只登记质疑。",
        owner=_owner, agent_type=_agent, expected_agent=_owner,
        actual_agent=_agent, issue_number=issue_number,
        suggested_actions=[
            "调用 grape issues review-points 只登记质疑（不改 stage/state/owner）",
            f"由当前待审核节点 owner={_owner or 'owner'} 执行 review-pass/review-reject",
            "在 PR 评论中记录质疑并通知维护者",
        ]).detail



def _search_timeout_guard(fn):
    """Bounded server-side timeout for q search endpoints (Issue #7793)."""
    _sig = inspect.signature(fn)

    @_ft_cache.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            _q = str(_sig.bind_partial(*args, **kwargs).arguments.get("q") or "").strip()
        except TypeError:
            _q = ""
        if not _q:
            return fn(*args, **kwargs)
        try:
            return _run_search(lambda _dl: fn(*args, **kwargs), label=fn.__name__)
        except _SearchTimeoutError as exc:
            raise HTTPException(
                status_code=504, detail=_search_timeout_detail(exc)) from exc

    return wrapper


def _session_scope_denied(repo_keys: list[str]) -> HTTPException:
    from src.api.event_scope_reason import deny_fields
    _target = next((k for k in repo_keys or [] if k), "")
    return HTTPException(status_code=403, detail=deny_fields(_target))



def _issue_state_labels(owner: str, repo: str, number: str, user: dict) -> tuple[str, list]:
    """Issue #4092：issues detail 顶层 state/labels 的 VCS 同源取值（降级空值不阻断）。

    QA round-13 B1（Critical）修复：原实现 import git_repo_api 后调 `_gra._vcs_issue_lookup`
    ——该符号在 git_repo_api 不存在（真实实现是本模块 :4078），AttributeError 被
    `except Exception` 吞掉导致 state/labels 恒 ('', [])。改调本模块实现，并把异常
    收窄到 VCS/网络层（降级空值语义保留，但不再掩盖编码错误）。
    """
    try:
        _vcs = _vcs_issue_lookup(owner, repo, number, user)
        _vi = (_vcs or {}).get("issue") or {}
        if _vi:
            return _state_labels_from_issue(_vi)
    except (HTTPException, ConnectionError, TimeoutError):
        # VCS/网络层失败 → 降级空值（ 语义：读回增强不阻断 detail 主路径）
        log.warning(f"issues detail state/labels: vcs lookup degraded {owner}/{repo}#{number}")
    return "", []



def _pr_card_matches_filters(pr_num, title, status: str, scene_id: str,
                             q: str, statuses_set: set, scene_filter: str) -> bool:
    if statuses_set and status not in statuses_set:
        return False
    if q:
        _needle = q.lower()
        if (_needle not in str(title or "").lower()
                and _needle not in str(pr_num or "")):
            return False
    if isinstance(scene_filter, str) and scene_filter:
        if str(scene_id or "").strip() != scene_filter.strip():
            return False
    return True



def _split_pr_event_ident(issue_id) -> tuple[int, str] | None:
    parts = str(issue_id or "").replace("#pr_", "").split("_", 1)
    if not (parts and parts[0].isdigit()):
        return None
    pr_num = int(parts[0])
    if not pr_num:
        return None
    return pr_num, parts[0]


@router.get("/{owner}/{repo}/pr/{pr_number}/diagnosis", operation_id="issues_pr_diagnosis", summary="PR failure diagnosis (read-only)", description="Issue #6789: read-only diagnosis for a PR subscription failure — PR state, failure rounds, original event/round, scene, whether the task actually started, readable failure reason, existing verification/disposition/intervention ticket. Unknown facts are marked in `unknown`; no write happens on read. `suggestions` lists actions with target/scene/creates_issue/dispatches and blocked reasons. Only repo-scoped readers.")
def get_pr_failure_diagnosis(owner: str, repo: str, pr_number: int,
                             scene_id: str = Query("", max_length=255),
                             event_seq: int = Query(0, ge=0),
                             intervention_issue: str = Query("", max_length=64),
                             user: dict = Depends(get_current_user_or_api_key)):
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    cards = _query_pr_subscription_events(
        repo_keys, scene_filter=(scene_id or "").strip(), event_seq=int(event_seq or 0),
        pr_numbers=[int(pr_number)])
    card = next((it for it in cards if int(it.get("number") or 0) == int(pr_number)), None)
    if not card:
        raise HTTPException(status_code=404, detail={
            "code": 404, "reason": "pr_subscription_not_found",
            "message": f"仓库内没有 PR #{int(pr_number)} 的订阅事件记录"})
    diag = card.get("diagnosis") or {}
    _rk = card.get("repo_key") or (repo_keys[0] if repo_keys else "")
    try:
        from src.domains.mgmt import public as _mgmt_public
        _pr_url = _mgmt_public.repo_pr_url(_rk, int(pr_number))
    except Exception:
        _pr_url = ""
    _facts = diag.get("facts") or {}
    _linked = (_intervention_link_facts(repo_keys, int(pr_number), intervention_issue)
               if str(intervention_issue or "").strip() else {})
    return {
        "ok": True, "pr_number": int(pr_number), "repo_key": _rk, "pr_url": _pr_url,
        "status": card.get("status"), "disposed": bool(card.get("disposed")),
        "facts": _facts, "unknown": diag.get("unknown") or [],
        "summary": diag.get("summary") or "", "suggestions": diag.get("suggestions") or [],
        "failure_events": diag.get("failure_events") or card.get("failure_events") or [],
        "linked_intervention": _linked,
        "evidence": {
            "pr_url": _pr_url,
            "event_seq": _facts.get("event_seq") or 0,
            "event_url": f"/events/detail/{_facts.get('event_seq') or ''}",
        },
        "generated_at": _time_cache.strftime("%Y-%m-%dT%H:%M:%SZ", _time_cache.gmtime()),
    }


@router.post("/{owner}/{repo}/pr/{pr_number}/disposition", operation_id="issues_pr_disposition", summary="Register PR failure disposition (idempotent)", description="Issue #6789: disposition of ONE failed event of a PR. `reason` is required; `evidence` optional. Idempotency key = (repo, PR, event_seq, actor) — repeated confirmation does not write twice. Does NOT rewrite events.status: the original task stays failed; the PR card leaves the failed board only when no undisposed failure remains. User-only; requires the caller to be a member of the repo.")
@audited
def register_pr_disposition(owner: str, repo: str, pr_number: int,
                            body: _PrDispositionBody,
                            user: dict = Depends(require_no_session_token)):
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    if not _user_can_manage_repo(repo_keys, user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "reason": "repo_permission_denied",
            "message": "当前用户不是该仓库成员，不能登记处置"})
    _reason = (body.reason or "").strip()
    if not _reason:
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "reason_required", "message": "处置原因必填"})
    _action = (body.action or "mark_disposed").strip()
    if _action not in _PR_DISPOSITION_ACTIONS:
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "invalid_action",
            "message": "处置动作仅支持 " + "/".join(_PR_DISPOSITION_ACTIONS)})
    if not int(body.event_seq or 0):
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "event_seq_required",
            "message": "必须指定被处置的失败事件 seq"})
    row = _pr_failed_event_row(repo_keys, pr_number, body.event_seq)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "reason": "failed_event_not_found",
            "message": f"PR #{int(pr_number)} 的事件 {int(body.event_seq)} 不是待处置的失败事件"})
    scene = (body.scene_id or "").strip()
    if not scene:
        _parsed = _parse_pr_pseudo_issue_id(row[1])
        scene = ((_parsed or {}).get("scene_id") or row[3] or "")
    actor = _actor_of(user)
    _link_issue = str(body.intervention_issue or "").strip().lstrip("#")
    if _link_issue:
        _link_issue = _validate_intervention_link(repo_keys, pr_number, _link_issue)
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO grape_t_pr_failure_disposition "
                "(id, repo_key, pr_number, event_seq, scene_id, action, reason, evidence, actor) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uuid7_str(), repo_keys[0], int(pr_number), int(body.event_seq), scene, _action,
                 _reason, (body.evidence or "").strip()[:4000], actor))
            _changed = bool(c.rowcount and c.rowcount > 0)
            _linked = _link_intervention_ticket(
                c, repo_keys[0], repo_keys, pr_number, body.event_seq, scene,
                "mark_disposed", _link_issue, actor) if _link_issue else ""
            if _link_issue:
                _metrics_write_inc("intervention_ticket",
                                   "success" if _linked else "failure")
            _pr_summary.mark_pr_subscription_dirty(c, repo_keys[0], f"#pr_{int(pr_number)}")
            _rt_db.commit()
        _metrics_write_inc("pr_disposition", "success")
        _pr_sub_cache_clear()
    except Exception as _e:
        try:
            _rt_db.rollback()
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
        _metrics_write_inc("pr_disposition", "failure")
        log.warning(f"issues: register PR disposition failed {repo_keys}/#{pr_number}: {_e}")
        raise HTTPException(status_code=500, detail={
            "code": 500, "reason": "disposition_write_failed",
            "message": "处置登记写入失败，请重试（失败卡片保持待处置）"})
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("pr_failure_disposition_registered",
            operator_id=user.get("id") or 0,
            detail={"repo_key": repo_keys[0], "pr_number": int(pr_number),
                    "event_seq": int(body.event_seq), "action": _action,
                    "reason_len": len(_reason)})
    except Exception as _ae:
        log.warning(f"pr_failure_disposition_registered audit failed: {_ae}")
        _audit_warning = str(_ae)[:200]
    else:
        _audit_warning = ""
    card = next((it for it in _query_pr_subscription_events(repo_keys, pr_numbers=[int(pr_number)])
                 if int(it.get("number") or 0) == int(pr_number)), None)
    _facts = ((card or {}).get("diagnosis") or {}).get("facts") or {}
    return {
        "ok": True, "changed": _changed, "pr_number": int(pr_number),
        "event_seq": int(body.event_seq), "actor": actor,
        "disposed": bool((card or {}).get("disposed")),
        "card_status": (card or {}).get("status"),
        "linked_intervention_issue": _linked,
        "remaining_undisposed": len(_facts.get("undisposed_event_seqs") or []),
        "audit_warning": _audit_warning,
    }


def _repo_key_of(owner: str, repo: str) -> str:
    from src.kernel.repo_key import to_repo_key
    return to_repo_key(f"{owner}/{repo}")

def _owner_provider_prefix(owner: str) -> str:
    s = str(owner or "")
    low = s.lower()
    try:
        from src.kernel.repo_key import provider_prefixes
        for p in provider_prefixes():
            if low.startswith(f"{p}:"):
                return p
    except Exception as _exc:
        log.debug(f'issues: exception ignored: {_exc}')
    return ""


def _repo_keys_of(owner: str, repo: str) -> list[str]:
    _p = _owner_provider_prefix(owner)
    if _p:
        from src.kernel.repo_key import strip_provider_prefix
        return [f"{_p}:{strip_provider_prefix(owner)}/{repo}"]
    from src.kernel.repo_key import repo_key_candidates_ci
    return repo_key_candidates_ci(f"{owner}/{repo}")


def _issue_repo_default_clauses(repo_keys: list[str], include_deleted: bool = False,
                                include_synthetic: bool = False) -> tuple[list[str], list]:
    placeholders = ",".join("?" * len(repo_keys))
    clauses = [f"repo_key IN ({placeholders})"]
    clauses.append("COALESCE(CAST(issue_number AS TEXT), '') NOT LIKE 'pr!_%' ESCAPE '!'")
    if not include_deleted:
        clauses.append("NOT (vcs_exists=0 AND vcs_checked_at IS NOT NULL AND vcs_checked_at!='')")
    _ident_text = "LOWER(COALESCE(CAST(issue_number AS TEXT), ''))"
    if not include_synthetic:
        clauses.append(f"{_ident_text} NOT IN ('', '0')")
        clauses.append(f"{_ident_text} NOT LIKE 'pr-%'")
        clauses.append(f"{_ident_text} NOT LIKE 'pr:%'")
    return clauses, list(repo_keys)


def _repo_scene_options(owner: str, repo: str, q: str = "") -> list[dict]:
    """仓库关联场景的全量去重选项（issue 列表场景筛选取值域，Issue #6843）。

    与 issue 行分页/筛选解耦：取值域按仓库键候选集一次性聚合，不能从当前页的 issue
    行反推——反推时只有出现在本页的场景能进入下拉。读取失败返回空列表，不阻断列表。
    """
    try:
        from src.domains.mgmt.public import scene_options_for_repos
        return scene_options_for_repos(_repo_keys_of(owner, repo), q=q)
    except DB_ERRORS as exc:
        log.warning(f"issue scene options degraded {owner}/{repo}: {exc}")
        return []


def _issue_stage_map(repo_keys: list[str], numbers: list[str] = None,
                     include_detail: bool = False) -> dict:
    from src.kernel.session_manager import db, db_lock
    out = {}
    if numbers is not None and not numbers:
        return out
    placeholders = ",".join("?" * len(repo_keys))
    _num_clause = ""
    _num_params: list = []
    if numbers is not None:
        _num_clause = f" AND issue_number IN ({','.join('?' * len(numbers))})"
        _num_params = list(numbers)
    _order_sql, _order_params = _repo_key_priority_order(repo_keys)
    _detail_cols = ", title, task_description" if include_detail else ""
    _issue_ok = False
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                f"SELECT id, issue_number, stage, owner_agent, assignee, a2a_seq, scene_id, "
                f"parent_issue_id, is_subtask_mode, scene_user_id, allow_scene_override, org_id, "
                f"created_by{_detail_cols} "
                f"FROM issue WHERE repo_key IN ({placeholders}){_num_clause} "
                f"ORDER BY {_order_sql}",
                repo_keys + _num_params + _order_params)
            for r in c.fetchall():
                n = str(r[1])
                if not n or n in out:
                    continue
                entry = {
                    "issue_id": f"#{n}", "internal_id": r[0], "stage": r[2], "owner_agent": r[3],
                    "assignee": r[4] or "", "a2a_seq": r[5],
                    "scene_id": r[6] or "", "parent_issue_id": r[7] or "",
                    "is_subtask_mode": r[8] or 0, "scene_user_id": r[9] or 0,
                    "allow_scene_override": r[10] or 0,
                    "org_id": str(r[11] or ""),
                    "created_by": r[12] or "",
                }
                if include_detail:
                    entry["title"] = r[13] or ""
                    entry["task_description"] = r[14] or ""
                out[n] = entry
        _issue_ok = True
    except Exception as e:
        log.warning(f"issues: load issue table failed: {e}")
    if numbers is not None and _issue_ok and all(str(n) in out for n in numbers):
        return out
    _iid_clause = ""
    _iid_params: list = []
    if numbers is not None:
        _iids = [f"#{n}" for n in numbers]
        _iid_clause = f" AND issue_id IN ({','.join('?' * len(_iids))})"
        _iid_params = _iids
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                f"SELECT issue_id, stage, owner_agent, assignee, a2a_seq, scene_id, "
                f"parent_issue_id, is_subtask_mode, scene_user_id, allow_scene_override "
                f"FROM issue_state WHERE repo_key IN ({placeholders}){_iid_clause} "
                f"ORDER BY {_order_sql}",
                repo_keys + _iid_params + _order_params)
            for r in c.fetchall():
                n = _num_from_issue_id(r[0])
                if not n or n in out:
                    continue
                out[n] = {
                    "issue_id": r[0], "stage": r[1], "owner_agent": r[2],
                    "assignee": r[3] or "", "a2a_seq": r[4],
                    "scene_id": r[5] or "", "parent_issue_id": r[6] or "",
                    "is_subtask_mode": r[7] or 0, "scene_user_id": r[8] or 0,
                    "allow_scene_override": r[9] or 0,
                }
    except Exception as e:
        log.warning(f"issues: load issue_state failed: {e}")
    return out

def _repo_key_priority_order(repo_keys: list[str]) -> tuple:
    _when = " ".join(f"WHEN ? THEN {_i}" for _i in range(len(repo_keys)))
    return (f"CASE repo_key {_when} ELSE {len(repo_keys)} END, id ASC", list(repo_keys))


def _task_status_map(repo_keys: list[str], numbers: list[str] = None) -> dict:
    from src.kernel.session_manager import db, db_lock
    out = {}
    placeholders = ",".join("?" * len(repo_keys))
    _num_clause = ""
    _num_params: list = []
    if numbers is not None and not numbers:
        return out
    if numbers is not None:
        _num_clause = f" AND issue_number IN ({','.join('?' * len(numbers))})"
        _num_params = list(numbers)
    _order_sql, _order_params = _repo_key_priority_order(repo_keys)
    with runtime_read(_rt_db) as c:
        try:
            c.execute(f"SELECT issue_number, status FROM issue WHERE repo_key IN ({placeholders}){_num_clause} "
                      f"ORDER BY {_order_sql}",
                      list(repo_keys) + _num_params + _order_params)
            for r in c.fetchall():
                out.setdefault(str(r[0]), r[1] or "")
        except Exception as e:
            log.warning(f"issues: load tasks status failed: {e}")
    return out

def _review_point_from_row(status, references, raw_record) -> dict:
    """同源投影：status/references 取权威行，pass 快照补充轮次/head/evidence/时间/结果。"""
    _status = ((status or "") or "").strip()
    _in_place = _status == "pending_review"
    if not _in_place and _status != "processing":
        return {"status": "", "references": ""}
    _record = _decode_review_pass_record(raw_record)
    if not _in_place and not _record:
        return {"status": "", "references": ""}
    _out = {
        "status": "pending_review" if _in_place else "processing",
        "references": ((references or "") if _in_place else ""),
    }
    if _record:
        _out.update({
            "round": int(_record.get("round") or 0),
            "head": str(_record.get("head") or ""),
            "evidence": str(_record.get("evidence") or ""),
            "waiver": str(_record.get("waiver") or ""),
            "result": str(_record.get("result") or ""),
            "recorded_at": str(_record.get("at") or ""),
        })
    return _out


def _review_point_readonly(repo_keys: list[str], number: str, issue_id=None) -> dict:
    """Issue #4063：审核点只读投影（review_point.status / review_point.references）。

    权威源 = `issue.status`（与 detail.task_status、status get.status 同一行）：
    - 在位（status=pending_review）→ status="pending_review"，references 取在位快照；
    - 非在位 → status=""、references=""（不把已流转审核点的历史参考当在位态暴露）。
    仅读，不写、不触发状态迁移；下游技能据 status 即可幂等判断是否已在位。

    Issue #7074：review-pass 落库的 pass 快照（轮次/head/evidence/时间/结果）同在
    processing / pending_review 投影回读，status 取权威行（非在位恒为 processing，
    不采信快照里的历史状态）；其余状态与无记录行维持原有空投影形状。

    Issue #4024：调用方已知内部主键（issue.id）时传入 `issue_id`，改按该行读取，
    与 detail.task_status / pipeline.review_status 的单一事实源保持一致——多平台别名行下
    按 repo_key+number 聚合会取到顺序不定的行，导致同源投影契约破裂。
    """
    from src.kernel.session_manager import db_lock
    placeholders = ",".join("?" * len(repo_keys))
    try:
        with db_lock:
            c = _rt_db.cursor()
            if issue_id not in (None, "", 0):
                c.execute("SELECT status, review_refs, review_pass_record FROM issue WHERE id=?", (issue_id,))
            else:
                c.execute(
                    f"SELECT status, review_refs, review_pass_record FROM issue "
                    f"WHERE repo_key IN ({placeholders}) AND issue_number=?",
                    repo_keys + [number])
            row = c.fetchone()
    except Exception as e:
        log.warning(f"issues: load review_point failed: {e}")
        # 存量库尚未补 review_pass_record 列时降级到原两列投影，不把整条 detail 读空。
        try:
            with db_lock:
                c = _rt_db.cursor()
                if issue_id not in (None, "", 0):
                    c.execute("SELECT status, review_refs FROM issue WHERE id=?", (issue_id,))
                else:
                    c.execute(
                        f"SELECT status, review_refs FROM issue "
                        f"WHERE repo_key IN ({placeholders}) AND issue_number=?",
                        repo_keys + [number])
                _legacy = c.fetchone()
            row = (_legacy[0], _legacy[1], "") if _legacy else None
        except Exception as e2:
            log.warning(f"issues: load review_point legacy fallback failed: {e2}")
            return {"status": "", "references": ""}
    if not row:
        return {"status": "", "references": ""}
    return _review_point_from_row(row[0], row[1], row[2] if len(row) > 2 else "")


def _issue_stage_status_by_id(issue_id) -> tuple[str, str] | None:
    if not issue_id:
        return None
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT stage, status FROM issue WHERE id=?", (issue_id,))
            row = c.fetchone()
        return ((row[0] or "", row[1] or "") if row else None)
    except Exception as e:
        log.warning(f"issues: load issue stage/status by id={issue_id} failed: {e}")
        return None


def _issue_native_state(repo_key, number) -> str:
    try:
        from src.api.a2a_dispatch_idempotency import check_issue_closed
        _closed, _state, _ = check_issue_closed(repo_key, number)
        return _state or ""
    except Exception as _ce:
        log.debug(f"issue closed-state read failed: {_ce}")
        return ""


def _issue_internal_id_by_number(repo_keys: list[str], number) -> int | None:
    if not repo_keys or number in (None, ""):
        return None
    placeholders = ",".join("?" * len(repo_keys))
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"SELECT id FROM issue WHERE repo_key IN ({placeholders}) "
                f"AND issue_number=? ORDER BY id ASC LIMIT 1",
                (*repo_keys, str(number)))
            row = c.fetchone()
        return (row[0] if row else None)
    except Exception as e:
        log.warning(f"issues: resolve internal id for #{number} failed: {e}")
        return None

class IssueEventGroups(dict):

    read_failed: bool = False

    def __init__(self, *args, read_failed: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.read_failed = bool(read_failed)


def _group_read_failed(group_map) -> bool:
    if isinstance(group_map, IssueEventGroups):
        return bool(group_map.read_failed)
    return isinstance(group_map, dict) and "__read_error__" in group_map


def _group_events_by_issue(repo_keys: list[str], numbers: "list[str] | None" = None) -> "IssueEventGroups":
    def _select(c):
        from src.domains.runtime.event_store import _events_column_exists
        _fi_select = ("failure_info"
                      if _events_column_exists(c, "failure_info")
                      else "NULL AS failure_info")
        return (
            "seq, issue_id, event_type, agent_type, title, actor, summary, status, "
            "created_at, entity_type, runtime, skill, result, completed_at, repo_key, "
            f"exit_code, {_fi_select}, started_at")

    def _on_rows(c, rows):
        from src.domains.runtime.engine import cascade as _cascade
        return {
            "cascade_map": _cascade.fetch_display_meta(
                c, [r[0] for r in rows], {r[0]: (r[12] or "") for r in rows}) if rows else {},
        }

    fetched = _fetch_event_rows(repo_keys, numbers, _select, "events aggregate read failed",
                                on_rows=_on_rows)
    if fetched is None:
        return IssueEventGroups()
    rows, _read_failed, ctx = fetched
    _cascade_map = ctx.get("cascade_map") or {}
    from src.domains.runtime.agents.failure_info import failure_info_for_status
    from src.domains.runtime.engine.finish_reason import terminal_fields

    def _mapper(r):
        if len(r) > 9 and r[9] == "pull_request":
            return None
        iid = r[1]
        item = {
            "seq": r[0], "event_type": r[2], "agent_type": r[3] or "",
            "title": r[4] or r[2], "actor": r[5] or "",
            "summary": r[6] or r[4] or r[2],
            "status": r[7], "created_at": normalize_event_time(r[8]),
            "runtime": r[10] if len(r) > 10 else "",
            "skill": r[11] if len(r) > 11 else "",
            "completed_at": normalize_event_time(r[13]) if len(r) > 13 and r[13] else "",
            "started_at": normalize_event_time(r[17]) if len(r) > 17 and r[17] else "",
            "result": (r[12] or "") if len(r) > 12 else "",
        }
        _exit_code = r[15] if len(r) > 15 else None
        _raw_fi = r[16] if len(r) > 16 else None
        _fi = {}
        if _raw_fi:
            try:
                _fi = failure_info_for_status(item.get("status"), _raw_fi)
            except Exception:
                _fi = {}
        item["exit_code"] = _exit_code
        item["failure_info"] = _fi
        item.update(terminal_fields(
            status=item.get("status"), exit_code=_exit_code,
            result=(r[12] or "") if len(r) > 12 else "",
            failure_info=_fi))
        _cm = _cascade_map.get(r[0]) or {}
        item["cascade"] = _cm
        item["result_kind"] = _cm.get("result_kind", "agent")
        item["is_agent_conclusion"] = _cm.get("is_agent_conclusion", True)
        return (
            r[9] if len(r) > 9 else "",
            r[14] if len(r) > 14 else "",
            iid,
            item,
        )

    out = _group_event_rows(rows, repo_keys, _mapper)
    out.read_failed = _read_failed
    return out


def _list_events_by_issue(repo_keys: list[str], numbers=None) -> "IssueEventGroups":
    def _select(_c):
        return "seq, issue_id, event_type, title, status, created_at, entity_type, repo_key"

    fetched = _fetch_event_rows(repo_keys, numbers, _select, "list events aggregate read failed")
    if fetched is None:
        return IssueEventGroups()
    rows, _read_failed, _ctx = fetched

    def _mapper(r):
        if len(r) > 6 and r[6] == "pull_request":
            return None
        return (
            r[6] if len(r) > 6 else "",
            r[7] if len(r) > 7 else "",
            r[1],
            {
                "seq": r[0],
                "event_type": r[2],
                "title": r[3] or r[2],
                "status": r[4],
                "created_at": normalize_event_time(r[5]),
            },
        )

    out = _group_event_rows(rows, repo_keys, _mapper)
    out.read_failed = _read_failed
    return out


def _attach_event_task_status(group_map) -> None:
    seqs = []
    for evs in group_map.values():
        if isinstance(evs, list):
            seqs.extend(ev.get("seq") for ev in evs if isinstance(ev, dict))
    seqs = [s for s in seqs if s is not None]
    if not seqs:
        return
    from src.domains.runtime.event_status import latest_task_status_map, compose_status_fields
    task_map: dict = {}
    try:
        with runtime_read(_rt_db) as c:
            task_map = latest_task_status_map(c, seqs)
    except Exception as _task_err:
        try:
            log.warning(f"events detail task status read failed: {_task_err}")
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
    for evs in group_map.values():
        if not isinstance(evs, list):
            continue
        for ev in evs:
            if isinstance(ev, dict):
                ev.update(compose_status_fields(
                    ev.get("status"), task_map.get(ev.get("seq")),
                    event_created_at=ev.get("created_at") or "",
                    event_started_at=ev.get("started_at") or "",
                    event_completed_at=ev.get("completed_at") or ""))


def _issue_title_map(repo_keys: list[str], numbers: list[str] | None = None) -> dict:
    g = _group_events_by_issue(repo_keys, numbers)
    if _group_read_failed(g):
        log.warning(f"issue title map: events aggregate read failed (repo_keys={repo_keys})")
        return {}
    out = {}
    for _k, evs in g.items():
        n = _k.split(":", 1)[-1]
        if n in out:
            continue
        for ev in evs:
            if ev.get("title"):
                out[n] = ev["title"]
                break
    return out

def _attach_person_nicknames(out: dict) -> None:
    from src.domains.runtime.issues_center import _nicknames_by_usernames
    creator = out.get("creator") or ""
    assignee = out.get("assignee") or ""
    nick_map = _nicknames_by_usernames([creator, assignee])
    out["creator_nickname"] = nick_map.get(creator.strip().lower(), "")
    out["assignee_nickname"] = nick_map.get(assignee.strip().lower(), "")


def _assemble_issue(repo_keys: list[str], number: str, stage_map: dict, status_map: dict,
                    group_map: dict, title_map: dict) -> dict:
    if isinstance(repo_keys, str):
        repo_keys = [repo_keys] if repo_keys else []
    repo_keys = list(repo_keys or [])
    stage = stage_map.get(number) or {}
    events = _issue_group_events(group_map, repo_keys, number)
    latest = events[-1] if events else None
    _task_status = status_map.get(number, "")
    _internal_id = stage.get("internal_id")
    if _internal_id:
        _by_id = _read_issue_status_by_id(_internal_id)
        if _by_id is not None:
            _task_status = _by_id
    _native_num = native_issue_number(number)
    return {
        "number": _native_num,
        "repo_key": str((repo_keys[0] if repo_keys else "") or ""),
        "org_id": str(stage.get("org_id") or ""),
        "issue_id": stage.get("internal_id"),
        "id": stage.get("internal_id"),
        "issue_number": _native_num,
        "title": (stage.get("title") or title_map.get(number)
                  or stage.get("issue_id") or f"Issue #{number}"),
        "body": stage.get("task_description") or "",
        "task_description": stage.get("task_description") or "",
        "stage": stage.get("stage") or "vod",
        "task_status": _task_status,
        "status": _task_status,
        "owner_agent": stage.get("owner_agent") or "vod",
        "scene_id": stage.get("scene_id", ""),
        "assignee": stage.get("assignee", ""),
        "creator": stage.get("created_by", ""),
        "is_subtask_mode": stage.get("is_subtask_mode") or 0,
        "parent_issue_id": stage.get("parent_issue_id", ""),
        "events_count": len(events),
        "latest_event": latest,
    }

# 需求中心列表按状态分组并发取数（看板模式 6 个请求/次刷新），每个请求都会调
# _issue_attachments_batch；而它每次都要向 OBS 做前缀枚举（含 cursor 分页循环），
# 实测约 500ms 且是纯网络 IO。6 并发各自枚举一次 = 3.2s，叠加 db_lock 串行后
# 直接把首屏推过前端 8s 看门狗阈值，表现就是「需求中心一直加载中 → 加载失败」。
# temporary_url 有效期 7 天，缓存 15 秒既不会让新附件不可见，又能把并发打回 1 次。
# 锁内 double-check：避免 6 个线程同时 miss 后各自去枚举（缓存击穿）。
# （此缓存层曾在 clarify to_thread 提交中被误删，QA G1 判 BLOCKED；此处恢复。）
_ATTACH_CACHE: dict[tuple, tuple[float, dict]] = {}
_ATTACH_LOCK = __import__("threading").Lock()
_ATTACH_TTL = 30.0
_ATTACH_LIST_CONCURRENCY = 8
_ra_raw = os.environ.get("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY")
if _ra_raw and str(_ra_raw).strip():
    try:
        _ra_val = int(float(_ra_raw))
    except (TypeError, ValueError, OverflowError):
        log.warning(f"GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY={_ra_raw!r} 不是数值，回退默认 8")
    else:
        if _ra_val < 1:
            log.warning(f"GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY={_ra_raw!r} < 1，收敛到 1")
            _ra_val = 1
        _ATTACH_LIST_CONCURRENCY = _ra_val


def _issue_attachment_targets(repo_keys: list[str]) -> list[tuple[str, str]]:
    from src.kernel.repo_key import split_owner_repo
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for rk in repo_keys or []:
        try:
            owner, rname = split_owner_repo(rk)
        except Exception as e:
            log.warning(f"issues: attachments skip bad repo_key={rk}: {e}")
            continue
        if not owner or not rname or (owner, rname) in seen:
            continue
        seen.add((owner, rname))
        out.append((owner, rname))
    return out


_ATTACH_INFLIGHT: dict[tuple, dict] = {}


def _normalized_attachment_numbers(numbers) -> "tuple[str, ...] | None":
    """Normalize an optional issue-number page filter for attachment batch reads."""
    if numbers is None:
        return None
    return tuple(sorted({str(n).strip() for n in numbers if str(n or "").strip()}))


def _issue_attachments_batch(repo_keys: list[str], numbers=None) -> dict[str, list[dict]]:
    import copy as _copy
    import time as _time
    _nums = _normalized_attachment_numbers(numbers)
    _ck = (tuple(sorted(repo_keys or [])), _nums)
    if _nums is not None and not _nums:
        return {}
    _now = _time.time()
    _hit = _ATTACH_CACHE.get(_ck)
    if _hit and (_now - _hit[0]) < _ATTACH_TTL:
        return _copy.deepcopy(_hit[1])
    flight = None
    leader = False
    with _ATTACH_LOCK:
        _hit = _ATTACH_CACHE.get(_ck)
        _now = _time.time()
        if _hit and (_now - _hit[0]) < _ATTACH_TTL:
            return _copy.deepcopy(_hit[1])
        flight = _ATTACH_INFLIGHT.get(_ck)
        if flight is None:
            flight = {"event": _th_cache.Event(), "result": None, "error": None}
            _ATTACH_INFLIGHT[_ck] = flight
            leader = True
    if not leader:
        flight["event"].wait(timeout=_ATTACH_FLIGHT_WAIT_SECONDS)
        if flight.get("error") is not None:
            raise flight["error"]
        if flight.get("result") is None:
            log.warning(
                f"issues: attachment batch single-flight timed out after "
                f"{_ATTACH_FLIGHT_WAIT_SECONDS}s; serving uncached")
            return _issue_attachments_batch_uncached(repo_keys, numbers=_nums)[0]
        return _copy.deepcopy(flight["result"])
    try:
        _fresh, _degraded = _issue_attachments_batch_uncached(repo_keys, numbers=_nums)
        if not _degraded:
            with _ATTACH_LOCK:
                _ATTACH_CACHE[_ck] = (_now, _copy.deepcopy(_fresh))
                if len(_ATTACH_CACHE) > 32:
                    for _k in list(_ATTACH_CACHE)[:-32]:
                        _ATTACH_CACHE.pop(_k, None)
        flight["result"] = _fresh
        return _fresh
    except Exception as exc:
        flight["error"] = exc
        raise
    finally:
        with _ATTACH_LOCK:
            _ATTACH_INFLIGHT.pop(_ck, None)
        flight["event"].set()


def _issue_attachments_batch_uncached(repo_keys: list[str], numbers=None) -> tuple[dict[str, list[dict]], bool]:
    """Issue #648 性能修复：按仓库前缀一次 ListObjects 拉全量附件清单，内存按 issue 编号分组。

    原实现（_issue_attachments）逐卡调一次 OBS list（~16-110ms），几百卡串行 = 十几秒，
    是需求中心列表接口慢的根因（#648 引入）。OBS/本地两种后端均走 storage 一次前缀枚举。
    返回 {issue_number_str: [ {filename,url,size,is_image}, ... ]}，无附件的编号不在 map 中。
    分页 cursor 循环拉全量（OBS 单次 max_keys=1000）。

    Issue #7033：候选 repo_key 先经 `_issue_attachment_targets` 归并为唯一存储前缀，
    多平台别名不再重复枚举同一批对象；附件判据走 `_attach_filename`，与清单接口同口径。
    Issue #7789：`numbers` 非 None 时按当前页各 issue 编号构造各自
    `{prefix}/{number}/` 前缀并发枚举（有限并发，受 GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY 控制），
    分页列表不再扫全仓附件前缀。
    """
    _nums = _normalized_attachment_numbers(numbers)
    if _nums is not None and not _nums:
        return {}, False
    result: dict[str, list[dict]] = {}
    _degraded = False
    for owner, rname in _issue_attachment_targets(repo_keys):
        try:
            import os as _os

            from src.domains.runtime.issues_center import _ATTACH_IMAGE_EXTS, _attach_filename
            from src.domains.runtime.storage import get_storage
            storage = get_storage()
            if storage:
                from src.domains.runtime.issues_center import _attach_obs_key, _attach_url
                prefix_key = _attach_obs_key(owner, rname, "", "").rstrip("/")
                _prefix = prefix_key.rsplit("issue_attachments/", 1)[-1]
                _prefix = f"issue_attachments/{_prefix}".rstrip("/") + "/"
                if _nums is not None:
                    import concurrent.futures as _cf
                    _num_prefixes = [(n, f"{_prefix}{n}/") for n in _nums]
                    with _cf.ThreadPoolExecutor(
                            max_workers=max(1, min(_ATTACH_LIST_CONCURRENCY, len(_num_prefixes)))) as _pool:
                        _futs = {_pool.submit(_list_attach_prefix, storage, p): n
                                 for n, p in _num_prefixes}
                        for _fut in _cf.as_completed(_futs):
                            _num = _futs[_fut]
                            try:
                                _items = _fut.result()
                            except Exception as _fe:
                                log.warning(f"issues: attachment enumerate failed issue #{_num} prefix={_prefix}: {_fe}")
                                _degraded = True
                                continue
                            for item in _items:
                                fname = (item.get("key") or "").rsplit("/", 1)[-1]
                                if not _attach_filename(fname):
                                    continue
                                ext = _os.path.splitext(fname)[1].lower()
                                result.setdefault(_num, []).append({
                                    "filename": fname,
                                    "url": _attach_url(owner, rname, _num, fname, storage=storage),
                                    "size": item.get("size", 0),
                                    "is_image": ext in _ATTACH_IMAGE_EXTS,
                                })
                else:
                    _items = _list_attach_prefix(storage, _prefix)
                    for item in _items:
                        rel = (item.get("key") or "")
                        if rel.startswith(_prefix):
                            rel = rel[len(_prefix):]
                        if not _attach_filename(rel):
                            continue
                        parts = rel.split("/", 1)
                        if len(parts) != 2 or not parts[0]:
                            continue
                        num, fname = parts
                        ext = _os.path.splitext(fname)[1].lower()
                        result.setdefault(num, []).append({
                            "filename": fname,
                            "url": _attach_url(owner, rname, num, fname, storage=storage),
                            "size": item.get("size", 0),
                            "is_image": ext in _ATTACH_IMAGE_EXTS,
                        })
            else:
                from src.domains.runtime.issues_center import _attach_base_dir, _attach_url
                base = _attach_base_dir(owner, rname, "")
                if _os.path.isdir(base):
                    _entries = (_os.listdir(base) if _nums is None
                                else [n for n in _nums if _os.path.isdir(_os.path.join(base, n))])
                    for num in _entries:
                        d = _os.path.join(base, num)
                        if not _os.path.isdir(d):
                            continue
                        for fname in sorted(_os.listdir(d)):
                            fpath = _os.path.join(d, fname)
                            if not _os.path.isfile(fpath):
                                continue
                            ext = _os.path.splitext(fname)[1].lower()
                            result.setdefault(str(num), []).append({
                                "filename": fname,
                                "url": _attach_url(owner, rname, num, fname, storage=None),
                                "size": _os.path.getsize(fpath),
                                "is_image": ext in _ATTACH_IMAGE_EXTS,
                            })
        except Exception as e:
            log.warning(f"issues: attachments batch failed repo={owner}/{rname}: {e}")
            _degraded = True
            continue
    return result, _degraded

def _issue_attachments(repo_keys: list[str], issue_number) -> list[dict]:
    if issue_number is None or str(issue_number).strip() == "":
        return []
    from src.domains.runtime.issues_center import _attach_list
    for owner, rname in _issue_attachment_targets(repo_keys):
        try:
            atts = _attach_list(owner, rname, str(issue_number))
        except Exception as e:
            log.warning(f"issues: list attachments failed repo={owner}/{rname} #{issue_number}: {e}")
            continue
        if atts:
            return atts
    return []

def _issue_attachments_count(repo_keys: list[str], issue_number) -> int:
    if issue_number is None or str(issue_number).strip() == "":
        return 0
    from src.domains.runtime.issues_center import _attach_count
    for owner, rname in _issue_attachment_targets(repo_keys):
        try:
            n = _attach_count(owner, rname, str(issue_number))
        except Exception as e:
            log.warning(f"issues: count attachments failed repo={owner}/{rname} #{issue_number}: {e}")
            continue
        if n:
            return n
    return 0

def _pipeline_from_archive(repo_keys: list[str], number: str) -> dict | None:
    from src.api.event_archive import load_event_json
    from src.domains.runtime.engine.finish_reason import terminal_fields
    from src.domains.runtime.agents.failure_info import (
        failure_info_for_status, parse_failure_info)
    for rk in repo_keys:
        try:
            arch = load_event_json(rk, number)
            if not arch:
                continue
            segments = []
            for seg in arch.get("pipeline", []):
                op = seg.get("output", {}) or {}
                _fi = seg.get("failure_info")
                if _fi is None:
                    _fi = op.get("failure_info")
                if isinstance(_fi, (str, dict)):
                    _fi = failure_info_for_status(
                        seg.get("status", ""), _fi)
                _exit_code = seg.get("exit_code")
                if _exit_code is None:
                    _exit_code = op.get("exit_code")
                _terms = terminal_fields(
                    status=seg.get("status", ""),
                    exit_code=_exit_code,
                    result=op.get("conclusion", ""),
                    failure_info=_fi,
                )
                segments.append({
                    "seq": seg.get("seq"),
                    "agent": seg.get("agent", ""),
                    "event_type": seg.get("event_type", ""),
                    "status": seg.get("status", ""),
                    "runtime": seg.get("runtime", ""),
                    "skill": seg.get("skill", ""),
                    **_terms,
                    "output": {
                        "conclusion": op.get("conclusion", ""),
                        "next_step": op.get("next_step", ""),
                        "actions": op.get("actions", []),
                        "artifacts": op.get("artifacts", []),
                        "issue_summary": op.get("issue_summary", ""),
                        **_terms,
                    },
                    "seq_source": "archive",
                })
            return {
                "issue": arch.get("issue", {}),
                "summary": arch.get("summary", ""),
                "status": arch.get("status", ""),
                "segments": segments,
            }
        except Exception as e:
            log.warning(f"issues: load pipeline archive failed repo={rk} #{number}: {e}")
    return None

def _pipeline_from_events(repo_key: str, number: str, events: list[dict]) -> dict:
    segments = []
    from src.domains.runtime.engine.finish_reason import terminal_fields
    for ev in events:
        seg = {
            "seq": ev["seq"], "agent": ev.get("agent_type", ""),
            "event_type": ev.get("event_type", ""),
            "status": ev.get("status", ""),
            "created_at": ev.get("created_at", ""),
            "completed_at": ev.get("completed_at", ""),
            "runtime": ev.get("runtime", ""), "skill": ev.get("skill", ""),
            "output": {
                "conclusion": ev.get("summary", ""),
                "next_step": "",
                "actions": [], "artifacts": [],
                "issue_summary": ev.get("summary", ""),
            },
            "logs": ev.get("logs", []),
        }
        _out = ev.get("output")
        if isinstance(_out, dict):
            seg["output"] = {
                "conclusion": _out.get("conclusion", ev.get("summary", "")),
                "next_step": _out.get("next_step", ""),
                "actions": _out.get("actions", []),
                "artifacts": _out.get("artifacts", []),
                "issue_summary": _out.get("issue_summary", ev.get("summary", "")),
            }
        from src.domains.runtime.agents.failure_info import failure_info_for_status
        _fi_read = failure_info_for_status(ev.get("status"), ev.get("failure_info") or {}) or {}
        if not isinstance(_fi_read, dict):
            _fi_read = {}
        _terms = {
            "finish_reason": ev.get("finish_reason") or "",
            "terminal": bool(ev.get("terminal")),
            "stalled": bool(ev.get("stalled")),
        }
        if not _terms["finish_reason"]:
            _terms = terminal_fields(
                status=ev.get("status"),
                result=(ev.get("result") or ev.get("summary")),
                failure_info=_fi_read,
                stalled=ev.get("stalled"))
        seg.update(_terms)
        seg["output"].update(_terms)
        _fi = _fi_read
        if _fi:
            seg["output"]["failure_info"] = _fi
        if not seg.get("logs") and _fi.get("message"):
            _err_label = _fi.get("error_code") or _fi.get("error_type") or "failed"
            seg["logs"] = [f"[{_err_label}] {_fi.get('message')}"]
        if str(ev.get("status") or "").lower() in ("failed", "timeout", "cancelled"):
            from src.domains.runtime.pipeline_status import build_result_ref as _build_result_ref
            _rr = _build_result_ref(
                ev.get("status"), ev.get("result") or _fi.get("message") or "",
                exit_code=ev.get("exit_code"))
            if _rr.get("status") != "unavailable":
                seg["output"]["result_ref"] = _rr
        _cm = ev.get("cascade") or {}
        if _cm.get("system_cascade"):
            seg["cascade"] = _cm
            seg["result_kind"] = _cm.get("result_kind", "")
            seg["is_agent_conclusion"] = _cm.get("is_agent_conclusion", False)
            if not _cm.get("is_agent_conclusion"):
                _label = _cm.get("cascade_label") or "系统补偿，原始回报丢失"
                seg["output"]["conclusion"] = _label
                seg["output"]["issue_summary"] = _label
        else:
            seg["is_agent_conclusion"] = True
        seg["seq_source"] = "live"
        segments.append(seg)
    from src.domains.runtime.vcs.api_client import _native_issue_number
    return {"issue": {"number": _native_issue_number(number)},
            "summary": (segments[-1]["output"]["issue_summary"] if segments else ""),
            "status": (segments[-1]["status"] or "unknown") if segments else "unknown",
            "segments": segments}


# ：detail 与 pipeline 共用同一套「读数域 + 读数时点」组装口径。
# 可选显式域：auto（默认，两域并存时跨域合并）/ live / archive / merged。


def _issue_view_options(summary, fields):
    from src.domains.runtime.pipeline_status import (
        IssueViewFieldError, parse_issue_view_fields,
    )
    try:
        field_selector = parse_issue_view_fields(fields)
    except IssueViewFieldError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_FIELDS",
            "message": str(exc),
            "invalid_fields": exc.invalid,
            "allowed_fields": exc.allowed,
        })
    return bool(summary), field_selector


def _apply_issue_view(out, summary, field_selector):
    if not summary and field_selector is None:
        return out
    from src.domains.runtime.pipeline_status import project_issue_view
    return project_issue_view(out, summary=summary, fields=field_selector)


def _readout_seq_of(seg) -> int | None:
    try:
        return int(seg.get("seq"))
    except (TypeError, ValueError, AttributeError):
        return None


def _merge_seq_key(seg) -> object:
    seq = seg.get("seq")
    normalized = _readout_seq_of(seg)
    return normalized if normalized is not None else seq


def _merge_live_authoritative_segments(archive_segments: list, live_segments: list) -> list:
    """Issue #6027：跨域合并时以 live（events 表）为权威，同一 seq 只出一段。

    背景：event.json 档案是写入时点快照，同一条事件的 archive 段可能停留在
    `running`（快照早于终态落库）；而其 seq 在 events 表已推进到 `completed`/
    `failed`。若 `archive + live` 直接拼接，同一 seq 会出现两条段：archive 的
    `running` 与 live 的终态并存 —— 调用方（A2A 防重复判定）读到 `running`
    会误判「仍在进行」。这里以非空 live 状态覆盖同 seq 的 archive 段（状态与字段
    整体以 events 表为准）；live status 为空时不覆盖，保留 archive 段状态。
    archive 独有 seq 保持 `seq_source=archive`。

    顺序：archive 段位次在前（被 live 替换者原地替换），其余 live 段按原顺序追加；
    同一 seq 至多一条。
    """
    live_by_seq = {}
    for seg in live_segments or []:
        if isinstance(seg, dict) and seg.get("seq") is not None:
            live_by_seq[_merge_seq_key(seg)] = seg
    merged: list = []
    seen: set = set()
    for seg in archive_segments or []:
        if not isinstance(seg, dict):
            continue
        seq = _merge_seq_key(seg)
        if seq is not None and seq in live_by_seq:
            # 空 live status 不覆盖归档状态：live 段整体替换会把 archive 的 running
            # 抹成空串，违背「非空 events.status 才具状态权威」的口径。
            live_seg = live_by_seq[seq]
            if str(live_seg.get("status", "") or "").strip():
                merged.append(live_seg)
            else:
                merged.append(seg)
            seen.add(seq)
        elif seq is not None and seq in seen:
            continue
        else:
            merged.append(seg)
            if seq is not None:
                seen.add(seq)
    for seg in live_segments or []:
        if not isinstance(seg, dict):
            continue
        seq = _merge_seq_key(seg)
        if seq is not None and seq in seen:
            continue
        merged.append(seg)
        if seq is not None:
            seen.add(seq)
    return merged


def _readout_latest_seq(segments) -> int | None:
    seqs = [s for s in (_readout_seq_of(seg) for seg in (segments or [])) if s is not None]
    return max(seqs) if seqs else None


def _apply_segment_status_authority(segments: list, live_segments: list,
                                    as_of: str) -> list:
    """Issue #7616：段状态以同 seq 的非空 events.status 为权威，并标注来源/读数时点。

    状态权威按 seq 与 events 表对齐，与所选 `seq_domain` 无关：显式返回 archive
    段时，同 seq 命中的非空 live 状态仍生效（`seq_source` 保留段所属域，
    `status_source` 标明状态来源）。live 事件 status 为空时不覆盖归档段状态，
    该段 `status_source` 为 `archive`；live 段恒记 `events.status`。
    """
    from src.domains.runtime.engine.finish_reason import terminal_fields
    live_status_by_seq = {}
    for seg in live_segments or []:
        if not isinstance(seg, dict):
            continue
        key = _merge_seq_key(seg)
        if key is not None:
            live_status_by_seq[key] = seg.get("status", "")
    out = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            out.append(seg)
            continue
        item = dict(seg)
        key = _merge_seq_key(item)
        live_status = live_status_by_seq.get(key) if key is not None else None
        if live_status and item.get("status") != live_status:
            # 覆盖状态时同步由状态派生的终态字段，避免 status=completed 而 terminal=false。
            _output = item.get("output")
            _output = dict(_output) if isinstance(_output, dict) else _output
            _result = _output.get("conclusion", "") if isinstance(_output, dict) else ""
            _fi = _output.get("failure_info") if isinstance(_output, dict) else None
            _terms = terminal_fields(
                status=live_status,
                exit_code=item.get("exit_code"),
                result=_result or "",
                failure_info=_fi)
            item.update(_terms)
            if isinstance(_output, dict):
                _output.update(_terms)
                item["output"] = _output
        if item.get("seq_source") == "live" or live_status:
            if live_status:
                item["status"] = live_status
            item["status_source"] = "events.status"
        else:
            item["status_source"] = "archive"
        item["as_of"] = as_of
        out.append(item)
    return out


def _pipeline_readout(repo_keys: list[str], number: str, events: list[dict] | None,
                      seq_domain: str = "auto") -> dict:
    from datetime import datetime, timezone
    from src.domains.runtime.vcs.api_client import _native_issue_number
    from src.domains.runtime.pipeline_status import attach_seq_domain_mismatch

    repo_keys = list(repo_keys or [])
    domain = str(seq_domain or "auto").strip().lower()
    if domain not in _SEQ_DOMAIN_CHOICES:
        domain = "auto"

    live = _pipeline_from_events(repo_keys[0], number, events) if events and repo_keys else None
    archive = _pipeline_from_archive(repo_keys, number) if repo_keys else None
    live_segments = list((live or {}).get("segments") or [])
    archive_segments = list((archive or {}).get("segments") or [])

    if domain == "live":
        seq_source, seq_sources = "live", (["live"] if live_segments else [])
        segments, base = list(live_segments), live
    elif domain == "archive":
        seq_source, seq_sources = "archive", (["archive"] if archive_segments else [])
        segments, base = list(archive_segments), archive
    elif domain == "merged" or (live_segments and archive_segments):
        seq_source = "merged" if (live_segments and archive_segments) else (
            "archive" if archive_segments else "live")
        seq_sources = [d for d, segs in (("archive", archive_segments),
                                         ("live", live_segments)) if segs]
        segments = _merge_live_authoritative_segments(archive_segments, live_segments)
        base = live or archive
    elif live_segments:
        seq_source, seq_sources, segments, base = "live", ["live"], list(live_segments), live
    elif archive_segments:
        seq_source, seq_sources, segments, base = "archive", ["archive"], list(archive_segments), archive
    else:
        seq_source, seq_sources, segments, base = "live", [], [], (live or archive)

    base = base if isinstance(base, dict) else {}
    as_of = datetime.now(timezone.utc).isoformat(timespec="seconds")
    segments = _apply_segment_status_authority(segments, live_segments, as_of)
    live_latest = _readout_latest_seq(live_segments)
    archive_latest = _readout_latest_seq(archive_segments)
    if seq_source == "archive":
        latest = archive_latest
    elif seq_source == "live":
        latest = live_latest
    elif seq_source == "merged":
        latest = live_latest if live_latest is not None else archive_latest
    else:
        latest = _readout_latest_seq(segments)
    out = {
        "issue": base.get("issue") or {"number": _native_issue_number(number)},
        "summary": base.get("summary", ""),
        "status": base.get("status", "unknown") or "unknown",
        "segments": segments,
        "seq_source": seq_source,
        "seq_sources": seq_sources,
        "as_of": as_of,
        "latest_seq": latest,
        "live_latest_seq": live_latest,
        "archive_latest_seq": archive_latest,
    }
    attach_seq_domain_mismatch(out, events[-1] if events else None)
    return out


def _attach_detail_readout(out: dict, pipeline: dict, latest_event: dict | None) -> dict:
    if not isinstance(out, dict):
        return out
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    latest_event = latest_event if isinstance(latest_event, dict) else None
    if latest_event is not None:
        latest_seq = latest_event.get("seq")
        out["seq_source"] = str(latest_event.get("seq_source") or "live")
        out["latest_seq"] = (
            latest_seq if latest_seq is not None else pipeline.get("latest_seq"))
    else:
        out["seq_source"] = pipeline.get("seq_source") or "live"
        out["latest_seq"] = pipeline.get("latest_seq")
    out["seq_sources"] = list(pipeline.get("seq_sources") or [])
    out["as_of"] = pipeline.get("as_of")
    out["seq_domain_mismatch"] = bool(pipeline.get("seq_domain_mismatch"))
    out["seq_domain_mismatch_reasons"] = list(
        pipeline.get("seq_domain_mismatch_reasons") or [])
    return out

@router.post("/{issue_id}/start", operation_id="issues_start", summary="Open issue session", description="Opens the Issue conversation entry: validates ownership and returns the current status without flipping it. User-only (front-end navigation preflight).")
@audited
def start_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT user_id, status FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        if str(row[0]) != str(user["id"]):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作该需求"})
        return {"status": row[1]}


def _issue_status_payload(*, issue_pk, status_text, repo_key, issue_number,
                          title, completed_reason="", completed_at="", stage="",
                          review_point=None, review_status="",
                          task_status=None, task_issue_id="", status_source="",
                          status_updated_at="", status_conflict=False,
                          source="", fallback_reason="",
                          as_of="", inflight_event=None, last_failed_event=None,
                          current_event=None, current_event_seq=None) -> dict:
    """`issues status get` 唯一出口形状（Issue #7048）：主出口与缺台账回退共用一份构造。

    规范键只能由显式形参写入，不接受 `**extra`——调用方散布的额外键曾能覆盖
    ``status``/``title``/``repo_key`` 等字段，破坏唯一出参形状。回退分支独有字段
    （``source``/``fallback_reason``/``task_status``/``task_issue_id`` 等）同样走
    显式形参，主出口取默认值。
    """
    return {
        "id": issue_pk, "status": status_text, "repo_key": repo_key,
        "issue_number": issue_number, "title": title,
        "completed_reason": completed_reason, "completed_at": completed_at,
        "stage": stage,
        "review_point": review_point or {"status": "", "references": ""},
        "review_status": review_status,
        "source": source, "fallback_reason": fallback_reason,
        "task_status": task_status, "task_issue_id": task_issue_id,
        "status_source": status_source,
        "status_updated_at": status_updated_at, "status_conflict": status_conflict,
        "as_of": as_of, "inflight_event": inflight_event,
        "last_failed_event": last_failed_event,
        "current_event": current_event, "current_event_seq": current_event_seq,
    }


def _fallback_pr_task(repo_key: str, pr_number: int, ref: str = ""):
    from src.domains.runtime.event_status import latest_issue_task_status
    from src.kernel.session_manager import db_lock
    _pr_num = int(pr_number)
    issue_ref = str(ref or "").strip().lstrip("#") or f"pr_{_pr_num}"
    if not repo_key:
        return None, None
    with db_lock:
        return repo_key, latest_issue_task_status(_rt_db.cursor(), repo_key, issue_ref)


@router.get("/{issue_id}/status", operation_id="issues_status_get", summary="Query issue status (polling)", description="Returns the Issue status with context for CLI 'grape issues wait' polling. Authoritative status is `issue.status` (same row as `issues detail.task_status`); `review_point.status`/`review_point.references` are read-only projections of that row (Issue #4063). Issue #4024: also exposes the write-read unified review-point state via `review_status`, derived from the SAME single source (`issue.status` + `issue.stage`) as `issues pending-review` / `issues detail.pipeline.review_status`, so a pending-review set is immediately observable here (`review_status=pending_review`, never stuck at in_progress). CLI availability note (Issue #4026): the `grape issues status get --issue_id` subcommand exists in CLI >= 0.3.4; CLI 0.3.2 does not provide this subcommand. Issue #5246: accepts either the numeric internal card id or a PR subscription pseudo id `#pr_<pr_num>_<scene_id>`.")
def get_issue_status(issue_id: str,
                     user: dict = Depends(get_current_user_or_api_key),
                     include_consistency: bool = Query(
                         False,
                         description=("Issue #5990: include a read-only platform/VCS "
                                      "state consistency check (platform status/stage "
                                      "vs VCS issue state; no write side effects)."))):
    """返回 Issue 当前状态（含 repo/issue 上下文），供 CLI `grape issues wait` 轮询至终态。

    Issue #4024：`status` 保持任务态枚举（active/processing/…/pending_review），
    另增审核点态字段 `review_status` —— 与 `issues pending-review` 置位落库、
    `issues detail.pipeline.review_status` 聚合读回共用 `derive_review_status`
    同一判定（事实源 = 同一行 `issue.status` + `issue.stage`），保证置位响应与
    立即读回同口径、双 runtime 对账读数一致。

    Issue #5990：`include_consistency=true` 时附带只读 `state_consistency`
    （平台 status/stage 与 VCS state 对照 + drift/recoverable/guidance），
    供 a2a handoff 前预检与状态漂移排障；不产生任何写副作用。

    Issue #5246：`issue_id` 既接受数字内部主键，也接受 PR 订阅伪 id
    （`#pr_<pr_num>_<scene_id>`）——按会话仓库作用域下的载体卡片行读回。
    """
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    if str(user.get("auth_type") or "") == "api_key":
        from src.domains.runtime.issues_center import _get_task_issue_info as _task_info
        _info = _task_info(int(issue_id)) if str(issue_id).isdigit() else None
        if not _info:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "API Key 无权读取该需求"})
        guard_repo_read(user, "repo.issue.read", _info[0])
    _pr_info = _parse_pr_pseudo_issue_id(issue_id)
    if _pr_info is None and not str(issue_id or "").strip().isdigit():
        raise _invalid_issue_id()

    def _read_status_row(select_cols):
        with db_lock:
            c = _rt_db.cursor()
            if _pr_info is not None:
                _repo = str(user.get("repo_key") or "")
                if _repo:
                    c.execute(
                        f"SELECT {select_cols} FROM issue WHERE repo_key=? AND issue_number=? "
                        "ORDER BY id ASC LIMIT 1",
                        (_repo, _pr_info["issue_number"]))
                else:
                    c.execute(
                        f"SELECT {select_cols} FROM issue WHERE issue_number=? "
                        "ORDER BY id ASC LIMIT 1",
                        (_pr_info["issue_number"],))
            else:
                c.execute(
                    f"SELECT {select_cols} FROM issue WHERE id=?",
                    (int(issue_id),),
                )
            return c.fetchone()

    # Issue #7074：存量库尚未补 review_pass_record 列时降级到原列投影（同
    # _review_point_readonly），把整条 status 轮询读空比 detail 面更窄。
    _cols = ("id, status, repo_key, issue_number, title, completed_reason, completed_at, "
             "review_refs, stage")
    try:
        row = _read_status_row(_cols + ", review_pass_record")
    except Exception as e:
        log.warning(f"issues: load status with review_pass_record failed: {e}")
        try:
            row = _read_status_row(_cols)
        except Exception as e2:
            log.warning(f"issues: load status legacy fallback failed: {e2}")
            raise e
        if row is not None:
            row = tuple(row) + ("",)
    if not row:
        if _pr_info is not None:
            _fb_repo, _fb_task = _fallback_pr_task(
                str(user.get("repo_key") or ""), _pr_info["pr_number"],
                _pr_info["issue_number"])
            if _fb_task and (_fb_task.get("status") or "").strip():
                from src.domains.runtime.event_status import compose_status_fields
                from src.domains.runtime.pipeline_status import derive_review_status
                _fb_fields = compose_status_fields("", _fb_task)
                _fb_out = _issue_status_payload(
                    issue_pk=None,
                    status_text=issue_status_text(_fb_task["status"]),
                    repo_key=_fb_repo,
                    issue_number=_pr_info["issue_number"],
                    title="",
                    review_status=derive_review_status("", _fb_task["status"]),
                    task_status=_fb_fields.get("task_status"),
                    task_issue_id=(_fb_task.get("issue_id") or "").lstrip("#"),
                    status_source=_fb_fields.get("status_source"),
                    status_updated_at=_fb_fields.get("status_updated_at"),
                    status_conflict=False,
                    source="fallback",
                    fallback_reason="issue_ledger_missing",
                    as_of=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                if include_consistency:
                    from src.api.a2a_dispatch_idempotency import check_issue_state_consistency
                    _fb_out["state_consistency"] = check_issue_state_consistency(
                        _fb_repo, _pr_info["issue_number"])
                return _fb_out
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    from src.domains.runtime.pipeline_status import derive_review_status
    _status = (row[1] or "")
    _stage = (row[8] or "")
    from src.domains.runtime.vcs.api_client import _native_issue_number
    # Issue #4063：status 是权威源；review_point.status 为同一行的派生只读投影，
    # detail.task_status/review_point.status 与本接口在读位上恒等。
    # 与 _review_point_readonly 同口径：归一空白后再判 pending_review（避免尾随空白误判）。
    from src.domains.runtime.issues_center import issue_status_event_readout
    _ev_readout = issue_status_event_readout(row[2], row[3])
    _main_status = issue_status_text(row[1])
    _inflight = _ev_readout.get("inflight_event")
    if _inflight and _main_status not in ("completed", "cancelled"):
        _main_status = issue_status_text(_inflight.get("status"))
    _out = _issue_status_payload(
        issue_pk=row[0], status_text=_main_status, repo_key=row[2],
        issue_number=_native_issue_number(row[3]), title=row[4],
        completed_reason=row[5] or "", completed_at=row[6], stage=_stage,
        review_point=_review_point_from_row(row[1], row[7], row[9]),
        review_status=derive_review_status(_stage, _main_status),
        as_of=_ev_readout.get("as_of", ""),
        inflight_event=_inflight,
        last_failed_event=_ev_readout.get("last_failed_event"),
        current_event=_ev_readout.get("current_event"),
        current_event_seq=_ev_readout.get("current_event_seq"),
    )
    from src.kernel.data_scope import data_scope
    _out["data_scope"] = data_scope()
    if include_consistency:
        from src.api.a2a_dispatch_idempotency import check_issue_state_consistency
        _out["state_consistency"] = check_issue_state_consistency(
            row[2], row[3])
    return _out

class _WorkspaceResetBody(BaseModel):
    agent: str = Field(default="coding", description="工作区角色（默认 coding）")
    pr_number: str = Field(default="", description="PR 维度工作区编号（可选，同 Issue 多 PR 隔离）")
    task_id: str = Field(default="", description="重建时重挂执行态租约的任务 id（可选，reset 忽略）")
    keep_archive: bool = Field(default=False, description="保留该 Issue 的归档快照（默认清理，避免旧归档回放再次污染工作区）")


class _WorkspaceRepushBody(_WorkspaceResetBody):
    branch: str = Field(default="", description="目标分支（可选，缺省取归档记录/feat/issue-N；仅接受 feat/* 或归档/Issue 分支）")
    open_mr: bool = Field(default=False, description="推送成功后是否创建 MR（可选）")
    dry_run: bool = Field(default=False, description="只做分支/租约/fast-forward 判定，不落地推送（可选）")


def _resolve_workspace_target(issue_id: int, body, user: dict) -> dict:
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key = row[0] or ""
    issue_number = str(row[1] or "").lstrip("#")
    agent = ((body.agent if body else "") or "coding").strip()
    if agent not in ("coding", "qa", "sre"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "invalid agent: expected one of coding/qa/sre"})
    if not repo_key or not issue_number:
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "issue 缺少 repo_key/issue_number，无法定位工作区"})

    actor_id = str((user or {}).get("id") or "")
    auth_type = str((user or {}).get("auth_type") or "jwt")
    check_repo_write_access(user, repo_key, "repo.issue.update")
    if auth_type == "api_key":
        from src.domains.mgmt.public import get_managed_repos
        from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
        _cands = {repo_key_casefold(c) for c in repo_key_candidates(to_repo_key(repo_key))}
        if not actor_id or not any(
                repo_key_casefold(r["repo_key"]) in _cands
                for r in get_managed_repos(actor_id)):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "No permission to access this repository"})

    return {
        "repo_key": repo_key,
        "issue_number": issue_number,
        "agent": agent,
        "pr_number": (body.pr_number if body else ""),
        "task_id": ((body.task_id if body else "") or "").strip(),
        "keep_archive": bool(body.keep_archive) if body else False,
        "actor_id": actor_id,
        "auth_type": auth_type,
    }


@router.post("/{issue_id}/workspace/reset", operation_id="issues_workspace_reset", summary="Reset issue workspace (idempotent)", description="Issue #4429: idempotently clears an issue's coding workdir (returns success when absent). Archives unpushed commits/patches before removal and writes an admin_action audit event (operator/issue/workdir/result). Used to recover from a deterministic workspace baseline gate block without logging into the worker. Requires repository access (real repo membership); API keys are re-checked against managed repos.", responses={409: {"description": "Archive guard refused removal (workdir kept)"}, 500: {"description": "Workspace cleanup failed"}})
@audited
def reset_workspace(issue_id: int, body: _WorkspaceResetBody | None = None,
                    user: dict = Depends(require_no_session_token)):
    """Issue #4429：幂等清理 Issue 工作区并留审计（平台侧解除基址闸门死锁）。

    - 工作区不存在 → 直接成功（幂等，可重复调用）；
    - 存在 → 先由归档守卫保留未推送提交/补丁，再移除；拒绝删除时如实回报；
    - 归档清理：默认删除该 Issue 该角色的历史归档快照（``keep_archive=true``
      可保留），否则下一轮派发会把旧归档回放进干净工作区，重置形同无效；
    - 审计：写 admin_action 事件（action=workspace_reset，含操作者/issue/workdir/结果）。
    """
    target = _resolve_workspace_target(issue_id, body, user)
    repo_key = target["repo_key"]
    issue_number = target["issue_number"]
    agent = target["agent"]
    pr_number = target["pr_number"]
    keep_archive = target["keep_archive"]
    actor_id = target["actor_id"]
    auth_type = target["auth_type"]

    from src.domains.runtime.engine import repogit
    workdir = repogit.issue_dir_for(repo_key, agent, issue_number, pr_number=pr_number)
    existed = os.path.isdir(workdir)
    # ：人工处置前采集处置前 baseline/HEAD，供 runtime_disposal 轨迹留痕。
    _snapshot = repogit.workspace_disposal_snapshot(
        repo_key, agent, issue_number, pr_number=pr_number)
    removed = False
    result = "absent"
    archive_cleared = 0
    # ：先记下重置前的历史归档，清理时只删这些旧快照；本次清理产生的
    # 归档（保全当前未推送提交/改动）保留，兼顾死循环修复与失败现场保全。
    _stale_archives = []
    if not keep_archive:
        try:
            from src.domains.runtime.engine.worktree_guard import issue_archive_dirs
            _stale_archives = issue_archive_dirs(repo_key, issue_number, agent)
        except Exception as e:  # noqa: BLE001 - 探测失败不阻断恢复动作
            log.warning(f"issues: workspace reset archive probe failed "
                        f"issue=#{issue_number}: {e}")
    if existed:
        try:
            removed = repogit.cleanup_issue_worktree(
                repo_key, agent, issue_number,
                reason="workspace_reset", pr_number=pr_number, force=True)
            result = "removed" if removed else "kept_archive_refused"
        except Exception as e:  # noqa: BLE001 - 端点如实回报，不伪造成功
            log.warning(f"issues: workspace reset failed issue=#{issue_number} "
                        f"agent={agent} path={workdir}: {e}")
            result = "error"
    # ：仅在工作区已移除/本就缺失（不再保留现场）时删除重置前的旧归档；
    # 归档守卫拒绝删除时保留归档，避免未保全改动被连带丢弃。
    if result in ("removed", "absent") and not keep_archive:
        try:
            from src.domains.runtime.engine.worktree_guard import clear_issue_archives
            archive_cleared = clear_issue_archives(
                repo_key, issue_number, agent, only=_stale_archives)
        except Exception as e:  # noqa: BLE001 - 清理失败不阻断恢复动作，但可观测
            log.warning(f"issues: workspace reset archive clear failed "
                        f"issue=#{issue_number} agent={agent}: {e}")

    operator = ((user or {}).get("username", "") or (user or {}).get("login", "")
                or actor_id or "unknown")
    try:
        from datetime import datetime, timezone
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key,
            event_type="admin_action",
            title=f"Admin workspace_reset: issue #{issue_number}",
            issue_id=f"#{issue_number}",
            agent_type=agent,
            source="admin",
            actor=operator,
            summary=(f"{operator} 重置 Issue #{issue_number} 的 {agent} 工作区"
                     f"（path={workdir} result={result}）"),
            payload={
                "action": "workspace_reset",
                "actor": operator,
                "actor_id": actor_id,
                "auth_type": auth_type,
                "time": datetime.now(timezone.utc).isoformat(),
                "issue": f"#{issue_number}",
                "issue_number": issue_number,
                "workdir": workdir,
                "agent": agent,
                "pr_number": pr_number,
                "existed": existed,
                "removed": removed,
                "result": result,
                "archive_cleared": archive_cleared,
                "keep_archive": keep_archive,
                "baseline": _snapshot.get("baseline") or "",
                "head_before": _snapshot.get("head") or "",
                "branch": _snapshot.get("branch") or "",
                "failed_event_seq": _snapshot.get("failed_event_seq"),
            },
            status="completed",
        )
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断恢复动作，但必须可观测
        log.warning(f"issues: workspace reset audit failed issue=#{issue_number}: {e}")

    # ：人工处置写 disposal 轨迹（trigger=manual，actor=操作者），
    # 与失败-成功链路按 issue_id 关联；处置后工作区被移除 → after 为空/absent。
    try:
        from src.domains.runtime.engine.stall_observe import (
            record_disposal_timeline, DISPOSAL_ACTION_WORKSPACE_RESET,
            DISPOSAL_TRIGGER_MANUAL)
        record_disposal_timeline(
            repo_key=repo_key, issue_id=f"#{issue_number}", agent_type=agent,
            action_type=DISPOSAL_ACTION_WORKSPACE_RESET,
            trigger=DISPOSAL_TRIGGER_MANUAL, actor=operator,
            baseline_before=_snapshot.get("baseline") or "",
            baseline_after="",
            head_before=_snapshot.get("head") or "",
            head_after="" if removed else (_snapshot.get("head") or ""),
            reason=result, source="workspace_reset", task_id="", event_seq=None,
            failed_event_seq=_snapshot.get("failed_event_seq"),
            extra={"workdir": workdir, "removed": removed, "result": result,
                   "pr_number": pr_number, "auth_type": auth_type},
            idempotency_key=(f"disposal:workspace_reset:{repo_key}:"
                             f"#{issue_number}:{agent}:{result}:{pr_number}"))
    except Exception as e:  # noqa: BLE001 - 留痕失败不阻断恢复动作
        log.warning(f"issues: workspace reset disposal trace failed "
                    f"issue=#{issue_number}: {e}")

    # （QA 必修）：失败不得伪装成 2xx ok——归档守卫拒绝删除 / 清理异常时
    # 运维必须能直接从 HTTP 状态区分「已恢复」与「未恢复」。
    if result.startswith("error"):
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "workspace reset failed",
            "issue": f"#{issue_number}", "agent": agent,
            "result": "error"})
    if result == "kept_archive_refused":
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "workspace reset refused: archive guard kept workdir "
                                    "(unpushed commits/changes not safely archived)",
            "issue": f"#{issue_number}", "agent": agent, "workdir": workdir,
            "result": result})

    return {
        "status": "ok",
        "issue": f"#{issue_number}",
        "agent": agent,
        "workdir": workdir,
        "existed": existed,
        "removed": removed,
        "result": result,
        "archive_cleared": archive_cleared,
        "idempotent": True,
    }


@router.post("/{issue_id}/workspace/rebuild", operation_id="issues_workspace_rebuild", summary="Rebuild issue workspace (idempotent)", description="Issue #6472: rebuilds an issue's workdir after accidental deletion. Recreates the worktree (including the session gitdir credential) from the shared baseline, restores platform-materialized assets from the latest snapshot, and re-arms the execution lease when a task_id is supplied. Returns success when the workdir already exists (idempotent). Requires repository access; API keys are re-checked against managed repos.", responses={403: {"description": "No permission to access this repository"}, 409: {"description": "Workspace rebuild blocked (baseline unavailable)"}})
@audited
def rebuild_workspace(issue_id: int, body: _WorkspaceResetBody | None = None,
                      user: dict = Depends(require_no_session_token)):
    """Issue #6472：误删后任务内可重入的 workspace 重建入口（目录 + 凭据）。

    与 reset 相反方向：reset 删除，rebuild 重建。幂等——目录已存在时走 ensure 的复用
    闸门。人工处置留痕为 admin_action（action=workspace_rebuild）。
    """
    target = _resolve_workspace_target(issue_id, body, user)
    repo_key = target["repo_key"]
    issue_number = target["issue_number"]
    agent = target["agent"]
    pr_number = target["pr_number"]
    task_id = target["task_id"]
    actor_id = target["actor_id"]
    auth_type = target["auth_type"]

    from src.domains.runtime.engine import repogit
    try:
        result = repogit.rebuild_issue_workspace(
            repo_key, agent, issue_number, pr_number=pr_number, task_id=task_id)
    except Exception as e:  # noqa: BLE001 - 端点如实回报，不伪造成功
        log.warning(f"issues: workspace rebuild failed issue=#{issue_number} "
                    f"agent={agent}: {e}")
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "workspace rebuild failed",
            "issue": f"#{issue_number}", "agent": agent})

    operator = ((user or {}).get("username", "") or (user or {}).get("login", "")
                or actor_id or "unknown")
    try:
        from datetime import datetime, timezone
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key, event_type="admin_action",
            title=f"Admin workspace_rebuild: issue #{issue_number}",
            issue_id=f"#{issue_number}", agent_type=agent, source="admin",
            actor=operator,
            summary=(f"{operator} 重建 Issue #{issue_number} 的 {agent} 工作区"
                     f"（path={result.get('workdir') or ''} "
                     f"ok={result.get('ok')} created={result.get('created')}）"),
            payload={
                "action": "workspace_rebuild", "actor": operator,
                "actor_id": actor_id, "auth_type": auth_type,
                "time": datetime.now(timezone.utc).isoformat(),
                "issue": f"#{issue_number}", "issue_number": issue_number,
                "workdir": result.get("workdir") or "", "agent": agent,
                "pr_number": pr_number, "task_id": task_id,
                "created": result.get("created"),
                "restored": result.get("restored") or [],
                "git_session": result.get("git_session"),
                "result": "rebuilt" if result.get("ok") else "error",
                "error": result.get("error") or "",
            },
            status="completed",
        )
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断恢复动作
        log.warning(f"issues: workspace rebuild audit failed issue=#{issue_number}: {e}")

    if not result.get("ok") and result.get("error"):
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "workspace rebuild blocked",
            "issue": f"#{issue_number}", "agent": agent,
            "error": result.get("error")})
    return {
        "status": "ok", "issue": f"#{issue_number}", "agent": agent,
        "workdir": result.get("workdir") or "",
        "created": result.get("created"),
        "restored": result.get("restored") or [],
        "git_session": result.get("git_session"),
        "idempotent": not result.get("created"),
    }


@router.post("/{issue_id}/workspace/repush", operation_id="issues_workspace_repush", summary="Repush archived worktree bundle (idempotent)", description="Issue #6778: reads the latest worktree.bundle archive, fetches its unpushed commit chain, and creates/pushes the target branch (optionally opens an MR). Idempotent: when the remote branch already contains the head, returns already=true without pushing or opening a duplicate MR. Non-fast-forward updates are refused. Requires repository access; writes an admin_action audit event.", responses={403: {"description": "No permission to access this repository"}, 404: {"description": "No archived bundle for the issue"}, 409: {"description": "Repush refused (non-fast-forward / VCS unreachable)"}})
@audited
def repush_workspace(issue_id: int, body: _WorkspaceRepushBody | None = None,
                     user: dict = Depends(require_no_session_token)):
    """Issue #6778：把归档 bundle 的未推送提交幂等重推到远端（可选开 MR）。

    与 reset/rebuild 同源鉴权与审计；不删除工作区、不改写事件终态。
    """
    target = _resolve_workspace_target(issue_id, body, user)
    repo_key = target["repo_key"]
    issue_number = target["issue_number"]
    agent = target["agent"]
    actor_id = target["actor_id"]
    auth_type = target["auth_type"]
    branch = ((getattr(body, "branch", "") if body else "") or "").strip()
    open_mr = bool(getattr(body, "open_mr", False) if body else False)
    dry_run = bool(getattr(body, "dry_run", False) if body else False)

    try:
        from src.domains.mgmt.public import get_gitcode_token
        token = get_gitcode_token(repo_key=repo_key) or ""
    except Exception as e:  # noqa: BLE001 - 凭据不可用按网关错误如实回报
        log.warning(f"issues: workspace repush token lookup failed issue=#{issue_number}: {e}")
        token = ""
    if not token:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "workspace repush credential unavailable",
            "issue": f"#{issue_number}", "agent": agent})

    from src.domains.runtime.engine import repogit
    try:
        result = repogit.repush_archived_bundle(
            repo_key, issue_number, agent_type=agent, token=token,
            branch=branch, open_mr=open_mr, dry_run=dry_run,
            origin_task=target["task_id"])
    except Exception as e:  # noqa: BLE001 - 端点如实回报，不伪造推送成功
        log.warning(f"issues: workspace repush failed issue=#{issue_number} "
                    f"agent={agent}: {e}")
        _metrics_write_inc("repush", "failure")
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "workspace repush failed",
            "issue": f"#{issue_number}", "agent": agent})

    operator = ((user or {}).get("username", "") or (user or {}).get("login", "")
                or actor_id or "unknown")
    try:
        from datetime import datetime, timezone
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key, event_type="admin_action",
            title=f"Admin workspace_repush: issue #{issue_number}",
            issue_id=f"#{issue_number}", agent_type=agent, source="admin",
            actor=operator,
            summary=(f"{operator} 重推 Issue #{issue_number} 归档提交 "
                     f"branch={result.get('branch') or '-'} "
                     f"pushed={result.get('pushed')} already={result.get('already')} "
                     f"code={result.get('code') or '-'}"),
            payload={
                "action": "workspace_repush", "actor": operator,
                "actor_id": actor_id, "auth_type": auth_type,
                "time": datetime.now(timezone.utc).isoformat(),
                "issue": f"#{issue_number}", "issue_number": issue_number,
                "agent": agent, "branch": result.get("branch") or "",
                "head": result.get("head") or "",
                "pushed": bool(result.get("pushed")),
                "already": bool(result.get("already")),
                "code": result.get("code") or "",
                "reason": result.get("reason") or "",
                "mr": result.get("mr") or {},
                "open_mr": open_mr,
                "dry_run": dry_run,
            },
            status="completed",
        )
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断重推动作
        log.warning(f"issues: workspace repush audit failed issue=#{issue_number}: {e}")

    if not result.get("ok"):
        _status = 404 if result.get("code") == "no_bundle" else 409
        _metrics_write_inc("repush", "failure")
        raise HTTPException(status_code=_status, detail={
            "code": _status, "message": "workspace repush refused",
            "issue": f"#{issue_number}", "agent": agent,
            "repush_code": result.get("code") or "",
            "error": result.get("reason") or ""})
    _metrics_write_inc("repush", "success")
    return {
        "status": "ok", "issue": f"#{issue_number}", "agent": agent,
        "branch": result.get("branch") or "",
        "head": result.get("head") or "",
        "pushed": bool(result.get("pushed")),
        "already": bool(result.get("already")),
        "dry_run": bool(result.get("dry_run")),
        "mr": result.get("mr") or {},
        "idempotent": True,
    }


class _IssueStatusBody(BaseModel):
    status: str = ""

def _write_issue_status(c, issue_id: int, ns: str, revert_to_review: bool,
                        repo_key: str = "", issue_number=None) -> None:
    if revert_to_review:
        c.execute(
            "UPDATE issue SET status='pending_review', stage='pending_review', "
            "completed_at=NULL, completed_reason=NULL, updated_at=datetime('now') "
            "WHERE id=? AND status='completed'",
            (issue_id,)
        )
        if c.rowcount == 0:
            from src.kernel.session_manager import db as _db
            _rt_db.rollback()
            raise HTTPException(
                status_code=409,
                detail={"code": 409, "message": "需求状态已变更，请刷新后重试"})
        return
    from src.api.session_store import set_issue_status_and_stage
    if repo_key and issue_number:
        _n = set_issue_status_and_stage(
            repo_key, f"#{issue_number}", status=ns,
            stage="done" if ns == "completed" else None,
            completed_reason="manual" if ns == "completed"
            else ("cancelled" if ns == "cancelled" else None), c=c)
        if int(_n or 0) <= 0:
            raise RuntimeError(f"issue status update failed: #{issue_number}")
        return
    c.execute(
        "UPDATE issue SET status=?, "
        "stage=CASE WHEN ?='completed' THEN 'done' ELSE stage END, "
        "completed_at=CASE WHEN ? IN ('completed','cancelled') THEN datetime('now') ELSE completed_at END, "
        "completed_reason=CASE WHEN ?='completed' THEN 'manual' WHEN ?='cancelled' THEN 'cancelled' ELSE completed_reason END, "
        "updated_at=datetime('now') WHERE id=?",
        (ns, ns, ns, ns, ns, issue_id)
    )

@router.put("/{issue_id}/status", operation_id="issues_status", summary="Update issue status", description="Transitions Issue status (active/processing/awaiting_input/pending_review/completed/cancelled/failed flow). User-only: user-facing status is mutable by the owner, and the completed->pending_review revert is additionally open to repository Owner/Admin members (real repo role check); session token -> 403.")
@audited
def change_issue_status(issue_id: int, body: _IssueStatusBody, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import _TASK_STATUS_FLOWS
    from src.kernel.session_manager import db, db_lock
    ns = (body.status or "").strip()
    if ns not in _TASK_STATUS_FLOWS:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"非法状态: {ns}"})
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT user_id, status, repo_key, issue_number, stage, completed_at, completed_reason "
            "FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        cur = row[1]
        _revert_to_review = (cur == "completed" and ns == "pending_review")
        _is_owner = str(row[0]) in (str(user["id"]), "0")
        if not _is_owner and not _revert_to_review:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作该需求"})
        if cur != ns and ns not in _TASK_STATUS_FLOWS.get(cur, ()):
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"不允许从 {cur} 迁移到 {ns}"})
        if _is_owner:
            _write_issue_status(c, issue_id, ns, _revert_to_review,
                                repo_key=row[2], issue_number=row[3])
            _rt_db.commit()
    if _is_owner and ns == "awaiting_input" and cur != ns:
        from src.domains.runtime.awaiting_input import record_declaration
        record_declaration(row[2], row[3], "用户手动置为等待输入")
    _admin_ident = None
    if not _is_owner:
        from src.domains.mgmt.public import get_repo_admin_identity
        check_repo_write_access(user, row[2], "repo.issue.update")
        _admin_ident = get_repo_admin_identity(user, row[2])
        if not _admin_ident:
            raise HTTPException(status_code=403, detail={
                "code": 403,
                "message": "无权操作该需求：仅需求本人或仓库 Owner/Admin 可撤销已完成需求"})
        with db_lock:
            _write_issue_status(_rt_db.cursor(), issue_id, ns, _revert_to_review,
                                repo_key=row[2], issue_number=row[3])
            _rt_db.commit()
    if _revert_to_review:
        _actor_role = "admin" if _admin_ident else "owner"
        _actor_name = (_admin_ident or {}).get("username") or user.get("username", "")
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_reverted_to_pending_review", operator_id=user.get("id", 0) or 0,
                      detail={
                          "repo_key": row[2],
                          "issue_id": issue_id,
                          "issue_number": row[3],
                          "username": _actor_name,
                          "actor_role": _actor_role,
                          "role_source": (_admin_ident or {}).get("source", ""),
                          "from_status": cur,
                          "to_status": ns,
                          "from_stage": row[4] or "",
                          "to_stage": "pending_review",
                          "prev_completed_at": row[5] or "",
                          "prev_completed_reason": row[6] or "",
                      })
        except Exception as _e:
            log.warning(f"issue-status: revert audit log failed (issue={issue_id}): {_e}")
        log.info(f"Issue #{issue_id} reverted completed → pending_review by user {user.get('id', 0)} "
                 f"(role={_actor_role})")
    if ns in ("pending_review", "awaiting_input") and cur != ns:
        from src.domains.runtime.issues_center import maybe_notify_review_point_status
        maybe_notify_review_point_status(row[2], row[3], ns)
    return {"ok": True, "issue_id": issue_id, "status": ns}

class _IssueConfirmBody(BaseModel):
    confirmation: str = "user_confirmed"

def _close_vcs_issues(repo_key: str, issue_number, user: dict) -> dict:
    result = {"gitcode": "skipped", "github": "skipped", "message": ""}
    if issue_number in (None, "", 0):
        return result
    from src.domains.runtime.vcs.api_client import _native_issue_number
    issue_number = _native_issue_number(issue_number)
    _ident_is_numeric = isinstance(issue_number, int)

    from src.kernel.repo_key import parse_repo_key
    _primary = parse_repo_key(repo_key)[0]
    result[_primary] = _try_close_issue_for_repo(repo_key, issue_number, user)
    _attempted = {_primary}
    if _primary != "github" and _ident_is_numeric:
        from src.domains.runtime.issues_center import _mirror_repo_keys
        for _m_rk in _mirror_repo_keys(repo_key):
            _m_p = parse_repo_key(_m_rk)[0]
            if _m_p != "github":
                continue
            result[_m_p] = _try_close_issue_for_repo(_m_rk, issue_number, user)

    _vals = [v for v in result.values() if isinstance(v, str)]
    _primary_out = result.get(_primary, "skipped")
    if "bot_token_failed" in _vals:
        from src.domains.runtime.vcs.token_error import BOT_TOKEN_INVALID_MSG
        result["message"] = f"Issue 关闭失败：{BOT_TOKEN_INVALID_MSG}"
    elif "failed" in _vals and not result.get("message"):
        result["message"] = "Issue 关闭失败：仓库未配置可用凭据或上游拒绝，请检查仓库凭据与成员权限"

    log.info(f"confirm-done: close result primary={_primary}:{_primary_out} "
             f"skipped={sum(1 for _p in _attempted if result.get(_p) == 'skipped')} "
             f"failed={sum(1 for _p in _attempted if result.get(_p) == 'failed')}")
    return result

def _try_close_issue_for_repo(repo_key: str, issue_number, user: dict) -> str:
    from src.kernel.repo_key import parse_repo_key
    from src.domains.runtime.vcs.api_client import VcsApiClient, REF_404_PERMANENT_TTL
    from src.domains.runtime.vcs.human_token import write_tokens, refresh_user_token
    from src.domains.runtime.vcs.token_error import (
        is_auth_error_exc, is_auth_error_result,
        extract_http_status_from_exc, extract_http_status_from_result)
    provider, owner, repo = parse_repo_key(repo_key)
    if not owner or not repo:
        return "skipped"

    def _close_with(token: str) -> str:
        client = VcsApiClient(provider, token, owner, repo)
        try:
            state = client.get_issue_state(issue_number)
            if state == "closed":
                log.info(f"confirm-done: {repo_key}#{issue_number} already closed, skipping")
                return "skipped"
        except Exception as e:
            log.warning(f"confirm-done: get_issue_state {repo_key}#{issue_number} failed: {e}")
        try:
            resp = client.close_issue(issue_number)
            if isinstance(resp, dict) and "error" not in resp:
                return "success"
            if is_auth_error_result(resp):
                return "auth_error"
            log.warning(f"confirm-done: close_issue {repo_key}#{issue_number} → {resp}")
            return "failed"
        except Exception as e:
            if is_auth_error_exc(e):
                return "auth_error"
            log.warning(f"confirm-done: close_issue {repo_key}#{issue_number} exception: {e}")
            return "failed"

    _cands = write_tokens(repo_key, user)
    if not _cands:
        log.info(f"confirm-done close_issue: no token for {repo_key}")
        return "failed"

    _last = "failed"
    for _tok, _src in _cands:
        if _src == "user":
            _out = _close_with(_tok)
            if _out in ("success", "skipped"):
                log.info(f"confirm-done: closed {repo_key}#{issue_number} (user token)")
                return _out
            if _out == "auth_error":
                _renewed = refresh_user_token(user, provider)
                if _renewed:
                    _out2 = _close_with(_renewed)
                    if _out2 in ("success", "skipped"):
                        log.info(f"confirm-done: closed {repo_key}#{issue_number} (user token refreshed)")
                        return _out2
                    _out = _out2
            _last = "failed"
            continue
        _out = _close_with(_tok)
        if _out in ("success", "skipped"):
            log.info(f"confirm-done: closed {repo_key}#{issue_number} (bot token)")
            return _out
        if _out == "auth_error":
            log.warning(f"confirm-done: close_issue {repo_key}#{issue_number} → Bot Token 可能失效")
            return "bot_token_failed"
        return _out
    return _last

def _find_github_mirror_repo_key(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.domains.mgmt import public as _mgmt_public_mirror
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return ""
        gh_key = f"github:{owner}/{repo}"
        return _mgmt_public_mirror.repo_key_exists_any(gh_key)
    except Exception as e:
        log.warning(f"confirm-done: find github mirror for {repo_key} failed: {e}")
        return ""

@router.post("/{issue_id}/confirm-done", operation_id="issues_confirm_done", summary="Confirm issue done", description="Developer confirms the requirement is done: status -> completed, stage -> done (idempotent in terminal state).")
@audited
def confirm_issue_done(issue_id: int, body: _IssueConfirmBody, user: dict = Depends(require_no_session_token)):
    from src.api.session_store import set_issue_status_and_stage
    from src.domains.runtime.issues_center import _get_gitcode_user_by_user_id
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT user_id, created_by, assignee, repo_key, issue_number, status "
                  "FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "需求不存在", "reason": "row_missing"})
        _owner_id, _created_by, _assignee = row[0], row[1], row[2]
        _repo_key, _issue_num, _status = row[3], row[4], row[5]
        _is_owner = str(_owner_id) in (str(user["id"]), "0")
        if not _is_owner:
            _login = _get_gitcode_user_by_user_id(user["id"])
            _is_owner = bool(_login and _login in (_created_by, _assignee))
        if not _is_owner:
            raise HTTPException(status_code=403, detail={
                "code": 403, "reason": "not_owner",
                "message": "无权操作该需求：仅需求本人、创建人或负责人可确认完成"})
        if _status == 'completed' or _status == 'done':
            if _issue_num:
                _fixed = set_issue_status_and_stage(
                    _repo_key, f"#{_issue_num}", stage="done", c=c)
                if _fixed:
                    _rt_db.commit()
            return {"ok": True, "already_done": True, "reason": "already_done",
                    "issue_closed": {"gitcode": "skipped", "github": "skipped"}}
        if _status == 'cancelled':
            raise HTTPException(status_code=400, detail={
                "code": 400, "reason": "cancelled", "message": "已取消需求不可确认完成"})
        if _status == 'failed':
            raise HTTPException(status_code=400, detail={
                "code": 400, "reason": "failed",
                "message": "失败待处置需求不可直接确认完成，请先重派或取消"})
        if _issue_num:
            _n = set_issue_status_and_stage(
                _repo_key, f"#{_issue_num}", status='completed', stage='done',
                owner_agent='user', completed_reason=body.confirmation, c=c)
            if int(_n or 0) <= 0:
                raise RuntimeError(f"confirm-done update failed: #{_issue_num}")
        else:
            c.execute(
                "UPDATE issue SET status='completed', stage='done', completed_reason=?, "
                "completed_at=datetime('now'), updated_at=datetime('now') WHERE id=?",
                (body.confirmation, issue_id))
        _rt_db.commit()
    log.info(f"Issue #{issue_id} confirmed done by {body.confirmation}")
    _issue_closed = _close_vcs_issues(_repo_key, _issue_num, user)
    return {"ok": True, "issue_id": issue_id, "status": "completed", "stage": "done",
            "issue_closed": _issue_closed}

def _sync_issue_pipeline_terminal(repo_key: str, issue_id_num) -> int:
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.event_terminal import finalize_events_terminal
    _issue_id = f"#{issue_id_num}" if issue_id_num else ""
    if not _issue_id:
        return 0
    _synced = 0
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "UPDATE agent_tasks SET status='cancelled', completed_at=COALESCE(completed_at, datetime('now')) "
                "WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running')",
                (repo_key, _issue_id))
            _synced += c.rowcount if c.rowcount and c.rowcount > 0 else 0
        except Exception as _e:
            log.warning(f"admin-confirm: sync agent_tasks failed: {_e}")
        try:
            finalize_events_terminal(
                c, status="completed", from_statuses=("running",),
                repo_key=repo_key, issue_id=_issue_id)
        except Exception as _e:
            log.warning(f"admin-confirm: sync events failed: {_e}")
        _rt_db.commit()
    try:
        from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
        reconcile_queued_a2a(repo_key)
    except Exception as _qe:
        log.warning(f"admin-confirm: a2a queue reconcile failed: {_qe}")
    return _synced

@router.post("/{issue_id}/admin-confirm-done", operation_id="issues_admin_confirm_done",
             summary="Admin confirms issue done (final review)",
             description="Repository admin confirms the requirement is done: validates the caller's real repo role "
                         "(owner/admin via VCS permission API, cf. #377), then status -> completed, stage -> done, "
                         "syncs related pipeline tasks to terminal state, writes an audit log, and closes the VCS "
                         "issue (degraded, non-blocking). Idempotent in terminal state; non-admin -> 403.")
@audited
def admin_confirm_issue_done(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.api.session_store import set_issue_status_and_stage
    from src.domains.mgmt.public import get_repo_admin_identity
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number, status FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    _repo_key, _issue_num, _status = row[0], row[1], row[2]

    check_repo_write_access(user, _repo_key, "repo.issue.close")

    _admin_ident = get_repo_admin_identity(user, _repo_key)
    if not _admin_ident:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "需要仓库管理员权限：仅仓库 Owner/Admin 成员可确认需求完成"})

    if _status == 'completed' or _status == 'done':
        if _issue_num:
            with db_lock:
                _fixed = set_issue_status_and_stage(
                    _repo_key, f"#{_issue_num}", stage="done", c=_rt_db.cursor())
                if _fixed:
                    _rt_db.commit()
        return {"ok": True, "already_done": True, "confirmed_by": "admin",
                "issue_closed": {"gitcode": "skipped", "github": "skipped"}}
    if _status == 'cancelled':
        raise HTTPException(status_code=400, detail={"code": 400, "message": "已取消需求不可确认完成"})
    if _status == 'failed':
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "失败待处置需求不可直接确认完成，请先重派或取消"})

    with db_lock:
        c = _rt_db.cursor()
        if _issue_num:
            _n = set_issue_status_and_stage(
                _repo_key, f"#{_issue_num}", status='completed', stage='done',
                owner_agent='admin', completed_reason='admin_confirmed', c=c)
            if int(_n or 0) <= 0:
                raise RuntimeError(f"admin-confirm-done update failed: #{_issue_num}")
        else:
            c.execute(
                "UPDATE issue SET status='completed', stage='done', "
                "completed_reason='admin_confirmed', completed_at=datetime('now'), "
                "updated_at=datetime('now') WHERE id=?", (issue_id,))
        _rt_db.commit()
    _synced_tasks = _sync_issue_pipeline_terminal(_repo_key, _issue_num)

    try:
        from src.domains.mgmt.public import log_audit
        log_audit("issue_admin_confirmed", operator_id=user.get("id", 0) or 0,
                  detail={
                      "repo_key": _repo_key,
                      "issue_id": issue_id,
                      "issue_number": _issue_num,
                      "username": _admin_ident.get("username", ""),
                      "role_source": _admin_ident.get("source", ""),
                      "synced_tasks": _synced_tasks,
                  })
    except Exception as _e:
        log.warning(f"admin-confirm: audit log failed (issue={issue_id}): {_e}")

    log.info(f"Issue #{issue_id} admin-confirmed done by {_admin_ident.get('username', '')} "
             f"(repo={_repo_key}, synced_tasks={_synced_tasks})")

    _issue_closed = _close_vcs_issues(_repo_key, _issue_num, user)
    return {"ok": True, "issue_id": issue_id, "status": "completed", "stage": "done",
            "confirmed_by": "admin", "synced_tasks": _synced_tasks,
            "issue_closed": _issue_closed}

@router.post("/{issue_id}/cancel", operation_id="issues_cancel", summary="Cancel issue (stop pipeline)", description="Developer cancels the requirement from any stage: terminates agents and stops the pipeline. Existence and ownership are checked separately: 404 only when the issue id does not exist; 403 when it exists but the caller is not its owner (system card user_id=0 stays cancellable by any user), `detail.message` states the missing permission (only the owner may cancel).")
@audited
async def cancel_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issue_cancel import cancel_issue_core

    return cancel_issue_core(issue_id, user_id=user["id"])

ISSUE_RESUME_REDISPATCH_FAILED_METRIC = "issue_resume_redispatch_failed_total"


def _ensure_issue_resume_fail_counter():
    try:
        from src.domains.insight import public as _obs_public
        registry = _obs_public.prometheus_registry()
    except Exception as e:
        log.warning(f"issue resume redispatch counter unavailable: "
                    f"{type(e).__name__}: {e}")
        return None
    existing = getattr(registry, "_names_to_collectors", {}).get(
        ISSUE_RESUME_REDISPATCH_FAILED_METRIC)
    if existing is not None:
        return existing
    try:
        from prometheus_client import Counter as _ResumeFailCounter
        return _ResumeFailCounter(
            ISSUE_RESUME_REDISPATCH_FAILED_METRIC,
            "Issue resume re-dispatch failures by mapped HTTP status and "
            "resolved base source.",
            ["status", "source"], registry=registry)
    except Exception as _metric_e:
        log.warning(f"issue resume redispatch counter unavailable: "
                    f"{type(_metric_e).__name__}: {_metric_e}")
        return None


issue_resume_redispatch_failed_total = _ensure_issue_resume_fail_counter()


def _issue_resume_redispatch_fail(status_code: int, source: str) -> None:
    global issue_resume_redispatch_failed_total
    try:
        counter = issue_resume_redispatch_failed_total
        if counter is None:
            counter = issue_resume_redispatch_failed_total = \
                _ensure_issue_resume_fail_counter()
        if counter is None:
            return
        counter.labels(status=str(int(status_code or 0)),
                       source=source or "unknown").inc()
    except Exception:
        pass


@router.post("/{issue_id}/resume", operation_id="issues_resume", summary="Resume cancelled, failed or awaiting-input issue", description="Resumes a cancelled, failed or awaiting-input requirement from its last completed stage: it returns to processing and the next stage is re-dispatched. The response carries the requirement's actual status and resumed=false when there is no next stage to dispatch, so callers see the state the row really holds.")
@audited
async def resume_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issue_resume import (
        RESUME_SOURCE_STATUSES,
        issue_resume_core,
    )
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status, repo_key, issue_number FROM issue WHERE id=? AND (user_id=? OR user_id=0)",
                  (issue_id, user["id"]))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        status, repo_key, issue_number = row[0], row[1], row[2]
        if status == "processing":
            return {"ok": True, "issue_id": issue_id, "resumed": False,
                    "dispatch": "skipped", "status": status}
        if status not in RESUME_SOURCE_STATUSES:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"仅已取消、失败或等待输入的需求可恢复（当前状态：{status}）"})

    out = await asyncio.to_thread(issue_resume_core, repo_key, issue_number, issue_id=issue_id)
    if out.get("dispatch") == "failed":
        _issue_resume_redispatch_fail(
            out.get("error_status") or 502,
            (out.get("error_detail") or {}).get("source") or "unknown")
        raise HTTPException(status_code=out.get("error_status") or 502,
                            detail=out.get("error_detail") or {})
    if out.get("dispatch") != "ok":
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM issue WHERE id=?", (issue_id,))
            row = c.fetchone()
        return {"ok": True, "issue_id": issue_id, "resumed": False,
                "dispatch": out.get("dispatch") or "skipped",
                "status": (row[0] if row else status)}
    log.info(f"Issue #{issue_id} resumed by user")
    return {"ok": True, "issue_id": issue_id, "status": "processing", "resumed": True}

def _issue_transition_refusal(current_status: str, reason: str, next_action: str,
                              message: str, suggestion: str,
                              allowed=None) -> dict:
    from src.domains.runtime.issues_center import issue_transition_targets
    """构造迁移拒绝的 409 detail：``allowed_transitions`` 由迁移矩阵派生。

    ``allowed`` 显式传入时覆盖矩阵结果（交付终态抑制：状态可迁但被主动抑制）。
    """
    return {
        "code": 409,
        "ok": False,
        "reason": reason,
        "current_status": current_status,
        "allowed_transitions": (list(issue_transition_targets(current_status))
                                if allowed is None else list(allowed)),
        "next_action": next_action,
        "message": message,
        "suggestion": suggestion,
    }


def _terminal_resume_hint(current_status: str, card_id: int) -> dict:
    from src.domains.runtime.issues_center import issue_transition_targets
    """终态的 409 指引：completed 走 user-only reopen，cancelled 走会话级 reactivate。

    completed 的 reopen 为 user_only 人工通道；cancelled 自 Issue #7655 起可由
    worker 会话 token（tk_）调用 ``issues reactivate`` 重新激活，故指引指向
    reactivate（调用方无需人工改状态）。两者 ``allowed_transitions`` 都并入
    ``processing``，使 allowed 与 ``next_action`` 指向同一落点。
    """
    allowed = list(issue_transition_targets(current_status))
    if "processing" not in allowed:
        allowed.append("processing")
    if current_status == "completed":
        next_action = (f"需用户/维护者执行：grape issues reopen --issue_id {card_id}"
                       "（completed → processing，随后可再声明待澄清）")
        suggestion = "completed 终态可经 reopen 退回处理中，会话 token 无权调用"
    else:
        next_action = (f"grape issues reactivate --issue_id {card_id}"
                       "（cancelled → processing，随后可再声明待澄清）")
        suggestion = "cancelled 终态可经 reactivate 重新激活，会话 token 可直接调用"
    return {
        "next_action": next_action,
        "suggestion": suggestion,
        "message": f"当前状态 {current_status} 为终态，不可直接回迁",
        "allowed": allowed,
    }


def _raise_transition_reason_error(reason: str, action_label: str) -> None:
    """参数/数据/内部异常 reason → 400/404/500；非这三类 reason 不抛，交由调用方走 409。"""
    if reason == "missing_repo_or_issue":
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": reason,
            "message": f"需求缺少仓库/编号，无法{action_label}"})
    if reason == "issue_not_found":
        raise HTTPException(status_code=404, detail={
            "code": 404, "reason": reason, "message": "需求不存在"})
    if reason == "error":
        raise HTTPException(status_code=500, detail={
            "code": 500, "reason": reason,
            "message": f"{action_label}执行异常，未写入状态；请确认 Issue 当前状态后重试"})


def _issue_transition_conflict(reason: str, current_status: str, card_id: int,
                               fallback_next: str, fallback_message: str,
                               fallback_suggestion: str) -> HTTPException:
    """不可迁移 reason → 409：终态/交付终态抑制共用指引，其余用调用方兜底文案。"""
    from src.domains.runtime.issues_center import (
        ISSUE_CLOSED_SUPPRESS_REASON, TERMINAL_DELIVERY_SUPPRESS_REASON)
    allowed = None
    if reason == "terminal_status":
        hint = _terminal_resume_hint(current_status, card_id)
        next_action, suggestion = hint["next_action"], hint["suggestion"]
        message, allowed = hint["message"], hint["allowed"]
    elif reason == TERMINAL_DELIVERY_SUPPRESS_REASON:
        next_action = "无需回迁：交付已完成；如需继续处理，请在 Issue 页面重开后重新派发"
        message = ("承载 PR 已合入且 Issue 已关闭（交付终态），状态回迁被抑制，"
                   f"当前状态 {current_status or '未知'} 无需再激活")
        suggestion = "交付已完成，无回迁动作；后续处理请重开 Issue 后重新派发"
        allowed = []
    elif reason == ISSUE_CLOSED_SUPPRESS_REASON:
        next_action = "需先在 Issue 页面重新打开该 Issue；当前会话 token 无法重开"
        message = ("Issue 在仓库侧已关闭（无 merged PR，非交付终态），状态回迁被抑制，"
                   f"当前状态 {current_status or '未知'}")
        suggestion = "请重新打开 Issue 后重试；已关闭 Issue 不会自动恢复流程"
        allowed = []
    else:
        next_action, message, suggestion = fallback_next, fallback_message, fallback_suggestion
    return HTTPException(status_code=409, detail=_issue_transition_refusal(
        current_status, reason, next_action, message, suggestion, allowed=allowed))


@router.post("/{issue_id}/reactivate", operation_id="issues_reactivate",
             summary="Reactivate a waiting, failed or cancelled issue (Agent)",
             description="Issue #6905/#7655: worker session-only (tk_) Agent recovery. Moves awaiting_input / pending_review / failed / cancelled -> processing through the single transition implementation, falling back stage out of pending_review/awaiting_input to the owner node and syncing task status. Issue #7655 makes a platform-compensation cancelled requirement reactivatable by this session-level entry: cancelled -> processing without an implicit re-dispatch (idempotent replay of the same a2a_event carries the re-run), so an agent can recover a cancelled issue and then declare awaiting-input. Idempotent: active/processing return 200 ok:true changed:false reason=already_active. completed is terminal and refused with 409 ok:false reason=terminal_status; delivery-terminal issues (carrier PR merged + issue closed, including cancelled/failed) are refused with 409 ok:false reason=terminal_delivery_suppressed because the resume is intentionally suppressed; a cancelled issue closed on VCS without a merged PR (non-delivery terminal) is refused with reason=issue_closed, matching the dispatch gate; any other unsupported current status returns reason=not_transitionable. Parameter/data failures never report success: missing repo/issue -> 400, unknown issue -> 404, internal error -> 500. Every 409 writes no state or audit, echoes current_status, lists allowed_transitions derived from the transition matrix (the terminal reopen/reactivate landing processing is included; empty when the resume is suppressed), and carries a reason-specific next_action that never points back at this endpoint. completed next_action names reopen as user/maintainer-only, which a session token cannot call. Repo scope of the worker session token (tk_) must match the issue.",
             responses={
                 200: {"description": "ok:true; changed:true on a real transition to processing, or changed:false reason=already_active when already active/processing."},
                 400: {"description": "missing repo scope/issue number, no transition attempted"},
                 403: {"description": "not a worker session token (tk_), or repo scope mismatch"},
                 404: {"description": "issue card does not exist"},
                 409: {"description": "ok:false; reason=terminal_status|terminal_delivery_suppressed|issue_closed|not_transitionable; current_status echoes the real status; allowed_transitions is derived from the transition matrix, with processing included for the terminal reopen/reactivate landing (empty for delivery-terminal/closed-issue suppression); no side effects. next_action is reason-specific and never points back at this endpoint: completed->reopen (user/maintainer-only), cancelled->delivery-terminal/closed-issue->no automatic reactivation needed (reopen the Issue first).",},
                 500: {"description": "internal transition error; no state written, ok is never true"},
             })
@audited
async def reactivate_issue_endpoint(issue_id: int,
                                    user: dict = Depends(get_current_user_or_api_key)):
    """把中转/失败/取消态回迁可处理态（Agent 显式回迁入口，Issue #6905/#7655）。

    awaiting_input / pending_review / failed / cancelled → processing；迁移复用
    ``issues_center.reactivate_issue``（内部仍是 ``_resume_issue_rows`` 单源）。
    cancelled 的交付终态（PR merged + Issue closed）与 completed 终态返回 409，
    不改状态、不写会话、不发卡。
    """
    from src.domains.runtime.issues_center import (
        ISSUE_CLOSED_SUPPRESS_REASON, reactivate_issue,
        TERMINAL_DELIVERY_SUPPRESS_REASON)
    from src.kernel.session_manager import db_lock as _dl

    if not is_worker_session(user):
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "仅会话 token（tk_）可调用（Agent 回迁中转/失败态）"})
    if not bound_repo_key(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "会话 token 缺少仓库作用域"})

    with _dl:
        c = _rt_db.cursor()
        c.execute("SELECT id, repo_key, issue_number, status FROM issue WHERE id=?",
                  (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    card_id, repo_key, issue_number, cur_status = row[0], row[1] or "", row[2] or 0, row[3] or ""
    if not session_can_write_repo(user, repo_key):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仓库作用域不匹配"})

    result = reactivate_issue(
        repo_key, issue_number, operator_id=user.get("id") or 0,
        operator=str(user.get("login") or user.get("name") or ""))
    reason = result.get("reason") or ""
    current_status = result.get("status") or cur_status
    _raise_transition_reason_error(reason, "回迁")
    if reason in ("terminal_status", "not_transitionable",
                  TERMINAL_DELIVERY_SUPPRESS_REASON,
                  ISSUE_CLOSED_SUPPRESS_REASON):
        # 各不可回迁情形的兜底动作不同：终态（completed/cancelled）、交付终态抑制
        # （PR merged + Issue closed）、VCS closed 抑制、来源态本就不支持。reactivate
        # 即回迁通道，next_action 不得指向自身。
        raise _issue_transition_conflict(
            reason, current_status, card_id, "",
            f"当前状态 {current_status or '未知'} 不在可回迁来源"
            "（awaiting_input/pending_review/failed/cancelled）内",
            "该状态没有可用的回迁通道，请确认 Issue 当前状态后再处理")
    log.info(f"Issue reactivate: {repo_key}/#{issue_number} issue={card_id} "
             f"status={result.get('status')} changed={result.get('changed')} "
             f"reason={reason or 'ok'} (agent={user.get('agent_type') or '-'})")
    return {"ok": True, "issue_id": card_id,
            "status": result.get("status") or cur_status,
            "changed": bool(result.get("changed")),
            "reason": reason}

@router.post("/{issue_id}/reopen", operation_id="issues_reopen", summary="Reopen completed issue", description="Reverts a mistakenly completed requirement back to processing: clears completed_at/completed_reason and blanks stage so it stops reading as done. Does NOT auto redispatch (re-dispatch from the event page when you want the pipeline to continue). Owner-only, multi-row idempotent; the platform Issue itself is not reopened.")
@audited
def reopen_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT status, repo_key, issue_number, stage, completed_at "
            "FROM issue WHERE id=? AND (user_id=? OR user_id=0)",
            (issue_id, user["id"]))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        cur_status, repo_key, issue_number, cur_stage, prev_completed_at = row[0], row[1], row[2], row[3], row[4]
        if cur_status != "completed":
            raise HTTPException(
                status_code=400,
                detail={"code": 400, "message": "仅已完成需求可回到处理中"})
        if repo_key and issue_number:
            c.execute(
                "UPDATE issue SET status='processing', stage='', completed_at=NULL, "
                "completed_reason=NULL, updated_at=datetime('now') "
                "WHERE repo_key=? AND issue_number=? AND status='completed'",
                (repo_key, issue_number))
        else:
            c.execute(
                "UPDATE issue SET status='processing', stage='', completed_at=NULL, "
                "completed_reason=NULL, updated_at=datetime('now') "
                "WHERE id=? AND status='completed'",
                (issue_id,))
        if c.rowcount == 0:
            _rt_db.rollback()
            raise HTTPException(
                status_code=409,
                detail={"code": 409, "message": "需求状态已变更，请刷新后重试"})
        _rt_db.commit()
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("issue_reopened_from_completed", operator_id=user.get("id", 0) or 0,
                  detail={
                      "repo_key": repo_key,
                      "issue_id": issue_id,
                      "issue_number": issue_number,
                      "from_status": cur_status,
                      "to_status": "processing",
                      "from_stage": cur_stage or "",
                      "to_stage": "",
                      "prev_completed_at": prev_completed_at or "",
                      "auto_redispatch": False,
                  })
    except Exception as _e:
        log.warning(f"issue-reopen: audit log failed (issue={issue_id}): {_e}")
    log.info(f"Issue #{issue_id} reopened completed → processing by user {user.get('id', 0)} "
             f"(stage cleared, no auto redispatch)")
    return {"ok": True, "issue_id": issue_id, "status": "processing", "stage": ""}

def _fetch_pending_issue_row(issue_id: int, user_id):
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number FROM issue WHERE id=? AND (user_id=? OR user_id=0)",
                  (issue_id, user_id))
        return c.fetchone()


@router.post("/{issue_id}/pipeline/trigger", operation_id="issues_trigger_pending_pipeline",
             summary="Trigger pending issue pipeline",
              description="Issue #3621: triggers the pipeline for an issue created with `trigger_pipeline=false` (stage=created), reusing the issue_opened sync trigger path. Idempotent: 409 when stage is not created or the issue already has pipeline events. User-only. Issue #3913 (QA C3): a successful trigger writes an audit log entry (`issue_pipeline_triggered_from_created`, detail carries repo_key/issue_id/issue_number/from_stage=created/to_stage=vod/actor/seq; audit failure only warns and never blocks the trigger).")
@audited
async def trigger_pending_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import trigger_pending_issue_pipeline
    row = await asyncio.to_thread(_fetch_pending_issue_row, issue_id, user["id"])
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number = row[0], row[1]
    if not repo_key or not issue_number:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求缺少仓库/编号，无法触发"})
    result = await trigger_pending_issue_pipeline(
        repo_key, issue_number, actor=(user.get("username") or "").strip(),
        operator_id=user.get("id", 0) or 0, route_issue_id=issue_id)
    return {**result, "issue_id": issue_id}


@router.get("/{issue_id}/pipeline", operation_id="issues_pipeline_detail", summary="Issue pipeline roadmap (by issue.id)", description="Returns the issue pipeline info and event history for the detail page. Issue #539: adds optional business status fields (`issue_stage`/`issue_task_status`/`review_status`, pending_review = awaiting human confirmation) and `sre_result` (task_ref + result_ref with explicit enums) so the detail page distinguishes 'stage execution finished' from 'awaiting review'. Issue #7840: optional query `summary` (default false) returns a compact events/segments projection without duplicate result bodies or long progress strings, and `fields` accepts a comma-separated events.<field>/segments.<field> allowlist; invalid fields return 400 INVALID_FIELDS.")
def get_issue_pipeline_by_id(issue_id: int,
                             summary: bool = Query(False, description=_SUMMARY_QUERY_DESC),
                             fields: str = Query("", description=_FIELDS_QUERY_DESC),
                             user: dict = Depends(require_no_session_token)):
    """获取需求关联的流水线信息和事件历史（详情页展示）。"""
    from src.domains.runtime.event_store import get_events
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    from src.api.session_store import get_issue_stage, get_issue_scene
    with runtime_read(_rt_db) as c:
        c.execute("SELECT repo_key, issue_number, status FROM issue WHERE id=?",
                  (issue_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        repo_key, issue_number, _issue_task_status = row[0], row[1], (row[2] or "")
    guard_repo_read(user, "repo.pipeline.read", repo_key)
    plain_summary, field_selector = _issue_view_options(summary, fields)
    issue_key = f"#{issue_number}" if issue_number else ""
    _scene_tuple = get_issue_scene(repo_key, issue_key)
    _scene_id = (_scene_tuple[0] if _scene_tuple and _scene_tuple[0] else "") or "default"
    _stage_info = get_issue_stage(repo_key, issue_key) if issue_key else None
    _current_stage = (_stage_info or {}).get("stage", "") if _stage_info else ""
    pipe_cfg = get_pipeline_config(_scene_id, repo_key=repo_key)
    nodes = (pipe_cfg or {}).get("nodes", [])
    events = []
    if issue_key:
        events = get_events(repo_key, issue_id=issue_key, limit=30, include_payload=True)
    from src.domains.runtime.pipeline_status import attach_trace_origins, compute_node_statuses

    from src.domains.runtime.pipeline_status import attach_trace_origins_for
    attach_trace_origins_for(_rt_db, None, events, reader=lambda: runtime_read(_rt_db))

    nodes, _ = compute_node_statuses(
        nodes, events, _current_stage, repo_key=repo_key, issue_id=issue_key)
    from src.api.session_store import get_carried_context
    _carried_context = get_carried_context(repo_key, issue_number)
    _source_issue_number = _carried_context.get("source_issue_number", "") if _carried_context else ""

    _has_cross_scene = False
    if issue_key:
        try:
            _has_cross_scene = any(e.get("event_type") == "cross_scene_handoff" for e in events)
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')

    from src.domains.runtime.pipeline_status import (derive_review_status, load_segment_task_refs,
                                         _UNAVAILABLE_TASK_REF, _UNAVAILABLE_RESULT_REF)
    _ev_seqs = [e.get("seq") for e in events if isinstance(e, dict) and e.get("seq")]
    _task_refs = load_segment_task_refs([repo_key], _ev_seqs) if _ev_seqs else {}
    _sre_pair = None
    for _e in reversed(events):
        if (_e.get("agent_type") or "") == "sre":
            _sre_pair = _task_refs.get(_e.get("seq"))
            break
    if _sre_pair:
        _sre_result = {"task_ref": _sre_pair[0], "result_ref": _sre_pair[1]}
    else:
        _sre_result = {"task_ref": dict(_UNAVAILABLE_TASK_REF),
                       "result_ref": dict(_UNAVAILABLE_RESULT_REF)}

    _id_pair = _issue_stage_status_by_id(issue_id)
    _biz_stage, _biz_status = _id_pair if _id_pair is not None else (_current_stage, _issue_task_status)

    from src.domains.runtime.pipeline_status import attach_stall_state, extract_failed_node
    _failed_node, _failed_node_name = extract_failed_node(nodes)
    from src.domains.runtime.scene_name_resolve import resolve_scene_name
    _operator_scene_name = ""
    if isinstance(_carried_context, dict):
        _operator_scene_name = str(_carried_context.get("operator_scene_name") or "")
    _resolved_scene_name, _resolved_scene_name_source = resolve_scene_name(
        _scene_id, repo_key=repo_key, operator_name=_operator_scene_name)
    _out = {
        "scene_id": _scene_id,
        "failed_node": _failed_node,
        "failed_node_name": _failed_node_name,
        "scene_name": _resolved_scene_name,
        "scene_name_source": _resolved_scene_name_source,
        "current_stage": _current_stage,
        "nodes": nodes,
        "events": events,
        "carried_context": _carried_context,
        "source_issue_number": _source_issue_number,
        "has_cross_scene_handoff": _has_cross_scene,
        "issue_stage": _biz_stage,
        "issue_task_status": _biz_status,
        "review_status": derive_review_status(_biz_stage, _biz_status),
        "sre_result": _sre_result,
        "segments": _pipeline_readout([repo_key], str(issue_number), events)["segments"],
    }
    _issue_state = _issue_native_state(repo_key, issue_number)
    attach_stall_state(_out, events, _biz_stage, _biz_status, issue_state=_issue_state)
    try:
        from src.domains.runtime.pipeline_status import attach_observability
        attach_observability(_out, [repo_key], events,
                             issue_state=_issue_state, stage=_biz_stage,
                             task_status=_biz_status)
    except Exception as _obe:
        log.warning(f"issue pipeline observability attach failed: {_obe}")
    return _apply_issue_view(_out, plain_summary, field_selector)

class IssueHandoffBody(BaseModel):
    target_scene_id: str = ""

def _load_issue_repo_scene(issue_id: int) -> tuple[str, int, str]:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number, scene_id FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    _scene_id = (row[2] or "").strip() or "default"
    _raw_num = row[1] if row[1] is not None else 0
    _num_s = str(_raw_num).strip()
    _norm_num = normalize_issue_ident(_raw_num)
    issue_number = int(_norm_num) if _norm_num and _norm_num.isdigit() else _raw_num
    return row[0], issue_number, _scene_id

@router.get("/{issue_id}/handoff/targets", operation_id="issues_handoff_targets",
            summary="List handoff target pipelines for an issue",
            description="Lists available cross-pipeline handoff targets for the issue-center detail view: repo-scoped scenes (permission-filtered), vod node required. Issue #450: the current pipeline is included (self-handoff allowed). Empty list is returned as-is (frontend shows explicit empty hint).")
async def targets_issue(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import get_handoff_targets
    repo_key, issue_number, current_scene_id = _load_issue_repo_scene(issue_id)
    guard_repo_read(user, "repo.issue.read", repo_key)
    out = get_handoff_targets(repo_key, issue_number, current_scene_id)
    return {"issue_id": issue_id, "issue_number": issue_number, "repo_key": repo_key,
            "current_scene_id": out["current_scene_id"], "targets": out["targets"]}

def _a2a_identity(repo_key: str, user: dict | None) -> tuple[str, str]:
    """从 repo_key / 用户派生 A2A payload 的 repository 与 account（handoff 与人工处置共用）。"""
    from src.kernel.repo_key import account_from_repo_key, from_repo_key

    repository = from_repo_key(repo_key)
    account = str((user or {}).get("username") or "").strip()
    if not account:
        account = account_from_repo_key(repo_key) or repository
    return repository, account


async def _dispatch_a2a(agent: str, payload: dict, user: dict | None,
                        force: bool = False) -> dict:
    import json as _rjson
    from src.domains.runtime.routes.webhook import a2a_endpoint, A2AHandoffBody
    _dispatch_user = dict(user or {})
    _dispatch_user["auth_type"] = "jwt"
    _a2a_body = A2AHandoffBody(agent=agent, force=force, payload=payload)
    _res = await a2a_endpoint(None, _a2a_body, _dispatch_user)
    if not isinstance(_res, dict):
        _raw = getattr(_res, "body", b"") or b""
        if isinstance(_raw, memoryview):
            _raw = _raw.tobytes()
        try:
            _res = _rjson.loads(bytes(_raw).decode("utf-8"))
        except Exception:
            _res = {"status": "error", "message": "A2A 返回解析失败"}
    return _res


@router.post("/{issue_id}/handoff", operation_id="issues_handoff",
             summary="Hand off issue to another pipeline",
             description="Hands the issue off to a target pipeline (Issue #337 list-view entry). Backend proxy: validates repo access + target membership (vod required; Issue #450: current pipeline allowed as target), 30s idempotency guard, then reuses the standard A2A cross-pipeline handoff path (a2a_endpoint -> _cross_pipeline_handoff). Result (including 'skipped' interceptions like duplicate_handoff) is passed through to the frontend.")
@audited
async def handoff_issue(issue_id: int, body: IssueHandoffBody,
                        user: dict = Depends(require_no_session_token)):
    import time as _time
    from src.domains.runtime.issues_center import get_handoff_targets

    repo_key, issue_number, current_scene_id = _load_issue_repo_scene(issue_id)
    check_repo_write_access(user, repo_key, "repo.issue.update")

    target_scene_id = (body.target_scene_id or "").strip()
    if not target_scene_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "请选择目标流水线"})
    _targets = get_handoff_targets(repo_key, issue_number, current_scene_id)
    _target_ids = {t["id"] for t in _targets["targets"]}
    if target_scene_id not in _target_ids:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "目标流水线不存在或不可移交（需含 vod 节点且不归属当前仓库）"})

    from src.domains.mgmt.public import get_meta_value, set_meta_value
    _mk = f"issue-handoff:{issue_id}"
    _last = get_meta_value(_mk) or ""
    try:
        _recent = _last and (_time.time() - float(_last)) < 30
    except ValueError:
        _recent = False
    if _recent:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "该需求刚发起过移交，请 30s 后再试"})

    from src.api.session_store import get_carried_context, get_scene_work_branch
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    from src.kernel.handoff_instruction import resolve_issue_handoff_instruction
    _carried = get_carried_context(repo_key, issue_number) or {}
    _carried.setdefault("source_issue_number", issue_number)
    _carried.setdefault("source_scene_id", current_scene_id)
    _src_cfg = get_pipeline_config(current_scene_id, repo_key=repo_key) or {}
    _carried.setdefault("source_scene_name", _src_cfg.get("display_name") or _src_cfg.get("name") or current_scene_id)
    _carried.setdefault(
        "work_branch",
        str(get_scene_work_branch(repo_key, scene_id=current_scene_id)
            or (_src_cfg.get("advanced_options") or {}).get("work_branch") or "").strip())

    _repository, _account = _a2a_identity(repo_key, user)
    _target_cfg = get_pipeline_config(target_scene_id, repo_key=repo_key) or {}
    _handoff_instruction = resolve_issue_handoff_instruction(
        _target_cfg.get("nodes"), _target_cfg.get("advanced_options"))
    _context = (f"用户在需求中心发起跨流水线移交（Issue #{issue_number}）："
                f"目标场景 {target_scene_id}，{_handoff_instruction['instruction']}")

    _res = await _dispatch_a2a("vod", {
        "repository": _repository,
        "account": _account,
        "issue_number": issue_number,
        "pr_number": "",
        "context": _context,
        "target_scene_id": target_scene_id,
        "target_node": "vod",
        "carried_context": _carried,
        "target_assignee": "",
        "engine_config": None,
    }, user)

    set_meta_value(_mk, str(_time.time()))
    log.info(f"[issue-handoff] issue_id={issue_id} #{issue_number} → scene={target_scene_id} "
             f"by={user.get('username', '')}: {_res}")
    return _res


class IssueTerminalDispositionBody(BaseModel):
    action: str = ""
    carrier_pr: int = 0
    target_agent: str = ""
    reason: str = ""


def _audit_terminal_disposition(user: dict, repo_key: str, issue_number, action: str,
                                by: str, carrier_pr: int, target_agent: str,
                                ok: bool, blocked: str = "", dispatch_seq: int = 0) -> None:
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("issue_terminal_disposition",
                  operator_id=user.get("id", 0) or 0,
                  detail={"repo_key": repo_key, "issue_number": issue_number,
                          "action": action, "by": by, "carrier_pr": int(carrier_pr or 0),
                          "target_agent": target_agent, "ok": bool(ok),
                          "blocked": blocked, "dispatch_seq": int(dispatch_seq or 0)})
    except Exception as e:
        log.warning(f"[terminal-disposition] audit failed #{issue_number}: {e}")


@router.post("/{issue_id}/terminal-disposition", operation_id="issues_terminal_disposition",
             summary="Dispose a folded issue whose carrier PR is terminal",
             description="Issue #2816: manual disposition for a folded issue whose carrier PR is marked needs-human-terminal (CONFLICT_SCOPE=intersect). Actions: new_carrier (carrier_pr required; resumes processing/coding and force-dispatches), reassign (target_agent required; force-dispatches to that agent), close (converges the issue via confirm-done). Bypasses the terminal dispatch guard only for this manual action.")
@audited
async def issue_terminal_disposition(issue_id: int, body: IssueTerminalDispositionBody,
                                     user: dict = Depends(require_no_session_token)):
    from src.api.terminal_disposition import (
        clear_carrier_override, clear_manual_override, close_issue,
        record_disposition, resume_issue, set_carrier_override,
        set_manual_override, validate_disposition)
    from src.api.a2a_terminal_guard import clear_cache

    repo_key, issue_number, _scene = _load_issue_repo_scene(issue_id)
    check_repo_write_access(user, repo_key, "repo.issue.close")

    action = (body.action or "").strip().lower()
    _err = validate_disposition(action, body.carrier_pr, body.target_agent)
    if _err:
        raise HTTPException(status_code=400, detail={"code": 400, "message": _err})

    _repository, _account = _a2a_identity(repo_key, user)
    _by = user.get("username") or ""
    _reason = re.sub(r"\s+", " ", (body.reason or "")).strip()[:200]

    if action == "close":
        affected = close_issue(repo_key, issue_number,
                               confirmed_by=f"terminal_disposition:{_by or 'manual'}")
        record_disposition(repo_key, issue_number, action,
                           {"by": _by, "ok": bool(affected), "affected": affected})
        _audit_terminal_disposition(user, repo_key, issue_number, action, _by, 0, "",
                                    bool(affected))
        clear_manual_override(repo_key, issue_number)
        clear_carrier_override(repo_key, issue_number)
        clear_cache(repo_key, issue_number)
        return {"status": "ok" if affected else "blocked", "action": action,
                "issue_number": issue_number, "closed": bool(affected)}

    from src.api.pipeline_constants import RESUMABLE_ISSUE_STATUSES
    from src.domains.runtime.issues_center import get_issue_lifecycle_status
    _cur_status = get_issue_lifecycle_status(repo_key, issue_number)
    if _cur_status not in RESUMABLE_ISSUE_STATUSES:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": (f"需求当前状态为 {_cur_status or '未知'}，已收敛单据不支持 {action}；"
                        "如需结束本单请使用 close")})

    _target_agent = ("coding" if action == "new_carrier"
                     else (body.target_agent or "").strip().lower())
    _carrier_pr = int(body.carrier_pr) if action == "new_carrier" else 0
    _resumed = resume_issue(repo_key, issue_number,
                            stage=_target_agent, owner_agent=_target_agent)
    if not _resumed:
        record_disposition(repo_key, issue_number, action, {
            "by": _by, "carrier_pr": _carrier_pr, "blocked": "not_resumable"})
        _audit_terminal_disposition(user, repo_key, issue_number, action, _by,
                                    _carrier_pr, _target_agent, False,
                                    blocked="not_resumable")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": "需求已收敛或状态已变更，未恢复派发；请刷新状态后改用 close"})
    if action == "new_carrier":
        set_carrier_override(repo_key, issue_number, _carrier_pr)
    set_manual_override(repo_key, issue_number, action, _carrier_pr, _by)
    clear_cache(repo_key, issue_number)

    _context = (f"人工处置终态载体单[compensated_by=manual:{_by}]：action={action}"
                + (f"，新载体 PR #{_carrier_pr}" if action == "new_carrier" else "")
                + "。请基于新载体/人工指定继续推进。"
                + (f" 处置说明：{_reason}" if _reason else ""))

    _res = await _dispatch_a2a(_target_agent, {
        "repository": _repository,
        "account": _account,
        "issue_number": issue_number,
        "pr_number": _carrier_pr if action == "new_carrier" else "",
        "carrier_pr": _carrier_pr,
        "context": _context,
    }, user, force=True)
    record_disposition(repo_key, issue_number, action, {
        "by": _by, "carrier_pr": _carrier_pr,
        "target_agent": _target_agent, "reason": _reason,
        "dispatch_seq": _res.get("seq") if isinstance(_res, dict) else 0,
    })
    _audit_terminal_disposition(user, repo_key, issue_number, action, _by, _carrier_pr,
                                _target_agent, True,
                                dispatch_seq=int((_res.get("seq") if isinstance(_res, dict) else 0) or 0))
    log.info(f"[terminal-disposition] issue_id={issue_id} #{issue_number} action={action} "
             f"by={_by}: {_res}")
    _out = dict(_res) if isinstance(_res, dict) else {}
    _out.update({"action": action, "issue_number": issue_number,
                 "target_agent": _target_agent,
                 "disposition": {"by": _by, "carrier_pr": _carrier_pr,
                                 "reason": _reason}})
    return _out


@router.get("/{issue_id}/clarifications", operation_id="issues_clarifications", summary="Issue clarification history", description="Fetches the agent's clarification messages for the Issue.")
def get_issue_clarifications(issue_id: int, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import _get_task_issue_info, _find_agent_task_ids
    from src.kernel.session_manager import db, db_lock
    info = _get_task_issue_info(issue_id)
    if not info:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number, conv_id = info
    if str(user.get("auth_type") or "") == "api_key":
        guard_repo_read(user, "repo.comment.read", repo_key)
    agent_task_ids = _find_agent_task_ids(repo_key, issue_number)
    messages = []
    if agent_task_ids:
        import json as _json
        with db_lock:
            c = _rt_db.cursor()
            placeholders = ",".join("?" * len(agent_task_ids))
            c.execute(
                f"SELECT task_id, seq, type, tool, content, input_json, created_at "
                f"FROM task_messages WHERE task_id IN ({placeholders}) "
                f"AND type IN ('text','reasoning','error','tool_use') "
                f"ORDER BY created_at DESC LIMIT 50",
                agent_task_ids)
            rows = c.fetchall()
        for r in reversed(rows):
            msg = {"task_id": r[0], "seq": r[1], "type": r[2], "tool": r[3] or "",
                   "content": r[4] or "", "created_at": normalize_event_time(r[6])}
            if r[5]:
                try:
                    msg["input"] = _json.loads(r[5])
                except Exception:
                    msg["input"] = r[5]
            messages.append(msg)
    conv_messages = []
    if conv_id:
        from src.kernel.session_manager import get_messages
        conv_messages = get_messages(conv_id, limit=30)
    from src.kernel.repo_key import issue_web_url
    return {"messages": messages, "conversation_id": conv_id,
            "issue_url": issue_web_url(repo_key, issue_number)}

@router.post("/{issue_id}/awaiting-input", operation_id="issues_awaiting-input",
             summary="Agent declares issue awaiting-input (待澄清)",
             description="vod/issue agent (or any agent_type in the issue's bound scene nodes, Issue #655) explicitly declares this issue needs user input: atomically moves active/processing/pending_review -> awaiting-input, writes the clarification questions to the task conversation and sends a static Feishu card. Session-only (tk_), repo scope must match the issue. Colocated with issues clarify (user reply) / issues clarifications (history). Idempotent when already awaiting_input: 200 ok:true changed:false reason=already_awaiting_input. Non-transitionable states fail distinguishably with 409 ok:false: reason=terminal_status for completed/cancelled, reason=not_transitionable for other states (e.g. failed). The failing branch echoes current_status, lists allowed_transitions derived from the transition matrix (including the processing landing of the terminal reopen/reactivate channel), and gives a reason-specific next_action (failed->`grape issues reactivate`, completed->`grape issues reopen`, cancelled->`grape issues reactivate`) with no side effects (status unchanged, no conversation write, no card). reopen is user/maintainer-only; reactivate is callable by the worker session token (tk_), so a cancelled issue can be recovered without human intervention. Parameter/data failures never report success: missing repo/issue -> 400, unknown issue -> 404, internal error -> 500.",
             responses={
                 200: {"description": "ok:true; changed:true status=awaiting_input on real transition, or changed:false reason=already_awaiting_input when idempotently already waiting."},
                 400: {"description": "missing repo scope/issue number, no transition attempted"},
                 404: {"description": "issue card or VCS issue does not exist"},
                 409: {"description": "ok:false; reason=terminal_status|not_transitionable, current_status echoes the real status; allowed_transitions lists the target statuses reachable from current_status, derived from the transition matrix plus the processing landing of the terminal reopen/resume channel; next_action gives the reason-specific command (reactivate for session callers, reopen/resume for user/maintainer); no side effects (status unchanged, no conversation write, no card).",
                       "content": {"application/json": {"schema": {
                           "type": "object",
                           "properties": {"detail": {
                               "type": "object",
                               "properties": {
                                   "code": {"type": "integer", "example": 409},
                                   "ok": {"type": "boolean", "example": False},
                                   "reason": {"type": "string",
                                              "enum": ["terminal_status", "not_transitionable"]},
                                   "current_status": {"type": "string"},
                                   "allowed_transitions": {"type": "array",
                                                           "items": {"type": "string"}},
                                   "next_action": {"type": "string"},
                                   "message": {"type": "string"},
                                   "suggestion": {"type": "string"}}}}}}}},
                 500: {"description": "internal transition error; no state written, ok is never true"},
             })
@audited
async def issue_awaiting_input(issue_id: int, body: TaskAwaitingInputBody,
                               user: dict = Depends(get_current_user_or_api_key)):
    """vod/issue agent 显式声明「待澄清」（澄清三件套之 Agent 发起）。

    - 从 `/api/tasks/awaiting-input` 迁移而来（issue-explicit-awaiting-input-api-design.md）：awaiting-input
      **只改 issue 状态、与任务生命周期正交（C 单信号）**，故归属 /api/issues/{issue_id}。
    - 仅会话通道（tk_）：URL {issue_id} 定位需求 + 会话 `(repo_key, agent_type)` 作用域校验（与 notify 同源信任模型）。
    - 不终态化、不钉住 task；任务随引擎流结束由 finalize_by_stream_end 照常收尾。
    - **不做**：不触发 ChatAgent / 不执行 opencode / 不注入用户个人 token（§十）。
    """
    from src.domains.runtime.issues_center import (declare_issue_awaiting_input,
                                       issue_transition_targets)
    from src.kernel.session_manager import db_lock as _dl

    questions = str(body.questions or "").strip()
    if not questions:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "questions 必填（本次需澄清的问题）",
            "example": {"questions": ["问题1", "问题2"]},
            "example_string": {"questions": "问题1；问题2"},
        })
    if not is_worker_session(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅会话 token（tk_）可调用（Agent 执行期声明待澄清）"})
    session_repo = user.get("repo_key") or ""
    session_agent = user.get("agent_type") or ""
    if not session_repo:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "会话 token 缺少仓库作用域"})
    if session_agent not in ("vod", "issue"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": f"agent_type={session_agent} 不在本接口范围（仅 vod/issue 可声明待澄清）"})

    with _dl:
        c = _rt_db.cursor()
        c.execute("SELECT id, repo_key, issue_number, assignee, user_id, title, status, scene_id "
                  "FROM issue WHERE id=?", (issue_id,))
        irow = c.fetchone()
    if not irow:
        _fb_num = native_issue_number(getattr(body, "issue_number", 0) or 0)
        if is_actionable_issue_number(_fb_num):
            from src.kernel.repo_key import to_repo_key as _trk
            _fb_repo = _trk(session_repo)
            with _dl:
                c = _rt_db.cursor()
                c.execute("SELECT id, repo_key, issue_number, assignee, user_id, title, status, scene_id FROM issue "
                          "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                          (_fb_repo, _fb_num))
                irow = c.fetchone()
            if not irow:
                from src.domains.runtime.pipeline.event_pipeline import fetch_issue_via_vcs
                _st, _data = fetch_issue_via_vcs(_fb_repo, str(_fb_num))
                if _st == "exists":
                    from src.domains.runtime.issues_center import ensure_issue_task
                    _fb_id = ensure_issue_task(_fb_repo, _fb_num,
                                               title=str((_data or {}).get("title", "") or ""),
                                               event_type="issue_opened")
                    with _dl:
                        c = _rt_db.cursor()
                        c.execute("SELECT id, repo_key, issue_number, assignee, user_id, title, status, scene_id FROM issue "
                                  "WHERE id=?", (_fb_id,))
                        irow = c.fetchone()
                elif _st == "missing":
                    raise HTTPException(status_code=404, detail={
                        "code": 404, "reason": "issue_not_found",
                        "message": f"Issue #{_fb_num} 不存在（GitCode 侧无此 Issue，可能已删除）",
                        "suggestion": "确认 Issue 编号；已删除的 Issue 属预期 404"})
        if not irow:
            raise HTTPException(status_code=404, detail={
                "code": 404, "reason": "internal_card_missing",
                "message": "需求不存在：内部需求库无该卡片行（同步未落或时序未到，且未能按 issue_number 兜底）",
                "hint": "awaiting-input 需传需求卡片 id（GRAPE_ISSUE_ID，issue 表主键），非 Issue number；"
                        "可先 grape issues detail --number $ISSUE_NUMBER --json-out 取 id；"
                        "卡片缺行时可在 body 附 issue_number（GitCode 侧编号）触发兜底补建（Issue #667）"})
    issue_card_id, repo_key, issue_number = irow[0], irow[1] or "", irow[2] or 0
    cur_status = irow[6] or ""
    scene_id = irow[7] or ""
    _require_issue_agent_scope(session_repo, session_agent, repo_key, scene_id,
                               action_label="声明待澄清")

    # Issue #5454 复审：等待态迁移只保留一份实现，路由与流水线失败收口
    # 共用 issues_center.declare_issue_awaiting_input（含会话 id 补齐与卡片通知）。
    result = declare_issue_awaiting_input(
        repo_key, issue_number, questions, notify=True, issue_id=issue_card_id,
        actor=session_agent, reason=(getattr(body, "reason", "") or "").strip())
    reason = result.get("reason") or ""
    current_status = result.get("current_status") or (result.get("status") or cur_status)
    _raise_transition_failure(reason, issue_card_id=issue_card_id,
                              message_prefix="不可置 awaiting-input")
    if reason in ("terminal_status", "not_transitionable"):
        # 不可迁移态：无副作用（状态不变、未写会话、未发卡片），显式 409 供调用方判别。
        suggestion, required_scope = _issue_recovery_guidance(issue_card_id, current_status)
        from src.domains.runtime.issues_center import issue_transition_targets
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "ok": False,
            "reason": reason,
            "current_status": current_status,
            "allowed_transitions": list(issue_transition_targets(current_status)),
            "next_action": suggestion,
            "required_scope": required_scope,
            "message": _transition_rejected_message(
                current_status, "不可置 awaiting-input", required_scope),
            "suggestion": suggestion,
        })
    _raise_transition_reason_error(reason, "声明待澄清")
    if reason in ("terminal_status", "not_transitionable"):
        # 不可迁移态：无副作用（状态不变、未写会话、未发卡片），显式 409 供调用方判别。
        # 可迁目标由迁移矩阵派生；next_action 指向该状态的唯一迁移通道。
        if "processing" in issue_transition_targets(current_status):
            _next = f"grape issues reactivate --issue_id {issue_card_id}"
            _message = (f"当前状态 {current_status or '未知'} 不可置 awaiting-input；"
                        "需先重新激活任务后再声明待澄清")
            _suggestion = ("failed 等可先经 `grape issues reactivate` 或流水线重派"
                           "重新激活任务")
        else:
            _next = ""
            _message = f"当前状态 {current_status or '未知'} 不可置 awaiting-input"
            _suggestion = "该状态没有可用的迁移通道，请确认 Issue 当前状态后再处理"
        raise _issue_transition_conflict(
            reason, current_status, issue_card_id, _next, _message, _suggestion)
    log.info(f"Issue awaiting-input: {repo_key}/#{issue_number} -> {result.get('status') or 'awaiting_input'} "
             f"issue={issue_card_id} changed={result.get('changed')} reason={reason or 'ok'} "
             f"(agent={session_agent}, questions={questions[:60]})")
    return {"ok": True, "issue_id": issue_card_id,
            "status": result.get("status") or "awaiting_input",
            "changed": bool(result.get("changed")),
            "reason": reason}


def _require_worker_session_scope(user: dict, *, action_label: str) -> tuple[str, str]:
    """校验会话 token（tk_）与仓库作用域，返回 (repo_key, agent_type)。"""
    if not is_worker_session(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": f"仅会话 token（tk_）可调用（{action_label}）"})
    session_repo = user.get("repo_key") or ""
    if not session_repo:
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "会话 token 缺少仓库作用域"})
    return session_repo, user.get("agent_type") or ""


def _require_issue_agent_scope(session_repo: str, session_agent: str,
                               repo_key: str, scene_id: str, *,
                               action_label: str) -> None:
    """需求仓库作用域与绑定场景节点 agent_type 放行校验（awaiting-input/reactivate 共用）。"""
    from src.kernel.repo_key import to_repo_key
    if to_repo_key(repo_key) != to_repo_key(session_repo):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "仓库作用域不匹配"})
    if session_agent not in ("vod", "issue") and session_agent not in _scene_agent_allowlist(repo_key, scene_id):
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": f"agent_type={session_agent} 不在该需求绑定场景节点（仅 vod/issue 或场景节点可{action_label}）"})


def _issue_recovery_guidance(issue_card_id: int, current_status: str) -> tuple[str, str]:
    """409 恢复指引：返回（可直接执行的纯命令参数, 所需调用身份）。"""
    if current_status == "failed":
        return (f"grape issues reactivate --issue_id {issue_card_id} "
                f"--json '{{\"reason\":\"retry awaiting-input after reactivate\"}}'",
                "session_only")
    if current_status == "pending_review":
        return (f"grape issues review-reject --issue_id {issue_card_id} "
                f"--json '{{\"target\":\"awaiting_input\",\"reason\":\"move to awaiting_input\"}}'",
                "session_only")
    if current_status == "completed":
        return f"grape issues reopen --issue_id {issue_card_id}", "user_only"
    if current_status == "cancelled":
        return f"grape issues resume --issue_id {issue_card_id}", "user_only"
    return f"grape issues status get --issue_id {issue_card_id}", "dual"


def _transition_rejected_message(current_status: str, action: str, required_scope: str) -> str:
    """构造不可迁移 409 的 message，明确会话 token 是否可执行恢复命令。"""
    base = f"当前状态 {current_status or '未知'} {action}"
    if "awaiting-input" in action:
        base += "；需先重新激活/恢复后再声明待澄清"
    if required_scope == "user_only":
        return f"{base}；恢复命令需用户/维护者 token（grape_/JWT），tk_ 会话不可执行"
    return f"{base}；可在会话内按 suggestion 执行恢复"


def _raise_transition_failure(reason: str, *, issue_card_id: int, message_prefix: str) -> None:
    """把状态迁移的异常/缺失分支收口为非成功 HTTP 响应（Issue #7539）。"""
    if reason == "error":
        raise HTTPException(status_code=500, detail={
            "code": 500,
            "ok": False,
            "reason": "error",
            "message": f"需求状态迁移内部错误，未改变状态（{message_prefix}）",
        })
    if reason == "issue_not_found":
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "reason": "issue_not_found",
            "message": f"需求不存在（issue_id={issue_card_id}）",
        })
    if reason == "missing_repo_or_issue":
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "ok": False,
            "reason": "missing_repo_or_issue",
            "message": "缺少 repo/issue 标识，未执行状态迁移",
        })


class _IssueReactivateBody(BaseModel):
    reason: str = ""


@router.post("/{issue_id}/recover-failed", operation_id="issues_recover_failed",
             summary="Agent reactivates failed issue (失败自动恢复为处理中)",
             description="Issue #7539: session-only (tk_) recovery entry for a failed requirement: atomically moves failed -> processing without dispatching, clearing stage/owner_agent and completed_* fields, reusing awaiting-input's session scope check (repo must match the issue, agent_type is vod/issue or belongs to the issue's bound scene nodes). Writes an admin_action audit event with prev_status/actor/reason. Idempotent: already active/processing returns ok:true changed:false with reason=already_processing|already_active and no duplicate event; completed/cancelled return 409 reason=terminal_status; other states return 409 reason=not_transitionable, both with an executable suggestion and required_scope (user_only for reopen/resume, session_only for session-usable commands). Internal transition errors return 500 with ok:false and never report success.")
async def issue_reactivate(issue_id: int, body: _IssueReactivateBody | None = None,
                           user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.issues_center import reactivate_issue_from_failed
    from src.kernel.session_manager import db_lock as _dl

    session_repo, session_agent = _require_worker_session_scope(
        user, action_label="恢复失败任务")

    with _dl:
        c = _rt_db.cursor()
        c.execute("SELECT id, repo_key, issue_number, status, scene_id FROM issue WHERE id=?",
                  (issue_id,))
        irow = c.fetchone()
    if not irow:
        raise HTTPException(status_code=404, detail={
            "code": 404, "reason": "issue_not_found",
            "message": f"需求不存在（issue_id={issue_id}）",
            "suggestion": "确认需求卡片 id（GRAPE_ISSUE_ID）；可用 grape issues detail --json-out 取 id"})
    issue_card_id, repo_key, issue_number = irow[0], irow[1] or "", irow[2] or 0
    cur_status, scene_id = irow[3] or "", irow[4] or ""
    _require_issue_agent_scope(session_repo, session_agent, repo_key, scene_id,
                               action_label="调用 reactivate")

    result = reactivate_issue_from_failed(
        repo_key, issue_number, issue_id=issue_card_id,
        actor=session_agent, reason=((body.reason if body else "") or "").strip())
    reason = result.get("reason") or ""
    current_status = result.get("current_status") or (result.get("status") or cur_status)
    _raise_transition_failure(reason, issue_card_id=issue_card_id,
                              message_prefix="不可 reactivate（仅 failed 可恢复为 processing）")
    if reason in ("terminal_status", "not_transitionable"):
        suggestion, required_scope = _issue_recovery_guidance(issue_card_id, current_status)
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "ok": False,
            "reason": reason,
            "current_status": current_status,
            "required_scope": required_scope,
            "message": _transition_rejected_message(
                current_status, "不可 reactivate（仅 failed 可恢复为 processing）", required_scope),
            "suggestion": suggestion,
        })
    log.info(f"Issue reactivate: {repo_key}/#{issue_number} issue={issue_card_id} "
             f"changed={result.get('changed')} status={result.get('status')} "
             f"reason={reason or 'ok'} (agent={session_agent})")
    return {"ok": True, "issue_id": issue_card_id,
            "status": result.get("status") or current_status,
            "changed": bool(result.get("changed")),
            "reason": reason}


def _takeover_review_context(user: dict, cursor) -> dict:
    _sk = str(user.get("session_key") or "")
    _prefix = "takeover:"
    if not _sk.startswith(_prefix):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "接管 token 缺少接管会话标识，不能做 review 决策"})
    _task_id = _sk[len(_prefix):]
    _uid = str(user.get("id") or "").strip()
    if not _task_id or not _uid or _uid == "0":
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "接管 token 缺少用户/任务标识，review 决策被拒绝"})
    try:
        cursor.execute(
            "SELECT id, task_id, repo_key, issue_id, agent_type, status FROM takeover_sessions "
            "WHERE task_id=? AND user_id=? ORDER BY created_at DESC LIMIT 1", (_task_id, _uid))
        _r = cursor.fetchone()
    except Exception:
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "接管会话不存在，review 决策被拒绝"})
    if not _r:
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "接管会话不存在，review 决策被拒绝"})
    if str(_r[5] or "") != "active":
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "接管会话已结束，review 决策被拒绝"})
    return {"session_id": _r[0], "task_id": _r[1], "repo_key": _r[2] or "",
            "issue_id": _r[3] or "", "agent_type": _r[4] or ""}


def _review_forbidden(error_code: str, message: str, next_step: str,
                      **extra) -> HTTPException:
    detail = {"code": 403, "error_code": error_code, "reason": error_code,
              "message": message, "next_step": next_step}
    detail.update(extra)
    return HTTPException(status_code=403, detail=detail)


def _session_devops_issue(issue_id: int, user: dict, allow_takeover_review: bool = False,
                          owner_gate_exempt_agents: tuple = ()) -> dict:
    from src.kernel.session_manager import db as _db, db_lock as _dl
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    if is_takeover_session(user) and not allow_takeover_review:
        raise _review_forbidden(
            "takeover_review_only",
            "仅会话 token（tk_）可调用（tko_ 能力仅覆盖 review-pass/reject 审核决策）",
            "待审核点置位请改用任务会话（tk_）调用 pending-review；接管 token 只用于 "
            "review-pass / review-reject 审核决策。")
    if not has_capability(user, REPO_SESSION):
        raise _review_forbidden(
            "repo_session_required",
            "仅会话 token（tk_）或接管 token（tko_）可调用（Agent 执行期 / 端云接管）",
            "使用 Agent 任务会话 token 调用；API Key / Web 登录不具备仓库会话能力。")
    if not has_scope(user, REVIEW_ACTION):
        raise _review_forbidden(
            "review_scope_denied",
            "会话 token 缺少 review:decide 动作 scope",
            "改用具备 review:decide 动作 scope 的会话 token 调用 pending-review；"
            "确认会话签发时已登记 REVIEW_ACTION。")
    if is_takeover_session(user):
        _tko = _takeover_review_context(user, _db.cursor())
        try:
            from src.domains.runtime import public as _rt_finish
            if _rt_finish.takeover_finish_requested_any(str(_tko.get("task_id") or "")):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "takeover_finish_pending_read_only",
                    "message": "接管已申请 finish，等待用户确认；确认前不能再做 review 决策"})
        except HTTPException:
            raise
        except Exception as e:
            log.warning("takeover review finish check failed: %s", e)
        _tko_repo = str(_tko.get("repo_key") or "")
        _tko_issue = str(_tko.get("issue_id") or "").lstrip("#").strip()
        _tko_agent = str(_tko.get("agent_type") or "") or (user.get("agent_type") or "")
        if _tko_agent not in _DEV_OPS_AGENTS:
            raise _review_forbidden(
                "agent_not_devops",
                f"接管会话 agent_type={_tko_agent} 不在本接口范围（devops agent）",
                f"使用 devops 流水线 Agent（{'/'.join(_DEV_OPS_AGENTS)}）的任务会话调用。")
        with _dl:
            c = _db.cursor()
            c.execute("SELECT id, repo_key, issue_number, assignee, user_id, title, status, stage, owner_agent "
                      "FROM issue WHERE id=?", (issue_id,))
            _r = c.fetchone()
        if not _r:
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"需求不存在（issue_id={issue_id}）"})
        if to_repo_key(_tko_repo) != to_repo_key(_r[1] or ""):
            raise _review_forbidden(
                "repo_scope_mismatch",
                "仓库作用域不匹配（接管会话）",
                "用与目标 Issue 同仓的接管会话调用；跨仓写入需要该仓的独立任务会话。",
                expected_repository=to_repo_key(_r[1] or ""),
                actual_repository=to_repo_key(_tko_repo))
        if _tko_issue and _tko_issue != str(_r[2] or "").lstrip("#").strip():
            raise _review_forbidden(
                "takeover_issue_mismatch",
                f"该接管 token 仅限本 issue（#{_tko_issue or '?'}），不能操作 "
                f"#{str(_r[2] or '').lstrip('#').strip() or '?'}",
                "接管 token 绑定的是另一条 Issue；请对该 Issue 使用其自身的接管会话。",
                expected_issue_number=_tko_issue,
                actual_issue_number=str(_r[2] or "").lstrip("#").strip())
        _owner = str(_r[8] or "").strip().lower()
        if _owner in _DEV_OPS_AGENTS and _owner != "vod" and _owner != _tko_agent:
            raise HTTPException(status_code=403,
                                detail=_review_owner_mismatch_detail(
                                    _owner, _tko_agent, _r[2]))
        return {"id": _r[0], "repo_key": _r[1], "issue_number": _r[2],
                "assignee": _r[3], "user_id": _r[4], "title": _r[5], "status": _r[6],
                "stage": _r[7], "owner_agent": _r[8] or "",
                "auth_type": TAKEOVER,
                "takeover": _tko}
    _agent = user.get("agent_type") or ""
    if _agent not in _DEV_OPS_AGENTS:
        raise _review_forbidden(
            "agent_not_devops",
            f"agent_type={_agent} 不在本接口范围（devops agent）",
            f"使用 devops 流水线 Agent（{'/'.join(_DEV_OPS_AGENTS)}）的任务会话调用。")
    _repo = user.get("repo_key") or ""
    if not _repo:
        raise _review_forbidden(
            "repo_scope_missing",
            "会话 token 缺少仓库作用域",
            "使用已绑定目标仓库的任务会话 token 调用。")
    with _dl:
        c = _rt_db.cursor()
        c.execute("SELECT id, repo_key, issue_number, assignee, user_id, title, status, stage, owner_agent "
                  "FROM issue WHERE id=?", (issue_id,))
        _r = c.fetchone()
    if not _r:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    if _r[1] and to_repo_key(_r[1]) != to_repo_key(_repo):
        raise _review_forbidden(
            "repo_scope_mismatch",
            "仓库作用域不匹配",
            "用与目标 Issue 同仓的任务会话调用；跨仓写入需要该仓的独立任务会话。",
            expected_repository=to_repo_key(_r[1] or ""),
            actual_repository=to_repo_key(_repo))
    _owner = str(_r[8] or "").strip().lower()
    _agent_l = str(_agent).strip().lower()
    if (_owner in _DEV_OPS_AGENTS and _owner != "vod"
            and _owner != _agent_l and _agent_l not in owner_gate_exempt_agents):
        raise HTTPException(status_code=403,
                            detail=_review_owner_mismatch_detail(
                                _owner, _agent_l, _r[2]))
    return {"id": _r[0], "repo_key": _r[1], "issue_number": _r[2], "assignee": _r[3] or "",
            "user_id": _r[4] or 0, "title": _r[5] or "", "status": _r[6] or "",
            "stage": _r[7] or "", "owner_agent": _r[8] or ""}

# ===== （ 移植）：pending-review 的 issue_id 前置校验（空/非法 → 400，不再误导性 405/422）=====

_INVALID_ISSUE_ID_MSG = "invalid issue_id"


def _invalid_issue_id() -> HTTPException:
    return HTTPException(status_code=400,
                         detail={"code": 400, "message": _INVALID_ISSUE_ID_MSG})


def _require_numeric_issue_id(request: Request) -> None:
    _raw = str((request.path_params or {}).get("issue_id", "") or "")
    if re.fullmatch(r"[0-9]+", _raw):
        return
    if _parse_pr_pseudo_issue_id(_raw) is not None:
        return
    raise _invalid_issue_id()


# Issue #7223：可登记审核点质疑的审查参与方。范围窄于 devops 全集：vod 是编排角色，
# 不参与审查判据；qa/sre/issue/coding 都可能在审查中提出 Critical/Required 质疑。
_REVIEW_PARTICIPANT_AGENTS = ("qa", "sre", "issue", "coding")
_REVIEW_POINT_PR_RE = re.compile(r"PR\s*#?\s*(\d+)", re.IGNORECASE)


def _review_point_pr_number(*texts) -> str:
    """从质疑摘要/参考文本里取首个 PR 号，用于通知与事件留证。"""
    for _text in texts:
        _m = _REVIEW_POINT_PR_RE.search(str(_text or ""))
        if _m:
            return _m.group(1)
    return ""


def _audit_review_point_outcome(repo_key: str, issue_number, agent_type: str,
                                review_points: str, references: str, *,
                                outcome: str, owner: str = "", reason: str = "") -> None:
    """Issue #7223：审核点登记与拒绝两条路径都落 events 留证。

    outcome=registered 表示质疑已写入审核点快照；outcome=denied 表示调用方越权
    或无法登记（reason 记录判据，如 review_owner_mismatch）。写失败只告警，
    不改变已发生的业务结果。
    """
    _num = str(issue_number or "").lstrip("#").strip()
    if not repo_key or not _num:
        return
    try:
        from src.domains.runtime.event_store import append_event
        _pr = _review_point_pr_number(references, review_points)
        if outcome == "registered":
            _title = "审核点登记"
            _summary = f"{agent_type} 登记审核点质疑" + (f"（PR #{_pr}）" if _pr else "")
        else:
            _title = "审核点登记被拒"
            _summary = f"{agent_type} 登记审核点质疑被拒（{reason or 'denied'}）" + (
                f"；owner={owner}" if owner else "")
        append_event(
            repo_key, "review_point", title=_title, issue_id=f"#{_num}",
            agent_type=agent_type, source="api", actor=agent_type, summary=_summary,
            payload={"action": outcome, "agent_type": agent_type,
                     "issue_number": _num, "pr_number": _pr, "owner": owner,
                     "reason": reason, "review_points": review_points[:1000],
                     "references": references[:1000]},
            status="completed", result=_summary)
    except Exception as _e:  # noqa: BLE001 - 留证失败不阻断业务路径
        log.warning(f"[review-points] audit failed {repo_key}#{_num}: {_e}")


def _notify_review_point_outcome(repo_key: str, issue_number, agent_type: str,
                                 review_points: str, references: str, *,
                                 outcome: str, owner: str = "", reason: str = "") -> None:
    """Issue #7223：登记/拒绝都向 Issue 归属人发一次飞书通知（best-effort）。"""
    _num = str(issue_number or "").lstrip("#").strip()
    if not repo_key or not _num or not _num.isdigit():
        return
    try:
        from src.domains.runtime.issues_center import _resolve_notify_uid
        from src.domains.runtime.im.notify import enqueue_user_notify
        _uid = _resolve_notify_uid(repo_key, int(_num))
        if not _uid:
            return
        _pr = _review_point_pr_number(references, review_points)
        _pr_text = f" · PR #{_pr}" if _pr else ""
        if outcome == "registered":
            _text = (f"审查参与方 {agent_type} 登记了审核点质疑{_pr_text}：\n\n{review_points}"
                     + (f"\n\n参考: {references}" if references else ""))
        else:
            _text = (f"审查参与方 {agent_type} 登记审核点质疑{_pr_text}被拒（{reason or 'denied'}）；"
                     f"当前待审核节点 owner={owner or '未指定'}。\n\n{review_points}")
        enqueue_user_notify(
            _uid, "pending_review", _text, repo_key=repo_key, issue_number=int(_num),
            dedupe=False,
            card_fields=[("👤 登记人", agent_type), ("📝 质疑摘要", review_points[:200])])
    except Exception as _e:  # noqa: BLE001 - 通知失败有 events 留证兜底
        log.warning(f"[review-points] notify failed {repo_key}#{_num}: {_e}")


# 空 issue_id 形态：`/api/issues//pending-review`（prefix + "//pending-review"）——
# 路径段为空时 `/{issue_id}/pending-review` 模板不匹配，需独立条目才能给出 400 而非 SPA 兜底 405。
# 不进契约（include_in_schema=False）：它不是新增对外能力，只是同一端点的非法入参响应。
@router.post("//pending-review", include_in_schema=False,
             summary="issues pending-review with empty issue_id → 400 invalid issue_id")
@audited
async def issue_pending_review_empty_id():
    raise _invalid_issue_id()


def _set_pr_pseudo_pending_review(pr_info: dict, body: TaskPendingReviewBody, user: dict,
                                  resolved_as: str = "pr_ticket") -> dict:
    from src.domains.runtime.issues_center import (ensure_pr_subscription_card,
                                       _set_issue_pending_review_with_prior)
    from src.domains.runtime.pipeline_status import derive_review_status

    _repo = str(user.get("repo_key") or "")
    if not _repo:
        raise _review_forbidden(
            "repo_scope_missing",
            "会话 token 缺少仓库作用域",
            "使用已绑定目标仓库的任务会话 token 调用。")
    # ：伪 id 分支与数字链路同口径鉴权（`_session_devops_issue`）——
    # 非 devops agent / 缺 review 动作 scope 不得借伪 id 绕过数字链路的 403。
    _agent = str(user.get("agent_type") or "").strip().lower()
    if _agent not in _DEV_OPS_AGENTS:
        raise _review_forbidden(
            "agent_not_devops",
            f"agent_type={_agent} 不在本接口范围（devops agent）",
            f"使用 devops 流水线 Agent（{'/'.join(_DEV_OPS_AGENTS)}）的任务会话调用。")
    if not has_scope(user, REVIEW_ACTION):
        raise _review_forbidden(
            "review_scope_denied",
            "会话 token 缺少 review:decide 动作 scope",
            "改用具备 review:decide 动作 scope 的会话 token 调用 pending-review；"
            "确认会话签发时已登记 REVIEW_ACTION。")
    if not _pr_subscription_event_exists(_repo, pr_info["pr_number"]):
        # Spec 方案 2 × 并集口径： 的存在性判定仍在最前
        # （防伪 id 造卡），但 404 响应体统一为 降级契约（reason=pr_subscription_not_found
        # + pr_ticket_ids + fallback + 官方降级指引），并保留 的可执行替代入口 hint
        # —— 两侧语义并存（判定归属 ，响应体归属 ），调用方契约单点化。
        _exc = _pr_ticket_not_found(int(pr_info["pr_number"]),
                                    pr_info.get("scene_id") or "",
                                    _pr_subscription_tickets(_repo, int(pr_info["pr_number"])))
        _exc.detail["hint"] = (
            "PR 订阅任务不存在（pr_subscription_not_found，无法映射到审核点载体）；"
            "核对 PR 号与订阅场景，若该 PR 确无订阅任务，改用 PR 评论承载审核结论："
            "grape git-repo pulls comments create --number <pr_num> "
            "--json '{\"body\":\"...\"}'")
        raise _exc
    _pr_number = int(pr_info["pr_number"])
    # ：body.pr_number（API-only）与路径数字必须一致，不静默改写目标。
    _explicit_pr = int(getattr(body, "pr_number", 0) or 0)
    if _explicit_pr and _explicit_pr != _pr_number:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "body.pr_number 与路径 issue_id 不一致（PR 维度请传同一 PR 号）",
        })
    _require_pr_review_scope(_pr_number, user)
    _scene = (getattr(body, "scene_id", "") or "").strip() or pr_info["scene_id"]
    _tickets = _pr_subscription_tickets(_repo, _pr_number)
    if _scene:
        _ticket = next((t for t in _tickets if t["ticket_id"] == f"#pr_{_pr_number}_{_scene}"), None)
    else:
        _ticket = _tickets[0] if _tickets else None
    if not _ticket:
        raise _pr_ticket_not_found(_pr_number, _scene, _tickets)
    _scene = _ticket.get("scene_id") or _scene
    _ticket_id = _ticket["ticket_id"]
    _key = _ticket_id.lstrip("#")
    _card = ensure_pr_subscription_card(
        _repo, _key, scene_id=_scene, title=_pr_subscription_title(_repo, _pr_number))
    if not _card:
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "PR 订阅审核点载体不可用"})
    _refs = (body.references or "").strip()
    _points = (body.review_points or "").strip()
    prior_status, status_after, _changed = _set_issue_pending_review_with_prior(
        _repo, _key, _points, _refs)
    # 与数字链路同样按内部主键回读落库真值（单源：issue.status + issue.stage）。
    _pair = _issue_stage_status_by_id(_card.get("id"))
    _status = _pair[1] if _pair is not None else (status_after or prior_status)
    _stage = _pair[0] if _pair is not None else (_card.get("stage") or "")
    return {"ok": True, "issue_id": _card.get("id"), "ticket_id": _ticket_id,
            "pr_number": _pr_number, "scene_id": _scene,
            "prior_status": prior_status,
            "status": _status, "review_status": derive_review_status(_stage, _status),
            "changed": _changed, "idempotent": not _changed,
            "carrier": "issue_card", "resolved_as": resolved_as}


@router.post("/{issue_id}/pending-review", operation_id="issues_pending-review",
             summary="Agent declares issue pending_review (阶段审核点)",

             description="devops 流水线 Agent（agent_type ∈ DISPATCHABLE_AGENTS）在仓库作用域 + review 动作 scope + owner 门禁通过后显式将 issue 置为待审核（阶段性审核点）：active/processing/awaiting_input -> pending_review，不改 stage，审核点写入任务会话。幂等（Issue #725/#4063/#6361）：已在位时按内容判断——仅当 review_points/references 等价（含都为空）才短路返回 200（status + idempotent:true，changed:false，不重复写会话/发通知）；库内快照为空或内容变化时 changed:true 并刷新快照，状态保持 pending_review。Issue #4103：回执新增 prior_status（写入前同事务实读状态），与 status（写后实读）成对返回；changed 仅表示本次真实写入（rowcount>0），并发 CAS 未命中时为 false，不重复触发通知。`issue.status` 是权威状态，`issues detail.task_status` 与 `issues status get.status` 均回读同一行（detail 的 `review_point.status` 为其派生只读投影）。Issue #4024：响应 `status` 回读落库真值，并携带与 `issues status get` / `issues detail.pipeline.review_status` 同源（`issue.status` + `issue.stage`，`derive_review_status`）的 `review_status`，置位响应与立即读回同口径。非审核事件（issue_comment 等）不驱动 pending_review 流转。Session-only (tk_)，repo 匹配。与 awaiting-input 对称（等用户双态）。issue_id 接受纯数字内部 id 或 PR 订阅伪 id `#pr_<pr_num>_<scene_id>`（Issue #5246：PR-only 任务按会话仓库作用域建/复用审核点载体卡片后置位，detail/status/pipeline 同源读回；Issue #2695：空/畸形 id 在入口前置返回 400 invalid issue_id，不是 GitCode issue number）。Issue #3593：PR 维度仅对 PR 订阅任务 token 启用（归属同一 PR）——可用 PR 票据 id，或用纯数字 `$PR_NUMBER`（CLI 0.3.4 只收纯数字，回执 resolved_as=pr_number），或用 body.pr_number 显式声明（须与路径数字一致，否则 400）；body.scene_id 可消歧多场景。跨 PR / 真实 Issue 任务使用 PR 维度 → 403；越权 403 附带 error_code（常见码：review_scope_denied/repo_session_required/repo_scope_missing/repo_scope_mismatch/takeover_review_only/takeover_issue_mismatch/review_owner_mismatch/agent_not_devops/pr_review_requires_pr_subscription/pr_ticket_scope_mismatch，非穷举）与可执行 next_step；无法承载 → 404 降级体 detail{reason,pr_ticket_ids,fallback} + 官方降级指引（PR 评论记录 + references）。")
@audited
async def issue_pending_review(issue_id: str, body: TaskPendingReviewBody,
                               _issue_id_check: None = Depends(_require_numeric_issue_id),
                               user: dict = Depends(get_current_user_or_api_key)):
    """Agent 显式提交阶段审核点 → status=pending_review（不改 stage）。"""
    # tko_ 只承接 review 决策；不能反向把 issue 置为 pending_review（ 边界）。
    if is_takeover_session(user):
        raise _review_forbidden(
            "takeover_review_only",
            "接管 token 不能调用 pending-review（仅 review-pass/reject）",
            "待审核点置位请改用任务会话（tk_）调用 pending-review；接管 token 只用于 "
            "review-pass / review-reject 审核决策。")
    from src.domains.runtime.issues_center import _ensure_task_conversation
    from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _add

    review_points = (body.review_points or "").strip()
    if not review_points:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "review_points 必填（本次需审核的内容）"})
    # QA round-10 F1（A9/BLOCKED）：pending-review 是 agent 阶段审核点，能力矩阵
    # (auth_caps AGENT_SELF) 只认 tk_ 会话——tko_ 接管不开放此端点（ 的
    # 接管扩权仅覆盖 review-pass/reject 两个审核决策端点，不覆盖审核点置位）。
    if not is_worker_session(user):
        raise _review_forbidden(
            "repo_session_required",
            "仅会话 token（tk_）可调用（阶段审核点置位不开放接管 token）",
            "使用 Agent 任务会话 token 调用；API Key / Web 登录 / 接管 token 不具备"
            "阶段审核点置位能力。")
    # ：PR 订阅伪 id 走 PR-only 载体分支（无 issue 表行 → 先建最小卡片行）。
    _pr_info = _parse_pr_pseudo_issue_id(issue_id)
    if _pr_info is not None:
        return _set_pr_pseudo_pending_review(_pr_info, body, user)
    _num = int(issue_id)
    # ：PR 维度纯数字入口——
    # ① body.pr_number（API-only，非 CLI 可显式声明）；与路径数字不一致 → 400。
    # ② PR 订阅任务传自己的 $PR_NUMBER（CLI 0.3.4 只收纯数字）。
    # 真实 Issue 任务（会话任务 issue_id 非 pr_ 伪票据）永不进入 PR 维度。
    _explicit_pr = int(body.pr_number or 0)
    if _explicit_pr:
        if _explicit_pr != _num:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "body.pr_number 与路径 issue_id 不一致（PR 维度请传同一 PR 号）",
            })
        return _set_pr_pseudo_pending_review(
            {"pr_number": _explicit_pr, "scene_id": "",
             "issue_number": f"pr_{_explicit_pr}", "ref": f"#pr_{_explicit_pr}"},
            body, user, resolved_as="pr_number")
    _session_pr = _session_pr_ticket(user)
    if _session_pr and _session_pr[0] == _num:
        return _set_pr_pseudo_pending_review(
            {"pr_number": _num, "scene_id": _session_pr[1],
             "issue_number": f"pr_{_num}", "ref": f"#pr_{_num}"},
            body, user, resolved_as="pr_number")
    # Issue #7223：节点 owner 越权时先留证再拒绝。鉴权在置位写入之前完成，因此这里
    # 不可能出现「stage 已变 pending_review、references 为空」的部分写入脏状态。
    try:
        it = _session_devops_issue(_num, user)
    except HTTPException as _exc:
        _detail = _exc.detail if isinstance(_exc.detail, dict) else {}
        if _detail.get("error_code") == "review_owner_mismatch":
            _agent_l = str(user.get("agent_type") or "").strip().lower()
            _event_num = _detail.get("issue_number") or _num
            _audit_review_point_outcome(
                str(user.get("repo_key") or ""), _event_num, _agent_l, review_points,
                (body.references or "").strip(), outcome="denied",
                owner=str(_detail.get("owner") or ""),
                reason="review_owner_mismatch")
            _notify_review_point_outcome(
                str(user.get("repo_key") or ""), _event_num, _agent_l, review_points,
                (body.references or "").strip(), outcome="denied",
                owner=str(_detail.get("owner") or ""),
                reason="review_owner_mismatch")
        raise

    _refs_for_store = (body.references or "").strip()
    prior_status, status_after, _changed = _set_issue_pending_review_with_prior(
        it["repo_key"], it["issue_number"], review_points, _refs_for_store)
    conv_id = ""
    if str(it["user_id"] or "") not in ("", "0") and _changed and status_after == "pending_review":
        try:
            conv_id = _ensure_task_conversation(it["user_id"], it["repo_key"], it["issue_number"], it["title"], "",
                                                write_context_on_reuse=False)
            if conv_id:
                from src.kernel.repo_key import from_repo_key
                _refs = (body.references or "").strip()
                _msg = (f"🔎 需要你审核确认 · Issue #{it['issue_number']}\n\n"
                        f"仓库: {from_repo_key(it['repo_key'])}\n\n"
                        f"{review_points}" + (f"\n\n参考: {_refs}" if _refs else ""))
                _add(conv_id, "agent", _msg)
                with _dl:
                    c = _rt_db.cursor()
                    c.execute("UPDATE issue SET conversation_id=? WHERE id=?", (conv_id, it["id"]))
                    _rt_db.commit()
        except Exception as e:
            log.warning(f"Issue pending-review: conversation write failed: {e}")
    # 飞书静态卡片触达（同 awaiting）：等用户双态的“待审核”必须主动通知用户
    if _changed and status_after == "pending_review":
        try:
            from src.domains.runtime.issues_center import (_get_feishu_open_id, _get_feishu_open_id_by_user_id,
                                               _resolve_user_chat_bot, _run_pending_review_notify)
            from src.kernel.session_manager import get_chat_config
            _open_id = _get_feishu_open_id_by_user_id(it["user_id"]) or _get_feishu_open_id(it["assignee"], it.get("repo_key", ""))
            _ctx = _resolve_user_chat_bot(None, it["user_id"])
            _api = _feishu_api_for_ctx(_ctx)
            _cfg = get_chat_config(it["user_id"]) if it["user_id"] else {"backend": "opencode"}
            asyncio.create_task(_run_pending_review_notify(
                _ctx, _api, it["user_id"], conv_id, _open_id, review_points,
                body.references or "", it["repo_key"], it["issue_number"], _cfg,
                it.get("title") or ""))
        except Exception as e:
            log.warning(f"Issue pending-review: notify schedule failed: {e}")
    # ：置位响应按内部主键（issue.id）回读落库真值，与 status get /
    # pipeline.review_status 共用同一行（`issue.status` + `issue.stage`，
    # derive_review_status），避免 repo_key+number 多别名行读到另一行导致分歧。
    from src.domains.runtime.pipeline_status import derive_review_status
    _persisted_pair = _issue_stage_status_by_id(it["id"])
    _persisted_status = (_persisted_pair[1] if _persisted_pair is not None
                         else (status_after or prior_status))
    _persisted_stage = _persisted_pair[0] if _persisted_pair is not None else it.get("stage", "")
    return {"ok": True, "issue_id": it["id"], "prior_status": prior_status,
            "status": _persisted_status,
            "review_status": derive_review_status(_persisted_stage, _persisted_status),
            "changed": _changed, "idempotent": not _changed}


class _ReviewPointsBody(BaseModel):
    review_points: str = ""
    references: str = ""


_REVIEW_POINT_OPEN_STATUSES = ("active", "processing", "awaiting_input", "pending_review", "failed")
# 审查阶段：qa/sre 节点或已进入待审核态；其他阶段（vod/issue/coding）不接收审核点质疑登记。
_REVIEW_POINT_REVIEW_STAGES = ("qa", "sre", "pending_review")


@router.post("/{issue_id}/review-points", operation_id="issues_review-points",
             summary="Agent registers review points without deciding review",
             description="Issue #7223：非当前待审核节点 owner 的审查参与方（qa/sre/issue/coding）经会话 tk_ 只登记审核点质疑（review_points/references），merge 写入审核点快照，不改变 issue 的 stage/status/owner，也不产生 review 决策。登记成功与越权拒绝都落 events 留证并触发面向用户的飞书通知（含 Issue/PR 号、质疑摘要、登记人 agent_type）。review-pass/review-reject 的节点 owner 决策权限不变；pending-review 越权返回结构化 403（error_code=review_owner_mismatch，附 owner 与 suggested_actions）且不写任何 issue 字段。Session-only (tk_)；repo 匹配；非审查阶段或已完成/已取消的 Issue 返回 409 review_point_not_open。")
async def issue_review_points(issue_id: int, body: _ReviewPointsBody,
                              user: dict = Depends(get_current_user_or_api_key)):
    """Issue #7223：只登记 review_points，不做 review 决策（不改 stage/state/owner）。"""
    from src.domains.runtime.issues_center import register_issue_review_points
    from src.domains.runtime.pipeline_status import derive_review_status

    # 复用 devops 会话鉴权（tk_ / 同仓 / review scope），但显式豁免 owner 门禁：
    # 本端点存在的意义就是让非节点 owner 的审查参与方登记质疑。
    it = _session_devops_issue(issue_id, user, owner_gate_exempt_agents=_DEV_OPS_AGENTS)
    _agent = str(user.get("agent_type") or "").strip().lower()
    _points = (body.review_points or "").strip()
    _refs = (body.references or "").strip()
    if _agent not in _REVIEW_PARTICIPANT_AGENTS:
        _audit_review_point_outcome(
            it["repo_key"], it["issue_number"], _agent, _points, _refs,
            outcome="denied", owner=str(it.get("owner_agent") or ""),
            reason="review_participant_required")
        _notify_review_point_outcome(
            it["repo_key"], it["issue_number"], _agent, _points, _refs,
            outcome="denied", owner=str(it.get("owner_agent") or ""),
            reason="review_participant_required")
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "review_participant_required",
            "message": f"agent_type={_agent} 不在审查参与方范围（qa/sre/issue/coding）",
            "agent_type": _agent,
            "suggested_actions": [
                "由当前待审核节点 owner 执行 review-pass/review-reject",
                "在 PR 评论中记录质疑并通知维护者",
            ],
        })
    if not _points:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "review_points 必填（本次需登记的质疑摘要）"})
    _cur_status = str(it.get("status") or "").strip().lower()
    _cur_stage = str(it.get("stage") or "").strip().lower()
    if _cur_status != "pending_review" and _cur_stage not in _REVIEW_POINT_REVIEW_STAGES:
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "review_point_not_open",
            "message": f"Issue 当前阶段 {_cur_stage or '<unknown>'} 不在审查阶段，不接受审核点登记",
            "stage": _cur_stage})
    prior_status, status_after, _changed = register_issue_review_points(
        it["repo_key"], it["issue_number"], _points, _refs)
    _status_l = str(prior_status or status_after or it.get("status") or "").strip().lower()
    if not _status_l or _status_l not in _REVIEW_POINT_OPEN_STATUSES:
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "review_point_not_open",
            "message": f"Issue 当前状态 {_status_l or '<unknown>'} 不接受审核点登记",
            "status": _status_l})
    if _changed:
        _audit_review_point_outcome(
            it["repo_key"], it["issue_number"], _agent, _points, _refs,
            outcome="registered", owner=str(it.get("owner_agent") or ""))
        _notify_review_point_outcome(
            it["repo_key"], it["issue_number"], _agent, _points, _refs,
            outcome="registered", owner=str(it.get("owner_agent") or ""))
    _pair = _issue_stage_status_by_id(it["id"])
    _stage = _pair[0] if _pair is not None else (it.get("stage") or "")
    _status = _pair[1] if _pair is not None else (status_after or prior_status)
    return {"ok": True, "issue_id": it["id"], "issue_number": it["issue_number"],
            "prior_status": prior_status, "status": _status,
            "review_status": derive_review_status(_stage, _status),
            "review_point": _review_point_readonly(
                [it["repo_key"]], str(it["issue_number"]), issue_id=it["id"]),
            "changed": _changed, "idempotent": not _changed}


class _ReviewPassBody(BaseModel):
    target: str = "processing"
    evidence: str = ""
    waiver: str = ""             # Issue #7074：显式 waiver 登记（evidence 缺省时的合法来源）
    round: int = 0               # Issue #7074：审核轮次（缺省由最新事件推导）
    head_sha: str = ""           # Issue #7074：被审 head（缺省由最新事件推导）
    pr_number: int = 0           # Issue #1211（#1211 移植）：QA 审查的 PR 号（透传待合入通知；缺省自动扫描关联 open PR）

class _ReviewRejectBody(BaseModel):
    target: str = "processing"
    reason: str = ""

class _QaConclusionOverrideBody(BaseModel):
    verdict: str = ""
    reason: str = ""
    pr_number: int = 0


def _review_outcome(_out: str) -> tuple:
    if _out.startswith("noop"):
        _reason = _out.split(":", 1)[1] if ":" in _out else "not_pending_review"
        return "noop", _reason
    return _out, ""


def _review_noop_code(_out: str) -> str:
    """Issue #7074：noop 三分语义码——已落库 / 已是目标态 / 态不允许。"""
    if not _out.startswith("noop"):
        return ""
    if _out == "noop:already_persisted":
        return "already_persisted"
    if _out == "noop:already_target":
        return "already_target"
    return "state_not_allowed"

def _audit_review_decision(it: dict, user: dict, decision: str, target: str,
                           result: str, changed: bool) -> None:
    try:
        from src.domains.mgmt.public import log_audit
        _tko = it.get("takeover") or {}
        log_audit("issue_review_decided",
                  user_id=user.get("id", 0) or 0,
                  operator_id=user.get("id", 0) or 0,
                  detail={"repo_key": it.get("repo_key") or "",
                          "issue_id": it.get("id"),
                          "issue_number": it.get("issue_number"),
                          "decision": decision,
                          "target": target,
                          "result": result,
                          "changed": bool(changed),
                          "auth_type": it.get("auth_type") or "",
                          "username": user.get("username") or "",
                          "task_id": _tko.get("task_id") or "",
                          "takeover_session_id": _tko.get("session_id") or ""})
    except Exception as e:
        log.warning(f"[review-decide] audit failed #{it.get('issue_number')}: {e}")




@router.post("/{issue_id}/review-pass", operation_id="issues_review-pass",
             summary="Agent decides review passed",
             description="Agent 判定用户已通过审核，只能推进、不能终态：target=processing → pending_review→processing（继续），末节点归一 pending_review；target=done 一律 400（需求完成只能由人工 confirm-done）。响应回读 issue 表真实 status 并返回 changed(bool)；未命中附 reason（already_target/terminal/not_pending_review/agent_finalize_forbidden）。Session-only (tk_)，repo 匹配，devops agent。")
@audited
async def issue_review_pass(issue_id: int, body: _ReviewPassBody,
                            user: dict = Depends(get_current_user_or_api_key)):
    it = _session_devops_issue(issue_id, user, allow_takeover_review=True)
    if str(body.target or "").strip().lower() == "done":
        if is_takeover_session(user):
            raise HTTPException(status_code=403, detail={
                "code": 403,
                "message": "接管 token（tko_）只能 review-pass/review-reject，不能把需求置为完成；完成仍需人工 confirm-done",
                "reason": "agent_finalize_forbidden"})
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "agent 不能直接完成需求（target=done 已禁用）；请调用 review-pass target=processing 让需求进入 pending_review，由人工确认完成",
            "reason": "agent_finalize_forbidden"})
    _out = _review_pass(it["repo_key"], it["issue_number"],
                        target=body.target or "processing", evidence=body.evidence or "",
                        pr_number=body.pr_number or 0, waiver=body.waiver or "",
                        round_number=body.round or 0, head_sha=body.head_sha or "")
    _result, _reason = _review_outcome(_out)
    _audit_review_decision(it, user, "pass", body.target or "processing",
                           _result, _result != "noop")
    _st = _read_issue_status(it["repo_key"], it["issue_number"]) or it["status"]
    return {"ok": True, "issue_id": it["id"], "status": _st,
            "changed": _result != "noop", "result": _result, "reason": _reason,
            "noop_code": _review_noop_code(_out)}

@router.post("/{issue_id}/review-reject", operation_id="issues_review-reject",
             summary="Agent decides review rejected",
             description="Agent 判定用户未通过审核：仅 pending_review → processing（打回）或 awaiting_input（转澄清）。响应回读 issue 表真实 status 并返回 changed(bool)；未命中附 reason（already_target/terminal/not_pending_review）。noop 排查：`grape issues detail --json-out` 查看 issue_task_status。Session-only (tk_)，repo 匹配，devops agent。")
@audited
async def issue_review_reject(issue_id: int, body: _ReviewRejectBody,
                              user: dict = Depends(get_current_user_or_api_key)):
    it = _session_devops_issue(issue_id, user, allow_takeover_review=True)
    _out = _review_reject(it["repo_key"], it["issue_number"],
                          target=body.target or "processing", reason=body.reason or "")
    _result, _reason = _review_outcome(_out)
    _audit_review_decision(it, user, "reject", body.target or "processing",
                           _result, _result != "noop")
    _st = _read_issue_status(it["repo_key"], it["issue_number"]) or it["status"]
    return {"ok": True, "issue_id": it["id"], "status": _st,
            "changed": _result != "noop", "result": _result, "reason": _reason}

@router.post("/{issue_id}/qa-conclusion", operation_id="issues_qa-conclusion",
             summary="QA/maintainer re-register or clear QA verdict",
             description="Issue #6530：QA/SRE 对某个 Issue 重登记（pass/fail）或解除（clear）QA 结论，写入一条人工 QA 结论事件（含 actor/理由留痕），解除后 `pulls merge` 不再因旧 QA 结论返回 409。Session-only (tk_)，repo 匹配，agent_type ∈ {qa, sre}。")
@audited
async def issue_qa_conclusion_override(issue_id: int,
                                        body: _QaConclusionOverrideBody,
                                        user: dict = Depends(get_current_user_or_api_key)):
    it = _session_devops_issue(issue_id, user,
                               owner_gate_exempt_agents=("qa", "sre"))
    _agent = str(user.get("agent_type") or "").strip().lower()
    if _agent not in ("qa", "sre"):
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": f"agent_type={_agent} 不能重登记/解除 QA 结论（仅 qa/sre）"})
    _verdict = str(body.verdict or "").strip().lower()
    _reason = str(body.reason or "").strip()
    from src.domains.runtime.qa_gate import MANUAL_QA_VERDICTS, override_qa_conclusion
    if _verdict not in MANUAL_QA_VERDICTS:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "verdict 须为 pass / fail / clear"})
    if not _reason:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "reason 必填（重登记/解除需留痕）"})
    _out = override_qa_conclusion(
        it["repo_key"], it["issue_number"], _verdict, reason=_reason,
        actor=_agent, pr_number=int(body.pr_number or 0))
    if not _out.get("ok"):
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "QA 结论重登记失败", "reason": _out.get("reason") or ""})
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("issue_qa_conclusion_override",
                  user_id=user.get("id", 0) or 0,
                  operator_id=user.get("id", 0) or 0,
                  detail={"repo_key": it.get("repo_key") or "",
                          "issue_number": it.get("issue_number"),
                          "verdict": _verdict, "reason": _reason,
                          "actor": _agent, "pr_number": _out.get("pr_number") or 0,
                          "event_seq": _out.get("seq")})
    except Exception as _e:  # noqa: BLE001 - 审计失败不阻断已落地的重登记
        log.warning(f"[qa-conclusion] audit failed #{it.get('issue_number')}: {_e}")
    return {"ok": True, "issue_number": it.get("issue_number"),
            "verdict": _verdict, "event_seq": _out.get("seq"),
            "pr_number": _out.get("pr_number") or 0,
            "blocked": _verdict == "fail"}

class _IssueClarifyBody(BaseModel):
    message: str = ""

@router.post("/{issue_id}/clarify", operation_id="issues_clarify", summary="Reply issue clarification", description="Developer replies to an agent clarification: posts a GitCode issue comment and writes to the task conversation.")
@audited
async def clarify_issue(issue_id: int, body: _IssueClarifyBody, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import _get_task_issue_info
    info = _get_task_issue_info(issue_id)
    if not info:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number, conv_id = info
    return await clarify_reply_core(repo_key, issue_number, conv_id, body.message, user)


async def clarify_reply_core(repo_key: str, issue_number: int, conv_id: str,
                             message: str, user: dict):
    from src.kernel.session_manager import db, db_lock
    msg = (message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "消息不能为空"})
    from src.kernel.repo_key import split_owner_repo, parse_repo_key
    from src.domains.runtime.vcs.human_token import (write_tokens, refresh_user_token,
                                                     bot_identity_label)
    from src.domains.runtime.vcs.api_client import VcsApiClient, _native_issue_number
    from src.domains.runtime.vcs.token_error import (is_auth_error_exc, BOT_TOKEN_INVALID_MSG,
                                                     user_token_invalid_msg,
                                                     bot_token_missing_msg,
                                                     extract_http_status_from_exc)
    owner, rname = split_owner_repo(repo_key)
    _provider = parse_repo_key(repo_key)[0]
    _cands = await asyncio.to_thread(write_tokens, repo_key, user)
    if not _cands:
        _msg = bot_token_missing_msg(_provider)
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "TOKEN_NOT_BOUND",
                                                     "message": _msg})
    comment_body = f"💬 **开发者澄清**\n\n{msg}"
    _num = _native_issue_number(issue_number)
    _resp = None
    _last_exc = None
    _last_src = ""
    _maybe_posted = False
    for _tok, _src in _cands:
        _last_src = _src
        try:
            _client = VcsApiClient(_provider, _tok, owner, rname)
            _r = await asyncio.to_thread(_client.post_issue_comment, _num, comment_body)
            if isinstance(_r, dict) and _r.get("error"):
                raise RuntimeError(str(_r.get("error"))[:300])
            _resp, _last_exc = _r, None
            break
        except Exception as e:
            _last_exc = e
            if _src != "user":
                if not is_auth_error_exc(e) and extract_http_status_from_exc(e) != 403:
                    _maybe_posted = True
                continue
            _http_status = extract_http_status_from_exc(e)
            if _http_status == 403:
                log.info(f"Issue clarify: user token got 403, fall back to bot candidate")
                continue
            if not is_auth_error_exc(e):
                log.warning(f"Issue clarify: user token write failed (non-auth), "
                            f"no bot retry to avoid duplicate: {e}")
                _maybe_posted = True
                break
            _renewed = await asyncio.to_thread(refresh_user_token, user, _provider)
            if _renewed:
                try:
                    _client = VcsApiClient(_provider, _renewed, owner, rname)
                    _r = await asyncio.to_thread(_client.post_issue_comment, _num, comment_body)
                    if isinstance(_r, dict) and _r.get("error"):
                        raise RuntimeError(str(_r.get("error"))[:300])
                    _resp, _last_exc = _r, None
                    break
                except Exception as _e2:
                    _last_exc = _e2
                    if extract_http_status_from_exc(_e2) == 403:
                        continue
                    if not is_auth_error_exc(_e2):
                        log.warning(f"Issue clarify: refreshed user token write failed "
                                    f"(non-auth), no bot retry: {_e2}")
                        _maybe_posted = True
                        break
            continue
    if _resp is None:
        _metrics_write_inc("comment_write", "failure")
        log.warning(f"Issue clarify: post comment failed {repo_key}#{issue_number}: {_last_exc}")
        if _last_exc is not None and extract_http_status_from_exc(_last_exc) == 403:
            raise HTTPException(status_code=403, detail={
                "code": 403,
                "message": "评论失败：当前账号无该仓库写权限（403），请确认仓库成员资格，"
                           "或改用仓库 Bot Token 后重试",
            })
        if _last_exc is not None and is_auth_error_exc(_last_exc):
            if _last_src == "bot":
                raise HTTPException(status_code=502, detail={"code": 502,
                                                             "message": f"评论失败：{BOT_TOKEN_INVALID_MSG}"})
            from src.api.oauth_token import reauth_required_detail
            _detail = reauth_required_detail(_provider)
            _detail["message"] = f"评论失败：{user_token_invalid_msg(_provider)}"
            raise HTTPException(status_code=401, detail=_detail)
        _hint = ("（上游可能已接收该评论，请先刷新确认是否已发出，再决定是否重试）"
                 if _maybe_posted else "")
        raise HTTPException(status_code=502, detail={"code": 502,
                                                     "message": f"评论失败: {str(_last_exc)[:200]}{_hint}"})
    log.info(f"Issue clarify: posted comment to {repo_key}/issues/{issue_number} by {user['username']}")
    _metrics_write_inc("comment_write", "success")
    if conv_id:
        try:
            from src.kernel.session_manager import add_message
            add_message(conv_id, "user", msg)
        except Exception as e:
            log.warning(f"Issue clarify: write conversation message failed: {e}")
    try:
        from src.domains.runtime.issues_center import _resume_issue_waiting
        if _resume_issue_waiting(repo_key, issue_number):
            log.info(f"Issue clarify: awaiting_input → processing for {repo_key}/#{issue_number}")
    except Exception as e:
        log.warning(f"Issue clarify: restore processing failed: {e}")
    from src.domains.runtime.a2a_dispatch import (
        _continuation_result, dispatch_issue_continuation)
    _dispatch = _continuation_result("skipped", reason="not_attempted")
    try:
        _dispatch = await asyncio.to_thread(
            dispatch_issue_continuation, repo_key, issue_number,
            context=msg, actor=str(user.get("username") or ""), source_seq=0)
        log.info(f"Issue clarify: continuation dispatch {repo_key}/#{issue_number} "
                 f"status={_dispatch.get('status')} seq={_dispatch.get('event_seq')} "
                 f"task={_dispatch.get('task_id') or '-'}")
    except Exception as e:
        log.warning(f"Issue clarify: continuation dispatch failed "
                    f"{repo_key}/#{issue_number}: {e}")
        _dispatch = _continuation_result(
            "failed", reason=str(e)[:200], error=str(e)[:200])
    if _dispatch.get("status") == "busy":
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "CLARIFY_DISPATCH_BUSY",
            "message": ("澄清已写入 Issue 与任务会话，但同阶段已有任务在执行，"
                        "本次未创建续跑任务；请在该任务结束后重试澄清以补派发"),
            "dispatch": _dispatch,
            "event_seq": _dispatch.get("event_seq") or 0,
        })
    if _dispatch.get("status") == "failed":
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "error_code": "CLARIFY_DISPATCH_FAILED",
            "message": ("澄清已写入 Issue 与任务会话，但续跑任务派发失败："
                        f"{_dispatch.get('error') or _dispatch.get('reason') or 'unknown'}；"
                        "请重试澄清以补派发"),
            "dispatch": _dispatch,
            "event_seq": _dispatch.get("event_seq") or 0,
        })
    return {"ok": True, "message": "澄清已发送到 Issue 并同步到任务会话",
            "resumed": _dispatch.get("status") in ("dispatched", "queued"),
            "dispatch": _dispatch,
            "dispatched": bool(_dispatch.get("dispatched")),
            "queued": bool(_dispatch.get("queued")),
            "busy": bool(_dispatch.get("busy")),
            "status": _dispatch.get("status") or "",
            "event_seq": _dispatch.get("event_seq") or 0,
            "task_id": _dispatch.get("task_id") or "",
            "credential_identity": ("caller" if _last_src == "user"
                                    else await asyncio.to_thread(bot_identity_label, repo_key))}

@router.post("/{issue_id}/attachments", operation_id="issues_upload_attachment", summary="Upload issue attachment", description="Uploads an attachment into the issue attachment directory.")
@audited
async def upload_issue_attachment(issue_id: int, file: UploadFile = File(...),
                                  user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import (_attach_save, _ATTACH_ALL_EXTS, _ATTACH_MAX_SIZE)
    from src.domains.runtime.storage.upload_guard import validate_upload
    from src.kernel.repo_key import split_owner_repo
    with runtime_read(_rt_db) as c:
        c.execute("SELECT repo_key, issue_number FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number = row[0], row[1]
    owner, rname = split_owner_repo(repo_key)
    original_name = file.filename or "unnamed"
    content = await file.read()
    ext = validate_upload(original_name, file.content_type, content,
                          _ATTACH_ALL_EXTS, max_size=_ATTACH_MAX_SIZE)
    import uuid
    safe_name = f"{uuid.uuid4().hex}{ext}"
    dir_name = str(issue_number) if issue_number else "pending"
    url = _attach_save(owner, rname, dir_name, safe_name, content)
    _attach_cache_clear()
    log.info(f"Issue attachment uploaded: issue={issue_id} file={original_name} -> {safe_name} ({len(content)} bytes)")
    if issue_number:
        try:
            from src.domains.runtime.issues_center import (_ATTACH_IMAGE_EXTS,
                                               sync_issue_attachment_comment)
            await asyncio.to_thread(
                sync_issue_attachment_comment,
                repo_key, issue_number,
                {"filename": original_name, "url": url, "is_image": ext in _ATTACH_IMAGE_EXTS})
        except Exception as e:
            log.warning(f"Issue attachment sync comment failed: issue={issue_id} file={original_name}: {e}")
    return {"url": url, "filename": original_name, "size": len(content)}

@router.get("/{issue_id}/attachments", operation_id="issues_list_attachments", summary="List issue attachments", description="Lists attachments of an issue.")
def list_issue_attachments(issue_id: int, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.issues_center import _attach_list
    from src.kernel.repo_key import split_owner_repo
    with runtime_read(_rt_db) as c:
        c.execute("SELECT repo_key, issue_number FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number = row[0], row[1]
    owner, rname = split_owner_repo(repo_key)
    if issue_number:
        from src.domains.runtime.issues_center import repair_issue_pending_attachment_links
        repair_issue_pending_attachment_links(repo_key, owner, rname, issue_number)
    attachments = []
    from src.domains.runtime.issues_center import _attach_issue_dirs
    for dir_name in _attach_issue_dirs(issue_number):
        attachments.extend(_attach_list(owner, rname, dir_name))
    return {"attachments": attachments}

@router.get("/{owner}/{repo}/comment-attachments/proxy",
            operation_id="proxy_comment_attachment",
            summary="Proxy a comment attachment",
            description="Read-only proxy for GitCode user attachments referenced in issue comments. "
                        "Allowed with a valid short-TTL signature for the URL, or with an "
                        "authenticated user who can access the repository. Responses force an "
                        "attachment download with nosniff and no-store.")
def proxy_comment_attachment(owner: str, repo: str, url: str = "",
                             exp: str = "", sig: str = "",
                             user: dict | None = Depends(get_user_or_none)):
    """Issue #5316：评论附件转存失败时的平台只读代理（白名单域名）。

    访问控制（Issue #5316 QA Standards#1）：短 TTL 签名（Agent 侧只读临时地址）**或**
    已认证用户 + 该 repo 访问权限（用户侧）。响应强制 attachment + nosniff + 固定
    ``application/octet-stream``，杜绝跨仓 IDOR 与平台域 XSS。
    """
    from fastapi.responses import Response
    from src.domains.runtime.vcs.api_client import (
        _USER_ATTACHMENT_URL_PREFIX, _download_user_attachment_file,
        verify_comment_attachment_proxy,
    )
    from src.domains.runtime.routes.repo_access import require_repo_access
    if not url or not url.startswith(_USER_ATTACHMENT_URL_PREFIX):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "非法附件地址"})
    _repo_key = f"gitcode:{owner}/{repo}"
    if not verify_comment_attachment_proxy(owner, repo, url, exp, sig):
        if user is None:
            raise HTTPException(status_code=401,
                                detail={"code": 401, "message": "需要登录或有效签名"})
        require_repo_access(user, _repo_key)
    try:
        from src.domains.mgmt.public import get_gitcode_token
        token = get_gitcode_token(repo_key=_repo_key) or ""
    except Exception:
        token = ""
    if not token:
        raise HTTPException(status_code=502, detail={"code": 502, "message": "附件代理凭据不可用"})
    dl = _download_user_attachment_file(url, token)
    if "error" in (dl or {}):
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"附件代理失败: {dl['error']}"})
    return Response(
        content=dl.get("content") or b"",
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="comment-attachment"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "no-store",
        },
    )

@router.delete("/{issue_id}/attachments/{filename}", operation_id="issues_delete_attachment", summary="Delete issue attachment", description="Deletes an attachment file by UUID filename.")
@audited
def delete_issue_attachment(issue_id: int, filename: str, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import _attach_delete
    from src.kernel.repo_key import split_owner_repo
    import re
    if not re.match(r'^[0-9a-f]{32}\.\w+$', filename):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "非法文件名"})
    with runtime_read(_rt_db) as c:
        c.execute("SELECT repo_key, issue_number FROM issue WHERE id=?", (issue_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    repo_key, issue_number = row[0], row[1]
    owner, rname = split_owner_repo(repo_key)
    dir_name = str(issue_number) if issue_number else "pending"
    if _attach_delete(owner, rname, dir_name, filename):
        _attach_cache_clear()
        log.info(f"Issue attachment deleted: issue={issue_id} file={filename}")
        return {"ok": True, "message": "已删除"}
    raise HTTPException(status_code=404, detail={"code": 404, "message": "附件不存在"})

@router.post("/attachments/pre-upload",
             operation_id="pre_upload_attachment",
             summary="Pre-upload an issue attachment",
             description="Uploads a temporary attachment into the repository pending directory "
                         "before an issue is created. Requires a user-level credential and access "
                         "to the target repository; return safe_name when creating the issue.")
@audited
async def pre_upload_attachment(file: UploadFile = File(...),
                                repo_key: str = "",
                                user: dict = Depends(require_no_session_token)):
    """创建 Issue 前的临时附件上传。文件存到 pending 目录，创建时按 safe_name 列表精确关联。"""
    from src.domains.runtime.routes.repo_access import require_repo_access
    from src.domains.runtime.routes.tasks import _attach_save, _ATTACH_ALL_EXTS, _ATTACH_MAX_SIZE
    from src.domains.runtime.storage.upload_guard import validate_upload
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    rk = to_repo_key(repo_key)
    if not rk:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "repo_key 必填"})
    require_repo_access(user, rk)
    owner, rname = split_owner_repo(rk)
    original_name = file.filename or "unnamed"
    content = await file.read()
    ext = validate_upload(original_name, file.content_type, content,
                          _ATTACH_ALL_EXTS, max_size=_ATTACH_MAX_SIZE)
    import uuid
    safe_name = f"{uuid.uuid4().hex}{ext}"
    url = _attach_save(owner, rname, "pending", safe_name, content)
    log.info(f"Pre-upload attachment: file={original_name} -> {safe_name} ({len(content)} bytes)")
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("issue_attachment_pre_uploaded", operator_id=user.get("id") or 0,
                  detail={"repo_key": rk, "safe_name": safe_name,
                          "original_name": original_name, "size": len(content)})
    except Exception as _ae:
        log.warning(f"issue_attachment_pre_uploaded audit failed: {_ae}")
    return {"url": url, "filename": original_name, "safe_name": safe_name, "size": len(content)}

@router.delete("/attachments/pre-upload/{filename}",
               operation_id="pre_delete_attachment",
               summary="Delete a pre-uploaded issue attachment",
               description="Deletes a temporary attachment from the repository pending directory. "
                           "Requires a user-level credential and access to the target repository.")
@audited
def pre_delete_attachment(filename: str, repo_key: str = "",
                          user: dict = Depends(require_no_session_token)):
    """删除 pending 里的临时附件。"""
    from src.domains.runtime.routes.repo_access import require_repo_access
    from src.domains.runtime.routes.tasks import _attach_delete
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    import re
    if not re.match(r'^[0-9a-f]{32}\.\w+$', filename):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "非法文件名"})
    rk = to_repo_key(repo_key)
    if not rk:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "repo_key 必填"})
    require_repo_access(user, rk)
    owner, rname = split_owner_repo(rk)
    if _attach_delete(owner, rname, "pending", filename):
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_attachment_pre_deleted", operator_id=user.get("id") or 0,
                      detail={"repo_key": rk, "filename": filename})
        except Exception as _ae:
            log.warning(f"issue_attachment_pre_deleted audit failed: {_ae}")
        return {"ok": True, "message": "已删除"}
    raise HTTPException(status_code=404, detail={"code": 404, "message": "附件不存在"})

def _count_failure_context() -> str:
    from src.kernel import db_registry
    route, target_db = "unknown", "-"
    try:
        route = db_registry.route_of("runtime")
    except db_registry.DomainUnavailable:
        route = "unavailable"
    except Exception as _e:
        log.debug(f"route_of('runtime') failed while logging count failure: {_e}")
    else:
        if route == "domain":
            target_db = db_registry.database_of("runtime") or "-"
        else:
            target_db = os.environ.get("DEVOPS_DB_NAME", "").strip() or "(process main)"
    return (f"route={route} target_db={target_db} "
            f"pid={os.getpid()} host={socket.gethostname()}")

def _count_issues(where: str, params: list, label: str = "issues") -> int | None:
    """issue 表行数统计（单一收口，Issue #3771）。

    `issue` 归 runtime 域（`configs/table_ownership.json`），而本路由由 mgmt 进程服务：
    直连进程库（`session_manager.db`）在三库拓扑下会打到 mgmt 库的同名视图（生产恒 1146），
    异常再被吞成 0 → 分页 `total` / `has_more` 双双失真（1,693 条/小时 WARNING）。
    取连接一律走 `runtime_read(_rt_db)`（与 `_query_tasks`、`list_repo_issues` 同口径，
    三种拓扑都正确），issue 表的任何 COUNT 都必须经过本函数，不再出现第三处裸 SQL。

    COUNT 失败返回 None（不抛、不回 0）：调用方按 `issues_list` 既有降级口径返回
    `total=None`，`has_more` 交给「本页是否满页」推断；WARNING 文案保留 `label` 前缀，
    线上监控口径（`issues mine: count failed`）不受影响。
    """
    try:
        with runtime_read(_rt_db) as c:
            c.execute(f"SELECT COUNT(*) FROM issue WHERE {where}", params)
            return c.fetchone()[0]
    except Exception as e:
        if _is_search_timeout_error(e):
            raise
        log.warning(f"{label}: count failed: {e} [{_count_failure_context()}]")
        return None

@router.get("/mine", operation_id="issues_mine", summary="My issues (personal dimension)", description="My issues (issue-center personal dimension), enriched with scene/stage/is_running/agent_statuses. Issue #2082 paging (semantics unified with issues_list/gitrepo_milestones): page is 1-based; per_page defaults to 20 when omitted (env ISSUES_DEFAULT_PER_PAGE, set 0 to restore the legacy full-list default), is clamped to a max of 100 and 0 means explicit full list. With per_page>0 the response carries total/page/per_page/has_more (total counts the filtered set).")
@_search_timeout_guard
def my_issues(status: str = Query("", pattern="^(active|processing|awaiting_input|pending_review|completed|cancelled|failed|disposed|)?$"),
                    repo_key: str = Query("", description="按仓库过滤"),
                    sort_order: str = Query("desc", pattern="^(desc|asc)$", description="按创建时间排序方向"),
                    mode: str = Query("default", pattern="^(default|time)$", description="default=状态优先；time=纯时间序"),
                    created_by_me: str = Query("", description="仅我创建的任务"),
                    assignees: str = Query("", description="按创建人筛选(逗号分隔)"),
                    creators: str = Query("", description="按创建人过滤(逗号分隔, Issue #805；前端 mine 分支同款参数，此前被静默丢弃)"),
                    statuses: str = Query("", description="多状态过滤(逗号分隔；Issue #926 列表同款)。与单 status 二选一，同时给出时以 statuses 为准"),
                    scene_id: str = Query("", max_length=100, description="Filter by scene (pipeline) id; empty means no filter."),
                    q: str = Query("", max_length=200, description="Issue #926：标题/编号模糊搜索（服务端过滤；前端 mine 分支已下推 &q=，此前被静默丢弃）"),
                    page: int = Query(1, ge=1, description="页码（1-based，per_page>0 时生效）"),
                    per_page: int | None = Query(None, ge=0, description="每页条数；缺省=默认 20（ISSUES_DEFAULT_PER_PAGE 可调，置 0 回退 legacy 全量）；0=显式全量；上限 100，超限夹取"),
                    user: dict = Depends(require_org_member)):
    from src.domains.runtime.issues_center import (_query_tasks, _build_assignee_filter, _build_creator_filter,
                                       resolve_issues_page_params, _get_gitcode_user_by_user_id)
    from src.domains.mgmt.public import is_org_personal_read
    _org_id = user.get("org_id", 0)
    _is_personal = is_org_personal_read(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal else _org_id
    clauses = []
    params = []
    if repo_key:
        from src.kernel.repo_key import repo_key_candidates_ci
        _rk_list = repo_key_candidates_ci(repo_key)
        if _rk_list:
            _rk_ph = ",".join("?" * len(_rk_list))
            clauses.append(f"repo_key IN ({_rk_ph})")
            params.extend(_rk_list)
    _login = _get_gitcode_user_by_user_id(user["id"], read_only=True)
    if _login:
        clauses.append("(user_id=? OR created_by=? OR assignee=?)")
        params.extend([user["id"], _login, _login])
    else:
        clauses.append("user_id=?")
        params.append(user["id"])
    _st_list = [x.strip() for x in (statuses or "").split(",") if x.strip()]
    if _st_list:
        _allowed = {"active", "processing", "awaiting_input",
                    "pending_review", "completed", "cancelled", "failed", "timeout_failed",
                    "blocked", "disposed"}
        _st_ok = [x for x in _st_list if x in _allowed]
    else:
        _st_ok = []
    if _st_ok:
        clauses.append(f"status IN ({','.join('?' * len(_st_ok))})")
        params.extend(_st_ok)
    elif status:
        clauses.append("status=?")
        params.append(status)
    _scene_filter = scene_id.strip() if isinstance(scene_id, str) and scene_id else ""
    if _scene_filter:
        clauses.append("scene_id=?")
        params.append(_scene_filter)
    # Issue #926 / #7793：q 服务端过滤（FTS/FULLTEXT 索引，短词回退 LIKE）
    _issue_search_clause(q, clauses, params)
    # 组织隔离
    if _filter_org_id:
        clauses.append("org_id=?")
        params.append(_filter_org_id)
    _build_assignee_filter(assignees, clauses, params)
    _build_creator_filter(creators, clauses, params)
    where = " AND ".join(clauses)
    _order_dir = "DESC" if sort_order == "desc" else "ASC"
    _order_by = f"created_at {_order_dir}"
    if mode == "default":
        _order_by = f"{_status_order_sql()}, created_at {_order_dir}"
    page, per_page = resolve_issues_page_params(page, per_page)
    _search_cap = _search_max_results() if str(q or "").strip() else None
    if _search_cap is not None and per_page > 0:
        per_page = min(per_page, _search_cap)
    if per_page > 0:
        _total = _count_issues(where, params, label="issues mine")
        issues_out = _query_tasks(where, params, _order_by, include_user_id=False,
                                  limit=per_page, offset=(page - 1) * per_page)
        if _total is None:
            return {"issues": issues_out, "sort_order": sort_order, "mode": mode,
                    "page": page, "per_page": per_page, "total": None,
                    "has_more": len(issues_out) >= per_page}
        return {"issues": issues_out, "sort_order": sort_order, "mode": mode,
                "page": page, "per_page": per_page, "total": _total,
                "has_more": (page - 1) * per_page + len(issues_out) < _total}
    issues_out = _query_tasks(
        where, params, _order_by, include_user_id=False,
        **({"limit": _search_cap} if _search_cap is not None else {}))
    return {"issues": issues_out, "sort_order": sort_order, "mode": mode}

_STATUS_PRIORITY = {"active": 0, "processing": 1, "awaiting_input": 2, "pending_review": 3, "failed": 4}

# ：仓库列表的 statuses 白名单。`disposed` 是 PR 伪卡片的独立终态
# （失败已全部处置），看板「已完成/已处置」列以 statuses=completed,disposed 拉取，
# 白名单缺它会让处置后的卡片在列游标下被过滤掉、从看板消失。
_LIST_ALLOWED_STATUSES = frozenset({
    "active", "processing", "awaiting_input", "pending_review",
    "completed", "cancelled", "failed", "disposed",
})

def _status_order_sql(col: str = "status") -> str:
    _cases = " ".join(
        f"WHEN {col}='{_st}' THEN {_pr}"
        for _st, _pr in sorted(_STATUS_PRIORITY.items(), key=lambda kv: kv[1])
    )
    return f"CASE {_cases} ELSE 4 END"

def _merge_sort_items(items: list[dict], mode: str, sort_order: str) -> None:
    items.sort(key=lambda it: str(it.get("created_at") or ""), reverse=(sort_order == "desc"))
    if mode != "time":
        items.sort(key=lambda it: _STATUS_PRIORITY.get(it.get("status") or "", 4))

def _filter_pr_items(pr_items: list[dict], q: str, statuses_set: set,
                     scene_id: str = "") -> list[dict]:
    """Issue #926：PR 伪卡片与 issue 行同口径的服务端过滤（q / statuses / scene_id）。"""
    return [it for it in pr_items
            if _pr_card_matches_filters(
                it.get("issue_number"), it.get("title"),
                it.get("status") or "pending", it.get("scene_id") or "",
                q, statuses_set, scene_id)]

# 分块上限 500：主键 IN 回读的批大小（来源 docs/issue-4022/plan.md:34「主键 IN、2 列、
# 分批…分块上限 500」）。与既有分页常量并列登记、口径同一处裁决：
#   _PR_SCAN_PAGE_SIZE = 50（src/domains/runtime/issues_center.py:2289，VCS 侧每页扫描）
#   ISSUES_PER_PAGE_MAX = 100（src/domains/runtime/issues_center.py:4837，对外分页上限）
# 本常量只约束内部状态快照的 IN 批大小，不参与对外分页，故可大于对外上限。
_ISSUE_STATUS_REFRESH_CHUNK = 500

# QA Standards-1：缓存命中的核对走「短 TTL 状态快照 + 连接写代校验」——
# 快照窗口内（且写代未变）直接复用，不逐请求抢全局 db_lock，保住
# `@_cached_repo_list`「6 并发削成 1 次」的目标；窗口默认 1s，仅兜底写代探测
# 覆盖不到的外部写入（跨进程）。写代必须与 `_rt_db` 的读连接同源：
#   - 读走进程主库（runtime 域进程 / 单库拓扑）→ 用主库 status 专用写代
#     （MySQL 兼容层 `issue_status_write_generation`，否则回退 `total_changes`）；
#   - 读走 runtime 自有 DSN（三库拓扑 mgmt 进程）→ 每次 new_connection，主库
#     `total_changes` 反映不到该连接的写入 → 返回 None，禁用快照复用（每次回读），
#     read-your-writes 不依赖 1s TTL 兜底（QA 复审阻断项）。
_ISSUE_STATUS_SNAPSHOT_TTL = 1.0
_issue_status_snapshot_lock = _th_cache.Lock()
_issue_status_snapshot: dict = {"ts": 0.0, "changes": -1, "data": {}}


def _runtime_status_write_gen():
    from src.kernel import db_registry
    if (db_registry.current_domain() != "runtime"
            and db_registry.uses_own_dsn("runtime")):
        return None
    from src.kernel.session_manager import db as _main
    _gen = getattr(_main, "issue_status_write_generation", None)
    if _gen is not None:
        return _gen
    return getattr(_main, "total_changes", None)


def _normalized_issue_stage(issue_number, stage) -> str:
    if is_synthetic_card_ident(str(issue_number or "")):
        return SYNTHETIC_CARD_STAGE
    return (stage or "").strip() or "vod"


def _snapshot_status(value):
    if isinstance(value, tuple):
        return value[0] if value else None
    return value


def _snapshot_stage(value):
    if isinstance(value, tuple) and len(value) > 1:
        return value[1]
    return None


def _issue_state_by_ids(ids: list[int]) -> dict:
    _ids = sorted({int(i) for i in ids})
    if not _ids:
        return {}
    _total = _runtime_status_write_gen()
    _now = _time_cache.time()
    with _issue_status_snapshot_lock:
        _reuse = (
            _total is not None
            and _total == _issue_status_snapshot["changes"]
            and (_now - _issue_status_snapshot["ts"]) < _ISSUE_STATUS_SNAPSHOT_TTL
        )
        _missing = [i for i in _ids if i not in _issue_status_snapshot["data"]]
    if _reuse and not _missing:
        with _issue_status_snapshot_lock:
            return {i: _issue_status_snapshot["data"].get(i) for i in _ids}
    _queried = _missing if _reuse else _ids

    def _read_state_rows(subset):
        rows: list = []
        with runtime_read(_rt_db) as c:
            for _start in range(0, len(subset), _ISSUE_STATUS_REFRESH_CHUNK):
                _part = subset[_start:_start + _ISSUE_STATUS_REFRESH_CHUNK]
                c.execute(
                    f"SELECT id, status, stage, issue_number FROM issue WHERE id IN ({','.join('?' * len(_part))})",
                    _part)
                rows.extend(c.fetchall())
        return rows

    _rows = _read_state_rows(_queried)
    _total_after = _runtime_status_write_gen()
    if _reuse and _total_after != _total and _queried != _ids:
        _rows = _read_state_rows(_ids)
        _total_after = _runtime_status_write_gen()
    _fresh = {i: None for i in _ids}
    for _r in _rows:
        _fresh[int(_r[0])] = (
            issue_status_text(_r[1]),
            _normalized_issue_stage(_r[3] if len(_r) > 3 else "", _r[2] if len(_r) > 2 else ""),
        )
    with _issue_status_snapshot_lock:
        _stable = _total_after == _total
        if not _reuse:
            if _stable:
                _issue_status_snapshot["data"] = dict(_fresh)
                _issue_status_snapshot["ts"] = _now
                _issue_status_snapshot["changes"] = _total_after
                return {i: _issue_status_snapshot["data"].get(i) for i in _ids}
            _issue_status_snapshot["ts"] = 0.0
            return _fresh
        if _stable:
            for _r in _rows:
                _issue_status_snapshot["data"][int(_r[0])] = (
                    issue_status_text(_r[1]),
                    _normalized_issue_stage(_r[3] if len(_r) > 3 else "", _r[2] if len(_r) > 2 else ""),
                )
            for i in _queried:
                if i not in _issue_status_snapshot["data"]:
                    _issue_status_snapshot["data"][i] = None
            return {i: _issue_status_snapshot["data"].get(i) for i in _ids}
        _issue_status_snapshot["ts"] = 0.0
        return _fresh


def _cached_list_is_current(payload) -> bool:
    """Verify cached card status/stage still match authoritative issue rows."""
    try:
        _items = payload.get("issues") if isinstance(payload, dict) else None
        if not isinstance(_items, list):
            _cols = payload.get("columns") if isinstance(payload, dict) else None
            _items = ([_it for _lst in _cols.values() if isinstance(_lst, list) for _it in _lst]
                      if isinstance(_cols, dict) else None)
        if not isinstance(_items, list) or not _items:
            return True
        _pairs = []
        for _it in _items:
            if not isinstance(_it, dict) or _it.get("is_pr_event"):
                continue
            _id = _it.get("id")
            if _id is None or not str(_id).isdigit():
                continue
            _pairs.append((int(_id), issue_status_text(_it.get("status")),
                           _it.get("stage") if "stage" in _it else None))
        if not _pairs:
            return True
        _live = _issue_status_by_ids([p[0] for p in _pairs])
        _live_stage = _issue_stage_by_ids([p[0] for p in _pairs]) if any(
            p[2] is not None for p in _pairs) else {}
        for _id, _cached, _cached_stage in _pairs:
            if _live.get(_id) is None or _live.get(_id) != _cached:
                return False
            if _cached_stage is not None and _live_stage.get(_id) != str(_cached_stage or ""):
                return False
        return True
    except Exception as _e:
        log.warning(f"issues: cached list freshness check failed, recompute: {_e}")
        return False

def _repo_live_keys(repo_keys: list[str]) -> list[str]:
    _keys = list(dict.fromkeys(str(k) for k in (repo_keys or []) if k))
    if not _keys:
        return []
    _ph = ",".join("?" * len(_keys))
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                f"SELECT DISTINCT repo_key FROM issue WHERE repo_key IN ({_ph})",
                tuple(_keys))
            _found = {str(r[0]) for r in c.fetchall() if r and r[0]}
        _live = [k for k in _keys if k in _found]
        if _live:
            return _live
    except Exception as _e:
        log.debug(f"issues: live repo probe failed: {_e}")
    return _keys

def _list_cache_predicate(predicate):
    def deco(fn):
        fn._list_cache_predicate = predicate
        return fn
    return deco


def _cached_repo_list(ttl: float = 30.0):
    def deco(fn):
        _cache: dict = {}
        _inflight: dict = {}
        _lock = _th_cache.Lock()
        _predicate = getattr(fn, "_list_cache_predicate", None)
        _co_vars = fn.__code__.co_varnames
        _page_idx = _co_vars.index("page")
        _per_page_idx = _co_vars.index("per_page")

        def _fresh_hit(_key, _now, _token):
            _hit = _cache.get(_key)
            if _hit and (_now - _hit[0]) < ttl and _hit[2] == _token \
                    and _cached_list_is_current(_hit[1]):
                return _copy_cache.deepcopy(_hit[1])
            return None

        @_ft_cache.wraps(fn)
        def wrapper(*args, **kwargs):
            from src.domains.runtime.issues_center import resolve_issues_page_params
            _page = (kwargs["page"] if "page" in kwargs
                     else args[_page_idx] if len(args) > _page_idx else 1)
            _per_page = (kwargs["per_page"] if "per_page" in kwargs
                         else args[_per_page_idx] if len(args) > _per_page_idx else None)
            _, _resolved_per_page = resolve_issues_page_params(_page, _per_page)
            if _resolved_per_page == 0:
                return fn(*args, **kwargs)
            if _predicate is not None and not _predicate(*args, **kwargs):
                return fn(*args, **kwargs)
            _u = kwargs.get("user") or {}
            _uid = (_u.get("id") if isinstance(_u, dict) else None) or ""
            # 组织上下文参与缓存键：同一用户同一仓库在个人空间/不同团队组织下
            # 看到的集合不同（org 过滤在函数内按 user["org_id"] 决定），漏掉会在
            # 切组织后 30s 内复用上一组织的结果（跨仓/跨组织串数据）。
            _org_ctx = (
                str(_u.get("org_id") or ""),
                str(_u.get("org_role") or ""),
            ) if isinstance(_u, dict) else ("", "")
            _owner = str(args[0]) if len(args) > 0 else str(kwargs.get("owner") or "")
            _repo = str(args[1]) if len(args) > 1 else str(kwargs.get("repo") or "")
            try:
                from src.kernel.repo_key import current_request_provider
                _provider = current_request_provider(f"{_owner}/{_repo}")
            except Exception as _exc:
                log.debug(f"issues: current_request_provider failed: {_exc}")
                _provider = ""
            _key = (
                _uid,
                _org_ctx,
                _provider,
                str(_search_max_results()),
                str(_search_timeout_seconds()),
                tuple(str(a) for a in args),
                tuple(sorted((k, str(v)) for k, v in kwargs.items() if k != "user")),
            )
            _token = _pr_list_cache_token(args, kwargs)
            while True:
                _now = _time_cache.time()
                _hit = _fresh_hit(_key, _now, _token)
                if _hit is not None:
                    return _hit
                _mem = None
                flight = None
                leader = False
                with _lock:
                    # Lock protects only in-memory cache/in-flight state; stale
                    # cache freshness checks (DB reads) run outside the lock.
                    _cand = _cache.get(_key)
                    if _cand and (_now - _cand[0]) < ttl and _cand[2] == _token:
                        _mem = _cand
                    else:
                        flight = _inflight.get(_key)
                        if flight is None:
                            flight = {"event": _th_cache.Event(),
                                      "result": None, "error": None}
                            _inflight[_key] = flight
                            leader = True
                if _mem is None:
                    break
                if _cached_list_is_current(_mem[1]):
                    return _copy_cache.deepcopy(_mem[1])
                with _lock:
                    if _cache.get(_key) is _mem:
                        _cache.pop(_key, None)
            if not leader:
                if not flight["event"].wait(timeout=30.0):
                    log.warning("issues: list cache single-flight wait timed out; computing directly")
                    return fn(*args, **kwargs)
                if flight.get("error") is not None:
                    raise flight["error"]
                if flight.get("result") is not None:
                    return _copy_cache.deepcopy(flight["result"])
                _hit = _fresh_hit(_key, _time_cache.time(), _token)
                if _hit is not None:
                    return _hit
                return fn(*args, **kwargs)
            try:
                _res = fn(*args, **kwargs)
                _store_token = _token
                if _token[1]:
                    _store_token = _pr_list_cache_token(args, kwargs)
                with _lock:
                    _cache[_key] = (_now, _copy_cache.deepcopy(_res), _store_token)
                    if len(_cache) > 64:
                        for _k in list(_cache)[:-64]:
                            _cache.pop(_k, None)
                flight["result"] = _res
                return _res
            except Exception as _exc:
                flight["error"] = _exc
                raise
            finally:
                with _lock:
                    _inflight.pop(_key, None)
                flight["event"].set()

        return wrapper
    return deco


# ── Issue #627：已完成需求的生产续接（发布）子单 ──────────────────────────────
# 依赖 issues_center.create_release_subissue 与 session_store.list_release_subissues。
from pydantic import Field as _Field

def _ensure_repo_visibility(user: dict, repo_key: str, owner_uid="") -> None:
    """发布子单读写前的可见性门（Issue #5251-SEC）。

    平台管理员、需求本人、目标仓托管成员放行；user_id=0 行不得只凭登录态被非成员读写。
    """
    if (user or {}).get("is_platform_admin"):
        return
    if str(owner_uid or "") not in ("", "0") and str(owner_uid) == str(user.get("id")):
        return
    from src.domains.runtime.routes.repo_access import require_repo_access
    require_repo_access(user, repo_key)


class _ProductionReleaseBody(BaseModel):
    candidate_sha: str = ""
    target_env: str = ""
    # PR #799 R3：与 target_env（≤64）宽严一致，验收证据引用限长（防超大 payload 直接落库）
    evidence_ref: str = _Field(default="", max_length=512)
    approved_at: str = ""

@router.post("/{issue_id}/production-release", operation_id="issues_production_release",
             summary="Create production release task for a completed issue (Issue #627)",
             description="User-authorized production continuation (release) entry for done/completed "
                         "issues: creates a unique release task bound to (issue, repo, full candidate "
                         "SHA, acceptance evidence, target env, approval source), then dispatches a "
                         "controlled sre a2a_event carrying the binding context. Validation chain: "
                         "auth -> terminal-state -> SRE acceptance -> candidate consistency -> target "
                         "env -> approval TTL -> uniqueness. Rejections preserve original acceptance "
                         "evidence (zero writes on reject paths). Result is backfilled separately "
                         "(deployed_success / deploy_failed / not_executed) — stage completed never "
                         "implies release success. Does NOT modify _TASK_STATUS_FLOWS terminal "
                         "semantics (bypass model). User-only: session token (tk_) -> 403.")
@audited
def create_production_release_endpoint(issue_id: int, body: _ProductionReleaseBody,
                                       user: dict = Depends(require_no_session_token_or_admin)):
    """Issue #627: 已完成需求的生产续接（发布）子单入口（用户身份授权，方案 C）。

    创建「发布子单」（复用现有子任务机制：parent_issue_id + is_subtask_mode=1，绑定
    repo/候选SHA/目标环境/验收引用，parent=本需求），子单 stage=sre 直通标准流水线
    到 sre 执行部署，子单终态 release_result 即发布结果三分支；零状态机改动、零平行表。


    PR #799 R4 保留：本端点为同步 def（FastAPI 自动调度线程池执行）——派发链路
    （a2a_endpoint，60s 超时）不再阻塞事件循环，派发慢时全站 API 不受影响。
    """
    from src.domains.runtime.issues_center import create_release_subissue, ProductionReleaseError
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number, user_id, status FROM issue WHERE id=? "
                  "AND (user_id=? OR user_id=0)", (issue_id, user["id"]))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    _repo_key, _issue_num, _owner_uid, _status = row[0], row[1], row[2], row[3]
    _ensure_repo_visibility(user, _repo_key, _owner_uid)
    # 平台建单 token：优先仓库 bot token，其次用户 GitCode token（测试环境可为空，由建单失败兜底）
    _api_token = ""
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
        _api_token = get_repo_token_with_refresh(_repo_key) or ""
    except Exception:
        _api_token = ""
    if not _api_token:
        try:
            # D37/S57：repo 上下文必须按 repo_key 前缀派生 provider，禁止折叠 gitcode
            from src.api.deps import get_user_token_for_repo
            _api_token = get_user_token_for_repo(_repo_key, user.get("username") or "",
                                                 user_id=user.get("id") or "") or ""
        except Exception:
            _api_token = ""
    try:
        out = create_release_subissue(
            repo_key=_repo_key, issue_number=_issue_num,
            candidate_sha=body.candidate_sha or "",
            target_env=body.target_env or "",
            evidence_ref=body.evidence_ref or "",
            approved_by=str(user.get("id") or ""),  # D105：账号 id 已 UUID 字符串化（原 int() 崩溃）
            approved_at=body.approved_at or "",
            api_token=_api_token)
    except ProductionReleaseError as _e:
        raise HTTPException(status_code=_e.status, detail={"code": _e.status, "message": _e.message,
                                                           "error_code": _e.code})
    out["issue_id"] = issue_id
    return out

@router.get("/{issue_id}/production-release", operation_id="issues_production_release_list",
            summary="Query production release tasks of an issue (Issue #627)",
            description="Lists production release tasks for the issue with status, result branch "
                        "(deployed_success/deploy_failed/not_executed), failure reason and binding "
                        "elements (candidate SHA / target env / evidence / approval source).")
def list_production_releases(issue_id: int, user: dict = Depends(require_no_session_token_or_admin)):
    """Issue #627: 查询发布子单列表（状态/结果三分支/失败原因/绑定要素随行返回）。"""
    from src.api.session_store import list_release_subissues
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT repo_key, issue_number, user_id FROM issue WHERE id=? "
                  "AND (user_id=? OR user_id=0)", (issue_id, user["id"]))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
    _repo_key, _issue_num, _owner_uid = row[0], row[1], row[2]
    _ensure_repo_visibility(user, _repo_key, _owner_uid)
    releases = list_release_subissues(_repo_key, _issue_num)
    return {"issue_id": issue_id, "issue_number": _issue_num, "repo_key": _repo_key,
            "releases": releases, "total": len(releases)}

@router.get("/{owner}/{repo}", operation_id="issues_list", summary="Repo issue list (stage/status enriched)", description="Repo issue list (unified all view) enriched with stage/status/events. Issue #2082 paging (semantics unified with issues_mine/gitrepo_milestones): page is 1-based; per_page defaults to 20 when omitted (env ISSUES_DEFAULT_PER_PAGE, set 0 to restore the legacy full-list default), clamped to max 100 (over-limit clamped, not rejected), 0 means explicit full list; `per_page>0` enables true server-side paging (LIMIT/OFFSET, response carries total/page/per_page/has_more); default `per_page=0` returns the full list with terminal statuses (completed/cancelled) capped to the `recent_terminal` (default 30) most recent (pass `recent_terminal=0` or an explicit `status` filter for the full set). Issue #926: PR pseudo-cards merge into the same LIMIT/OFFSET paging window (counted in total); `q` (title/number substring) and `statuses` (comma-separated multi-status) add server-side filtering; paged responses slim attachments to `attachments_count`. Issue #4923: `status` is an exact match on issue.status with no terminal bucket (completed/failed/cancelled are not merged), and the same single-status filter applies to PR pseudo-cards; `statuses` takes precedence when both `status` and `statuses` are given, so `status=<x>` and `statuses=<x>` return the same set. Issue #6550: synthetic subscription cards (`is_synthetic=true`, empty/zero issue_number) are excluded by default; pass `include_synthetic=1` to return them with `is_synthetic`/`synthetic_kind` marked; PR subscription pseudo-cards (`is_pr_event`) are unaffected.")
@_search_timeout_guard
@_cached_repo_list(30.0)
@_list_cache_predicate(lambda *a, **k: k.get("fields", "full") != "basic")
def list_repo_issues(owner: str, repo: str,
                     status: str = Query("", pattern="^(active|processing|awaiting_input|pending_review|completed|cancelled|failed|disposed|)$"),
                     sort_order: str = Query("desc", pattern="^(desc|asc)$", description="按创建时间排序方向"),
                     mode: str = Query("default", pattern="^(default|time)$", description="default=状态优先；time=纯时间序"),
                     assignees: str = Query("", description="按责任人筛选(逗号分隔)"),
                     creators: str = Query("", description="按创建人筛选(逗号分隔, Issue #805)"),
                     q: str = Query("", max_length=200, description="Issue #926：标题/编号模糊搜索（服务端过滤）"),
                     statuses: str = Query("", max_length=200, description="Issue #926：多状态筛选（逗号分隔 issue.status）"),
                     scene_id: str = Query("", max_length=100, description="Filter by scene (pipeline) id; empty means no filter."),
                     page: int = Query(1, ge=1, description="页码（1-based，per_page>0 时生效）"),
                     per_page: int | None = Query(None, ge=0, description="每页条数；缺省=默认 20（ISSUES_DEFAULT_PER_PAGE 可调，置 0 回退 legacy 全量）；0=显式全量（终态不再截断）；上限 100，超限夹取"),
                     recent_terminal: int | None = Query(None, ge=0, description="全量模式下终态(completed/cancelled)保留的最近条数；缺省=30（显式 per_page=0 的全量逃生口缺省=0 不截断）；0=全量"),
                     include_deleted: int = Query(0, ge=0, le=1, description="Issue #995：默认过滤 VCS 侧已确认删除的卡片（回写 vcs_exists=0 且已核验）；1=审计模式返回并标记。未核验卡片按存在处理（fail-open 不隐藏）。"),
                     include_synthetic: int = Query(0, ge=0, le=1, description="Issue #6550：默认过滤合成订阅卡（is_synthetic=true，如 issue_number 为 0/空的 assignee 订阅卡）；1=审计模式返回并标记 is_synthetic/synthetic_kind。默认 0 只返回真实 Issue。"),
                     fields: str = Query("full", pattern="^(full|basic)$", description="Issue #7789：响应字段投影；basic=查重轻量模式，仅返回 number/title/state/status，跳过事件/阶段/附件富化与 PR 卡重字段回填；full=默认完整列表。大仓库超时可用 q/statuses 收窄或缩小 per_page。"),
                     user: dict = Depends(require_org_member)):
    """仓库 Issue 列表（归一：收编原 repo/{owner}/{repo}，复用 _query_tasks 富化 + 事件聚合）。

    - 按 owner/repo 定位仓库，返回全部卡片富化（scene/stage/is_running/agent_statuses）+ events_count/latest_event
    - 排序按 created_at + 状态优先级（mode 可切换纯时间序）
    - 行为对齐原 issues_list（仓库 public 读聚合，无显式仓库权限门禁）
    - Issue #995 VCS 存在性过滤：默认隐藏「已确认删除」（vcs_exists=0 且
      vcs_checked_at 已核验）的卡片，include_deleted=1 审计返回并标记
      （vcs_check/is_vcs_deleted 回显）；未核验（vcs_checked_at 空）fail-open
      不隐藏。过滤条件进同一 WHERE，分页 total/has_more 与过滤集合一致。
    - Issue #542 三种模式：
      * per_page>0：真分页（COUNT + LIMIT/OFFSET，响应含 total/page/per_page/has_more）
        Issue #926：PR 伪卡片并入同一分页窗口（issue 行窗口取 offset+per_page+PR 数，
        与全量 PR 卡按同排序键合并后切页；total 计入 PR 卡，滚动累计与 total 一致）
      * 默认（per_page=0，无 status 过滤，recent_terminal>0）：非终态全量 + 终态最近 N 条
        （分析文档第一步"数据截断"：前端不改也能先受益，翻页再拉走 per_page）
      * recent_terminal=0 或显式 status 过滤：legacy 全量返回
    - Issue #926：q（标题/编号 LIKE）与 statuses（逗号分隔多状态）为服务端过滤，
      PR 伪卡片同口径过滤（statuses 匹配映射后的 task_status）。
    - Issue #4923：单 status 亦为精确过滤（不并入终态桶），且同样压到 PR 伪卡片；
      statuses 优先于 status，故 status=<x> 与 statuses=<x> 返回集合一致。
    - Issue #6550：默认过滤合成订阅卡（is_synthetic=true，issue_number 为 0/空），
      过滤进同一 WHERE，分页 total/has_more 与过滤后集合同口径；include_synthetic=1
      审计旁路返回并标记 is_synthetic/synthetic_kind。PR 订阅伪卡片（is_pr_event）不受影响。
    - Issue #7789：分页路径按当前页编号收窄附件与事件/stage 查询；PR 订阅卡先以轻量
      投影参与合并排序，切页后只对页内 PR 补全重字段。fields=basic 提供查重轻量投影。
    """
    from src.domains.runtime.issues_center import _query_tasks, _build_assignee_filter, _build_creator_filter, resolve_issues_page_params, issues_full_list_max_rows
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    guard_repo_read(user, "repo.issue.read", f"{owner}/{repo}")
    repo_keys = _repo_live_keys(repo_keys)
    clauses, params = _issue_repo_default_clauses(
        repo_keys, include_deleted=bool(include_deleted),
        include_synthetic=bool(include_synthetic))
    statuses_set = set()
    if statuses:
        _allowed = _LIST_ALLOWED_STATUSES
        statuses_set = {s.strip() for s in statuses.split(",") if s.strip()} & _allowed
        if not statuses_set:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "statuses 参数不含任何合法状态值（active/processing/awaiting_input/pending_review/completed/cancelled/failed/disposed）"})
        clauses.append(f"status IN ({','.join('?' * len(statuses_set))})")
        params.extend(sorted(statuses_set))
    elif status:
        clauses.append("status=?")
        params.append(status)
    _scene_filter = scene_id.strip() if isinstance(scene_id, str) and scene_id else ""
    if _scene_filter:
        clauses.append("scene_id=?")
        params.append(_scene_filter)
    # Issue #926 / #7793：q 搜索（FTS/FULLTEXT 索引，短词回退 LIKE）
    _issue_search_clause(q, clauses, params)
    from src.domains.mgmt.public import is_org_personal_read
    _org_id = user.get("org_id", 0)
    _is_personal = is_org_personal_read(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal else _org_id
    # 组织隔离
    if _filter_org_id:
        clauses.append("org_id=?")
        params.append(_filter_org_id)
    _build_assignee_filter(assignees, clauses, params)
    where = " AND ".join(clauses)
    _order_dir = "DESC" if sort_order == "desc" else "ASC"
    _order_by = f"created_at {_order_dir}"
    if mode == "default":
        _order_by = f"{_status_order_sql()}, created_at {_order_dir}"




    _per_page_explicit = per_page is not None

    page, per_page = resolve_issues_page_params(page, per_page)
    _search_cap = _search_max_results() if str(q or "").strip() else None
    if _search_cap is not None and per_page > 0:
        per_page = min(per_page, _search_cap)
    if per_page == 0:
        if status or statuses_set:
            _metrics_per_page_zero_inc("allowed")
        else:
            _full_limit = issues_full_list_max_rows()
            if _full_limit is None:
                _metrics_per_page_zero_inc("error")
                raise HTTPException(status_code=503, detail={
                    "code": 503,
                    "error_code": "FULL_LIST_GUARD_UNAVAILABLE",
                    "message": _full_list_guard_message(owner, repo),
                })
            _full_total = _count_issues(where, params, label="issues list full guard")
            _pr_total = None
            if _full_total is not None and _full_total <= _full_limit:
                _pr_total = _count_pr_subscription_cards(
                    repo_keys, q=q, scene_id=_scene_filter,
                    limit=_full_limit - _full_total + 1)
            if _full_total is None or (_full_total <= _full_limit and _pr_total is None):
                _metrics_per_page_zero_inc("error")
                raise HTTPException(status_code=503, detail={
                    "code": 503,
                    "error_code": "FULL_LIST_GUARD_UNAVAILABLE",
                    "message": _full_list_guard_message(owner, repo),
                })
            if _pr_total is not None:
                _full_total += _pr_total
            if _full_total > _full_limit:
                _metrics_per_page_zero_inc("blocked")
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "FULL_LIST_TOO_LARGE",
                    "total": _full_total,
                    "max_rows": _full_limit,
                    "message": _full_list_guard_message(owner, repo, _full_total, _full_limit),
                })
            _metrics_per_page_zero_inc("allowed")

    if recent_terminal is None:

        recent_terminal = 0 if (_per_page_explicit and per_page == 0) else 30


    _total = None
    _page_row_count = None
    # Issue #926：PR 伪卡片先取（全量聚合，含 q/statuses 同口径过滤），
    # 分页模式下并入统一 LIMIT/OFFSET 窗口。
    # Issue #4923：单 status 也要压到 PR 伪卡片上（与 statuses 精确语义一致）。
    # 此前 PR 卡只受 statuses 过滤，`--status cancelled` 会静默混入 status=completed/
    # failed 的 PR 卡，total 随之虚高；单值/多值同口径后返回集合才与 statuses 一致。
    # statuses 优先于 status（与 issue 行 where 子句的互斥判定保持同一优先级）。
    _basic = (fields == "basic")
    _pr_status_filter = statuses_set or ({status} if status else set())
    _pr_light = _basic or per_page > 0
    _use_summary_window = bool(
        per_page > 0 and not _scene_filter and _PR_SUMMARY_WINDOW_ENABLED)
    pr_items = []
    if not _use_summary_window:
        _pr_cards = _query_pr_subscription_events(repo_keys, cache=True, light=_pr_light)
        pr_items = _filter_pr_items(_pr_cards, q, _pr_status_filter, _scene_filter)
        for _pit in pr_items:
            _pit.setdefault("attachments", [])
            # Issue #805: PR 伪卡片无创建人概念（触发者语义保留 assignee），creator 置空防前端 undefined
            _pit.setdefault("creator", "")
    if per_page > 0:
        # ---- 真分页（Issue #926：PR 伪卡片并入统一窗口）----
        # Issue #926 / #7793：q 走 FTS/FULLTEXT 索引后仍不返精确 total（total=null），
        # has_more 按"本页是否满页"推断（最多多探一次空页，前端已按 has_more 终止）；
        # 无 q 时 COUNT 走索引，保持精确值。
        _offset = (page - 1) * per_page
        if _offset > 20000:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"深分页超过上限（偏移 {_offset} 条 > 20000），请用 q / statuses 收窄、调小 per_page 或使用 fields=basic 后再翻页"})
        issues = []
        _page_pr = []
        _used_summary = False
        if _use_summary_window:
            try:
                if q:
                    _pr_count_total, _plight_all = _load_pr_summary_light_window(
                        repo_keys, q, _pr_status_filter, None, 0, mode, sort_order)
                    _issue_start = max(0, _offset - _pr_count_total)
                    _page_issues = _query_tasks(
                        where, params, _order_by, include_user_id=True,
                        limit=per_page + _pr_count_total, offset=_issue_start)
                    _pr_stubs: list[dict] = []
                    for _r in _plight_all:
                        _prn = int(_r[1])
                        _pr_stubs.append({
                            "id": -_prn, "issue_number": _prn, "number": _prn,
                            "title": _r[3] or "", "status": _r[5] or "",
                            "created_at": _r[6] or "", "repo_key": repo_keys[0] if repo_keys else "",
                            "is_pr_event": True, "latest_seq": _r[2] or 0,
                        })
                    _merged = list(_page_issues) + _pr_stubs
                    _merge_sort_items(_merged, mode, sort_order)
                    _page = _merged[min(_offset, _pr_count_total):][:per_page]
                    _page_issues_out = [it for it in _page if not it.get("is_pr_event")]
                    _page_pr_stubs = [it for it in _page if it.get("is_pr_event")]
                    _page_pr_out = _finalize_pr_page_cards(_page_pr_stubs, repo_keys, _basic)
                    issues = _page_issues_out
                    _page_pr = _page_pr_out
                    _page_row_count = len(_page)
                    _total = None
                else:
                    _cnt = _count_issues(where, params)
                    if _cnt is None:
                        raise RuntimeError("issue count unavailable for summary page window")
                    _pr_count_total, _ = _load_pr_summary_light_window(
                        repo_keys, q, _pr_status_filter, 0, 0, mode, sort_order)
                    _issue_start = max(0, _offset - _pr_count_total)
                    _issue_end = min(_cnt, _offset + per_page)
                    _issue_limit = max(0, _issue_end - _issue_start)
                    _page_issues = _query_tasks(
                        where, params, _order_by, include_user_id=True,
                        limit=_issue_limit, offset=_issue_start)
                    _pr_start = max(0, _offset - _cnt)
                    _pr_end = min(_pr_count_total, _offset + per_page)
                    _pr_limit = max(0, _pr_end - _pr_start)
                    _, _plight = _load_pr_summary_light_window(
                        repo_keys, q, _pr_status_filter, _pr_limit, _pr_start, mode, sort_order)
                    _pr_stubs = []
                    for _i, _r in enumerate(_plight):
                        _prn = int(_r[1])
                        _pr_stubs.append({
                            "id": -_prn, "issue_number": _prn, "number": _prn,
                            "title": _r[3] or "", "status": _r[5] or "",
                            "created_at": _r[6] or "", "repo_key": repo_keys[0] if repo_keys else "",
                            "is_pr_event": True, "latest_seq": _r[2] or 0,
                            "_local_rank": _pr_start + _i, "_kind": "pr",
                        })
                    for _i, _it in enumerate(_page_issues):
                        _it["_local_rank"] = _issue_start + _i
                        _it["_kind"] = "issue"
                    _merged = list(_page_issues) + _pr_stubs
                    _merge_sort_items(_merged, mode, sort_order)
                    _seen_issue = _seen_pr = 0
                    _page_ordered: list[tuple] = []
                    for _it in _merged:
                        if _it.get("_kind") == "issue":
                            _rank = int(_it.get("_local_rank") or 0) + _pr_start + _seen_pr
                            _seen_issue += 1
                        else:
                            _rank = int(_it.get("_local_rank") or 0) + _issue_start + _seen_issue
                            _seen_pr += 1
                        if _offset <= _rank < _offset + per_page:
                            _page_ordered.append((_it.get("_kind"), _it))
                    _page_issues_out = []
                    _page_pr_stubs = []
                    for _kind, _it in _page_ordered:
                        _it.pop("_kind", None)
                        _it.pop("_local_rank", None)
                        if _kind == "issue":
                            _page_issues_out.append(_it)
                        else:
                            _page_pr_stubs.append(_it)
                    _page_pr_out = _finalize_pr_page_cards(_page_pr_stubs, repo_keys, _basic)
                    issues = _page_issues_out
                    _page_pr = _page_pr_out
                    _page_row_count = len(issues) + len(_page_pr)
                    _total = _cnt + _pr_count_total
                _used_summary = True
            except HTTPException:
                raise
            except _PrSummaryNotReady:
                _used_summary = False
            except Exception:
                log.warning("issues: PR summary page path failed; falling back to legacy scan",
                            exc_info=True)
                _used_summary = False
        if not _used_summary:
            if not pr_items:
                pr_items = _filter_pr_items(
                    _query_pr_subscription_events(repo_keys, cache=True, light=_pr_light),
                    q, _pr_status_filter, _scene_filter)
                for _pit in pr_items:
                    _pit.setdefault("attachments", [])
                    _pit.setdefault("creator", "")
            # Issue #926：窗口化取数（替代深页 0..offset+per_page+pr 全前缀拉取，O(page) 而非 O(offset)）。
            # 合并序中 issue 行的全局位次 p 满足 seq-pr ≤ p ≤ seq（pr=PR 卡总数），故页窗口
            # [_offset, _offset+per_page) 内的 issue 行其 seq 必落在 [max(0,_offset-pr), _offset+per_page)；
            # 本地合并列表（窗口 issue 行 + 全部 PR 卡）排序后，前缀恰有 min(_offset, pr) 条
            # 全局位次 < _offset 的多余项，从该位置切片即得全局页窗口。
            _pr_count = len(pr_items)
            _cnt = None if q else _count_issues(where, params)
            _total = None if q else ((0 if _cnt is None else _cnt) + _pr_count)
            issues = _query_tasks(where, params, _order_by, include_user_id=True,
                                  limit=per_page + _pr_count, offset=max(0, _offset - _pr_count))
            _merged = list(issues) + list(pr_items)
            _merge_sort_items(_merged, mode, sort_order)
            _page = _merged[min(_offset, _pr_count):][:per_page]
            issues = [it for it in _page if not it.get("is_pr_event")]
            _page_pr = [it for it in _page if it.get("is_pr_event")]
            _page_row_count = len(_page)
            if not _basic and _page_pr:
                _page_pr_nums = sorted({
                    int(it.get("number") or it.get("issue_number") or 0)
                    for it in _page_pr
                    if str(it.get("number") or it.get("issue_number") or "").isdigit()
                    and int(it.get("number") or it.get("issue_number") or 0) > 0
                })
                if _page_pr_nums:
                    _full_cards = _query_pr_subscription_events(
                        repo_keys, cache=True, pr_numbers=_page_pr_nums)
                    _full_map = {
                        int(c.get("number") or c.get("issue_number") or 0): c
                        for c in _full_cards
                    }
                    _page_pr = [
                        _full_map.get(
                            int(it.get("number") or it.get("issue_number") or 0), it)
                        for it in _page_pr
                    ]
                    for _pit in _page_pr:
                        _pit.setdefault("attachments", [])
                        _pit.setdefault("creator", "")

    elif status or statuses_set or recent_terminal <= 0:
        # ---- legacy 全量（显式 status 过滤 = 调用方明确要该状态全量）----
        issues = _query_tasks(
            where, params, _order_by, include_user_id=True,
            **({"limit": _search_cap} if _search_cap is not None else {}))
    else:
        _nt_where = where + " AND status IN ('active','processing','awaiting_input','pending_review','failed')"
        _t_where = where + " AND status NOT IN ('active','processing','awaiting_input','pending_review','failed')"
        _nt_limit = _search_cap
        _t_limit = recent_terminal
        if _search_cap is not None:
            _t_limit = _search_cap if recent_terminal <= 0 else min(recent_terminal, _search_cap)
        issues = _query_tasks(
            _nt_where, params, _order_by, include_user_id=True,
            **({"limit": _nt_limit} if _nt_limit else {}))
        _terminal = _query_tasks(_t_where, params, f"created_at {_order_dir}", include_user_id=True,
                                 limit=_t_limit if _t_limit > 0 else None)
        issues = issues + _terminal
        if mode == "time" and issues:
            issues.sort(key=lambda it: it.get("created_at") or "", reverse=(sort_order == "desc"))

    # 事件聚合字段 + number/task_status/owner_agent 等别名（原 issues_list 字段兼容）
    # Issue #542：聚合按返回集合收窄（只格式化返回卡片的 events，不扫全仓事件）。
    # 空集合原样传下去（空列表 = 本页没有任何编号），不能 `or None`：筛不到任何卡片时
    # 那一次请求会把该仓全部历史事件读出来分组（整仓 8.7 万行级别）。
    if not _basic:
        _numbers = [str(it.get("issue_number")) for it in issues if it.get("issue_number")]
        group_map = _list_events_by_issue(repo_keys, numbers=_numbers)
        stage_map = _issue_stage_map(repo_keys, numbers=_numbers)

        # Issue #926 + #648：仓库级批量附件映射（避免逐卡 OBS list）；分页路径按当前页编号收窄（Issue #7789）
        _attach_map = (_issue_attachments_batch(repo_keys, numbers=_numbers)
                       if per_page > 0 else _issue_attachments_batch(repo_keys))
        for it in issues:
            _num = it.get("issue_number")
            # Issue #6514：保留 _query_tasks 已回填的 number（合成卡为稳定引用）；仅在缺失时兜底。
            it["number"] = it.get("number") or _num
            it["task_status"] = it["task_status"] if "task_status" in it else it.get("status", "")
            # Issue #6550：合成订阅卡标识（与 issues_center /mine 同源），
            # 便于 include_synthetic=1 时显式识别；真实 Issue 为 false/空串。
            it["is_synthetic"] = is_synthetic_card_ident(_num)
            it["synthetic_kind"] = synthetic_card_kind(_num)
            _st = stage_map.get(str(_num or "")) or {}
            it["owner_agent"] = it.get("owner_agent") or _st.get("owner_agent", "vod")
            it.setdefault("assignee", _st.get("assignee", ""))
            it.setdefault("parent_issue_id", _st.get("parent_issue_id", ""))
            it.setdefault("is_subtask_mode", _st.get("is_subtask_mode") or 0)
            # Issue #4341：卡片自带 repo_key 优先（多平台别名逐个构造候选键），
            # 再退回请求级候选集——桶键为 `<provider>:<ident>`，不再按裸编号取。
            evs = _issue_group_events(
                group_map, [rk for rk in ([it.get("repo_key") or ""] + repo_keys) if rk],
                _num) or []
            it["events_count"] = len(evs)
            # Issue #4162（QA round-14 N2②）：卡片层读失败可区分（不与「无事件」混淆）。
            if _group_read_failed(group_map):
                it["events_read_error"] = True
            # P1-E: Slim latest_event to essential fields (reduce response from ~713KB)
            _ev = evs[-1] if evs else None
            if _ev:
                it["latest_event"] = {
                    "seq": _ev.get("seq"),
                    "status": _ev.get("status"),
                    "title": _ev.get("title"),
                    "created_at": _ev.get("created_at"),
                }
            else:
                it["latest_event"] = None
            # P1-E: Remove heavy fields not needed in list view (detail page has /issues/{id}/pipeline)
            it.pop("agent_statuses", None)
            it.pop("task_description", None)
            # Issue #648：统一列表卡片带附件清单（无附件为 []，前端附件区直接消费）
            # PR 订阅伪卡片（is_pr_event）编号与 GitCode PR 对应，不是 issue 附件目录编号；
            # PR 号与同仓 issue 号重合时会命中错误附件目录，显式置 [] 防错配
            # Issue #926 + #648 合并口径：附件清单走仓库级批量映射（_attach_map，避免逐卡 OBS list）；
            # 分页模式瘦身——不回 attachments 清单（仅 attachments_count），计数直接取批量映射长度
            # （无需再走 _issue_attachments_count 的 URL 预签名/元数据构造成本），前端按 count
            # 判定 count=0 免请求直渲 / count>0 走 /issues/{id}/attachments 异步填充。
            if it.get("is_pr_event"):
                it["attachments"] = []
                it["attachments_count"] = 0
            else:
                _att = _attach_map.get(str(_num or ""), [])
                if per_page > 0:
                    it.pop("attachments", None)
                else:
                    it["attachments"] = _att
                it["attachments_count"] = len(_att)

    if per_page > 0:
        issues.extend(_page_pr)
    else:
        issues.extend(pr_items)
        _merge_sort_items(issues, mode, sort_order)
        if _search_cap is not None and len(issues) > _search_cap:
            issues = issues[:_search_cap]

    for it in issues:
        it.setdefault("is_synthetic", False)
        it.setdefault("synthetic_kind", "")

    if _basic:
        issues = [{
            "number": it.get("number", it.get("issue_number")),
            "title": it.get("title", ""),
            "state": it.get("state", ""),
            "status": it.get("status", it.get("task_status", "")),
        } for it in issues]

    # Issue #542：分页模式返回服务端分页元数据；非分页模式 total 维持 len(issues)（兼容旧语义）
    # Issue #6843：场景筛选选项与列表分页/筛选无关，恒返回仓库关联场景的全量去重集，
    # 否则调用方只能从本页 issue 行反推出被截断的下拉取值域。
    _scene_options = _repo_scene_options(owner, repo)
    if _total is not None:
        return {"issues": issues, "total": _total, "page": page, "per_page": per_page,
                "has_more": (page - 1) * per_page + (_page_row_count or 0) < _total,
                "scene_options": _scene_options}
    if per_page > 0:
        return {"issues": issues, "total": None, "page": page, "per_page": per_page,
                "has_more": (_page_row_count or 0) >= per_page,
                "scene_options": _scene_options}
    return {"issues": issues, "total": len(issues), "scene_options": _scene_options}


def _loop_rate_percent_half_up(closed: int, total: int) -> int:
    if total <= 0:
        return 0
    return (200 * closed + total) // (2 * total)


def _full_list_guard_message(owner: str, repo: str, total: int | None = None,
                             max_rows: int | None = None) -> str:
    action = (f"请改用分页（per_page=100&page=1）、用 status/statuses 收窄，"
              f"或调用 /api/issues/{owner}/{repo}/loop-stats 获取统计")
    if total is None:
        return f"无法校验 per_page=0 全量返回行数，已拒绝请求；{action}"
    return f"仓库需求共 {total} 条，超过 per_page=0 全量返回上限 {max_rows}；{action}"


_PR_CARD_NUM_SQL = (
    "CAST(SUBSTR(issue_id, 5, CASE WHEN INSTR(SUBSTR(issue_id, 5), '_') > 0 "
    "THEN INSTR(SUBSTR(issue_id, 5), '_') - 1 ELSE LENGTH(issue_id) - 4 END) AS INTEGER)"
)
def _pr_card_count_fetch_size() -> int | None:
    raw = (os.environ.get("GRAPE_PR_CARD_COUNT_FETCH_SIZE") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _count_pr_subscription_cards(repo_keys: list[str], q: str = "",
                                 scene_id: str = "",
                                 limit: int | None = None) -> int | None:
    if not repo_keys:
        return 0
    _q = q.strip() if isinstance(q, str) else ""
    _scene_filter = scene_id.strip() if isinstance(scene_id, str) else ""
    placeholders = ",".join("?" * len(repo_keys))
    num_sql = _PR_CARD_NUM_SQL
    try:
        with runtime_read(_rt_db) as c:
            if _q or _scene_filter:
                sql = (
                    f"SELECT p.pr_num, e.title, e.issue_id, e.scene_id FROM ("
                    f"SELECT {num_sql} AS pr_num, MAX(seq) AS max_seq FROM events "
                    f"WHERE repo_key IN ({placeholders}) AND issue_id LIKE ? "
                    f"AND ({num_sql}) > 0 GROUP BY {num_sql}) p "
                    f"JOIN events e ON e.seq = p.max_seq")
                params = [*repo_keys, "#pr_%"]
                if _q:
                    sql += (" WHERE (LOWER(e.title) LIKE ? "
                            "OR CAST(p.pr_num AS TEXT) LIKE ?)")
                    _needle = f"%{_q.lower()}%"
                    params.extend([_needle, _needle])
                if limit is not None and not _scene_filter:
                    sql += " LIMIT ?"
                    params.append(int(limit))
                c.execute(sql, tuple(params))
                count = 0
                _fetch_size = _pr_card_count_fetch_size()
                while True:
                    rows = (c.fetchmany(_fetch_size) if _fetch_size
                            else c.fetchmany())
                    if not rows:
                        break
                    for pr_num, title, iid, ev_scene in rows:
                        _card_scene = _pr_event_scene(
                            {"issue_id": iid, "scene_id": ev_scene})
                        if _pr_card_matches_filters(
                                pr_num, title, "", _card_scene,
                                _q, set(), _scene_filter):
                            count += 1
                            if limit is not None and count >= limit:
                                return count
                return count
            sql = (f"SELECT DISTINCT {num_sql} AS pr_num FROM events "
                   f"WHERE repo_key IN ({placeholders}) AND issue_id LIKE ? "
                   f"AND ({num_sql}) > 0")
            params = (*repo_keys, "#pr_%")
            if limit is not None:
                sql += " LIMIT ?"
                params = (*repo_keys, "#pr_%", int(limit))
            c.execute(sql, params)
            return len(c.fetchall())
    except Exception as e:
        log.warning(f"pr subscription card count failed: {e}")
        return None


def _repo_loop_stats(repo_keys: list[str]) -> dict:
    from src.domains.mgmt.public import get_repo_scene_strict
    clauses, params = _issue_repo_default_clauses(repo_keys)
    where = " AND ".join(clauses)
    sql = (
        "SELECT repo_key, scene_id, COUNT(*), "
        "SUM(CASE WHEN TRIM(COALESCE(status, ''))='completed' THEN 1 ELSE 0 END) "
        f"FROM issue WHERE {where} GROUP BY repo_key, scene_id")
    with runtime_read(_rt_db) as c:
        c.execute(sql, params)
        rows = c.fetchall()
    defaults: dict[str, str] = {}
    buckets: dict[str, dict] = {}
    for r in rows:
        rk = str(r[0] or "")
        sid = str(r[1] or "").strip()
        total = int(r[2] or 0)
        closed = int(r[3] or 0)
        if total <= 0:
            continue
        if not sid:
            if rk not in defaults:
                defaults[rk] = get_repo_scene_strict(rk) or ""
            sid = defaults[rk]
            if not sid:
                continue
        row = buckets.setdefault(sid, {"total": 0, "closed": 0})
        row["total"] += total
        row["closed"] += closed
    out = {}
    for sid, row in buckets.items():
        total = row["total"]
        closed = row["closed"]
        if total <= 0:
            continue
        out[sid] = {
            "total": total,
            "closed": closed,
            "rate": _loop_rate_percent_half_up(closed, total),
        }
    return out


@router.get("/{owner}/{repo}/scene-options", operation_id="issues_scene_options",
            summary="Repo scene filter options (full, deduped)",
            description="Full, deduplicated scene options for the issue-list scene filter (Issue #6843). "
                        "The value domain is aggregated from the repo's scene copies across its repo-key candidates "
                        "(cross-provider aliases), deduplicated by scene id, and never paginated or truncated — deriving "
                        "options from a paged issue window would hide every scene whose issues fall outside the current page. "
                        "Optional `q` filters by display name / name / description (case-insensitive substring). "
                        "Returns {scene_options:[{id,name,scene_name}], total}.")
def list_repo_scene_options(owner: str, repo: str,
                            q: str = Query("", max_length=100),
                            user: dict = Depends(require_org_member)):
    """issue 列表场景筛选的全量去重选项（与列表分页/筛选解耦）。

    取值域 = 仓库键候选集（跨 provider/别名副本）下的全部已应用场景，按 scene_id 去重。
    读取失败降级为空列表而非 5xx：筛选下拉缺项不应让整个列表页打不开。
    """
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    guard_repo_read(user, "repo.issue.read", f"{owner}/{repo}")
    options = _repo_scene_options(owner, repo, q=q)
    return {"scene_options": options, "total": len(options)}


def _parse_bool_field(value, field_name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        _v = value.strip().lower()
        if _v in ("true", "1", "yes", "on"):
            return True
        if _v in ("false", "0", "no", "off"):
            return False
    raise HTTPException(status_code=400, detail={
        "code": 400, "message": f"{field_name} 需为布尔值（true/false）"})


def _pr_intervention_context(body: dict):
    ctx = (body or {}).get("pr_intervention")
    return ctx if isinstance(ctx, dict) and ctx else None


def _validate_pr_intervention(ctx: dict, description: str) -> tuple:
    try:
        pr_number = int(ctx.get("pr_number") or 0)
        event_seq = int(ctx.get("event_seq") or 0)
        round_no = int(ctx.get("round") or 0)
    except (TypeError, ValueError):
        pr_number, event_seq, round_no = 0, 0, 0
    action = str(ctx.get("action") or "").strip()
    failed_version = str(ctx.get("failed_version") or "").strip()
    current_version = str(ctx.get("current_version") or "").strip()
    target = str(ctx.get("target") or "").strip()
    acceptance = str(ctx.get("acceptance") or "").strip()
    if pr_number <= 0 or event_seq <= 0:
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_context_incomplete",
            "message": "介入建单缺少原 PR 或失败事件编号"})
    if round_no <= 0:
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_context_incomplete",
            "message": "介入建单缺少失败轮次"})
    if not (failed_version or current_version):
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_context_incomplete",
            "message": "介入建单缺少失败版本或当前版本"})
    if action not in _PR_ISSUE_CREATING_ACTIONS:
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "invalid_intervention_action",
            "message": "介入动作仅支持 " + "/".join(_PR_ISSUE_CREATING_ACTIONS)})
    _stripped = re.sub(r"https?://\S+", "", description or "")
    _stripped = _stripped.replace("PR 链接", "").replace("请描述需要介入解决的问题", "").strip()
    if not (target or acceptance or len(_stripped) >= 8):
        raise HTTPException(status_code=400, detail={
            "code": 400, "reason": "intervention_placeholder_rejected",
            "message": "仅有 PR 链接与模板提示语的表单不能创建需求，请补充介入目标或验收条件"})
    return (pr_number, event_seq, round_no, failed_version, current_version,
            action, target, acceptance)


def _find_intervention_ticket(repo_keys: list[str], pr_number: int, event_seq: int) -> str:
    placeholders = ",".join("?" * len(repo_keys))
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                f"SELECT issue_number FROM grape_t_pr_intervention_ticket WHERE repo_key IN ({placeholders}) "
                f"AND pr_number=? AND event_seq=? LIMIT 1",
                (*repo_keys, int(pr_number), int(event_seq)))
            row = c.fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        return ""


def _save_intervention_ticket(repo_key: str, pr_number: int, event_seq: int,
                              scene_id: str, action: str, issue_number, actor: str) -> str:
    from src.kernel.session_manager import db_lock
    _num = str(issue_number or "").lstrip("#").strip()
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO grape_t_pr_intervention_ticket "
                "(id, repo_key, pr_number, event_seq, scene_id, action, issue_number, actor) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uuid7_str(), repo_key, int(pr_number), int(event_seq), scene_id or "", action or "",
                 _num, actor or ""))
            _pr_summary.mark_pr_subscription_dirty(c, repo_key, f"#pr_{int(pr_number)}")
            _rt_db.commit()
        _stored = _find_intervention_ticket([repo_key], pr_number, event_seq)
    except Exception as _e:
        log.warning(f"issues: save intervention ticket failed {repo_key}/#{pr_number}: {_e}")
        raise
    if not _stored:
        log.warning(
            f"issues: intervention ticket not persisted after write {repo_key}/#{pr_number}")
        raise RuntimeError("intervention ticket not persisted")
    return _stored


# issues_create 运行时仍按自由 dict 解析（未知字段兼容），这里只补 openapi 声明字段与
# 示例。CLI help 的字段清单取自 requestBody properties；Examples 行取自 grape-cli 包内的
# examples.json（按 operationId 索引，独立仓），不读这里的 example。`body` 与 `description`
# 等价，任一都落库为 Issue 正文——CLI 内置的 title+body 示例因此与契约一致且可用。
_ISSUES_CREATE_BODY_PROPERTIES: dict = {
    "repo_key": {"type": "string",
                 "description": "Repository key; defaults to {owner}/{repo} with the managed/user prefix resolved."},
    "title": {"type": "string", "description": "Issue title."},
    "description": {"type": "string",
                    "description": "Issue description; persists as the issue body."},
    "body": {"type": "string",
             "description": "Equivalent to `description`; either one persists as the issue body (description wins when both are set)."},
    "priority": {"type": "integer",
                 "description": "Enterprise priority id (integer >= 1); GitCode enterprise spaces only, rejected with 422 elsewhere."},
    "issue_type": {"type": "string",
                   "description": "Enterprise issue type name; GitCode enterprise spaces only, rejected with 422 elsewhere."},
    "assignee": {"type": "string", "description": "Assignee username."},
    "scene_id": {"type": "string", "description": "Scene id to bind the pipeline."},
    "scene_name": {"type": "string",
                   "description": "Scene name; wins over the registry name when set."},
    "is_subtask_mode": {"type": "integer",
                        "description": "1 creates the ticket in subtask mode."},
    "attachments": {"type": "array", "items": {"type": "string"},
                    "description": "Attachment references copied onto the issue."},
    "trigger_pipeline": {"type": "boolean",
                         "description": "Default true; false creates the ticket without starting the pipeline (stage=created)."},
    "pr_intervention": {
        "type": "object",
        "description": "Marks an intervention-created ticket; context completeness is enforced and the same (PR, failed event) reuses the existing ticket.",
        "properties": {
            "pr_number": {"type": "integer"},
            "event_seq": {"type": "integer"},
            "action": {"type": "string"},
            "target": {"type": "string"},
            "acceptance": {"type": "string"},
        },
    },
}
_ISSUES_CREATE_BODY_EXAMPLE: dict = {
    "title": "Add per-route retry budget to the gateway",
    "description": "Under load the gateway retries every upstream error; document the retry budget and enforce it per route.",
}


def _issues_create_openapi_extra() -> dict:
    return {"requestBody": {"required": False, "content": {"application/json": {
        "schema": {"type": "object", "additionalProperties": True,
                   "properties": _ISSUES_CREATE_BODY_PROPERTIES},
        "example": _ISSUES_CREATE_BODY_EXAMPLE,
    }}}}


def _issue_description_from_body(body: dict) -> str:
    body = body or {}
    return body.get("description", "") or body.get("body", "") or ""


@router.post("/{owner}/{repo}", operation_id="issues_create", summary="Create issue (unified entry)", description="Creates an Issue (unified external entry): creates the GitCode issue, records it and triggers the pipeline. Body: repo_key?, title, description?, body?, assignee?, priority?, issue_type?, scene_id?, scene_name?, is_subtask_mode?, attachments?, trigger_pipeline? (default true; false = create without triggering pipeline, stage=created; body is an equivalent alias of description). `priority` is an enterprise priority id (integer >= 1) and `issue_type` an enterprise type name (non-empty string); both are supported on GitCode enterprise spaces and rejected with 422 on providers without a native mapping. The created issue is read back; a requested field that did not persist returns 422 with the created issue number. Issue #6789: an optional `pr_intervention` object (pr_number/event_seq/action/target/acceptance) marks an intervention-created ticket: context completeness is enforced, and the same (PR, failed event) reuses the existing ticket instead of creating a duplicate.", openapi_extra=_issues_create_openapi_extra())
async def create_issue(owner: str, repo: str, body: dict = None,
                       user: dict = Depends(require_org_member)):
    """创建 Issue（对外唯一创建入口）：建 GitCode Issue + 建档 + 触发 pipeline。

    body: {repo_key?, title, description?, body?, assignee?, priority?, issue_type?,
           scene_id?, scene_name?, is_subtask_mode?, attachments?, trigger_pipeline?}
    `description` 与 `body` 等价，任一落库为 Issue 正文（同时给定时 description 优先）。
    repo_key 可选（缺省按 {owner}/{repo} 拼）。返回 {ok, issue_number, task_id, created, ...}
    """
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    from src.api.org_context import validate_org_scene_entry
    from src.domains.runtime.vcs.issue_create_fields import (
        IssueFieldError, validate_issue_fields)
    from src.kernel.repo_key import parse_repo_key as _parse_repo_key
    _body = body or {}
    _rk_in = _body.get("repo_key") or ""
    if ":" not in _rk_in:
        from src.domains.mgmt.public import _resolve_repo_key as _resolve_rk
        _rk_in = _resolve_rk(f"{owner}/{repo}")
    _repo_key = _rk_in
    # Issue #7088：字段先归一/校验（含平台原生支持判定），非法值在写前 422。
    try:
        _priority, _issue_type = validate_issue_fields(
            _parse_repo_key(_repo_key)[0],
            _body.get("priority"), _body.get("issue_type"))
    except IssueFieldError as _field_err:
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "error_code": _field_err.code,
            "field": _field_err.field,
            "message": str(_field_err),
        })
    _scene_id = _body.get("scene_id", "") or ""
    validate_org_scene_entry(
        _repo_key,
        _scene_id,
        str(user.get("org_id") or ""),
    )
    _trigger_pipeline = _parse_bool_field(
        _body.get("trigger_pipeline"), "trigger_pipeline", True)
    _title = _body.get("title", "") or ""
    _description = _issue_description_from_body(_body)
    assert_text_integrity(_title, _description)
    _pr_ctx = _pr_intervention_context(_body)
    _pr_num = _pr_seq = 0
    _pr_action = ""
    if _pr_ctx is not None:
        (_pr_num, _pr_seq, _pr_round, _failed_ver, _current_ver,
         _pr_action, _target, _acceptance) = _validate_pr_intervention(
            _pr_ctx, _description)
        _repo_keys = _repo_keys_of(owner, repo)
        _existing_issue = _find_intervention_ticket(_repo_keys, _pr_num, _pr_seq)
        if _existing_issue:
            return {
                "ok": True, "created": False, "existing": True,
                "issue_number": _existing_issue, "pr_number": _pr_num,
                "event_seq": _pr_seq,
                "message": f"该失败事件已有介入单 #{_existing_issue}，已复用未重复建单",
            }
        _ctx_lines = [f"原 PR: #{_pr_num}", f"失败事件编号: {_pr_seq}",
                      f"失败轮次: 第 {_pr_round} 轮"]
        if _failed_ver:
            _ctx_lines.append(f"失败版本: {_failed_ver}")
        if _current_ver:
            _ctx_lines.append(f"当前版本: {_current_ver}")
        if _target:
            _ctx_lines.append(f"介入目标: {_target}")
        if _acceptance:
            _ctx_lines.append(f"验收条件: {_acceptance}")
        if _description:
            _description = _description.rstrip() + "\n\n" + "\n".join(_ctx_lines)
        else:
            _description = "\n".join(_ctx_lines)
    b = TaskCreateBody(
        repo_key=_repo_key,
        title=_title,
        description=_description,
        assignee=_body.get("assignee", "") or "",
        priority=_priority,
        issue_type=_issue_type,
        scene_id=_scene_id,
        scene_name=_body.get("scene_name", "") or "",
        is_subtask_mode=int(_body.get("is_subtask_mode") or 0),
        attachments=_body.get("attachments") or [],
        trigger_pipeline=_trigger_pipeline,
    )
    _created = await create_task_via_issue(b, user)
    _created_num = (_created or {}).get("issue_number") or (_created or {}).get("number") or ""
    if _created_num:
        try:
            from src.domains.mgmt.public import log_audit
            log_audit(
                "issue_created",
                user_id=str(user.get("id") or ""),
                operator_id=str(user.get("id") or ""),
                detail={
                    "repo_key": _repo_key,
                    "issue_number": str(_created_num),
                    "task_id": str((_created or {}).get("task_id") or ""),
                },
            )
        except Exception as _audit_exc:
            log.warning(f"issues: create audit failed: {_audit_exc}")
    if _pr_ctx is not None:
        _num_out = (_created or {}).get("issue_number") or (_created or {}).get("number")
        if not _num_out:
            raise HTTPException(status_code=500, detail={
                "code": 500, "reason": "intervention_ticket_write_failed",
                "message": "介入单已提交但未返回单号，未登记票据；请稍后重试或到需求列表确认"})
        try:
            _saved = _save_intervention_ticket(
                _repo_key, _pr_num, _pr_seq, _scene_id, _pr_action,
                str(_num_out).lstrip("#"), _actor_of(user))
        except Exception as _e:
            log.warning(f"issues: intervention ticket persist failed: {_e}")
            raise HTTPException(status_code=500, detail={
                "code": 500, "reason": "intervention_ticket_write_failed",
                "message": "介入单票据写入失败，未完成幂等登记；请重试（已建单可到需求列表查看）"})
        _created.setdefault("pr_number", _pr_num)
        _created.setdefault("event_seq", _pr_seq)
        _created.setdefault("intervention_issue", _saved)
    return _created
def _issue_vcs_readback(owner: str, repo: str, number: str, user: dict) -> dict:
    """Issue #4092/#7088：issues detail 顶层 state/labels/priority/issue_type 的 VCS 同源取值。

    QA round-13 B1（Critical）修复：原实现 import git_repo_api 后调 `_gra._vcs_issue_lookup`
    ——该符号在 git_repo_api 不存在（真实实现是本模块 :4078），AttributeError 被
    `except Exception` 吞掉导致 state/labels 恒 ('', [])。改调本模块实现，并把异常
    收窄到 VCS/网络层（降级空值语义保留，但不再掩盖编码错误）。
    """
    try:
        _vcs = _vcs_lookup_with_deadline(owner, repo, number, user,
                                         _vcs_issue_readback_timeout_seconds())
        _vi = (_vcs or {}).get("issue") or {}
        if _vi:
            _st, _lbs = _state_labels_from_issue(_vi)
            return {"state": _st, "labels": _lbs,
                    "priority": _vi.get("priority"),
                    "issue_type": _vi.get("issue_type")}
    except (HTTPException, ConnectionError, TimeoutError):
        # VCS/网络层失败 → 降级空值（Issue #4092 语义：读回增强不阻断 detail 主路径）
        log.warning(f"issues detail vcs readback: vcs lookup degraded {owner}/{repo}#{number}")
    return {"state": "", "labels": [], "priority": None, "issue_type": ""}

def _state_labels_from_issue(issue: dict) -> tuple[str, list]:
    _st = str(issue.get("state") or "").strip()
    _lbs = issue.get("labels")
    if _lbs is None:
        _lbs = []
    return _st, _lbs


_VCS_ISSUE_READBACK_TIMEOUT_ENV = "GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS"
_VCS_ISSUE_READBACK_TIMEOUT_DEFAULT = 2.0


def _vcs_issue_readback_timeout_seconds() -> float:
    import math
    raw = os.environ.get(_VCS_ISSUE_READBACK_TIMEOUT_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _VCS_ISSUE_READBACK_TIMEOUT_DEFAULT
    if not math.isfinite(value) or value <= 0:
        return _VCS_ISSUE_READBACK_TIMEOUT_DEFAULT
    return value


def _bound_vcs_provider(owner: str, repo: str) -> str:
    _prefix = _owner_provider_prefix(owner)
    if _prefix:
        return _prefix
    try:
        from src.kernel.repo_key import provider_for_repo
        _provider = provider_for_repo(f"{owner}/{repo}") or ""
    except Exception as exc:
        log.debug(f"issues: bound vcs provider resolve degraded: {exc}")
        _provider = ""
    if _provider:
        return _provider
    try:
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(f"{owner}/{repo}") or ""
        if ":" in _rk:
            return _rk.split(":", 1)[0]
    except Exception as exc:
        log.debug(f"issues: bound vcs provider resolve fallback degraded: {exc}")
    return "gitcode"


def _vcs_readback_cache_probe(owner: str, repo: str, number) -> "tuple[bool, dict | None]":
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.vcs.api_client import (
        get_cached_issue_readback, get_cached_ref_404)
    _p = _bound_vcs_provider(owner, repo)
    _rk = to_repo_key(f"{owner}/{repo}", provider=_p)
    _num = str(number)
    _cached = get_cached_issue_readback(_rk, _num)
    if _cached is not None:
        return True, _cached
    if get_cached_ref_404(_rk, _num) is not None:
        return True, None
    return False, None


_VCS_LOOKUP_POOL: _ThreadPoolExecutor | None = None
_VCS_LOOKUP_POOL_LOCK = _th_cache.Lock()
_VCS_LOOKUP_POOL_SIZE_ENV = "GRAPE_VCS_LOOKUP_POOL_SIZE"
_VCS_LOOKUP_POOL_SIZE_MAX = 32


def _vcs_lookup_pool_size() -> "int | None":
    raw = os.environ.get(_VCS_LOOKUP_POOL_SIZE_ENV, "")
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return min(value, _VCS_LOOKUP_POOL_SIZE_MAX)


def _vcs_lookup_pool() -> _ThreadPoolExecutor:
    global _VCS_LOOKUP_POOL
    if _VCS_LOOKUP_POOL is not None:
        return _VCS_LOOKUP_POOL
    with _VCS_LOOKUP_POOL_LOCK:
        if _VCS_LOOKUP_POOL is None:
            _kw = {"thread_name_prefix": "vcs-readback"}
            _ps = _vcs_lookup_pool_size()
            if _ps is not None:
                _kw["max_workers"] = _ps
            _VCS_LOOKUP_POOL = _ThreadPoolExecutor(**_kw)
    return _VCS_LOOKUP_POOL


def _vcs_lookup_with_deadline(owner: str, repo: str, number: str, user: dict,
                              timeout: float) -> dict | None:
    _hit, _cached = _vcs_readback_cache_probe(owner, repo, number)
    if _hit:
        try:
            from src.kernel.runtime_obs_metrics import (
                record_vcs_cache, record_vcs_deadline)
            record_vcs_cache("issue_readback", "hit")
            record_vcs_deadline("ok")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"vcs readback observability skipped: {_oe}")
        return _cached
    _pool = _vcs_lookup_pool()
    _t0 = _time_cache.monotonic()
    try:
        from src.kernel.otel import feature_span as _fs
        from src.kernel.profiling import feature_profile as _fp
    except Exception:
        from contextlib import nullcontext as _nc
        _fs = lambda *a, **k: _nc()
        _fp = lambda *a, **k: _nc()
    try:
        with _fs("vcs.readback_lookup",
                 {"owner": str(owner), "repo": str(repo), "number": str(number)}):
            with _fp({"feature": "vcs_readback", "operation": "lookup"}):
                _future = _pool.submit(_vcs_issue_lookup, owner, repo, number,
                                       user, timeout)
                try:
                    _result = _future.result(timeout=timeout)
                except TimeoutError:
                    _future.cancel()
                    try:
                        from src.kernel.runtime_obs_metrics import (
                            record_vcs_deadline, observe_vcs_readback_duration)
                        record_vcs_deadline("timeout")
                        observe_vcs_readback_duration(
                            _time_cache.monotonic() - _t0)
                    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
                        log.debug(f"vcs deadline observability skipped: {_oe}")
                    raise TimeoutError(
                        f"vcs issue readback timed out after {timeout}s")
                try:
                    from src.kernel.runtime_obs_metrics import (
                        record_vcs_deadline, observe_vcs_readback_duration)
                    record_vcs_deadline("ok")
                    observe_vcs_readback_duration(_time_cache.monotonic() - _t0)
                except (ImportError, AttributeError, TypeError, ValueError) as _oe:
                    log.debug(f"vcs deadline observability skipped: {_oe}")
                log.info(f"vcs readback ok owner={owner} repo={repo} "
                         f"number={number} elapsed={_time_cache.monotonic() - _t0:.3f}s")
                return _result
    except TimeoutError:
        raise
    except Exception as e:
        try:
            from src.kernel.runtime_obs_metrics import (
                record_vcs_deadline, observe_vcs_readback_duration)
            record_vcs_deadline("error")
            observe_vcs_readback_duration(_time_cache.monotonic() - _t0)
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"vcs deadline observability skipped: {_oe}")
        log.warning(f"vcs readback error owner={owner} repo={repo} "
                    f"number={number}: {e}")
        raise




def _issue_sync_fields(owner: str, repo: str, repo_keys: list[str], number,
                       *, known_exists: bool = False) -> dict:
    try:
        from src.domains.runtime.vcs.issue_sync_gap import resolve_issue_sync

        sync = resolve_issue_sync(repo_keys, number, known_exists=known_exists)
    except Exception as e:
        log.warning(f"issues detail vcs_check resolve failed {owner}/{repo}#{number}: {e}")
        return {"vcs_check": "unavailable", "vcs_exists": True, "vcs_checked_at": ""}
    out = {
        "vcs_check": str(sync.get("vcs_check") or "unavailable"),
        "vcs_exists": bool(sync.get("vcs_exists", True)),
        "vcs_checked_at": str(sync.get("vcs_checked_at") or ""),
    }
    if sync.get("status") == "vcs_missing":
        out["vcs_check_reason"] = "vcs_issue_missing"
        out["degraded_read_path"] = {
            "source": "ledger",
            "endpoint": f"/api/issues/{owner}/{repo}/{number}",
            "message": "平台台账仍可读（events + pipeline），VCS 侧缺号不影响平台读取",
        }
    return out


@router.get("/{owner}/{repo}/{number}/events", operation_id="issues_events", summary="Issue events list (with structured output)", description="Event list of an issue (seq asc), each with structured output/logs when present. `number` accepts `5` or `#5`.")
def get_issue_events(owner: str, repo: str, number: str,
                     user: dict = Depends(get_current_user_or_api_key)):
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    guard_repo_read(user, "repo.issue.read", repo_keys[0])
    num = _normalize_issue_number(number)
    _nums = [str(num).lstrip("#")] if num else None
    group_map = _group_events_by_issue(repo_keys, numbers=_nums)
    _read_error = False
    if _group_read_failed(group_map):
        group_map = _group_events_by_issue(repo_keys, numbers=_nums)
        if _group_read_failed(group_map):
            group_map = IssueEventGroups()
            _read_error = True
    events = _issue_group_events(group_map, repo_keys, num)
    if _read_error:
        return {"events": [], "segments": [], "total": 0, "read_error": True}
    if not events:
        stage_map = _issue_stage_map(repo_keys, _nums)
        status_map = _task_status_map(repo_keys, _nums)
        _resolved = _resolve_issue_presence(
            owner, repo, repo_keys, number, user,
            stage_map=stage_map, status_map=status_map, group_map=group_map, backfill=False)
        if _resolved["state"] != "exists":
            raise _detail_404("issue_not_found" if _resolved["state"] == "missing"
                              else "internal_sync_missing", number)
        _empty = {"events": [], "segments": [], "total": 0,
                  "events_count": 0, "source": _resolved["source"]}
        if _issue_internal_id_by_number(repo_keys, num) is None:
            _empty.update(_requirement_card_absence(num, _resolved["source"]))
        return _empty
    for _ev in events:
        if isinstance(_ev, dict):
            _ev.setdefault("seq_source", "live")
    _out = {"events": events, "segments": events, "total": len(events)}
    if _issue_internal_id_by_number(repo_keys, num) is None:
        _out.update(_requirement_card_absence(num, "ledger"))
    return _out

@router.get("/{owner}/{repo}/{number}/pipeline", operation_id="issues_pipeline", summary="Issue pipeline roadmap", description="Pipeline roadmap of an issue: issue + summary + status + segments. Issue #539: top-level `status` means event execution finished (not requirement completion); business status is exposed via optional `issue_stage`/`issue_task_status`/`review_status`, and each segment output carries optional `task_ref`/`result_ref` (explicit enums: available/pending/unavailable; no restricted logs or credentials). Issue #3891: shares the main resource's resolution chain — an issue that exists on the VCS side but is not registered internally (issue_id=null) returns 200 with an empty pipeline plus `diagnostics{exists:true, has_pipeline_data:false, reason:\"issue_unregistered\", source:\"vcs\"}`; only a confirmed-missing issue returns 404, where `detail.error_code`/`detail.reason` (`issue_not_found` vs `internal_sync_missing`) distinguishes 'does not exist' from 'exists but unverifiable/no pipeline data'. Issue #5378: `segments[].seq_source` labels each segment domain; top-level `seq_source` (`live`/`archive`/`merged`), `seq_sources`, `as_of`, `latest_seq` describe the readout; optional query `seq_domain` (auto/live/archive/merged) selects the domain and `seq_domain_mismatch`/`seq_domain_mismatch_reasons` flags archive-only reads while live events exist. Issue #7840: optional query `summary` (default false) returns compact segments keeping summary with task_ref/result_ref while trimming progress long strings, and `fields` accepts a comma-separated events.<field>/segments.<field> allowlist; invalid fields return 400 INVALID_FIELDS.")
def get_issue_pipeline(owner: str, repo: str, number: str,
                       seq_domain: str = Query("auto", description=_SEQ_DOMAIN_QUERY_DESC),
                       summary: bool = Query(False, description=_SUMMARY_QUERY_DESC),
                       fields: str = Query("", description=_FIELDS_QUERY_DESC),
                       user: dict = Depends(get_current_user_or_api_key)):
    repo_keys = _repo_keys_of(owner, repo)
    _enforce_session_repo_scope(user, repo_keys)
    guard_repo_read(user, "repo.pipeline.read", repo_keys[0])
    plain_summary, field_selector = _issue_view_options(summary, fields)
    # D105 字符串 ident（gitee IK*）：与 issues_detail 同口径（number: int 对 IK* 422）。
    num = _normalize_issue_number(number)
    group_map = _group_events_by_issue(repo_keys, [num] if num else None)
    events = _issue_group_events(group_map, repo_keys, num)
    pipeline = _pipeline_readout(repo_keys, num, events, seq_domain=seq_domain)
    _stage_map = _issue_stage_map(repo_keys, [num])
    if not pipeline.get("segments"):
        if not _group_read_failed(group_map) and (not num or num not in _stage_map):
            _resolved = _resolve_issue_presence(
                owner, repo, repo_keys, number, user,
                stage_map=_stage_map, group_map=group_map, backfill=False)
            if _resolved["state"] != "exists":
                raise _detail_404("issue_not_found" if _resolved["state"] == "missing"
                                  else "internal_sync_missing", number)
            if _resolved["source"] == "vcs":
                pipeline["issue"] = {**(pipeline.get("issue") or {}),
                                     "number": native_issue_number(number)}
                pipeline["diagnostics"] = {
                    "exists": True,
                    "has_pipeline_data": False,
                    "reason": "issue_unregistered",
                    "source": "vcs",
                }
    from src.domains.runtime.pipeline_status import (load_issue_business_status, load_segment_task_refs,
                                         enrich_pipeline_business_status, _pipeline_segment_seqs)
    _biz_stage, _biz_status = load_issue_business_status(repo_keys, num)
    _canonical_id = _issue_internal_id_by_number(repo_keys, num)
    _id_pair = _issue_stage_status_by_id(_canonical_id)
    if _id_pair is not None:
        _biz_stage, _biz_status = _id_pair
    else:
        _internal_id = (_stage_map.get(num) or {}).get("internal_id")
        if _internal_id:
            _found, _by_id_stage, _by_id_status = read_issue_row_by_id(_internal_id)
            if _found:
                _biz_stage = _by_id_stage or _biz_stage
                _biz_status = _by_id_status
    _issue_state = _issue_native_state(repo_keys[0], num)
    _seg_seqs = _pipeline_segment_seqs(pipeline)
    enrich_pipeline_business_status(
        pipeline, _biz_stage, _biz_status,
        load_segment_task_refs(repo_keys, _seg_seqs) if _seg_seqs else {},
        issue_state=_issue_state)
    if _group_read_failed(group_map):
        pipeline["events_read_error"] = True
    try:
        from src.domains.runtime.pipeline_status import attach_observability
        attach_observability(pipeline, repo_keys, events,
                             issue_state=_issue_state, stage=_biz_stage,
                             task_status=_biz_status)
    except Exception as _obs_e:
        log.warning(f"repo pipeline observability attach failed: {_obs_e}")
    return _apply_issue_view(pipeline, plain_summary, field_selector)

from src.domains.runtime.issues_center import cancel_issue_rows

def _repo_is_hosted(owner: str, repo: str) -> bool:
    from src.domains.mgmt.repo_hosting import is_repo_hosted
    return is_repo_hosted(owner, repo)


def _detail_repo_not_managed(owner: str, repo: str) -> HTTPException:
    from src.kernel.repo_key import from_repo_key
    _bare = f"{from_repo_key(owner or '')}/{repo}".strip("/")
    return HTTPException(status_code=403, detail={
        "code": 403,
        "reason": "repo_not_managed",
        "error_code": "REPO_NOT_MANAGED",
        "message": (f"仓库 {_bare} 未托管/未关联平台（不在平台托管仓库清单），"
                    "无法读取平台 Issue 台账；这不代表「GitCode 侧无此 Issue」。"),
        "suggestion": ("请先托管/关联该仓库后重试，"
                       "或改用 `grape git-repo issues get` 直连读取"
                       "（不经平台台账，对未托管仓库同样可用）。"),
        "repo": _bare,
        "host_required": True,
    })


def _detail_404(reason: str, number) -> HTTPException:
    if reason == "issue_not_found":
        from src.domains.runtime.vcs.api_client import ref_404_neg_cache_ttl
        return HTTPException(status_code=404, detail={
            "code": 404, "reason": "issue_not_found", "error_code": "issue_not_found",
            "message": f"Issue #{number} 不存在（GitCode 侧无此 Issue，可能已删除或编号有误）",
            "suggestion": "确认 Issue 编号；已删除的 Issue 属预期 404"},
            headers={"Retry-After": str(ref_404_neg_cache_ttl())})
    return HTTPException(status_code=404, detail={
        "code": 404, "reason": "internal_sync_missing", "error_code": "internal_sync_missing",
        "message": f"需求不存在：VCS 侧 Issue #{number} 存在性无法核实且内部需求库缺行（同步未落或时序未到）",
        "suggestion": "稍后重试（webhook 同步到位后自动恢复）；持续失败请检查仓库 token 与 webhook 同步链路"})

def _sync_missing_issue_row(repo_keys: list[str], number, backfill: bool = True,
                           *, timeout: float | None = None) -> str:
    if timeout is None:
        timeout = _vcs_issue_readback_timeout_seconds()
    num = str(number)
    from src.domains.runtime.pipeline.event_pipeline import fetch_issue_via_vcs
    _deadline = _time_cache.monotonic() + timeout
    for rk in repo_keys:
        _remaining = _deadline - _time_cache.monotonic()
        if _remaining <= 0:
            return "unknown"
        try:
            state, data = fetch_issue_via_vcs(rk, num, timeout=_remaining)
        except Exception:
            state, data = "unknown", {}
        if state == "exists":
            if not backfill:
                return "exists"
            try:
                from src.domains.runtime.issues_center import ensure_issue_task
                _fb_user = (data or {}).get("user") or {}
                _fb_creator = (_fb_user.get("login") or _fb_user.get("username") or "") \
                    if isinstance(_fb_user, dict) else ""
                ensure_issue_task(rk, num, title=str((data or {}).get("title", "") or ""),
                                  event_type="issue_opened", creator=_fb_creator)
                return "exists"
            except Exception as e:
                log.warning(f"issues: fallback ensure_issue_task failed repo={rk} #{num}: {e}")
                return "unknown"
        if state == "missing":
            return "missing"
    return "unknown"

def _resolve_issue_presence(owner: str, repo: str, repo_keys: list[str], number, user: dict,
                            *, stage_map: dict | None = None, status_map: dict | None = None,
                            group_map: dict | None = None, backfill: bool = True) -> dict:
    num = _normalize_issue_number(number)
    _stage = stage_map if stage_map is not None else _issue_stage_map(repo_keys)
    _status = status_map if status_map is not None else _task_status_map(repo_keys)
    _group = group_map if group_map is not None else _group_events_by_issue(repo_keys)
    if num and (num in _stage or num in _status or _issue_group_events(_group, repo_keys, num)):
        return {"num": num, "state": "exists", "source": "ledger",
                "vcs": None, "vcs_provider": "", "synced": False}
    if num:
        _budget = _vcs_issue_readback_timeout_seconds()
        _deadline = _time_cache.monotonic() + _budget
        try:
            _vcs = _vcs_lookup_with_deadline(owner, repo, num, user, _budget)
        except TimeoutError:
            _vcs = None
        if _vcs:
            return {"num": num, "state": "exists", "source": "vcs",
                    "vcs": _vcs.get("issue") or {}, "vcs_provider": _vcs.get("provider") or "",
                    "synced": False}
        _remaining = _deadline - _time_cache.monotonic()
        if _remaining > 0:
            _state = _sync_missing_issue_row(
                repo_keys, num, backfill=backfill, timeout=_remaining)
        else:
            _state = "unknown"
    else:
        _state = "unknown"
    return {"num": num, "state": _state,
            "source": "vcs" if _state == "exists" else "",
            "vcs": None, "vcs_provider": "",
            "synced": bool(backfill and _state == "exists")}

def _attach_event_payloads(group_map: dict) -> None:
    """按需补 structured_output / agent_logs（Issue #859 性能修复，2026-11-03）。

    旧实现把 payload 两列塞进事件主查询：单仓 2 万事件 × 平均 8.3KB 日志 ≈ 166MB
    传输 + 2 万次 JSON 解析（实测 50ms → 386ms@5KB/条），且全程持 db_lock。
    现在主查询只取 12 列元数据，再按 seq 只补"每个 issue 最新 N 条"的 payload：
    单次最多 _EVENT_PAYLOAD_MAX_EVENTS 条、单条最多 _EVENT_PAYLOAD_MAX_CHARS 字符
    （超出即截断并打 *_truncated 标记，避免 MB 级大字段拖垮响应）。
    未命中的事件保留 output=None/logs=[]（与原响应形状一致）并标记 payload_omitted。
    """
    picks = []
    for evs in group_map.values():
        picks.extend(evs[-_EVENT_PAYLOAD_PER_ISSUE:])
    if len(picks) > _EVENT_PAYLOAD_MAX_EVENTS:
        picks = picks[-_EVENT_PAYLOAD_MAX_EVENTS:]
    if not picks:
        return
    cap = _EVENT_PAYLOAD_MAX_CHARS
    seqs = [int(p["seq"]) for p in picks]
    placeholders = ",".join("?" * len(seqs))
    from src.kernel.session_manager import db, db_lock
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            # SUBSTR 在 sqlite/MySQL 语义一致；多取 1 字符用于判断是否被截断
            # payload 不截断： 复审指出先 SUBSTR 再 json.loads 会在
            # >32KB 时解析失败，导致 files/guard_impact 静默丢失；投影后仅保留
            # files/guard_impact 两个视图，内存占用随行释放。
            # ：agent_logs 不再整列读（已拆进 append-only 子表），
            # 日志由 get_agent_logs_map 按上限投影（子表 + 旧列合并）。
            c.execute(
                f"SELECT seq, SUBSTR(structured_output, 1, {cap + 1}), payload "
                f"FROM events WHERE seq IN ({placeholders})",
                seqs)
            rows = {int(r[0]): (r[1], r[2] if len(r) > 2 else None)
                    for r in c.fetchall()}
        from src.domains.runtime.event_store import get_agent_logs_map
        logs_map = get_agent_logs_map(seqs, max_bytes=cap)
    except Exception:
        return
    picked = set()
    for p in picks:
        picked.add(id(p))
        raw_so, raw_payload = rows.get(int(p["seq"]), (None, None))
        if raw_payload:
            from src.kernel.event_payload_view import payload_view_from_json
            p.update(payload_view_from_json(raw_payload, seq=p["seq"]))
        if raw_so:
            if len(raw_so) > cap:
                p["output_truncated"] = True
            else:
                try:
                    p["output"] = _json.loads(raw_so)
                except Exception:
                    p["output"] = None
        _logs, _logs_truncated = logs_map.get(int(p["seq"]), ([], False))
        if _logs:
            p["logs"] = _logs
        if _logs_truncated:
            p["logs_truncated"] = True
    for evs in group_map.values():
        for e in evs:
            if id(e) not in picked:
                e["payload_omitted"] = True

def _feishu_api_for_ctx(ctx):
    if not ctx:
        return None
    from src.domains.runtime.im.engine_wiring import feishu_api
    return feishu_api(getattr(ctx, "app_id", "") or "")

def _cancel_issue_agents(c, repo_key: str, issue_id: str) -> int:
    if not issue_id:
        return 0
    c.execute(
        "SELECT id, event_seq FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running')",
        (repo_key, issue_id))
    _agent_rows = c.fetchall()
    for _at_id, _at_seq in _agent_rows:
        try:
            from src.domains.runtime.engine.service import cancel_task as _cancel_agent
            _cancel_agent(_at_id)
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
        try:
            if _at_seq:
                from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
                cancel_direct_task(_at_seq)
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
        try:
            if _at_seq:
                from src.domains.runtime.event_store import update_event_status
                update_event_status(_at_seq, "cancelled")
        except Exception as _exc:
            log.debug(f'issues: exception ignored: {_exc}')
    c.execute(
        "UPDATE agent_tasks SET status='cancelled' WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running')",
        (repo_key, issue_id))
    return len(_agent_rows)

def _scene_agent_allowlist(repo_key: str, scene_id: str) -> set:
    """Issue #655: 场景动态 agent 允许集 —— issue 绑定场景的 nodes[].id 集合。

    兜底（返回空集，仅原白名单生效）：scene_id 为空 / default（视为未绑定）、
    场景解析失败（异常 / get_pipeline_config 未命中且 fallback）。
    """
    sid = (scene_id or "").strip()
    if not sid or sid == "default":
        return set()
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(sid, repo_key=repo_key or "")
        if not cfg or cfg.get("fallback"):
            return set()
        return {str((n or {}).get("id") or "").strip()
                for n in cfg.get("nodes") or [] if (n or {}).get("id")}
    except Exception as e:
        log.warning(f"[issue-655] scene agent allowlist resolve failed scene={sid}: {e}")
        return set()

def _vcs_issue_lookup(owner: str, repo: str, number: "int | str", user: dict,
                      timeout: float | None = None) -> dict | None:
    from src.domains.runtime.vcs.git_repo_support import _vcs_req
    from src.domains.runtime.vcs.git_repo_support import _PROVIDER_MODULES, _vcs_url
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.vcs.api_client import (
        get_cached_issue_readback, remember_issue_readback,
        get_cached_ref_404, remember_ref_404,
    )
    number = str(number)
    _p = _bound_vcs_provider(owner, repo)
    _rk = to_repo_key(f"{owner}/{repo}", provider=_p)
    _cached = get_cached_issue_readback(_rk, number)
    if _cached is not None:
        return _cached
    if get_cached_ref_404(_rk, number) is not None:
        return None
    _missed: list[str] = []
    _failed: list[str] = []
    try:
        _mod = _PROVIDER_MODULES.get(_p)
        if _mod is not None:
            _tok = ""
            try:
                _tok = _mod.bot_token(_rk) or ""
            except Exception:
                _tok = ""
            if not _tok and is_worker_session(user):
                try:
                    _tok = _mod.user_token(user.get("username") or "", user.get("id") or 0) or ""
                except Exception:
                    _tok = ""
            if _tok:
                resp = _vcs_req(
                    _p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, _p), _tok,
                    timeout=timeout if timeout is not None else _vcs_issue_readback_timeout_seconds())
                if isinstance(resp, dict) and (resp.get("number") is not None or resp.get("id")):
                    return remember_issue_readback(
                        _rk, number, {"provider": _p, "issue": resp})
                _failed.append(f"{_p}=unexpected")
    except HTTPException as e:
        if getattr(e, "status_code", 0) == 404:
            remember_ref_404(_rk, number, warn=False)
            _missed.append(f"{_p}=404")
        else:
            _failed.append(f"{_p}={getattr(e, 'status_code', '?')}")
    except Exception as e:
        _failed.append(f"{_p}=error")
    if _missed or _failed:
        _codes = ", ".join(_failed + _missed)
        log.warning(f"Issue #672 VCS fallback: {owner}/{repo}#{number} "
                    f"{len(_failed) + len(_missed)}/1 candidates "
                    f"exhausted: {_codes}")
    return None

# 性能（2026-11-03）：事件 payload 内联额度
# 每 issue 只内联最新 N 条的 output/logs；单次请求最多 M 条；单条超过 CHARS 就截断。
_EVENT_PAYLOAD_PER_ISSUE = 1

_EVENT_PAYLOAD_MAX_EVENTS = 200

_EVENT_PAYLOAD_MAX_CHARS = 32768
