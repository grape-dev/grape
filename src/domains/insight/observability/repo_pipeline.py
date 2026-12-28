"""本仓流水线观测快照（`grape_t_obs_repo_pipeline_snapshot`）。

数值来源（Issue #8338 B2 台账；env 未设置或非法时按占位行为运行，不落未测量默认值）：
- ACCESS_TRIGGER_SEC：<undecided: 缺访问触发刷新频率与陈旧容忍度测量>；env OBS_REPO_PIPELINE_ACCESS_TRIGGER_SEC；未设置时不按访问陈旧度自动触发刷新（手动/强制刷新保留）。
- ACTIVE_REFRESH_SEC：<undecided: 缺活跃仓刷新周期要求>；env OBS_REPO_PIPELINE_ACTIVE_REFRESH_SEC；未设置时不执行活跃仓后台刷新。
- ACTIVE_WINDOW_SEC：<undecided: 缺活跃窗口业务定义>；env OBS_REPO_PIPELINE_ACTIVE_WINDOW_SEC；未设置时不执行活跃仓后台刷新。
- LOOP_TICK_SEC：<undecided: 缺刷新耗时与调度周期要求>；env OBS_REPO_PIPELINE_LOOP_TICK_SEC；未设置时不启动后台刷新循环。
- VCS_MAX_PAGES：<undecided: 缺仓库 issue/PR 规模实测>；env OBS_REPO_PIPELINE_VCS_MAX_PAGES；未设置时沿用 VcsApiClient/paginate_pages 既有默认分页上限（与 list_prs 同口径，来源=既有 API 客户端默认，非本模块新定值）。
- VCS_TIMEOUT：<undecided: 缺 VCS 上游响应耗时实测>；env OBS_REPO_PIPELINE_VCS_TIMEOUT；未设置时使用 VcsApiClient 默认超时，同时作用于 list_prs 与 list_issues。
- VCS_LIST_PER_PAGE：来源=平台/厂商限额（GitHub/GitLab 列表接口 per_page 上限 100），由 VcsApiClient 公共方法默认参数承载。
- EVENT_PAGE_SIZE：<undecided: 缺事件表单仓规模与查询耗时实测>；env OBS_REPO_PIPELINE_EVENT_PAGE_SIZE；未设置时单次不分页查询。
- EVENT_MAX_ROWS：<undecided: 缺单仓事件量实测>；env OBS_REPO_PIPELINE_EVENT_MAX_ROWS；未设置时不截断。
- EVENT_LOOKBACK_DAYS：<undecided: 缺时区与事件入库延迟测量>；env OBS_REPO_PIPELINE_EVENT_LOOKBACK_DAYS；未设置时不额外回溯（从窗口起始日 UTC 起查）。
- OPEN_AGE_GE2_DAYS / OPEN_AGE_GE7_DAYS：<undecided: 缺未闭环分档业务定义>；env OBS_REPO_PIPELINE_OPEN_AGE_GE2_DAYS / OBS_REPO_PIPELINE_OPEN_AGE_GE7_DAYS；未设置时不归档对应 open_ge2d / open_ge7d 分档。
- MONTHLY_WINDOW_DAYS / MONTHLY_FUTURE_SKEW_DAYS：<undecided: 缺月度统计口径业务定义>；env OBS_REPO_PIPELINE_MONTHLY_WINDOW_DAYS / OBS_REPO_PIPELINE_MONTHLY_FUTURE_SKEW_DAYS；未设置时不统计月度 cohort/闭环/垃圾率。
- VCS_ERROR_MAX_LEN：<undecided: 缺错误日志可读性与存储约束要求>；env OBS_REPO_PIPELINE_VCS_ERROR_MAX_LEN；未设置时保留完整错误文本。
- BATCH_PR_THRESHOLD：<undecided: 缺批处理判定业务要求>；env OBS_REPO_PIPELINE_BATCH_PR_THRESHOLD；未设置时不判定批量关闭 PR。
- REFRESH_LOCK_TTL：<undecided: 缺刷新耗时实测>；env OBS_REPO_PIPELINE_REFRESH_LOCK_TTL；未设置时沿用 runtime.public.distributed_lock 既有默认 TTL（来源=既有锁机制默认，非本模块新定值）；锁覆盖「读旧快照 + 抓取聚合 + 写快照」全程以保持互斥。
- 前端轮询与分级阈值（POLL_MAX_COUNT / POLL_INTERVAL_MS / GARBAGE_RATE_ALERT / GARBAGE_RATE_WARN / SUCCESS_RATE_GOOD / SUCCESS_RATE_WARN）：<undecided: 缺刷新耗时与分级业务定义>；由 src/api/frontend_flags.py 下发（env GRAPE_FE_OBS_REPO_PIPELINE_*），未设置时不下发数值（前端关闭自动轮询并跳过分级着色）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from src.kernel.config import log
from src.kernel.time_utils import normalize_event_time

TABLE = "grape_t_obs_repo_pipeline_snapshot"
SCHEMA_VERSION = 1
CST = timezone(timedelta(hours=8))

COLUMNS = ("repo_key", "snapshot_json", "snapshot_at", "last_success_at",
           "last_access_at", "vcs_ok", "vcs_error", "vcs_failed_at",
           "schema_version", "updated_at")

_REFRESHING_LOCK = threading.Lock()
_REFRESHING: Set[str] = set()

_BRANCH_ISSUE_RE = re.compile(r"(?:issue|issues)[-_/ ]?(\d+)", re.IGNORECASE)
_HASH_ISSUE_RE = re.compile(r"#(\d+)")
_PR_NUM_KEYS = ("pr_number", "pr_num", "pull_request_number", "number")


class VcsFetchError(RuntimeError):
    pass


def _env_positive_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    try:
        v = int(str(raw).strip()) if raw not in (None, "") else None
    except Exception:
        v = None
    return v if v is not None and v > 0 else None


def _env_non_negative_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    try:
        v = int(str(raw).strip()) if raw not in (None, "") else None
    except Exception:
        v = None
    return v if v is not None and v >= 0 else None


def access_trigger_sec() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_ACCESS_TRIGGER_SEC")


def active_refresh_sec() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_ACTIVE_REFRESH_SEC")


def active_window_sec() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_ACTIVE_WINDOW_SEC")


def loop_tick_sec() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_LOOP_TICK_SEC")


def _vcs_max_pages() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_VCS_MAX_PAGES")


def _vcs_timeout() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_VCS_TIMEOUT")


def _event_page_size() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_EVENT_PAGE_SIZE")


def _event_max_rows() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_EVENT_MAX_ROWS")


def _event_lookback_days() -> Optional[int]:
    return _env_non_negative_int("OBS_REPO_PIPELINE_EVENT_LOOKBACK_DAYS")


def _open_age_ge2_days() -> Optional[int]:
    return _env_non_negative_int("OBS_REPO_PIPELINE_OPEN_AGE_GE2_DAYS")


def _open_age_ge7_days() -> Optional[int]:
    return _env_non_negative_int("OBS_REPO_PIPELINE_OPEN_AGE_GE7_DAYS")


def _monthly_window_days() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_MONTHLY_WINDOW_DAYS")


def _monthly_future_skew_days() -> Optional[int]:
    return _env_non_negative_int("OBS_REPO_PIPELINE_MONTHLY_FUTURE_SKEW_DAYS")


def _vcs_error_max_len() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_VCS_ERROR_MAX_LEN")


def _batch_pr_threshold() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_BATCH_PR_THRESHOLD")


def _refresh_lock_ttl() -> Optional[int]:
    return _env_positive_int("OBS_REPO_PIPELINE_REFRESH_LOCK_TTL")


@dataclass
class _Window:
    start: datetime
    end: datetime
    now: datetime


@dataclass
class _IssueTablesInputs:
    platform_map: Dict[int, Dict[str, Any]]
    handoff_map: Dict[str, Set[int]]
    vcs_issues: List[Dict[str, Any]]
    vcs_prs: List[Dict[str, Any]]
    window: _Window


@dataclass
class _IssuePoolInputs:
    platform_map: Dict[int, Dict[str, Any]]
    vcs_issue_map: Dict[int, Dict[str, Any]]
    prs_by_issue: Dict[int, List[Dict[str, Any]]]
    batch_keys: Set[Any]
    window: _Window
    open_age_ge2_days: Optional[int]
    open_age_ge7_days: Optional[int]
    monthly_window_days: Optional[int]
    monthly_future_skew_days: Optional[int]


@dataclass
class _StageError:
    stage: str
    message: str


@dataclass
class _PayloadInputs:
    repo_key: str
    snapshot_at: str
    last_success_at: str
    vcs_ok: int
    vcs_error: str
    vcs_failed_at: str
    delivery_table: Dict[str, Any]
    non_delivery_table: Dict[str, Any]
    review_table: Dict[str, Any]
    error_stage: str
    error_message: str
    thresholds: Dict[str, Any]


@dataclass
class _SnapshotRow:
    repo_key: str
    payload: Dict[str, Any]
    snapshot_at: str
    last_success_at: str
    last_access_at: str
    vcs_ok: int
    vcs_error: str
    vcs_failed_at: str
    updated_at: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).isoformat()


def _parse_dt(raw: Any) -> Optional[datetime]:
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _day_window(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    n = (now or _now()).astimezone(CST)
    start = n.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, n


def _in_window(dt: Optional[datetime], start: datetime, end: datetime) -> bool:
    if dt is None:
        return False
    try:
        x = dt.astimezone(start.tzinfo)
    except Exception:
        return False
    return start <= x <= end


def _issue_num(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    s = str(raw).strip()
    if not s:
        return 0
    m = re.search(r"(\d+)\s*$", s)
    if not m:
        return 0
    try:
        n = int(m.group(1))
    except ValueError:
        return 0
    return n if n > 0 else 0


def _node_role_tokens(nodes: Any) -> Set[str]:
    out: Set[str] = set()
    if not isinstance(nodes, list):
        return out
    for n in nodes:
        if not isinstance(n, dict):
            continue
        for key in ("tag", "id", "name", "skill", "agent_type", "role"):
            v = str(n.get(key) or "").strip().lower()
            if v:
                out.add(v)
    return out


def _has_role(tokens: Set[str], role: str) -> bool:
    pat = re.compile(rf"^{re.escape(role)}(?:$|[-_/])")
    return any(pat.match(t) for t in tokens)


def classify_scene(scene: Dict[str, Any]) -> Optional[str]:
    tokens = _node_role_tokens(scene.get("nodes") or [])
    if _has_role(tokens, "coding"):
        return "delivery"
    if _has_role(tokens, "issue"):
        return "non_delivery"
    if _has_role(tokens, "qa"):
        return "review"
    return None


def _scene_name(scene: Dict[str, Any]) -> str:
    return str(scene.get("display_name") or scene.get("name") or scene.get("id") or "")


def _pr_head_ref(pr: Dict[str, Any]) -> str:
    head = pr.get("head")
    if isinstance(head, dict) and head.get("ref"):
        return str(head.get("ref") or "")
    ref = pr.get("source_branch") or pr.get("head_ref") or ""
    return str(ref or "")


def _pr_base_ref(pr: Dict[str, Any]) -> str:
    base = pr.get("base")
    if isinstance(base, dict) and base.get("ref"):
        return str(base.get("ref") or "")
    ref = pr.get("target_branch") or pr.get("base_ref") or ""
    return str(ref or "")


def _pr_linked_issues(pr: Dict[str, Any]) -> Set[int]:
    out: Set[int] = set()
    branch = _pr_head_ref(pr)
    if branch:
        for m in _BRANCH_ISSUE_RE.finditer(branch):
            n = _issue_num(m.group(1))
            if n:
                out.add(n)
        if not out:
            for m in _HASH_ISSUE_RE.finditer(branch):
                n = _issue_num(m.group(1))
                if n:
                    out.add(n)
    return out


def _normalize_issue_state(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("open", "opened", "active", "reopened"):
        return "open"
    if s in ("closed", "close", "merged"):
        return "closed"
    return s


def _parse_vcs_issues(items: List[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Set[int] = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if it.get("pull_request") or it.get("merge_request"):
            continue
        num = _issue_num(it.get("number") or it.get("iid") or it.get("id"))
        if not num or num in seen:
            continue
        seen.add(num)
        out.append({
            "number": num,
            "state": _normalize_issue_state(it.get("state")),
            "created_at": _parse_dt(it.get("created_at")),
            "closed_at": _parse_dt(it.get("closed_at") or it.get("finished_at")),
        })
    return out


def _parse_vcs_prs(items: List[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Set[int] = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        num = _issue_num(it.get("number") or it.get("iid") or it.get("id"))
        if not num or num in seen:
            continue
        seen.add(num)
        state_raw = str(it.get("state") or "").strip().lower()
        merged_at = _parse_dt(it.get("merged_at"))
        merged = bool(merged_at) or state_raw in ("merged", "merged_at") or bool(it.get("merged"))
        state = "merged" if merged else ("open" if state_raw in ("open", "opened") else
                                         ("closed" if state_raw in ("closed", "close") else state_raw))
        out.append({
            "number": num,
            "key": num,
            "state": state,
            "merged": merged,
            "open": state == "open",
            "closed_unmerged": state == "closed" and not merged,
            "closed_at": _parse_dt(it.get("closed_at") or it.get("updated_at")),
            "base_ref": _pr_base_ref(it).lower(),
            "linked_issues": _pr_linked_issues(it),
        })
    return out


def _fetch_vcs(repo_key: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    from src.domains.mgmt.public import repo_token_for
    from src.domains.runtime import public as rt_public
    from src.kernel.repo_key import parse_repo_key

    token = repo_token_for(repo_key) or ""
    if not token:
        raise VcsFetchError("vcs token unavailable")
    provider, owner, repo = parse_repo_key(repo_key)
    if not owner or not repo:
        raise VcsFetchError("invalid repo_key")
    client = rt_public.VcsApiClient(provider, token, owner, repo)
    timeout = _vcs_timeout()
    prs_kwargs: Dict[str, Any] = {"state": "all"}
    pages = _vcs_max_pages()
    if pages is not None:
        prs_kwargs["max_pages"] = pages
    if timeout is not None:
        prs_kwargs["timeout"] = timeout
    prs_raw = client.list_prs(**prs_kwargs)
    if isinstance(prs_raw, dict) or not isinstance(prs_raw, list):
        err = prs_raw.get("error") if isinstance(prs_raw, dict) else "invalid response"
        raise VcsFetchError(f"vcs prs failed: {err}")
    issues_kwargs: Dict[str, Any] = {"state": "all"}
    if pages is not None:
        issues_kwargs["max_pages"] = pages
    if timeout is not None:
        issues_kwargs["timeout"] = timeout
    issues_raw = client.list_issues(**issues_kwargs)
    if isinstance(issues_raw, dict):
        raise VcsFetchError(f"vcs issues failed: {issues_raw.get('error') or issues_raw}")
    return _parse_vcs_issues(issues_raw), _parse_vcs_prs(prs_raw)


def _event_pr_number(row: Dict[str, Any]) -> str:
    raw = row.get("pr_number")
    if raw not in (None, "", 0, "0"):
        return str(raw).strip()
    payload = row.get("payload")
    if isinstance(payload, str) and payload:
        try:
            payload = json.loads(payload)
        except Exception:
            payload = None
    if isinstance(payload, dict):
        for k in _PR_NUM_KEYS:
            v = payload.get(k)
            if v not in (None, "", 0, "0"):
                return str(v).strip()
    return ""


def _loose_cutoff(start: datetime) -> str:
    days = _event_lookback_days()
    base = start.astimezone(timezone.utc)
    if days is not None:
        base = base - timedelta(days=days)
    return base.strftime("%Y-%m-%d")


def _query_today_events(repo_key: str, event_type: str, start: datetime,
                        statuses: Optional[Tuple[str, ...]] = None) -> List[Dict[str, Any]]:
    from src.domains.runtime import public as rt_public

    cols = ("seq, issue_id, event_type, agent_type, status, scene_id, pr_number, "
            "payload, created_at")
    base_where = "repo_key=? AND event_type=? AND created_at>=?"
    base_params: List[Any] = [repo_key, event_type, _loose_cutoff(start)]
    if statuses:
        ph = ",".join("?" * len(statuses))
        base_where += f" AND status IN ({ph})"
        base_params.extend(statuses)
    keys = ("seq", "issue_id", "event_type", "agent_type", "status",
            "scene_id", "pr_number", "payload", "created_at")
    page_size = _event_page_size()
    max_rows = _event_max_rows()
    out: List[Dict[str, Any]] = []
    last_seq = 0
    while True:
        if max_rows is not None and len(out) >= max_rows:
            break
        where = f"{base_where} AND seq>?"
        params = tuple(base_params) + (last_seq,)
        rows = rt_public.query_events_any(cols, where, params,
                                          order_by="seq ASC",
                                          limit=page_size if page_size is not None else 0)
        if not rows:
            break
        out.extend(dict(zip(keys, r)) for r in rows)
        if page_size is None or len(rows) < page_size:
            break
        last_seq = int(rows[-1][0] or 0)
    if max_rows is not None and len(out) >= max_rows:
        log.warning(f"repo_pipeline events truncated repo={repo_key} type={event_type} "
                    f"rows={len(out)}")
        out = out[:max_rows]
    return out


def _review_table(repo_key: str, review_scenes: List[Dict[str, Any]],
                  start: datetime, end: datetime) -> Dict[str, Any]:
    scene_ids = {str(s.get("id") or "") for s in review_scenes}
    acc: Dict[str, Dict[str, Any]] = {}
    for s in review_scenes:
        sid = str(s.get("id") or "")
        acc[sid] = {"scene_id": sid, "name": _scene_name(s), "prs": set(),
                    "completed": 0, "failed": 0, "reviews": 0}
    if scene_ids:
        events = _query_today_events(repo_key, "a2a_event", start,
                                     statuses=("completed", "failed"))
        for ev in events:
            sid = str(ev.get("scene_id") or "")
            if sid not in scene_ids:
                continue
            if not _in_window(_parse_dt(ev.get("created_at")), start, end):
                continue
            st = str(ev.get("status") or "").lower()
            if st not in ("completed", "failed"):
                continue
            slot = acc[sid]
            slot["reviews"] += 1
            if st == "completed":
                slot["completed"] += 1
            else:
                slot["failed"] += 1
            pr = _event_pr_number(ev)
            if pr:
                slot["prs"].add(pr)
    rows = []
    for slot in acc.values():
        denom = slot["completed"] + slot["failed"]
        rows.append({
            "scene_id": slot["scene_id"],
            "name": slot["name"],
            "today_pr": len(slot["prs"]),
            "today_reviews": slot["reviews"],
            "completed": slot["completed"],
            "failed": slot["failed"],
            "success_rate": (slot["completed"] / denom) if denom > 0 else None,
        })
    rows.sort(key=lambda r: (-r["today_pr"], -r["today_reviews"], r["name"]))
    return {"rows": rows, "total": None}


def _platform_issue_map(repo_key: str) -> Dict[int, Dict[str, Any]]:
    from src.domains.runtime import public as rt_public

    out: Dict[int, Dict[str, Any]] = {}
    rows = rt_public.repo_issue_pool_rows(repo_key)
    for r in rows:
        num = _issue_num(r[0])
        if not num or num in out:
            continue
        out[num] = {
            "number": num,
            "created_at": _parse_dt(r[1]),
            "status": str(r[2] or ""),
            "scene_id": str(r[3] or ""),
        }
    return out


def _handoff_map(repo_key: str, start: datetime, end: datetime) -> Dict[str, Set[int]]:
    out: Dict[str, Set[int]] = {}
    events = _query_today_events(repo_key, "cross_scene_handoff", start)
    for ev in events:
        if not _in_window(_parse_dt(ev.get("created_at")), start, end):
            continue
        payload = ev.get("payload")
        if isinstance(payload, str) and payload:
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("handoff_withdrawn"):
            continue
        target = str(payload.get("target_scene_id") or ev.get("scene_id") or "").strip()
        if not target:
            continue
        num = _issue_num(ev.get("issue_id") or payload.get("issue_number"))
        if not num:
            continue
        out.setdefault(target, set()).add(num)
    return out


def _batch_pr_keys(prs: List[Dict[str, Any]]) -> Set[Any]:
    threshold = _batch_pr_threshold()
    if threshold is None:
        return set()
    buckets: Dict[Tuple[str, str], List[Any]] = {}
    for p in prs:
        if not p.get("closed_unmerged"):
            continue
        closed_at = p.get("closed_at")
        day = closed_at.astimezone(CST).strftime("%Y-%m-%d") if closed_at else ""
        if not day:
            continue
        buckets.setdefault((day, str(p.get("base_ref") or "")), []).append(p.get("key"))
    batch: Set[Any] = set()
    for keys in buckets.values():
        if len(keys) >= threshold:
            batch.update(keys)
    return batch


class _IssueFlags:
    def __init__(self) -> None:
        self.open: Set[int] = set()
        self.ge2: Set[int] = set()
        self.ge7: Set[int] = set()
        self.in_flight: Set[int] = set()
        self.today_closed: Set[int] = set()
        self.cohort: Set[int] = set()
        self.monthly_closed: Set[int] = set()
        self.garbage: Set[int] = set()


def _issue_flags_for_pool(pool_nums: Set[int], ctx: _IssuePoolInputs,
                          flags: _IssueFlags, record_pr: bool,
                          record_monthly: bool) -> None:
    window = ctx.window
    for num in pool_nums:
        vi = ctx.vcs_issue_map.get(num)
        if not vi:
            continue
        created = vi.get("created_at") or (ctx.platform_map.get(num) or {}).get("created_at")
        if vi.get("state") == "open":
            flags.open.add(num)
            if created is not None:
                age = window.now - created.astimezone(timezone.utc)
                ge2 = ctx.open_age_ge2_days
                ge7 = ctx.open_age_ge7_days
                if ge2 is not None and age >= timedelta(days=ge2):
                    flags.ge2.add(num)
                if ge7 is not None and age >= timedelta(days=ge7):
                    flags.ge7.add(num)
        closed_at = vi.get("closed_at")
        if vi.get("state") == "closed" and _in_window(closed_at, window.start, window.end):
            flags.today_closed.add(num)
        if record_pr:
            linked = ctx.prs_by_issue.get(num) or []
            if any(p.get("open") for p in linked):
                flags.in_flight.add(num)
        if record_monthly and created is not None:
            cdt = created.astimezone(timezone.utc)
            mdays = ctx.monthly_window_days
            skew = ctx.monthly_future_skew_days
            if mdays is not None and skew is not None and (
                    window.now - timedelta(days=mdays) <= cdt
                    <= window.now + timedelta(days=skew)):
                flags.cohort.add(num)
                linked = ctx.prs_by_issue.get(num) or []
                merged_any = any(p.get("merged") for p in linked)
                effective = [p for p in linked
                             if not (p.get("closed_unmerged") and p.get("key") in ctx.batch_keys)]
                if merged_any and vi.get("state") == "closed":
                    flags.monthly_closed.add(num)
                elif effective and all(p.get("closed_unmerged") for p in effective):
                    flags.garbage.add(num)


def _flags_to_metrics(flags: _IssueFlags, ge2_enabled: bool,
                      ge7_enabled: bool, monthly_enabled: bool) -> Dict[str, Any]:
    denom = len(flags.cohort) - len(flags.garbage)
    return {
        "today_assigned": 0,
        "open_issues": len(flags.open),
        "open_ge2d": len(flags.ge2) if ge2_enabled else None,
        "open_ge7d": len(flags.ge7) if ge7_enabled else None,
        "in_flight_pr": len(flags.in_flight),
        "today_closed": len(flags.today_closed),
        "monthly_total": len(flags.cohort) if monthly_enabled else None,
        "monthly_closed": len(flags.monthly_closed) if monthly_enabled else None,
        "monthly_garbage": len(flags.garbage) if monthly_enabled else None,
        "close_rate": (len(flags.monthly_closed) / denom)
        if monthly_enabled and denom > 0 else None,
        "garbage_rate": (len(flags.garbage) / len(flags.cohort))
        if monthly_enabled and flags.cohort else None,
    }


def _issue_tables(scenes: List[Dict[str, Any]], kind: str,
                  inputs: _IssueTablesInputs) -> Dict[str, Any]:
    window = inputs.window
    vcs_issue_map = {i["number"]: i for i in inputs.vcs_issues}
    prs_by_issue: Dict[int, List[Dict[str, Any]]] = {}
    for p in inputs.vcs_prs:
        for num in p.get("linked_issues") or ():
            prs_by_issue.setdefault(num, []).append(p)
    batch_keys = _batch_pr_keys(inputs.vcs_prs)
    ge2 = _open_age_ge2_days()
    ge7 = _open_age_ge7_days()
    mdays = _monthly_window_days()
    skew = _monthly_future_skew_days()
    monthly_enabled = mdays is not None and skew is not None
    pool_inputs = _IssuePoolInputs(
        platform_map=inputs.platform_map,
        vcs_issue_map=vcs_issue_map,
        prs_by_issue=prs_by_issue,
        batch_keys=batch_keys,
        window=window,
        open_age_ge2_days=ge2,
        open_age_ge7_days=ge7,
        monthly_window_days=mdays,
        monthly_future_skew_days=skew,
    )
    record_pr = kind == "delivery"
    record_monthly = kind == "delivery"
    total_flags = _IssueFlags()
    total_today_assigned: Set[int] = set()
    rows: List[Dict[str, Any]] = []
    empty_rows: List[Dict[str, Any]] = []
    for s in scenes:
        sid = str(s.get("id") or "")
        pool_nums = {n for n, info in inputs.platform_map.items()
                     if str(info.get("scene_id") or "") == sid}
        today_assigned: Set[int] = set()
        for n in pool_nums:
            if _in_window((inputs.platform_map.get(n) or {}).get("created_at"), window.start, window.end):
                today_assigned.add(n)
        today_assigned |= set(inputs.handoff_map.get(sid) or set())
        total_today_assigned |= today_assigned
        flags = _IssueFlags()
        _issue_flags_for_pool(pool_nums, pool_inputs, flags,
                              record_pr=record_pr, record_monthly=record_monthly)
        total_flags.open |= flags.open
        total_flags.ge2 |= flags.ge2
        total_flags.ge7 |= flags.ge7
        total_flags.in_flight |= flags.in_flight
        total_flags.today_closed |= flags.today_closed
        total_flags.cohort |= flags.cohort
        total_flags.monthly_closed |= flags.monthly_closed
        total_flags.garbage |= flags.garbage
        metrics = _flags_to_metrics(flags, ge2 is not None, ge7 is not None, monthly_enabled)
        metrics["today_assigned"] = len(today_assigned)
        row = {"scene_id": sid, "name": _scene_name(s), "pool_empty": len(pool_nums) == 0}
        row.update(metrics)
        if row["pool_empty"]:
            empty_rows.append(row)
        else:
            rows.append(row)
    if kind == "delivery":
        rows.sort(key=lambda r: (-r["today_closed"], r["name"]))
        empty_rows.sort(key=lambda r: r["name"])
    else:
        rows.sort(key=lambda r: (-r["today_assigned"], r["name"]))
        empty_rows.sort(key=lambda r: r["name"])
    total_metrics = _flags_to_metrics(total_flags, ge2 is not None, ge7 is not None,
                                     monthly_enabled)
    total_metrics["today_assigned"] = len(total_today_assigned)
    total = {"pool_empty": False}
    total.update(total_metrics)
    return {"rows": rows + empty_rows, "total": total}


def _empty_table() -> Dict[str, Any]:
    return {"rows": [], "total": None}


def _previous_vcs_fields(old_row: Optional[Dict[str, Any]]) -> Tuple[int, str, str]:
    if not old_row:
        return 1, "", ""
    v = old_row.get("vcs_ok")
    return (int(v) if v is not None else 1,
            str(old_row.get("vcs_error") or ""),
            str(old_row.get("vcs_failed_at") or ""))


def _fallback_tables(old_row: Optional[Dict[str, Any]], review_done: bool,
                     review_table: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], str, str]:
    prev_payload = _payload_from_row(old_row)
    prev_tables = prev_payload.get("tables") if isinstance(prev_payload, dict) else None
    prev_success = str((old_row or {}).get("last_success_at") or
                       (old_row or {}).get("snapshot_at") or "")
    if isinstance(prev_tables, dict) and prev_success:
        delivery = prev_tables.get("delivery") or _empty_table()
        non_delivery = prev_tables.get("non_delivery") or _empty_table()
        review = review_table if review_done else (prev_tables.get("review") or review_table)
        return (delivery, non_delivery, review,
                str((old_row or {}).get("snapshot_at") or prev_success), prev_success)
    review = review_table if review_done else _unavailable_table()
    return _unavailable_table(), _unavailable_table(), review, "", ""


def _classify_scenes(scenes: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    delivery: List[Dict[str, Any]] = []
    non_delivery: List[Dict[str, Any]] = []
    review: List[Dict[str, Any]] = []
    for s in scenes:
        k = classify_scene(s)
        if k == "delivery":
            delivery.append(s)
        elif k == "non_delivery":
            non_delivery.append(s)
        elif k == "review":
            review.append(s)
    return delivery, non_delivery, review


def _build_payload(inputs: _PayloadInputs, now: datetime) -> Dict[str, Any]:
    return {
        "repo_key": inputs.repo_key,
        "snapshot_at": inputs.snapshot_at,
        "last_success_at": inputs.last_success_at,
        "vcs_ok": inputs.vcs_ok,
        "vcs_error": inputs.vcs_error,
        "vcs_failed_at": inputs.vcs_failed_at,
        "error_stage": inputs.error_stage,
        "error_message": inputs.error_message,
        "thresholds": inputs.thresholds,
        "tables": {"delivery": inputs.delivery_table,
                   "non_delivery": inputs.non_delivery_table,
                   "review": inputs.review_table},
        "generated_at": _iso(now),
    }


def _thresholds() -> Dict[str, Any]:
    return {
        "open_ge2d_days": _open_age_ge2_days(),
        "open_ge7d_days": _open_age_ge7_days(),
        "monthly_window_days": _monthly_window_days(),
    }


def _load_scenes(repo_key: str) -> Tuple[Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]], Optional[_StageError]]:
    from src.domains.mgmt.public import get_scenes

    try:
        scenes = get_scenes(repo_key=repo_key) or []
        return _classify_scenes(scenes), None
    except Exception as e:
        log.warning(f"repo_pipeline scenes failed repo={repo_key}: {e}")
        return ([], [], []), _StageError("scenes", str(e) or "scenes failed")


def _load_review_table(repo_key: str, review_scenes: List[Dict[str, Any]],
                       window: _Window) -> Tuple[Dict[str, Any], Optional[_StageError]]:
    try:
        return _review_table(repo_key, review_scenes, window.start, window.end), None
    except Exception as e:
        log.warning(f"repo_pipeline review table failed repo={repo_key}: {e}")
        return _unavailable_table(), _StageError("review", str(e) or "review table failed")


def _load_vcs_tables(repo_key: str) -> Tuple[Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]], Optional[_StageError]]:
    try:
        return _fetch_vcs(repo_key), None
    except Exception as e:
        log.warning(f"repo_pipeline vcs fetch failed repo={repo_key}: {e}")
        msg = str(e) or "vcs fetch failed"
        limit = _vcs_error_max_len()
        if limit is not None:
            msg = msg[:limit]
        return None, _StageError("vcs", msg)


def _load_issue_tables(repo_key: str, delivery_scenes: List[Dict[str, Any]],
                       non_delivery_scenes: List[Dict[str, Any]],
                       vcs_pair: Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]],
                       window: _Window) -> Tuple[Optional[Tuple[Dict[str, Any], Dict[str, Any]]], Optional[_StageError]]:
    try:
        vcs_issues, vcs_prs = vcs_pair or ([], [])
        platform_map = _platform_issue_map(repo_key)
        handoff_map = _handoff_map(repo_key, window.start, window.end)
        inputs = _IssueTablesInputs(
            platform_map=platform_map,
            handoff_map=handoff_map,
            vcs_issues=vcs_issues,
            vcs_prs=vcs_prs,
            window=window,
        )
        return (_issue_tables(delivery_scenes, "delivery", inputs),
                _issue_tables(non_delivery_scenes, "non_delivery", inputs)), None
    except Exception as e:
        log.warning(f"repo_pipeline aggregate failed repo={repo_key}: {e}")
        return None, _StageError("aggregate", str(e) or "aggregate failed")


def _collect_refresh_data(repo_key: str, window: _Window,
                          old_row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    now = window.now
    vcs_ok = 1
    vcs_error = ""
    vcs_failed_at = ""
    delivery_table: Dict[str, Any] = _empty_table()
    non_delivery_table: Dict[str, Any] = _empty_table()
    review_table: Dict[str, Any] = _unavailable_table()
    review_done = False
    snapshot_at = _iso(now)
    last_success_at = _iso(now)
    stage_error: Optional[_StageError] = None
    (delivery_scenes, non_delivery_scenes, review_scenes), stage_error = _load_scenes(repo_key)
    if stage_error is None:
        review_table, stage_error = _load_review_table(repo_key, review_scenes, window)
        review_done = stage_error is None
    vcs_failed = False
    if stage_error is None and (delivery_scenes or non_delivery_scenes):
        vcs_pair, stage_error = _load_vcs_tables(repo_key)
        if stage_error is not None:
            vcs_ok = 0
            vcs_error = stage_error.message
            vcs_failed_at = _iso(now)
            vcs_failed = True
        else:
            tables_pair, stage_error = _load_issue_tables(
                repo_key, delivery_scenes, non_delivery_scenes, vcs_pair, window)
            if stage_error is None:
                delivery_table, non_delivery_table = tables_pair or (_empty_table(), _empty_table())
    if stage_error is not None:
        if not vcs_failed:
            vcs_ok, vcs_error, vcs_failed_at = _previous_vcs_fields(old_row)
        (delivery_table, non_delivery_table, review_table,
         snapshot_at, last_success_at) = _fallback_tables(old_row, review_done, review_table)
    return {
        "snapshot_at": snapshot_at,
        "last_success_at": last_success_at,
        "vcs_ok": vcs_ok,
        "vcs_error": vcs_error,
        "vcs_failed_at": vcs_failed_at,
        "delivery_table": delivery_table,
        "non_delivery_table": non_delivery_table,
        "review_table": review_table,
        "error_stage": stage_error.stage if stage_error is not None else "",
        "error_message": stage_error.message if stage_error is not None else "",
    }


def _build_snapshot_row(repo_key: str, now: datetime,
                        old_row: Optional[Dict[str, Any]]) -> _SnapshotRow:
    start, end = _day_window(now)
    window = _Window(start=start, end=end, now=now)
    data = _collect_refresh_data(repo_key, window, old_row)
    payload = _build_payload(_PayloadInputs(
        repo_key=repo_key,
        snapshot_at=data["snapshot_at"],
        last_success_at=data["last_success_at"],
        vcs_ok=data["vcs_ok"],
        vcs_error=data["vcs_error"],
        vcs_failed_at=data["vcs_failed_at"],
        delivery_table=data["delivery_table"],
        non_delivery_table=data["non_delivery_table"],
        review_table=data["review_table"],
        error_stage=data["error_stage"],
        error_message=data["error_message"],
        thresholds=_thresholds(),
    ), now)
    return _SnapshotRow(
        repo_key=repo_key,
        payload=payload,
        snapshot_at=data["snapshot_at"],
        last_success_at=data["last_success_at"],
        last_access_at=str((old_row or {}).get("last_access_at") or ""),
        vcs_ok=data["vcs_ok"],
        vcs_error=data["vcs_error"],
        vcs_failed_at=data["vcs_failed_at"],
        updated_at=_iso(now),
    )


def refresh_repo(repo_key: str) -> Dict[str, Any]:
    now = _now()
    old_row = _get_row(repo_key)
    row = _build_snapshot_row(repo_key, now, old_row)
    _upsert_row(row)
    return row.payload


def _unavailable_table() -> Dict[str, Any]:
    return {"rows": [], "total": None, "unavailable": True}


def _payload_from_row(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not row:
        return {}
    raw = row.get("snapshot_json")
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _row_dict(row: Any) -> Dict[str, Any]:
    return {
        "repo_key": str(row[0] or ""),
        "snapshot_json": row[1] or "",
        "snapshot_at": str(row[2] or ""),
        "last_success_at": str(row[3] or ""),
        "last_access_at": str(row[4] or ""),
        "vcs_ok": int(row[5] if row[5] is not None else 1),
        "vcs_error": str(row[6] or ""),
        "vcs_failed_at": str(row[7] or ""),
        "schema_version": int(row[8] if row[8] is not None else SCHEMA_VERSION),
        "updated_at": str(row[9] or ""),
    }


def _get_row(repo_key: str) -> Optional[Dict[str, Any]]:
    from src.kernel.db_registry import cursor_for

    cols = ", ".join(COLUMNS)
    try:
        with cursor_for("insight") as c:
            c.execute(f"SELECT {cols} FROM {TABLE} WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
        return _row_dict(row) if row else None
    except Exception as e:
        log.warning(f"repo_pipeline read row failed repo={repo_key}: {e}")
        return None


def _upsert_row(row: _SnapshotRow) -> None:
    from src.kernel.db_registry import cursor_for

    snapshot_json = json.dumps(row.payload, ensure_ascii=False, separators=(",", ":"))
    with cursor_for("insight", write=True) as c:
        c.execute(
            f"INSERT INTO {TABLE} (repo_key, snapshot_json, snapshot_at, last_success_at, "
            "last_access_at, vcs_ok, vcs_error, vcs_failed_at, schema_version, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(repo_key) DO UPDATE SET "
            "snapshot_json=excluded.snapshot_json, snapshot_at=excluded.snapshot_at, "
            "last_success_at=excluded.last_success_at, "
            "vcs_ok=excluded.vcs_ok, vcs_error=excluded.vcs_error, "
            "vcs_failed_at=excluded.vcs_failed_at, schema_version=excluded.schema_version, "
            "updated_at=excluded.updated_at",
            (row.repo_key, snapshot_json, row.snapshot_at, row.last_success_at,
             row.last_access_at, int(row.vcs_ok), row.vcs_error, row.vcs_failed_at,
             SCHEMA_VERSION, row.updated_at))


def _touch_access(repo_key: str, now_iso: str) -> None:
    from src.kernel.db_registry import cursor_for

    try:
        with cursor_for("insight", write=True) as c:
            c.execute(f"UPDATE {TABLE} SET last_access_at=? WHERE repo_key=?",
                      (now_iso, repo_key))
    except Exception as e:
        log.warning(f"repo_pipeline touch access failed repo={repo_key}: {e}")


async def refresh_with_lock(repo_key: str) -> bool:
    from src.domains.runtime import public as rt_public

    ttl = _refresh_lock_ttl()
    if ttl is None:
        lock = rt_public.distributed_lock(f"obs_repo_pipeline_refresh:{repo_key}")
    else:
        lock = rt_public.distributed_lock(f"obs_repo_pipeline_refresh:{repo_key}", ttl=ttl)
    async with lock as acquired:
        if not acquired:
            return False
        await asyncio.to_thread(refresh_repo, repo_key)
        return True


def _bg_refresh(repo_key: str) -> None:
    try:
        asyncio.run(refresh_with_lock(repo_key))
    except Exception as e:
        log.warning(f"repo_pipeline background refresh failed repo={repo_key}: {e}")
    finally:
        with _REFRESHING_LOCK:
            _REFRESHING.discard(repo_key)


def trigger_refresh(repo_key: str) -> bool:
    with _REFRESHING_LOCK:
        if repo_key in _REFRESHING:
            return False
        _REFRESHING.add(repo_key)
    try:
        th = threading.Thread(target=_bg_refresh, args=(repo_key,),
                              name=f"obs-repo-pipeline-{repo_key}", daemon=True)
        th.start()
    except Exception as e:
        with _REFRESHING_LOCK:
            _REFRESHING.discard(repo_key)
        log.warning(f"repo_pipeline trigger failed repo={repo_key}: {e}")
        return False
    return True


def is_refreshing(repo_key: str) -> bool:
    with _REFRESHING_LOCK:
        return repo_key in _REFRESHING


def _due_for_refresh(row: Dict[str, Any], now: datetime) -> bool:
    trigger = access_trigger_sec()
    if trigger is None:
        return False
    last_attempt = _parse_dt(row.get("updated_at") or row.get("snapshot_at"))
    if last_attempt is None:
        return True
    return (now - last_attempt.astimezone(timezone.utc)).total_seconds() >= trigger


def _empty_response(repo_key: str, triggered: bool) -> Dict[str, Any]:
    return {
        "repo_key": repo_key,
        "snapshot_at": "",
        "last_success_at": "",
        "stale": True,
        "vcs_ok": 0,
        "vcs_error": "",
        "vcs_failed_at": "",
        "error_stage": "",
        "error_message": "",
        "thresholds": _thresholds(),
        "refreshing": triggered or is_refreshing(repo_key),
        "unavailable": True,
        "tables": {"delivery": _unavailable_table(),
                   "non_delivery": _unavailable_table(),
                   "review": _unavailable_table()},
    }


def _build_response(repo_key: str, row: Dict[str, Any], payload: Dict[str, Any],
                    tables: Dict[str, Any], triggered: bool) -> Dict[str, Any]:
    vcs_ok = int(row.get("vcs_ok") if row.get("vcs_ok") is not None else 1)
    snapshot_at = str(row.get("snapshot_at") or payload.get("snapshot_at") or "")
    last_success = str(row.get("last_success_at") or payload.get("last_success_at") or "")
    error_stage = str(payload.get("error_stage") or "")
    error_message = str(payload.get("error_message") or "")
    stale = bool(vcs_ok == 0 or error_stage)
    delivery_table = tables.get("delivery") or _empty_table()
    non_delivery_table = tables.get("non_delivery") or _empty_table()
    review_table = tables.get("review") or _empty_table()
    unavailable = bool(delivery_table.get("unavailable")
                       and non_delivery_table.get("unavailable")
                       and review_table.get("unavailable"))
    raw_thresholds = payload.get("thresholds")
    thresholds = raw_thresholds if isinstance(raw_thresholds, dict) else _thresholds()
    return {
        "repo_key": repo_key,
        "snapshot_at": snapshot_at,
        "last_success_at": last_success,
        "stale": stale,
        "vcs_ok": vcs_ok,
        "vcs_error": str(row.get("vcs_error") or payload.get("vcs_error") or ""),
        "vcs_failed_at": str(row.get("vcs_failed_at") or payload.get("vcs_failed_at") or ""),
        "error_stage": error_stage,
        "error_message": error_message,
        "thresholds": thresholds,
        "refreshing": bool(triggered or is_refreshing(repo_key)),
        "unavailable": unavailable,
        "tables": {
            "delivery": delivery_table,
            "non_delivery": non_delivery_table,
            "review": review_table,
        },
    }


def response_for_repo(repo_key: str, force: bool = False) -> Dict[str, Any]:
    now = _now()
    now_iso = _iso(now)
    row = _get_row(repo_key)
    triggered = False
    if not row:
        triggered = trigger_refresh(repo_key)
        return _empty_response(repo_key, triggered)
    payload = _payload_from_row(row)
    raw_tables = payload.get("tables")
    tables: Dict[str, Any] = raw_tables if isinstance(raw_tables, dict) else {}
    if force or _due_for_refresh(row, now):
        triggered = trigger_refresh(repo_key)
    _touch_access(repo_key, now_iso)
    return _build_response(repo_key, row, payload, tables, triggered)


def _active_rows() -> List[Dict[str, Any]]:
    from src.kernel.db_registry import cursor_for

    cols = ", ".join(COLUMNS)
    try:
        with cursor_for("insight") as c:
            c.execute(f"SELECT {cols} FROM {TABLE}")
            rows = c.fetchall() or []
        return [_row_dict(r) for r in rows]
    except Exception as e:
        log.debug(f"repo_pipeline active rows failed: {e}")
        return []


async def active_refresh_tick() -> int:
    win = active_window_sec()
    interval = active_refresh_sec()
    if win is None or interval is None:
        return 0
    now = _now()
    done = 0
    for row in _active_rows():
        rk = row.get("repo_key") or ""
        if not rk:
            continue
        last_access = _parse_dt(row.get("last_access_at"))
        if last_access is None:
            continue
        if (now - last_access.astimezone(timezone.utc)).total_seconds() > win:
            continue
        last_attempt = _parse_dt(row.get("updated_at") or row.get("snapshot_at"))
        if last_attempt is not None:
            if (now - last_attempt.astimezone(timezone.utc)).total_seconds() < interval:
                continue
        try:
            ok = await refresh_with_lock(rk)
            if ok:
                done += 1
        except Exception as e:
            log.warning(f"repo_pipeline active refresh failed repo={rk}: {e}")
    return done