from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

#: 观测去重窗口（秒）：窗口内同一仓库/来源/request-id 只完整告警一次。
# <undecided: 需告警去重窗口的告警量/时效测量>（docs/issue-6045/pending-values.md）
# 当前 60.0 为临时工作值，env GRAPE_REPO_ARCHIVE_ALERT_WINDOW_SECONDS 可覆盖。
_ALERT_WINDOW_ENV = "GRAPE_REPO_ARCHIVE_ALERT_WINDOW_SECONDS"
_ALERT_WINDOW_S = 60.0
#: 去重状态表容量上限（超限淘汰过期键）。
# <undecided: 需告警状态表容量与内存测量>（同上登记处）
# 当前 4096 为临时工作值，env GRAPE_REPO_ARCHIVE_ALERT_STATE_CAP 可覆盖。
_ALERT_STATE_CAP_ENV = "GRAPE_REPO_ARCHIVE_ALERT_STATE_CAP"
_ALERT_STATE_CAP = 4096
_ALERT_STATE: dict = {}
_ALERT_LOCK = threading.Lock()

#: 活跃态兜底：与 service.TASK_CLAIMABLE_STATUSES 对齐并补 dispatched（在途）。
#: 实际取值优先从 service 单一来源派生，避免 pending 漏出告警清单。
_ACTIVE_STATUSES_FALLBACK = ("queued", "pending", "dispatched", "running")


def _active_statuses() -> tuple:
    try:
        from src.domains.runtime.engine.service import TASK_CLAIMABLE_STATUSES
        return tuple(dict.fromkeys(tuple(TASK_CLAIMABLE_STATUSES) + ("dispatched",)))
    except Exception:  # noqa: BLE001 - 导入失败保留兜底集合
        return _ACTIVE_STATUSES_FALLBACK


def _repo_key_candidates(repo_key: str) -> list:
    raw = str(repo_key or "").strip()
    if not raw:
        return []
    out = [raw]
    try:
        from src.kernel.repo_key import repo_key_candidates
        for candidate in repo_key_candidates(raw) or ():
            if candidate and candidate not in out:
                out.append(candidate)
    except Exception as e:  # noqa: BLE001 - 候选解析失败保留原文
        log.debug(f"repo_archive_watch: repo_key candidates fallback for {raw}: {e}")
    return out


def _dedupe_key(repo_key: str, source: str, request_id: str) -> str:
    return f"{repo_key}|{source}|{request_id}"


def _alert_window_s() -> float:
    return env_float(_ALERT_WINDOW_ENV, _ALERT_WINDOW_S, minimum=1.0)


def _alert_state_cap() -> int:
    return env_int(_ALERT_STATE_CAP_ENV, _ALERT_STATE_CAP, minimum=16)


def _should_emit(repo_key: str, source: str, request_id: str) -> bool:
    key = _dedupe_key(repo_key, source, request_id)
    now = time.monotonic()
    window = _alert_window_s()
    with _ALERT_LOCK:
        last = _ALERT_STATE.get(key, 0.0)
        if now - last < window:
            return False
        _ALERT_STATE[key] = now
        cap = _alert_state_cap()
        if len(_ALERT_STATE) > cap:
            # 先淘汰窗口外过期键；仍超限则按最旧时间戳强制淘汰至 cap
            # （CS-02：窗口内全新鲜也要淘汰最旧，防去重键无界增长）。
            for stale in [k for k, ts in _ALERT_STATE.items()
                          if now - ts > window]:
                _ALERT_STATE.pop(stale, None)
            if len(_ALERT_STATE) > cap:
                for oldest in sorted(_ALERT_STATE, key=lambda _k: _ALERT_STATE[_k])[
                        : len(_ALERT_STATE) - cap]:
                    _ALERT_STATE.pop(oldest, None)
    return True


def _active_tasks_for_repo(repo_key: str) -> list:
    candidates = _repo_key_candidates(repo_key)
    if not candidates:
        return []
    statuses = _active_statuses()
    placeholders = ",".join("?" for _ in candidates)
    status_ph = ",".join("?" for _ in statuses)
    sql = ("SELECT id, event_seq, issue_id, agent_type, status FROM agent_tasks "
           f"WHERE repo_key IN ({placeholders}) AND status IN ({status_ph})")
    params = list(candidates) + list(statuses)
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


def classify_write_failure(repo_key: str, text: str, *, evidence: str = "",
                           source: str = "execution_write") -> dict | None:
    from src.kernel.repo_archive import (
        FAILURE_LAYER_EXECUTION_WRITE, build_error_payload, classify,
    )
    raw = str(text or "")
    if not raw:
        return None
    reason = classify(403, raw)
    status = 403
    if not reason:
        reason = classify(404, raw)
        status = 404
    if not reason:
        return None
    payload = build_error_payload(
        status_code=status, text=raw, repo=repo_key,
        layer=FAILURE_LAYER_EXECUTION_WRITE, reason=reason)
    observe_repo_archived(repo_key, source=source, payload=payload, evidence=evidence)
    return payload


def build_push_failure_entry(repo_key: str, push_result: dict, err: str,
                             evidence: str = "", warn=None) -> dict:
    """推送失败 → 任务结果条目；两条 linked-PR 推送路径共用同一构造。

    先取 ``guarded_push`` 回带的结构化 ``error_code``；再尝试把「仓库状态故障」
    （归档/只读等）归一为结构化证据并观测——观测异常不改变失败语义，仅经 ``warn``
    留痕。返回的条目最终进入任务结果，供归因面消费。
    """
    entry = {"repo_key": repo_key, "status": "failed",
             "reason": f"push: {str(err or '')[:100]}"}
    _code = (push_result or {}).get("error_code")
    if _code:
        entry["error_code"] = _code
    try:
        archive = classify_write_failure(
            repo_key, err, evidence=evidence or "linked-pr push")
        if archive:
            entry.update({
                "error_code": archive["error_code"],
                "request_id": archive.get("request_id") or "",
                "failure_layer": archive.get("failure_layer") or "",
                "failed_at": archive.get("failed_at") or "",
                "archive_reason": archive.get("reason") or "",
            })
    except Exception as e:  # noqa: BLE001 - 观测失败不改变失败语义
        if warn:
            warn(f"repo_archive observe failed {repo_key}: {e}")
    return entry


def _repo_key_identity_error(repo_key: str) -> str:
    """结构合法性判据：复用 repo_key 的解析与出站校验（返回空串=合法）。"""
    from src.kernel.repo_key import parse_repo_key, validate_owner_repo
    provider, owner, repo = parse_repo_key(repo_key)
    return validate_owner_repo(owner, repo, provider=provider)


def observe_repo_archived(repo_key: str, *, source: str, payload: dict | None = None,
                          evidence: str = "") -> dict:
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
        _ident_err = _repo_key_identity_error(resolved_key)
    except Exception as e:  # noqa: BLE001 - 结构判定不可用时不阻断既有观测
        log.debug(f"repo_archive_watch: identity check failed repo={resolved_key}: {e}")
        _ident_err = ""
    if _ident_err:
        if _should_emit(resolved_key, source, _rid):
            log.debug(
                f"repo_archive.invalid_ident_ignored repo={resolved_key or '-'} "
                f"source={source} error={_ident_err} request_id={_rid or '-'}")
        return result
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
            from src.domains.mgmt.public import log_audit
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
