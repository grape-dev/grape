"""调度侧仓库归档感知 / 告警留证（Issue #6045）。

当代理层或执行写路径识别到「目标仓库已归档」时，本模块：

1. 查出该仓库当前处于 ``queued/dispatched/running`` 的任务（即将/正在交付的任务）；
2. 打一条结构化 WARNING（含 repo / request-id / 来源 / 受影响任务），供告警规则抓取；
3. best-effort 写审计留痕（``repo_archive_observed``），记录状态变化证据；
4. 返回受影响任务清单，供调用方在错误包络/失败记录中引用。

设计约束：
- **事件驱动**，不主动轮询上游（正常仓库零额外延迟，对齐 #6045 Spec）；
- 观测链故障（DB/审计不可用）不得改变上游错误语义，只降级为日志；
- 按 ``repo + source + request-id`` 做短窗口去重，避免同一归档事件刷屏。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log

#: 观测去重窗口（秒）：窗口内同一仓库/来源/request-id 只完整告警一次。
_ALERT_WINDOW_S = 60.0
_ALERT_STATE: dict = {}
_ALERT_LOCK = threading.Lock()

_ACTIVE_STATUSES = ("queued", "dispatched", "running")


def _repo_key_candidates(repo_key: str) -> list:
    """仓库键候选（兼容 ``owner/repo`` 裸名与 ``provider:owner/repo`` 全名）。"""
    raw = str(repo_key or "").strip()
    if not raw:
        return []
    out = [raw]
    try:
        from src.kernel.repo_key import repo_key_candidates
        for candidate in repo_key_candidates(raw) or ():
            if candidate and candidate not in out:
                out.append(candidate)
    except Exception:  # noqa: BLE001 - 候选解析失败保留原文
        pass
    return out


def _dedupe_key(repo_key: str, source: str, request_id: str) -> str:
    return f"{repo_key}|{source}|{request_id}"


def _should_emit(repo_key: str, source: str, request_id: str) -> bool:
    key = _dedupe_key(repo_key, source, request_id)
    now = time.monotonic()
    with _ALERT_LOCK:
        last = _ALERT_STATE.get(key, 0.0)
        if now - last < _ALERT_WINDOW_S:
            return False
        _ALERT_STATE[key] = now
        if len(_ALERT_STATE) > 4096:
            for stale in [k for k, ts in _ALERT_STATE.items()
                          if now - ts > _ALERT_WINDOW_S]:
                _ALERT_STATE.pop(stale, None)
    return True


def _active_tasks_for_repo(repo_key: str) -> list:
    """查询绑定该仓库的活跃任务（queued/dispatched/running）。

    表归 runtime 域，走 ``db_registry.cursor_for("runtime")`` 保证三库拓扑下
    读到 owner 库真实状态；查询失败返回空列表（不阻断观测）。
    """
    candidates = _repo_key_candidates(repo_key)
    if not candidates:
        return []
    placeholders = ",".join("?" for _ in candidates)
    sql = ("SELECT id, event_seq, issue_id, agent_type, status FROM agent_tasks "
           f"WHERE repo_key IN ({placeholders}) AND status IN (?,?,?)")
    params = list(candidates) + list(_ACTIVE_STATUSES)
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            rows = c.execute(sql, params).fetchall() or []
        return [
            {"task_id": r[0], "event_seq": r[1], "issue_id": r[2],
             "agent_type": r[3], "status": r[4]}
            for r in rows
        ]
    except Exception as e:  # noqa: BLE001 - 观测链 DB 故障只降级
        log.warning(f"repo_archive_watch: active task probe failed repo={repo_key}: {e}")
        return []


def observe_repo_archived(repo_key: str, *, source: str, payload: dict | None = None,
                          evidence: str = "") -> dict:
    """仓库归档观测入口：告警 + 运行中任务留证（返回观测结果）。

    幂等/去重：同一 ``repo + source + request-id`` 在窗口内只完整记录一次。
    """
    payload = payload or {}
    _rid = str(payload.get("request_id") or "")
    resolved_key = str(repo_key or payload.get("repo") or "").strip()
    result = {
        "repo_key": resolved_key,
        "source": source,
        "request_id": _rid,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "affected_tasks": [],
        "emitted": False,
    }
    try:
        if not _should_emit(resolved_key, source, _rid):
            return result
        try:
            tasks = _active_tasks_for_repo(resolved_key)
        except Exception as e:  # noqa: BLE001 - 任务探测故障只降级为空清单
            log.warning(f"repo_archive_watch: active task probe failed "
                        f"repo={resolved_key}: {e}")
            tasks = []
        result["affected_tasks"] = tasks
        result["emitted"] = True
        _task_ids = ",".join(str(t.get("task_id") or "") for t in tasks[:10]) or "-"
        _seqs = ",".join(str(t.get("event_seq") or "") for t in tasks[:10]) or "-"
        log.warning(
            "repo_archive.archived_observed "
            f"repo={resolved_key or '-'} source={source} "
            f"reason={payload.get('reason') or '-'} "
            f"request_id={_rid or '-'} failure_layer={payload.get('failure_layer') or '-'} "
            f"affected_tasks={len(tasks)} task_ids={_task_ids} event_seqs={_seqs} "
            f"evidence={str(evidence or '')[:300]}")
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit(
                "repo_archive_observed",
                detail={
                    "repo_key": resolved_key,
                    "source": source,
                    "reason": payload.get("reason") or "",
                    "request_id": _rid,
                    "failure_layer": payload.get("failure_layer") or "",
                    "affected_task_ids": [t.get("task_id") for t in tasks[:50]],
                    "affected_event_seqs": [t.get("event_seq") for t in tasks[:50]],
                    "observed_at": result["observed_at"],
                    "evidence": str(evidence or "")[:300],
                },
            )
        except Exception as e:  # noqa: BLE001 - 审计失败只降级
            log.warning(f"repo_archive_watch: audit failed repo={resolved_key}: {e}")
    except Exception as e:  # noqa: BLE001 - 观测链整体 fail-open
        log.warning(f"repo_archive_watch: observe failed repo={resolved_key} "
                    f"source={source}: {e}")
    return result