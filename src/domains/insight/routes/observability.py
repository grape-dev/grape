"""可观测性（Observability）API —— 面向用户的观测接口。

设计：docs/weekly-07/observability-redesign-design.md（§5.3 可见性边界）
       docs/weekly-07/observability-overview-page-design.md

边界铁律（对所有 /api/obs/* 生效）：
1. **可见范围后端强制**：先解析调用者可见的仓库/设备范围，再拼查询条件；
   越权对象一律 404（不是 403 —— 避免探测存在性）。
2. **不提供平台基础设施接口**：DB 连接池、慢查询、主机拓扑、全租户数据一律不给，
   归 admin 健康中心（L2）。L1 只看用户自己的资产。
"""

import os

from fastapi import APIRouter, Depends, HTTPException, Query

from pydantic import BaseModel

from src.api.deps import require_org_member

# 认证依赖走 owner 域 public（原 import runtime.routes.runtime 内部函数）
from src.domains.runtime import public as _rt_auth
_require_credential = _rt_auth.require_credential

from src.kernel.config import log

from src.domains.insight.observability.overview import DEFAULT_RANGE, RANGE_SPECS, RepoNotVisible, build_overview

router = APIRouter(prefix="/api/obs", tags=["observability"])


def _obs_mock_enabled() -> bool:
    """临时演示 mock：GRAPE_MOCK=1 时返回模拟数据，供前端展示回归，不落库。"""
    return os.environ.get("GRAPE_MOCK") == "1"


def _mock_overview(range_str: str) -> dict:
    from datetime import datetime, timedelta, timezone
    import random

    now = datetime.now(timezone.utc)
    hours = 7 * 24 if range_str == "7d" else 24
    buckets = [(now - timedelta(hours=hours - 1 - i)).isoformat() for i in range(hours)]
    completed = [random.randint(30, 80) for _ in range(hours)]
    failed = [random.randint(0, 8) for _ in range(hours)]
    cancelled = [random.randint(0, 3) for _ in range(hours)]
    rate = [
        round(c * 100.0 / (c + f + k), 1) if (c + f + k) else 100.0
        for c, f, k in zip(completed, failed, cancelled)
    ]
    return {
        "range": range_str,
        "bucket_seconds": 3600,
        "generated_at": now.isoformat(),
        "scope": {"repo": "", "repos": 1, "restricted": True},
        "kpis": {
            "queue_depth": 7,
            "success_rate": 96.8,
            "p95_duration_s": 18.4,
            "engines_online": 3,
            "engines_total": 5,
            "tokens": 1234567,
        },
        "charts": {
            "task_outcome": {
                "buckets": buckets,
                "completed": completed,
                "failed": failed,
                "cancelled": cancelled,
                "rate": rate,
            },
            "token_trend": {
                "buckets": buckets,
                "input": [random.randint(20000, 80000) for _ in range(hours)],
                "output": [random.randint(10000, 50000) for _ in range(hours)],
                "cache": [random.randint(0, 15000) for _ in range(hours)],
            },
            "model_share": [
                {"model": "gpt-4o", "tokens": 520000, "share": 42.1},
                {"model": "claude-sonnet", "tokens": 360000, "share": 29.2},
                {"model": "deepseek-v3", "tokens": 210000, "share": 17.0},
                {"model": "qwen-max", "tokens": 145000, "share": 11.7},
            ],
        },
    }


def _mock_slos(repo: str) -> dict:
    return {
        "slos": [
            {"slo_id": 1, "name": "task_success_rate", "sli_type": "task_success_rate",
             "target": 0.99, "window_days": 30, "value": 0.946, "budget_total": 100.0,
             "budget_consumed": 100.0, "budget_remaining_pct": 0.0, "state": "breached",
             "reason": "mock"},
            {"slo_id": 2, "name": "task_queue_wait_p95", "sli_type": "task_queue_wait_p95",
             "target": 0.95, "window_days": 30, "value": 1.0, "budget_total": 100.0,
             "budget_consumed": 0.0, "budget_remaining_pct": 100.0, "state": "ok",
             "reason": "mock"},
            {"slo_id": 3, "name": "engine_availability", "sli_type": "engine_availability",
             "target": 0.99, "window_days": 30, "value": 0.982, "budget_total": 100.0,
             "budget_consumed": 55.0, "budget_remaining_pct": 45.0, "state": "warning",
             "reason": "mock"},
        ],
        "global": False,
        "repo": str(repo or ""),
    }


def _mock_now_iso(offset_min: int = 0) -> str:
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) - timedelta(minutes=offset_min)).isoformat()


def _mock_events(repo: str) -> dict:
    """临时演示 mock：统一事件视图（GRAPE_MOCK=1）。"""
    def _ev(key, source, kind, state, started_min, duration, ongoing, extra=None):
        base = {
            "key": key, "source": source, "kind": kind, "level": "warning",
            "scope": "user", "repo_key": repo or "gitcode:grape-local-demo/developer-portal",
            "dim_key": "", "issue_id": "", "task_id": "", "trace_id": "",
            "started_at": _mock_now_iso(started_min),
            "last_seen_at": _mock_now_iso(started_min - max(0, duration // 60)),
            "duration_sec": duration, "ongoing": ongoing,
            "state": state, "value": None, "threshold": None, "metric": "",
            "silenced": False, "escalated": False, "next_step": "timeline",
        }
        if extra:
            base.update(extra)
        return base
    events = [
        _ev("task:t1:stuck", "task", "task_stuck", "stuck", 42, 2520, True,
            {"task_id": "t_8f3a", "issue_id": "#1024", "outcome": "stuck",
             "next_step": "timeline"}),
        _ev("task:t2:failed", "task", "task_failed", "failed", 130, 0, False,
            {"task_id": "t_2c11", "issue_id": "#1021", "outcome": "failed",
             "next_step": "timeline"}),
        _ev("alert:1", "monitor", "task_success_rate", "firing", 18, 1080, True,
            {"metric": "task_success_rate", "value": 0.941, "threshold": 0.99,
             "dim_key": "runtime:11", "next_step": "logs"}),
        _ev("gap:1", "gap", "data_gap", "firing", 90, 5400, True,
            {"metric": "heartbeat", "next_step": "logs"}),
        _ev("mutation:1", "mutation", "alert_rule_updated", "done", 300, 0, False,
            {"next_step": ""}),
        _ev("change:1", "change", "change", "done", 480, 0, False,
            {"title": "合并 PR #2077：修复计费服务告警阈值",
             "issue_id": "#2077", "next_step": "issue"}),
    ]
    return {"events": events, "next_cursor": None, "truncated_sources": [],
            "by_source": {"task": 2, "monitor": 1, "gap": 1, "mutation": 1, "change": 1},
            "q": "", "state": ""}


def _mock_logs(level: str, source: str, repo: str, task_id: str, q: str, limit: int) -> dict:
    """临时演示 mock：错误日志（GRAPE_MOCK=1）。"""
    samples = [
        ("ERROR", "master", "billing-service 支付回调签名校验失败，已重试 3 次",
         "gitcode:grape-local-demo/developer-portal", "t_8f3a", "billing"),
        ("WARNING", "worker-linux-02", "engine heartbeat 延迟 12s，超过告警阈值",
         "gitcode:grape-local-demo/developer-portal", "", "runtime"),
        ("ERROR", "worker-mac-01", "coding agent 执行超时：download_deps 步骤卡住",
         "gitcode:grape-local-demo/developer-portal", "t_2c11", "coding"),
        ("WARNING", "master", "Kafka 消费组 rebalance，短暂中断 3s",
         "gitcode:grape-local-demo/developer-portal", "", "mq"),
        ("ERROR", "worker-win-03", "磁盘空间不足：/tmp 使用率 96%",
         "", "", "worker"),
        ("WARNING", "master", "token 用量接近月度配额 90%",
         "gitcode:grape-local-demo/developer-portal", "", "billing"),
    ]
    items = []
    for i, (lvl, src, msg, rk, tid, comp) in enumerate(samples):
        if level and lvl != level:
            continue
        if source and src != source:
            continue
        if task_id and tid != task_id:
            continue
        if q and q.lower() not in msg.lower() and q.lower() not in comp.lower():
            continue
        items.append({"ts": _mock_now_iso(i * 12), "source": src, "level": lvl,
                      "component": comp, "repo_key": rk, "task_id": tid, "msg": msg})
    return {"items": items, "total": len(items), "limit": limit, "offset": 0}


def _mock_log_sources() -> dict:
    return {"sources": ["master", "worker-linux-02", "worker-mac-01", "worker-win-03"],
            "levels": {"ERROR": 3, "WARNING": 3}}


def _mock_plugin_summary(range_hours: int) -> dict:
    """临时演示 mock：插件调用聚合（GRAPE_MOCK=1）。"""
    def _series(base_calls, base_failed):
        return [{"bucket": _mock_now_iso((23 - i) * 60), "calls": base_calls + (i % 5) * 3,
                 "failed": base_failed + (i % 3)}
                for i in range(24)]
    plugins = [
        {"plugin": "code-review", "calls": 486, "failed": 23, "failure_rate": 0.0473,
         "avg_duration_ms": 1820, "last_called_at": _mock_now_iso(6),
         "series": _series(18, 1)},
        {"plugin": "issue-triage", "calls": 322, "failed": 11, "failure_rate": 0.0342,
         "avg_duration_ms": 940, "last_called_at": _mock_now_iso(11),
         "series": _series(12, 0)},
        {"plugin": "deploy", "calls": 158, "failed": 9, "failure_rate": 0.0570,
         "avg_duration_ms": 4210, "last_called_at": _mock_now_iso(28),
         "series": _series(6, 0)},
        {"plugin": "test-runner", "calls": 274, "failed": 31, "failure_rate": 0.1131,
         "avg_duration_ms": 1280, "last_called_at": _mock_now_iso(4),
         "series": _series(10, 1)},
    ]
    return {"range_hours": range_hours, "plugins": plugins,
            "total_calls": sum(p["calls"] for p in plugins),
            "total_failed": sum(p["failed"] for p in plugins)}


def _mock_plugin_calls(plugin: str, outcome: str, q: str, limit: int, offset: int) -> dict:
    """临时演示 mock：插件调用明细（GRAPE_MOCK=1）。"""
    _plugins = ["code-review", "issue-triage", "deploy", "test-runner"]
    _outcomes = ["success", "success", "success", "failed", "timeout"]
    items = []
    for i in range(34):
        pl = _plugins[i % len(_plugins)]
        oc = _outcomes[i % len(_outcomes)]
        if plugin and pl != plugin:
            continue
        if outcome and oc != outcome:
            continue
        items.append({
            "id": 5000 + i, "ts": _mock_now_iso(i * 18), "plugin": pl,
            "command": f"{pl}:run", "adapter": "gitcode",
            "duration_ms": (800 + (i % 9) * 430), "exit_code": 0 if oc == "success" else 1,
            "outcome": oc, "runtime_id": 11 + (i % 4), "task_id": f"t_{1000 + i:04x}",
            "repo_key": "gitcode:grape-local-demo/developer-portal",
            "error_json": "" if oc == "success" else "{\"code\": \"E_TIMEOUT\", \"message\": \"execution exceeded deadline\"}",
        })
    if q:
        items = [it for it in items if q.lower() in it["command"].lower() or q.lower() in it["plugin"].lower()]
    total = len(items)
    paged = items[offset:offset + limit]
    return {"total": total, "items": paged,
            "facets": {"plugins": _plugins, "adapters": ["gitcode"],
                       "outcomes": {"success": 24, "failed": 6, "timeout": 4}},
            "limit": limit, "offset": offset, "scoped_repos": 1}


def _mock_plugin_coverage(repo: str, include_disabled: bool) -> dict:
    """临时演示 mock：插件安装覆盖矩阵（GRAPE_MOCK=1）。"""
    engines = [
        {"runtime_id": 11, "engine_name": "coding-mac-01", "status": "online",
         "healthy": True, "last_seen_at": _mock_now_iso(0)},
        {"runtime_id": 12, "engine_name": "qa-linux-02", "status": "online",
         "healthy": True, "last_seen_at": _mock_now_iso(0)},
        {"runtime_id": 13, "engine_name": "sre-win-03", "status": "offline",
         "healthy": False, "last_seen_at": _mock_now_iso(60)},
    ]
    rows = [
        {"plugin": "code-review", "display_name": "代码审查", "version": "1.4.0",
         "status": "installed",
         "cells": {"11": {"presence": "present", "version": "1.4.0", "source": "runtime_self_report"},
                   "12": {"presence": "present", "version": "1.4.0", "source": "runtime_self_report"},
                   "13": {"presence": "missing", "version": "", "source": "runtime_self_report"}}},
        {"plugin": "issue-triage", "display_name": "Issue 分诊", "version": "0.9.2",
         "status": "installed",
         "cells": {"11": {"presence": "present", "version": "0.9.2", "source": "runtime_self_report"},
                   "12": {"presence": "present", "version": "0.9.2", "source": "runtime_self_report"},
                   "13": {"presence": "missing", "version": "", "source": "runtime_self_report"}}},
        {"plugin": "deploy", "display_name": "部署", "version": "2.1.0",
         "status": "installed",
         "cells": {"11": {"presence": "present", "version": "2.1.0", "source": "runtime_self_report"},
                   "12": {"presence": "missing", "version": "", "source": "runtime_self_report"},
                   "13": {"presence": "missing", "version": "", "source": "runtime_self_report"}}},
        {"plugin": "test-runner", "display_name": "测试执行", "version": "1.0.5",
         "status": "installed",
         "cells": {"11": {"presence": "present", "version": "1.0.5", "source": "runtime_self_report"},
                   "12": {"presence": "present", "version": "1.0.5", "source": "runtime_self_report"},
                   "13": {"presence": "missing", "version": "", "source": "runtime_self_report"}}},
    ]
    return {"engines": engines, "rows": rows,
            "include_disabled": bool(include_disabled), "repo": str(repo or "")}


@router.get(
    "/overview",
    operation_id="obs_overview",
    summary="Observability overview aggregates",
    description=(
        "Aggregated overview for the Observability section (KPIs, task outcome trend, "
        "token usage trend, model share). Results are always restricted to the caller's "
        "visible repositories; an out-of-scope ?repo returns 404. "
        "Platform infrastructure metrics (DB pools, host topology) are intentionally excluded."
    ),
)
def obs_overview(
    repo: str = "",
    range: str = DEFAULT_RANGE,
    user: dict = Depends(require_org_member),
):
    """总览聚合。单请求返回全部卡片数据，避免首屏 N 个并发请求（设计文档 §6）。"""
    _range = range if range in RANGE_SPECS else DEFAULT_RANGE
    if _obs_mock_enabled():
        return _mock_overview(_range)
    try:
        return build_overview(user, repo=repo, range_str=_range)
    except RepoNotVisible:
        # 越权 → 404：不区分"不存在"与"无权限"
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/overview failed user={user.get('id')} repo={repo!r} range={_range}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "overview failed"})

@router.get(
    "/queue-triage",
    operation_id="obs_queue_triage",
    summary="Queue triage: waiting tasks timeline + idle runtimes",
    description=(
        "Issue #4471: makes the 'dispatched-but-unclaimed' segment observable. Returns "
        "waiting tasks (queued/dispatched, not yet started) with their four-point timeline "
        "(enqueued / queue baseline / session created / task started) and derived "
        "queue_wait_seconds, plus online-but-idle runtimes and the 'waiting while idle' "
        "correlation. Results are restricted to repositories visible to the caller; an "
        "out-of-scope ?repo returns 404."
    ),
)
def obs_queue_triage(
    repo: str = "",
    wait_threshold_seconds: int | None = None,
    no_session_timeout_seconds: int | None = None,
    idle_threshold_seconds: int | None = None,
    limit: int | None = None,
    user: dict = Depends(require_org_member),
):
    """排队体检：等待任务时间线 + 空闲引擎（runtime 空闲但任务排队）。

    可见性口径与 /overview 同源（``overview._scope_keys``）：越权仓库 404，
    可见范围为空直接返回空结果，不降级为全量。
    """
    from src.domains.insight.observability.overview import (
        RepoNotVisible, _scope_keys, is_personal_scope,
    )
    from src.domains.runtime import public as _rt_public
    # Issue #4471 复审 F5：未显式传阈值时取 sweeper 同源 env（显式 query 仍可覆盖），
    # 避免面板默认 breached 写死 900/600 与已调低的 sweeper/告警口径分叉。
    if wait_threshold_seconds is None or no_session_timeout_seconds is None:
        _tw, _tn = _rt_public.waiting_claim_thresholds()
        if wait_threshold_seconds is None:
            wait_threshold_seconds = _tw
        if no_session_timeout_seconds is None:
            no_session_timeout_seconds = _tn
    # Issue #4471 复审 F1：idle 阈值同样取同源 env（显式 query 仍可覆盖）。
    if idle_threshold_seconds is None:
        idle_threshold_seconds = _rt_public.idle_engine_threshold()
    try:
        keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    if not keys:
        return {
            "generated_at": "", "wait_threshold_seconds": int(wait_threshold_seconds),
            "no_session_timeout_seconds": int(no_session_timeout_seconds),
            "idle_threshold_seconds": int(idle_threshold_seconds),
            "repo_keys_truncated": False,
            "repo_keys_total": 0,
            "summary": {"waiting_total": 0, "breached_total": 0, "idle_runtimes": 0,
                        "waiting_while_idle": 0},
            "waiting": [], "idle_runtimes": [], "waiting_while_idle": [],
        }
    _org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(_org_id)
    # 复审 F1/B2: 可见仓库截断上界具名常量(waiting_claim.REPO_KEYS_CAP,
    # <undecided: 可见仓库数量分布 p95 实测定值>), 截断对调用方显式可见——
    # 回显 repo_keys_truncated 与 repo_keys_total, 静默漏仓正是 #4471 要治的形态。
    from src.domains.runtime.engine.waiting_claim import (
        REPO_KEYS_CAP, TRIAGE_LIMIT_DEFAULT, TRIAGE_LIMIT_MAX)
    _truncated = len(keys) > REPO_KEYS_CAP
    _limit_val = max(1, min(int(limit or TRIAGE_LIMIT_DEFAULT), TRIAGE_LIMIT_MAX))
    try:
        resp = _rt_public.queue_triage(
            repo_keys=keys[:REPO_KEYS_CAP],
            wait_threshold_seconds=int(wait_threshold_seconds),
            no_session_timeout_seconds=int(no_session_timeout_seconds),
            idle_threshold_seconds=int(idle_threshold_seconds),
            limit=_limit_val,
            org_id=_org_id, personal_org=_is_personal,
            uname=str(user.get("username") or ""),
        )
        resp["repo_keys_truncated"] = _truncated
        resp["repo_keys_total"] = len(keys)
        return resp
    except Exception as e:
        log.warning(f"obs/queue-triage failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "queue triage failed"})


@router.get(
    "/alerts",
    operation_id="obs_alerts",
    summary="Observability alerts (banner + panel)",
    description=(
        "Alert banner and panel data for the Observability overview: firing summary plus "
        "recent events and the rule list. User-facing results only ever contain "
        "level='user' events on repositories visible to the caller; platform-level rules "
        "(DB pool, aborted connects, all-runtimes-offline, HTTP 5xx) are never returned here."
    ),
)
def obs_alerts(
    status: str = "",
    limit: int = 50,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    """告警横幅 + 面板数据（一次拿全，面板内切换子视图不再请求）。"""
    from src.domains.insight.observability import alerts as alerts_mod
    try:
        _limit = max(1, min(int(limit or 50), 200))
        # 口径：`events` 按请求参数分页/筛选；`summary` 是**独立的 firing 计数**（固定 status='firing'，
        # 不受 `?status=` / `?limit=` 影响），两者共用同一份可见范围（`alerts._event_scope`）。
        # 否则 `?status=resolved` 会把横幅打成"当前无告警"，`?limit=10` 会把 12 条告警报成 10 条。
        return {
            "summary": alerts_mod.firing_summary(user, repo=repo),
            "events": alerts_mod.list_events(user, status=status, limit=_limit, repo=repo),
            "rules": alerts_mod.list_rules(level="user"),
        }
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/alerts failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "alerts failed"})

@router.post(
    "/alerts/{event_id}/silence",
    operation_id="obs_alert_silence",
    summary="Silence an alert event",
    description=("Silence an alert event for N minutes (notifications suppressed, the event "
                 "is still recorded). Only events on the caller's visible repositories can be "
                 "silenced; anything else returns 404."),
)
def obs_alert_silence(
    event_id: int,
    minutes: int = 60,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ok = alerts_mod.silence_event(event_id, minutes, user)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "event not found"})
    return {"ok": True, "event_id": event_id, "minutes": max(1, int(minutes))}

@router.post(
    "/alerts/rules/{rule_id}/toggle",
    operation_id="obs_alert_rule_toggle",
    summary="Enable/disable an alert rule",
    description="Enable or disable a user-facing alert rule.",
)
def obs_alert_rule_toggle(
    rule_id: int,
    enabled: bool = True,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    # 只允许操作 level='user' 的规则（平台级规则属 L2）
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    if not alerts_mod.set_rule_enabled(rule_id, bool(enabled)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "toggle failed"})
    return {"ok": True, "rule_id": rule_id, "enabled": bool(enabled)}

@router.post(
    "/alerts/rules/{rule_id}/threshold",
    operation_id="obs_alert_rule_threshold",
    summary="Update an alert rule threshold",
    description="Update the threshold of a user-facing alert rule.",
)
def obs_alert_rule_threshold(
    rule_id: int,
    threshold: float,
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    if not alerts_mod.set_rule_threshold(rule_id, float(threshold)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "update failed"})
    return {"ok": True, "rule_id": rule_id, "threshold": float(threshold)}

@router.post(
    "/alerts/rules/{rule_id}/notify",
    operation_id="obs_alert_rule_notify",
    summary="Set alert rule notification channels",
    description=("Set the notification channels of a user-facing alert rule. "
                 "Comma-separated: 'feishu' (private message via the recipient's own chat bot), "
                 "'webhook' (OBS_ALERT_WEBHOOK_URL). Empty = record only, never push."),
)
def obs_alert_rule_notify(
    rule_id: int,
    channels: str = "",
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import alerts as alerts_mod
    ids = {int(r["id"]) for r in alerts_mod.list_rules(level="user")}
    if int(rule_id) not in ids:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "rule not found"})
    _allowed = {"feishu", "webhook"}
    _chans = [c.strip() for c in (channels or "").split(",") if c.strip()]
    bad = [c for c in _chans if c not in _allowed]
    if bad:
        raise HTTPException(status_code=400, detail={"code": 400,
                                                    "message": f"unsupported channel: {','.join(bad)}"})
    if not alerts_mod.set_rule_notify(rule_id, ",".join(_chans)):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "update failed"})
    return {"ok": True, "rule_id": rule_id, "channels": ",".join(_chans)}

@router.post(
    "/alerts/test-notify",
    operation_id="obs_alert_test_notify",
    summary="Send a test alert to myself",
    description=("Send a test alert message to the caller's own IM identity (via their own chat bot) "
                 "so the notification channel can be verified end to end. Returns reason=no_open_id / "
                 "no_bot / send_failed when it cannot be delivered."),
)
async def obs_alert_test_notify(user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import alerts as alerts_mod
    try:
        return await alerts_mod.send_test_notification(user)
    except Exception as e:
        log.warning(f"obs/alerts/test-notify failed user={user.get('id')}: {e}")
        return {"ok": False, "reason": "exception", "message": str(e)}

class LogRecordBody(BaseModel):
    ts: str = ""
    level: str = ""
    msg: str = ""
    component: str = ""
    task_id: str = ""
    repo_key: str = ""
    trace_id: str = ""
    runtime_id: int = 0

class LogIngestBody(BaseModel):
    records: list[LogRecordBody] = []
    runtime_id: int = 0

@router.post(
    "/logs/ingest",
    operation_id="obs_logs_ingest",
    summary="Ingest worker logs (WARNING/ERROR)",
    description=(
        "Batch ingest of WARNING/ERROR log lines from a worker (authenticated with the worker's "
        "rta_ credential). INFO is intentionally dropped — it stays in the local file logs. "
        "Secrets are redacted before storage; task/repo context is extracted from the message "
        "so the lines become visible under the owning repository."
    ),
)
def obs_logs_ingest(body: LogIngestBody, credential_id: int = Depends(_require_credential)):
    from src.domains.insight.observability import logs as logs_mod

    src = f"worker-{credential_id}"
    try:
        # 凭据显示名归 runtime：原实现「legacy lib 优先 + 本域兜底 SQL」两条路径，
        # 三库拆分后 insight 进程库没有 runtime_credentials → 兜底 225 行必 1146。
        # 改走 owner 任意拓扑原语（自有 DSN 打 runtime / 单库回落进程库，同一份语句）。
        from src.domains.runtime import public as runtime_public
        row = runtime_public.dashboard_credential_name_device(credential_id)
        if row:
            src = row[1] or row[0] or src
    except Exception as e:
        # 取不到显示名只降级成 worker-<id>，不阻断日志摄取；但要可观测。
        log.debug(f"obs/logs/ingest credential name lookup failed cred={credential_id}: {e}")

    recs = []
    for r in body.records:
        d = r.model_dump() if hasattr(r, "model_dump") else r.dict()
        if not d.get("runtime_id"):
            d["runtime_id"] = int(body.runtime_id or 0)
        d["source"] = src
        recs.append(d)
    n = logs_mod.ingest(recs, default_source=src)
    return {"ok": True, "ingested": n, "received": len(recs), "source": src}

@router.get(
    "/logs",
    operation_id="obs_logs",
    summary="Search observability logs",
    description=(
        "Search WARNING/ERROR logs stored on the master (cross-machine). Results are restricted "
        "to repositories visible to the caller; rows without repository context (process/platform "
        "logs) are never returned here. Filters: level, source, repo, task_id, trace_id, keyword, "
        "time range; newest first."
    ),
)
def obs_logs(
    level: str = "",
    source: str = "",
    repo: str = "",
    task_id: str = "",
    trace_id: str = "",
    q: str = "",
    since: str = "",
    until: str = "",
    limit: int = 100,
    offset: int = 0,
    user: dict = Depends(require_org_member),
):
    if _obs_mock_enabled():
        return _mock_logs(level, source, repo, task_id, q, limit)
    from src.domains.insight.observability import logs as logs_mod
    try:
        return logs_mod.query(user, level=level, source=source, repo=repo, task_id=task_id,
                              trace_id=trace_id, q=q, since=since, until=until,
                              limit=limit, offset=offset)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/logs failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "logs failed"})

@router.get(
    "/logs/sources",
    operation_id="obs_logs_sources",
    summary="Log sources available in the caller's scope",
    description="Distinct log sources (master / worker names) present in the caller's visible scope.",
)
def obs_logs_sources(user: dict = Depends(require_org_member)):
    if _obs_mock_enabled():
        return _mock_log_sources()
    from src.domains.insight.observability import logs as logs_mod
    try:
        res = logs_mod.query(user, limit=1)
        return {"sources": (res.get("facets") or {}).get("sources", []),
                "levels": (res.get("facets") or {}).get("levels", {})}
    except Exception as e:
        log.warning(f"obs/logs/sources failed: {e}")
        return {"sources": [], "levels": {}}

@router.get(
    "/trace/{trace}",
    operation_id="obs_trace",
    summary="Task trace timeline",
    description=(
        "Rebuild a task's execution timeline (no OTel): enqueue → dispatch → engine steps "
        "(task_messages) → terminal, plus token usage, events and matching log lines. "
        "Accepts either a task-level trace id or a pipeline-level one (all tasks of the same "
        "issue share a pipeline trace). Restricted to the caller's visible repositories; "
        "an unknown or out-of-scope trace returns 404."
    ),
)
def obs_trace(trace: str, with_steps: bool = True, user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import trace as trace_mod
    try:
        data = trace_mod.timeline(user, trace, with_steps=with_steps)
    except Exception as e:
        log.warning(f"obs/trace failed user={user.get('id')} trace={trace!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "trace failed"})
    if not data.get("tasks"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "trace not found"})
    return data

@router.get(
    "/trace",
    operation_id="obs_trace_by_issue",
    summary="Pipeline timeline by issue",
    description=(
        "Timeline of the whole development flow of one issue (all tasks sharing the pipeline "
        "trace id). Same visibility rules as /trace/{trace}."
    ),
)
def obs_trace_by_issue(
    repo: str = Query(...),
    issue_id: str = Query(...),
    user: dict = Depends(require_org_member),
):
    from src.domains.insight.observability import trace as trace_mod
    try:
        data = trace_mod.pipeline_by_issue(user, repo, issue_id)
    except Exception as e:
        log.warning(f"obs/trace by issue failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "trace failed"})
    if not data.get("tasks"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "trace not found"})
    return data

@router.post(
    "/trace/stamp",
    operation_id="obs_trace_stamp",
    summary="Backfill trace ids for legacy tasks",
    description="Backfill trace_id / pipeline_trace_id for tasks created before tracing existed.",
)
def obs_trace_stamp(user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import trace as trace_mod
    n = trace_mod.stamp_missing()
    return {"ok": True, "stamped": n}

@router.get(
    "/runtimes/history",
    operation_id="obs_runtime_history",
    summary="Engine resource history (devices section)",
    description=(
        "Per-engine resource history (CPU / memory / disk / health score) for the Devices "
        "section resource curves. Only engines visible to the caller are returned "
        "(same visibility rule as the device list); an unknown or out-of-scope ?runtime_id "
        "returns 404."
    ),
)
def obs_runtime_history(
    range: str = "6h",
    runtime_id: int = 0,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    """设备资源历史（采样表 obs_runtime_samples）。"""
    from src.domains.insight.observability import rollup
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys

    try:
        repo_keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})

    runtimes = []
    try:
        # 可见性谓词归 runtime 本域（与原 `_cred_visibility` 三口径同源，同一 helper）：
        # insight 侧不再拼 WHERE 片段、不再直查外域表。
        from src.domains.mgmt.public import is_org_personal
        from src.domains.runtime import public as runtime_public

        _org_id = str(user.get("org_id") or "")
        _personal = True
        if _org_id:
            try:
                _personal = bool(is_org_personal(_org_id))
            except Exception as e:
                # 与 `_cred_visibility` 原兜底一致：判定失败按「非个人组织」→ 走 org 过滤。
                log.debug(f"obs/runtimes/history org personal lookup failed org={_org_id}: {e}")
                _personal = False
        rows = runtime_public.runtime_credentials_visible_rows(
            org_id=_org_id, personal_org=_personal,
            uname=user.get("username") or "", repo_keys=repo_keys)
        runtimes = [{"id": int(r[0]), "device_name": r[1] or "", "name": r[2] or ""}
                    for r in rows]
    except Exception as e:
        log.warning(f"obs/runtimes/history list failed: {e}")

    visible_ids = [r["id"] for r in runtimes]
    if runtime_id:
        if int(runtime_id) not in visible_ids:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        visible_ids = [int(runtime_id)]

    try:
        data = rollup.runtime_history(visible_ids, range_str=range)
    except Exception as e:
        log.warning(f"obs/runtimes/history failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "history failed"})

    data["runtimes"] = [r for r in runtimes if r["id"] in set(visible_ids)]
    return data

@router.get(
    "/events",
    operation_id="obs_events",
    summary="Unified event view (multi-source)",
    description=(
        "Unified event stream (design §6.9): alert rules (monitor), data gaps, mutations, "
        "task incidents (stuck/failed) and change events (merged PRs) normalized into one "
        "shape with first-seen time, duration and a suggested next step. Results are always "
        "restricted to the caller's visible repositories and devices; platform-level alerts "
        "and platform audit actions are never returned here (the latter live in the admin API). "
        "The `q` parameter is a server-side keyword filter (alert rule name/dim key, change "
        "title/actor/issue, task fields) — it searches the whole source, not just the loaded page. "
        "Pagination uses an opaque cursor: pass the `next_cursor` of the previous page back as "
        "`before` (null `next_cursor` means the end). `truncated_sources` lists sources whose "
        "fetch window was saturated, i.e. older items may exist beyond the returned cursor."
    ),
)
def obs_events(
    sources: str = "",
    state: str = "",
    repo: str = "",
    limit: int = 100,
    q: str = "",
    before: str = "",
    user: dict = Depends(require_org_member),
):
    """统一事件视图（用户面）：来源/状态/仓库/关键字过滤，含首次发生与已持续时长。

    关键字 `q` 由**服务端检索**（不是前端过滤已加载页）：告警来源下沉到 SQL 的
    `rule_name/dim_key`，变更到 `title/actor/issue_id`，任务来源在服务端对这一来源的
    当前卡住/失败列表过滤。空则不过滤。
    """
    if _obs_mock_enabled():
        return _mock_events(repo)
    from src.domains.insight.observability import events_view
    from src.domains.insight.observability.overview import RepoNotVisible

    _limit = max(1, min(int(limit or 100), 500))
    want = [s.strip() for s in str(sources or "").split(",") if s.strip()]
    try:
        return events_view.unified_events(user, sources=want, state=state, repo=repo,
                                          limit=_limit, allow_audit=False, q=q, before=before)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/events failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "events failed"})

@router.get(
    "/events/failed-result-gap",
    operation_id="obs_events_failed_result_gap",
    summary="Failed events with empty result ratio (cross-repo)",
    description=(
        "Issue #476: cross-repo ratio of failed events whose result is empty or only a "
        "legacy marker (pre-#476 undiagnosable failures). Scope restricted to the caller's "
        "visible repositories. Returns total_failed / empty_result / legacy / with_diag and "
        "ratios plus recent empty-or-legacy samples."
    ),
)
def obs_events_failed_result_gap(
    limit: int = 20,
    user: dict = Depends(require_org_member),
):
    """跨仓 failed 空 result 占比（#476）。融入可观测性统一事件视图 Tab。"""
    from src.domains.insight.observability import failed_gap
    _limit = max(1, min(int(limit or 20), 100))
    try:
        return failed_gap.failed_result_gap(user, limit=_limit)
    except Exception as e:
        log.warning(f"obs/events/failed-result-gap failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "failed-result-gap failed"})

@router.get(
    "/metrics/series",
    operation_id="obs_metrics_series",
    summary="Business metric time series (from the rollup table)",
    description=(
        "Minute/hour time series for business metrics (task outcome, success rate, queue wait, "
        "duration, token usage) read from obs_metric_rollup (design §6.2). Series are aggregated "
        "over the caller's visible repositories; there is no platform-wide ('global') series on "
        "the user-facing side — use the admin API for that."
    ),
)
def obs_metrics_series(
    metric: str = "task_success_rate,task_done,task_failed",
    repo: str = "",
    hours: int = 6,
    resolution: str = "minute",
    user: dict = Depends(require_org_member),
):
    """业务指标序列（用户面）：只覆盖调用者可见仓库；越权仓库 → 404。"""
    from datetime import datetime, timedelta, timezone
    from src.domains.insight.observability import metric_rollup
    from src.domains.insight.observability.overview import RepoNotVisible, _scope_keys

    res = (resolution or "minute").strip().lower()
    if res not in (metric_rollup.RES_MINUTE, metric_rollup.RES_HOUR):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "resolution must be minute|hour"})
    mets = [m.strip() for m in str(metric or "").split(",") if m.strip()]
    bad = [m for m in mets if m not in metric_rollup.ALL_METRICS]
    if not mets or bad:
        raise HTTPException(status_code=400, detail={"code": 400,
                                                     "message": f"unknown metric: {bad or 'empty'}"})
    try:
        repo_keys = _scope_keys(user, repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    span = max(1, min(int(hours or 6), 24 * 40))
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=span)
    dims = [f"repo:{k}" for k in repo_keys]
    data = metric_rollup.series(mets, dims, start, now, res)
    status = metric_rollup.rollup_status(now)
    return {"resolution": res, "hours": span, "dim_keys": dims, "series": data,
            "scanned_repos": len(repo_keys), "global": False,
            "source": "rollup", "available": status["available"],
            "rollup_lag_minutes": status["lag_minutes"]}

@router.get(
    "/slo",
    operation_id="obs_slo_list",
    summary="SLO / error budget (caller's visible repositories)",
    description=(
        "Health conclusions for the caller: per-SLO state (ok/warning/breached/no_data), current "
        "value, target and remaining error budget. Buckets are hourly; the bad-bucket ratio method "
        "gives the budget. Engine-availability SLOs are platform targets and are only exposed on "
        "the admin API. Scope is always the caller's visible repositories (never platform-wide)."
    ),
)
def obs_slo_list(repo: str = "", user: dict = Depends(require_org_member)):
    """SLO 列表（用户面）：范围是可见仓库；`repo` 给了就只看这个仓（越权 → 404）。

    与总览页其它 KPI/趋势图同一口径：页面选了仓库，这里也只看那个仓，避免"别的数字跟着仓变、
    只有 SLO 卡片不变"的错觉。
    """
    if _obs_mock_enabled():
        return _mock_slos(repo)
    from src.domains.insight.observability import slo as slo_mod
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        return {"slos": slo_mod.list_summaries(user=user, global_scope=False, repo=repo),
                "global": False, "repo": str(repo or "")}
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/slo failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "slo failed"})

@router.get(
    "/slo/{slo_id}",
    operation_id="obs_slo_detail",
    summary="One SLO with its burn-down series",
    description="Same scope rules as the list; includes the burn series (ideal vs used budget %).",
)
def obs_slo_detail(slo_id: int, repo: str = "", user: dict = Depends(require_org_member)):
    """单条 SLO（含燃尽序列）；不存在/不可见/越权仓库 → 404。"""
    from src.domains.insight.observability import slo as slo_mod
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        data = slo_mod.detail(int(slo_id), user=user, global_scope=False, repo=repo)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/slo/{slo_id} failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "slo failed"})
    if not data:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "slo not found"})
    return data

def _obs_token_engine_ids(user: dict, repo: str = "") -> list:
    """调用者可见的引擎 id 列表（设备维度可见性），拿不到就返回空（不降级）。"""
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        from src.domains.insight.observability.alerts import visible_runtime_dim_keys
        keys = sorted(visible_repo_keys(user or {}))
        dims = visible_runtime_dim_keys(user or {}, keys)
        return [int(str(d).split(":", 1)[1]) for d in dims if str(d).startswith("runtime:")]
    except Exception as e:
        log.warning(f"obs tokens visible engines failed: {e}")
        return []

def _obs_token_scope(repo: str, user: dict) -> None:
    """越权仓库 → 404（口径同事件视图/指标序列）。"""
    if not repo:
        return
    from src.domains.insight.observability.overview import RepoNotVisible, visible_repo_keys
    from src.kernel.repo_key import to_repo_key
    want = set(repo_key_candidates(to_repo_key(repo)))  # S94/D69：候选集统一（S25 helper）
    if not (want & set(visible_repo_keys(user or {}))):
        raise RepoNotVisible(repo)

@router.get("/tokens/engines", operation_id="obs_tokens_engines",
            summary="Token usage per engine (caller's visible engines/repos)")
def obs_tokens_engines(range: str = "24h", repo: str = "", user: dict = Depends(require_org_member)):
    """每个引擎的 token 消耗（用户面：可见引擎 ∪ 可见仓库）。"""
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.engine_totals(user=user, repo=repo, range_str=range,
                                 engine_ids=_obs_token_engine_ids(user, repo))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/tokens/engines failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/tasks", operation_id="obs_tokens_tasks",
            summary="Token usage per task/run")
def obs_tokens_tasks(range: str = "24h", repo: str = "", limit: int = 100, run_kind: str = "",
                     user: dict = Depends(require_org_member)):
    """每个任务/运行的 token 消耗（按 total 降序）。"""
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.task_totals(user=user, repo=repo, range_str=range, run_kind=run_kind,
                               limit=max(1, min(int(limit or 100), 500)))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/tokens/tasks failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/issues/{issue_id}/stages", operation_id="obs_tokens_issue_stages",
            summary="Token usage per stage event of one issue (e.g. vod -> issue)")
def obs_tokens_issue_stages(issue_id: str, range: str = "30d", repo: str = "",
                            user: dict = Depends(require_org_member)):
    """单个 issue 的阶段事件 token（一个 issue 走 vod→issue 就是两行）。"""
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.issue_stages(issue_id, user=user, repo=repo, range_str=range)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/tokens/issues failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})

@router.get("/tokens/stages", operation_id="obs_tokens_stages",
            summary="Token usage grouped by issue x stage (visible scope)")
def obs_tokens_stages(range: str = "24h", repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import tokens as tok
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _obs_token_scope(repo, user)
        return tok.stage_totals(user=user, repo=repo, range_str=range)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/tokens/stages failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "tokens failed"})


# ---------------------------------------------------------------- 插件调用观测（Issue #5516）

#: summary 窗口与序列桶的钳制上限（Spec 契约：range_hours 1–720；桶数上限远超
#: 粒度自然上限——≤72h 小时桶 72 个、>72h 天桶 30 个，钳制只防异常入参）
_PLUGIN_RANGE_MAX_HOURS = 720
_PLUGIN_BUCKETS_MAX = 240


@router.get(
    "/plugin-calls/summary",
    operation_id="obs_plugin_calls_summary",
    summary="Plugin call aggregates (per-plugin usage / failure rate / trend)",
    description=(
        "Aggregated plugin call stats for the Observability plugins section: per-plugin "
        "calls, failed (outcome failed|timeout), failure rate, avg duration, last call "
        "time and a bucketed trend series (auto granularity: hourly <= 72h, daily above; "
        "?buckets only coarsens). Default buckets=24 so the trend card renders out of the "
        "box; buckets=0 disables the series. Scope is always the caller's visible "
        "repositories; machine-level calls without a repo are excluded; an out-of-scope "
        "?repo returns 404."
    ),
)
def obs_plugin_calls_summary(
    range_hours: int = 24,
    repo: str = "",
    ts_end: str = "",
    buckets: int = 24,
    user: dict = Depends(require_org_member),
):
    """插件调用聚合（薄路由层：参数钳制 + 复用 plugin_audit.stats）。"""
    if _obs_mock_enabled():
        return _mock_plugin_summary(range_hours)
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        _rh = max(1, min(int(range_hours or 24), _PLUGIN_RANGE_MAX_HOURS))
        _bk = max(0, min(int(buckets or 0), _PLUGIN_BUCKETS_MAX))
        return pa.stats(user, range_hours=_rh, ts_end=ts_end, repo=repo,
                        include_last_called=True, include_series=True, buckets=_bk)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/plugin-calls/summary failed user={user.get('id')}"
                    f" repo={repo!r} range={range_hours}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin calls failed"})


@router.get(
    "/plugin-calls",
    operation_id="obs_plugin_calls",
    summary="Plugin call audit detail (paged, redacted)",
    description=(
        "Paged plugin call audit rows for the Observability plugins section. Each row "
        "carries the audit fields (plugin / command / adapter / outcome / exit_code / "
        "task_id / runtime_id / repo_key) and a redacted error_json; secrets are masked "
        "before storage and masked again on the way out. Filters: plugin, command, "
        "adapter, outcome, repo, task_id, keyword, time range, duration min/max (ms), "
        "limit/offset. Scope is the caller's visible repositories (machine-level calls "
        "are excluded); an out-of-scope ?repo returns 404."
    ),
)
def obs_plugin_calls(
    plugin: str = "",
    command: str = "",
    adapter: str = "",
    outcome: str = "",
    repo: str = "",
    task_id: str = "",
    q: str = "",
    since: str = "",
    until: str = "",
    duration_min: int | None = None,
    duration_max: int | None = None,
    limit: int = 100,
    offset: int = 0,
    user: dict = Depends(require_org_member),
):
    """插件调用明细（plugin_audit.query 直出：组合筛选 + facets + 分页）。"""
    if _obs_mock_enabled():
        return _mock_plugin_calls(plugin, outcome, q, limit, offset)
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        return pa.query(user, plugin=plugin, command=command, adapter=adapter,
                        outcome=outcome, repo=repo, task_id=task_id, q=q,
                        since=since, until=until,
                        duration_min=duration_min, duration_max=duration_max,
                        limit=limit, offset=offset)
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/plugin-calls failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin calls failed"})


@router.get(
    "/plugin-coverage",
    operation_id="obs_plugin_coverage",
    summary="Plugin install coverage matrix (registry facts x engine self-reports)",
    description=(
        "Cross-engine plugin coverage matrix for the Observability plugins section. "
        "Rows come from the install registry grape_t_plugin_registry (the only source of "
        "install facts); each cell reflects the engine's self-reported installed_plugins "
        "(source=runtime_self_report) as a HINT only — it never overrides the registry "
        "fact, and an engine that did not report a plugin yields presence=missing. "
        "Columns are the installed engines bound to the caller's visible credentials; "
        "include_disabled=true keeps disabled rows (marked status=disabled), the default "
        "filters them via the single disabled-plugin entry point. An out-of-scope ?repo "
        "returns 404."
    ),
)
def obs_plugin_coverage(
    include_disabled: bool = False,
    repo: str = "",
    user: dict = Depends(require_org_member),
):
    """插件安装覆盖矩阵（plugin_audit.coverage 直出：安装事实 × 引擎自报）。"""
    if _obs_mock_enabled():
        return _mock_plugin_coverage(repo, include_disabled)
    from src.domains.insight.observability import plugin_audit as pa
    from src.domains.insight.observability.overview import RepoNotVisible
    try:
        return pa.coverage(user, repo=repo, include_disabled=bool(include_disabled))
    except RepoNotVisible:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "repo not found"})
    except Exception as e:
        log.warning(f"obs/plugin-coverage failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "plugin coverage failed"})


from src.kernel.repo_key import repo_key_candidates  # S94/D69：候选集统一


@router.get("/sandbox-setup", operation_id="obs_sandbox_setup",
            summary="Cloud sandbox setup failures/retries by reason and provider (visible scope)")
def obs_sandbox_setup(window_sec: int = 300, repo: str = "",
                      user: dict = Depends(require_org_member)):
    """云沙箱建箱失败/重试指标（Issue #4449）：按 reason × provider 维度。

    数据源是 `agent_tasks.errors` 的累计条目 `SANDBOX_SETUP_STATS`（每次建箱尝试计数，
    容量类抖动被退避吸收的轮次也在内），因此能看到「抖动被吸收」与「持续容量不足」的区别。
    可见范围后端强制：只返回调用者可见仓库的行。
    """
    from datetime import datetime, timedelta, timezone
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.domains.runtime import public as _rt_obs
    try:
        _win = max(60, min(int(window_sec or 300), 86400))
        _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_win)).isoformat()
        _visible = set(visible_repo_keys(user))
        _rows = []
        for (repo_key, reason, provider, failed, retried, exhausted) in \
                _rt_obs.alerts_sandbox_setup_metrics(_cutoff):
            if repo_key not in _visible:
                continue
            if repo and repo_key != repo:
                continue
            _rows.append({"repo_key": repo_key, "reason": reason, "provider": provider,
                          "setup_failed": failed, "retry_total": retried,
                          "retry_exhausted": exhausted})
        _rows.sort(key=lambda r: (-r["setup_failed"], r["repo_key"], r["reason"]))
        return {"window_sec": _win, "rows": _rows}
    except Exception as e:
        log.warning(f"obs/sandbox-setup failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "sandbox setup metrics failed"})


@router.get("/sandbox-resource", operation_id="obs_sandbox_resource",
            summary="Sandbox platform throttling/resource exhaustion requeues (visible repos only)")
def obs_sandbox_resource(window_sec: int = 300, repo: str = "",
                         user: dict = Depends(require_org_member)):
    """沙箱平台限流/资源不足指标（Issue #4888）。

    - `rows`：`agent_tasks.errors` 累计条目 `SANDBOX_RESOURCE_STATS` 按
      仓库 × reason × provider 聚合（回队次数 / throttled / 资源码），只返回调用者可见仓库。
    - Issue #4888 审查 F1（A9，2026-12-02）：原 `providers` 段（各 provider
      active/max 容量水位）对任意登录用户可见且无任何前端消费者，属越权暴露
      面——已按运维视角收窄移除；排障请走 admin 管理接口（provider-configs）。
      仓库维度 rows 的 provider 列保留（调用者本就只看得到自己仓库的回队）。
    """
    from datetime import datetime, timedelta, timezone
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.domains.runtime import public as _rt_obs
    try:
        _win = max(60, min(int(window_sec or 300), 86400))
        _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_win)).isoformat()
        _visible = set(visible_repo_keys(user))
        _rows = []
        for (repo_key, reason, provider, requeued, throttled, resource) in \
                _rt_obs.alerts_sandbox_resource_metrics(_cutoff):
            if repo_key not in _visible:
                continue
            if repo and repo_key != repo:
                continue
            _rows.append({"repo_key": repo_key, "reason": reason, "provider": provider,
                          "requeue_count": requeued, "throttled_count": throttled,
                          "resource_count": resource})
        _rows.sort(key=lambda r: (-r["requeue_count"], r["repo_key"], r["reason"]))
        return {"window_sec": _win, "rows": _rows}
    except Exception as e:
        log.warning(f"obs/sandbox-resource failed user={user.get('id')} repo={repo!r}: {e}")
        raise HTTPException(status_code=500,
                            detail={"code": 500, "message": "sandbox resource metrics failed"})
