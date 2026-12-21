"""Issue #6727：错误族修复 PR 滞留巡检（只读）。

背景：生产高频错误族的修复 PR 全部滞留（无审核人 / 必需评审未过 / 冲突），其中多个
子 PR 串行依赖同一出口 PR（dev-* → dev 同步）。逐 PR 并列告警会把一个真实卡点报成
多条；同族错误按周复燃重复建单。本模块把「错误族 Issue → 修复 PR → 晋升 PR」三跳
关联成一张表，先于建单做复发判定。

数据与边界：
- 数据源 = events 表 PR 生命周期事件 payload（opened/updated/merged/closed）。
  取数走 runtime public 的 ``pr_lifecycle_rows_any``（events 归 runtime 域，
  本模块不留 SQL）。
- 只读铁律：不写 events / obs_alert_events，不 merge、不 assign、不改标签。
- 阻塞码字段缺省按 unknown 处理（不出现该码，不误判为阻塞）：webhook payload 的
  字段覆盖因平台而异，缺失只能说明「未知」，不能说明「通过」或「阻塞」。
- 输出确定性：固定列序 + 稳定排序（父 PR 优先、age 倒序、pr 号升序），同输入
  重复运行 rows/promotions/alerts 逐字节一致（generated_at 除外）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

#: 在途 PR 年龄告警阈值（小时）。
DEFAULT_AGE_HOURS = 24.0
#: 晋升 PR 单列告警阈值（小时）。
DEFAULT_PROMOTION_AGE_HOURS = 24.0
#: 晋升 PR 的合入目标（dev-* 同步分支 → dev）。
PROMOTION_BASE = "dev"
#: 晋升 PR 的 head 前缀（dev-* 同步分支）。
PROMOTION_HEAD_PREFIX = "dev-"

# 阻塞码（告警明细与表列共用；缺字段 → 不出现该码）。
BLOCK_REVIEWERS = "reviewers_not_assigned"
BLOCK_APPROVAL = "approval_reviewers_required_passed"
BLOCK_CONFLICT = "conflict_passed"
BLOCK_AGE = "age_over_threshold"

#: 表列固定顺序（API 契约；repo_key 追加在末尾用于跨仓定位）。
COLUMNS = ("issue", "pr", "base", "head", "age", "blocking_codes",
           "parent_pr", "needs_action_by")

_OPEN_TAIL_STATES = ("opened", "updated")


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


def age_threshold_hours() -> float:
    return _env_float("GRAPE_PR_FAMILY_AGE_HOURS", DEFAULT_AGE_HOURS)


def promotion_age_threshold_hours() -> float:
    return _env_float("GRAPE_PR_PROMOTION_AGE_HOURS", DEFAULT_PROMOTION_AGE_HOURS)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _dt(raw: Any) -> Optional[datetime]:
    try:
        s = str(raw or "").strip().replace("Z", "+00:00")
        if not s:
            return None
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _pr_object(payload: Dict[str, Any]) -> Dict[str, Any]:
    """PR 对象：优先嵌套（pull_request/merge_request/object_attributes），顶层即 PR 时回落自身。"""
    for key in ("pull_request", "merge_request", "object_attributes"):
        obj = payload.get(key)
        if isinstance(obj, dict) and any(obj.get(f) for f in ("number", "iid", "id")):
            return obj
    return payload


def _pr_number(payload: Dict[str, Any]) -> str:
    direct = str(payload.get("pr_number") or payload.get("number") or "").strip().lstrip("#")
    if direct:
        return direct
    for key in ("pull_request", "merge_request", "object_attributes"):
        obj = payload.get(key)
        if isinstance(obj, dict):
            _v = str(obj.get("number") or obj.get("iid") or "").strip().lstrip("#")
            if _v:
                return _v
    return ""


def _ref(payload: Dict[str, Any], obj: Dict[str, Any], which: str) -> str:
    for src in (payload, obj):
        v = src.get(which)
        if isinstance(v, dict) and v.get("ref"):
            return str(v["ref"])
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _field(payload: Dict[str, Any], obj: Dict[str, Any], name: str, default=None):
    if name in payload:
        return payload[name]
    return obj.get(name, default)


def _mergeable_state(payload: Dict[str, Any], obj: Dict[str, Any]) -> Dict[str, Any]:
    for src in (payload, obj):
        st = src.get("mergeable_state")
        if isinstance(st, dict):
            return st
    return {}


def _normalize_issue(value: Any) -> str:
    """issue 引用归一为纯数字（#3451 / 3451 / issue-3451 → 3451）。"""
    s = str(value or "").strip()
    if not s:
        return ""
    if "#" in s:
        s = s.rsplit("#", 1)[-1]
    digits = ""
    for ch in s:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    return digits


def _action_by(codes: List[str]) -> str:
    if BLOCK_CONFLICT in codes:
        return "author"
    if codes:
        return "maintainer"
    return ""


def _blocking_codes(mergeable, approval_passed, reviewers,
                     age_hours: Optional[float], threshold_hours: float) -> List[str]:
    codes: List[str] = []
    if isinstance(reviewers, list) and not reviewers:
        codes.append(BLOCK_REVIEWERS)
    if approval_passed is False:
        codes.append(BLOCK_APPROVAL)
    if mergeable is False:
        codes.append(BLOCK_CONFLICT)
    if age_hours is not None and age_hours > threshold_hours:
        codes.append(BLOCK_AGE)
    return codes


def _scan_open_prs(repo_keys: List[str], now: datetime,
                   threshold_hours: float) -> List[Dict[str, Any]]:
    """在途 PR 内部行（含归并所需的全部内部字段；终态 PR 不进表）。

    取数异常直接上抛：调用方据此返回 500，不能把「扫描坏了」降级成健康空表。
    底层 ``pr_lifecycle_rows_any`` 默认按 seq 倒序 limit=20000 有界取数；
    如后续需要更大历史窗口，应在底层 public 原语增加游标而不是在这里全量拉取。
    """
    from src.domains.runtime.public import pr_lifecycle_rows_any
    raw = pr_lifecycle_rows_any(repo_keys)

    parsed: List[tuple] = []
    for repo_key, event_type, created_at, payload_raw, issue_id in raw:
        try:
            payload = payload_raw
            if isinstance(payload_raw, str):
                payload = json.loads(payload_raw or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        pr = _pr_number(payload)
        if not pr:
            continue
        state = str(event_type or "").rsplit("_", 1)[-1].strip().lower()
        parsed.append((str(repo_key or "").strip(), pr, state,
                       str(created_at or ""), payload, str(issue_id or "").strip()))
    # 折叠确定性：同 (repo, pr) 的事件按 (created_at, state) 定序后取末条为末态。
    parsed.sort(key=lambda r: (r[0], r[1], r[3], r[2]))

    per: Dict[tuple, Dict[str, Any]] = {}
    for repo_key, pr, state, created, payload, issue_id in parsed:
        e = per.setdefault((repo_key, pr), {"repo_key": repo_key, "pr": int(pr), "events": []})
        e["events"].append((state, _dt(created), payload, issue_id, created))

    rows: List[Dict[str, Any]] = []
    for (repo_key, pr), e in sorted(per.items()):
        events = e["events"]
        state, latest_ts, payload, issue_id, _created = events[-1]
        if state not in _OPEN_TAIL_STATES:
            continue                     # merged/closed → 终态
        obj = _pr_object(payload)
        ts_list = [t for (_, t, _, _, _) in events if t is not None]
        first_ts = min(ts_list) if ts_list else latest_ts
        age_hours = (round((now - first_ts).total_seconds() / 3600.0, 2)
                     if first_ts is not None else None)
        issue_digits = _normalize_issue(issue_id)
        if not issue_digits:
            for (_, _, _, iid, _) in events:
                issue_digits = _normalize_issue(iid)
                if issue_digits:
                    break
        mergeable = _field(payload, obj, "mergeable")
        reviewers = _field(payload, obj, "approval_reviewers")
        approval_passed = _mergeable_state(payload, obj).get(
            "approval_reviewers_required_passed")
        codes = _blocking_codes(mergeable, approval_passed, reviewers,
                                age_hours, threshold_hours)
        rows.append({
            "repo_key": repo_key,
            "issue": f"#{issue_digits}" if issue_digits else "",
            "pr": e["pr"],
            "base": _ref(payload, obj, "base"),
            "head": _ref(payload, obj, "head"),
            "age": age_hours,
            "blocking_codes": codes,
            "needs_action_by": _action_by(codes),
            "parent_pr": 0,
            "is_parent": False,
        })
    return rows


def _attach_parents(rows: List[Dict[str, Any]]) -> None:
    """父 PR 归并：子 PR 的 base = 某在途 PR 的 head → 后者是父（出口/晋升）PR。

    关系完全由 base-head 推导，不依赖分支命名；未命中（base 分支没有在途出口 PR）
    的 PR 保持 parent_pr=0，告警回退逐 PR。
    """
    head_owner: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        if not r["head"]:
            continue
        k = (r["repo_key"], r["head"])
        cur = head_owner.get(k)
        if cur is None or r["pr"] < cur["pr"]:
            head_owner[k] = r
    for r in rows:
        base = r["base"]
        if not base:
            continue
        parent = head_owner.get((r["repo_key"], base))
        if parent is None or parent is r:
            continue
        r["parent_pr"] = parent["pr"]
        parent["is_parent"] = True


def _is_promotion(r: Dict[str, Any]) -> bool:
    """晋升 PR：dev-* 同步分支合入 dev。

    base 是判据：只凭「head 被其它在途 PR 当作 base」会把普通特性栈的栈顶也标成晋升；
    补上 base=dev 后，无子 PR 的 dev-*→dev 同步 PR 仍能单列。
    """
    if str(r.get("base") or "").strip() != PROMOTION_BASE:
        return False
    return bool(r.get("is_parent")) or str(r.get("head") or "").startswith(PROMOTION_HEAD_PREFIX)


def _display_row(r: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: r.get(k) for k in COLUMNS}
    out["parent_pr"] = r.get("parent_pr") or ""
    out["repo_key"] = r.get("repo_key")
    return out


def patrol(user: Dict[str, Any], repo: str = "",
           age_hours: Optional[float] = None,
           promotion_age_hours: Optional[float] = None) -> Dict[str, Any]:
    """错误族 PR 滞留巡检（只读）。返回 rows / promotions / alerts / columns。

    rows：全部在途 PR（含父与子）；promotions：dev-* → dev 的晋升 PR 单列；
    alerts：仅父 PR 一条升级告警 + 无父关系在途 PR 的逐 PR 告警。
    """
    from src.domains.insight.observability.alerts import pr_family_alert_rows
    from src.domains.insight.observability.overview import _scope_keys
    repo_keys = _scope_keys(user, repo)
    now = _now()
    thr = float(age_hours) if age_hours is not None else age_threshold_hours()
    pthr = (float(promotion_age_hours) if promotion_age_hours is not None
            else promotion_age_threshold_hours())
    rows = _scan_open_prs(repo_keys, now, thr)
    _attach_parents(rows)
    for r in rows:
        r["is_promotion"] = _is_promotion(r)
    rows.sort(key=lambda r: (not r["is_parent"], -(r["age"] or 0.0), r["pr"], r["repo_key"]))
    alerts = pr_family_alert_rows(rows, age_threshold_hours=thr,
                                  promotion_threshold_hours=pthr)
    promotions = [_display_row(r) for r in rows if r.get("is_promotion")]
    return {
        "rows": [_display_row(r) for r in rows],
        "promotions": promotions,
        "alerts": alerts,
        "columns": list(COLUMNS),
        "age_threshold_hours": thr,
        "promotion_age_threshold_hours": pthr,
        "repo_keys": repo_keys,
        "generated_at": _iso(now),
    }


def recurrence_check(user: Dict[str, Any], repo: str = "", issue: str = "") -> Dict[str, Any]:
    """建单前复发判定（只读）：同族存量单名下在途 PR 未合入 → 回填存量单，不新建。

    复用巡检的在途 PR 查询；命中返回存量单号 + 在途 PR 号，``create_new=false``。
    """
    from src.domains.insight.observability.overview import _scope_keys
    want = _normalize_issue(issue)
    if not want:
        return {"repo": repo or "", "issue": "", "existing_issue": "",
                "in_flight_prs": [], "create_new": True,
                "note": "未指定存量单号，无法判定复发，按新建处理"}
    repo_keys = _scope_keys(user, repo)
    rows = _scan_open_prs(repo_keys, _now(), age_threshold_hours())
    in_flight = sorted(r["pr"] for r in rows
                       if _normalize_issue(r["issue"]) == want)
    if in_flight:
        return {"repo": repo or "", "issue": f"#{want}", "existing_issue": f"#{want}",
                "in_flight_prs": in_flight, "create_new": False,
                "note": "存量单在途 PR 未合入，回填存量单，不新建"}
    return {"repo": repo or "", "issue": f"#{want}", "existing_issue": "",
            "in_flight_prs": [], "create_new": True,
            "note": "存量单名下无在途 PR，可新建"}
