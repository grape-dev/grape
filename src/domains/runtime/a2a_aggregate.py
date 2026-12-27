from __future__ import annotations

import os
from datetime import datetime, timezone

from src.domains.runtime.a2a_event_entry import build_event_entry
from src.kernel.config import log
from src.kernel.issue_ident import is_actionable_issue_number, native_issue_number
from src.kernel.repo_key import from_repo_key

# 仍在执行、尚未到终态的事件状态（顶层 status 与 dispatch_state 同口径）。
_INFLIGHT_STATUSES = ("queued", "running", "dispatched")
# 在途派发记录单 Issue 查询上限：只需覆盖单 Issue 全生命周期可能并存的段事件
# （场景节点数 × 轮次的量级），超出部分仅增加 Python 侧过滤行数，不影响正确性。
# 纯 env：未设=None（禁用上限，返回全量）；五源注释：1.来源=单 Issue 并存段事件量级
# 2.约束=SQL LIMIT 安全帽 3.影响=在途查询返回行数 4.回退=None 不限制 5.定案=50 为经验值
_inflight_raw = os.environ.get("GRAPE_INFLIGHT_QUERY_LIMIT")
_INFLIGHT_QUERY_LIMIT = int(_inflight_raw) if _inflight_raw else None  # None=禁用上限


def _read_inflight_rows(c, repo_key: str, issue_id: str, agent: str) -> list:
    """读取 dispatch 层在途记录（阶段守卫 + 非 a2a 在途事件），按 seq 去重。"""
    rows: list = []
    seen: set[int] = set()
    guards: list = []
    try:
        sql = ("SELECT seq, agent_type FROM event_active_guard "
               "WHERE repo_key=? AND issue_id=?")
        params: list = [repo_key, issue_id]
        if agent:
            sql += " AND agent_type=?"
            params.append(agent)
        if _INFLIGHT_QUERY_LIMIT:
            c.execute(sql + " ORDER BY seq DESC LIMIT ?", (*params, _INFLIGHT_QUERY_LIMIT))
        else:
            c.execute(sql + " ORDER BY seq DESC", params)
        guards = c.fetchall() or []
    except Exception as exc:  # noqa: BLE001 - 守卫表读取失败仍可用事件状态兜底
        log.warning(f"a2a aggregate guard read failed repo={repo_key} "
                    f"issue={issue_id}: {exc}")
    for seq, guard_agent in guards:
        seq = int(seq or 0)
        if seq <= 0 or seq in seen:
            continue
        seen.add(seq)
        c.execute(
            "SELECT seq, issue_id, agent_type, status, title, summary, created_at, "
            "payload, idempotency_key, event_type FROM events "
            "WHERE repo_key=? AND seq=? LIMIT 1", (repo_key, seq))
        row = c.fetchone()
        if not row:
            continue
        event_status = str(row[3] or "")
        if event_status not in _INFLIGHT_STATUSES:
            continue
        rows.append(build_event_entry(
            payload_raw=row[7], seq=seq, issue_id=row[1] or issue_id,
            agent=row[2] or guard_agent or "", status=event_status,
            created_at=row[6] or "", event_type=row[9] or "",
            idempotency_key=row[8] or "", title=row[4] or "", summary=row[5] or "",
            dispatch_inflight=True))
    # 跨通道阶段守卫之外的在途派发事件（issue_updated 等非 a2a_event）同样属于
    # dispatch 在途记录：a2a status 只看 event_type='a2a_event' 才会漏掉 409 的
    # existing_seq，这里按事件状态补齐。
    try:
        sql = ("SELECT seq, issue_id, agent_type, status, title, summary, created_at, "
               "payload, idempotency_key, event_type FROM events "
               "WHERE repo_key=? AND issue_id=? AND status IN (?,?,?) "
               "AND event_type<>'a2a_event'")
        params = list((repo_key, issue_id, *_INFLIGHT_STATUSES))
        if agent:
            sql += " AND agent_type=?"
            params.append(agent)
        if _INFLIGHT_QUERY_LIMIT:
            c.execute(sql + " ORDER BY seq DESC LIMIT ?",
                      (*params, _INFLIGHT_QUERY_LIMIT))
        else:
            c.execute(sql + " ORDER BY seq DESC", params)
        for row in c.fetchall() or []:
            seq = int(row[0] or 0)
            if seq <= 0 or seq in seen:
                continue
            seen.add(seq)
            rows.append(build_event_entry(
                payload_raw=row[7], seq=seq, issue_id=row[1] or issue_id,
                agent=row[2] or "", status=str(row[3] or ""), created_at=row[6] or "",
                event_type=row[9] or "", idempotency_key=row[8] or "",
                title=row[4] or "", summary=row[5] or "", dispatch_inflight=True))
    except Exception as exc:  # noqa: BLE001 - 兜底查询失败不阻断主聚合
        log.warning(f"a2a aggregate inflight event read failed repo={repo_key} "
                    f"issue={issue_id}: {exc}")
    return rows


def dispatch_inflight_records(repo_key: str, issue_id: str, agent: str = "") -> list[dict]:
    """Issue 维度的 dispatch 在途记录（Issue #7640）。

    ``handoff`` 的 409 ``existing_seq`` 来自 dispatch 层（阶段守卫/在途事件），
    而 ``a2a status`` 只查 ``event_type='a2a_event'``，两处视角因此漂移。本函数
    返回这些在途记录（含 ``observed_head_sha``），由 status 聚合并入 events，
    使 409 的 seq 能按同一 seq 命中。查询失败返回空列表（status 维持原视图）。
    """
    if not (repo_key and issue_id):
        return []
    try:
        from src.domains.runtime.event_store import db, db_lock

        with db_lock:
            return _read_inflight_rows(db.cursor(), repo_key, issue_id, agent)
    except Exception as exc:  # noqa: BLE001 - 读失败不改变既有 status 语义
        log.warning(f"a2a aggregate inflight read failed repo={repo_key} "
                    f"issue={issue_id}: {exc}")
        return []


def dispatch_inflight_record_by_seq(repo_key: str, seq: int) -> dict:
    """按 seq 取单条在途派发记录（供 status event 维度命中 409 的 existing_seq）。"""
    if not (repo_key and seq):
        return {}
    try:
        from src.domains.runtime.event_store import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, issue_id, agent_type, status, title, summary, created_at, "
                "payload, idempotency_key, event_type FROM events "
                "WHERE repo_key=? AND seq=? LIMIT 1", (repo_key, int(seq)))
            row = c.fetchone()
        if not row or str(row[3] or "") not in _INFLIGHT_STATUSES:
            return {}
        return build_event_entry(
            payload_raw=row[7], seq=int(row[0] or 0), issue_id=row[1] or "",
            agent=row[2] or "", status=str(row[3] or ""), created_at=row[6] or "",
            event_type=row[9] or "", idempotency_key=row[8] or "",
            title=row[4] or "", summary=row[5] or "", dispatch_inflight=True)
    except Exception as exc:  # noqa: BLE001 - 读失败按未命中处理
        log.warning(f"a2a aggregate inflight seq read failed repo={repo_key} "
                    f"seq={seq}: {exc}")
        return {}


def trigger_org_aggregate(dispatch: dict, targets: list[dict] | None,
                          terminal_status: str) -> dict:
    from src.domains.mgmt.public import (
        get_pipeline_config,
        get_pipeline_transition,
        node_role,
    )
    from src.domains.runtime.event_store import append_event, find_event_by_idempotency_key

    repo_key = str((dispatch or {}).get("org_repo_key") or "")
    issue_number = native_issue_number((dispatch or {}).get("org_issue_number") or "")
    dispatch_id = str((dispatch or {}).get("id") or "")
    revision = int((dispatch or {}).get("revision") or 1)
    scene_id = str((dispatch or {}).get("scene_id") or "") or "default"
    if not repo_key or not is_actionable_issue_number(issue_number) or not dispatch_id:
        return {"status": "skipped", "seq": 0}

    idem = f"org_agg:{dispatch_id}:{revision}:{str(terminal_status or '')}"[:128]
    existing = find_event_by_idempotency_key(repo_key, idem)
    if existing:
        return {"status": "dedup", "seq": int(existing.get("seq") or 0)}

    transition = get_pipeline_transition(scene_id, "org_aggregate", repo_key=repo_key) or {}
    node = transition.get("node") or {}
    if not node:
        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        node = next(
            (n for n in (cfg.get("nodes") or [])
             if str(n.get("skill") or "") == "org-aggregate-cli"),
            None,
        ) or {}
    role = node_role(node) or "qa"
    repository = from_repo_key(repo_key) or repo_key
    context = (
        f"组织下派 #{dispatch_id} 已进入终态 {terminal_status}，请聚合各目标结果并收口组织 Issue"
    )
    payload = {
        "repository": repository,
        "account": repository,
        "issue_number": str(issue_number),
        "pr_number": "",
        "context": context[:500],
        "aggregate_recheck": True,
        "aggregate_round": 1,
        "org_id": str((dispatch or {}).get("org_id") or ""),
        "dispatch_id": dispatch_id,
        "dispatch_revision": revision,
        "terminal_status": str(terminal_status or ""),
        "ref_seq": 0,
        "_not_before": datetime.now(timezone.utc).isoformat(),
    }
    evt = {
        "type": "a2a_event", "repository": repository, "account": repository,
        "issue_id": f"#{issue_number}", "issue_number": str(issue_number),
        "payload": {k: v for k, v in payload.items() if k != "_a2a_queue"},
        "_a2a_context": context,
    }
    payload["_a2a_queue"] = {
        "existing_seq": 0,
        "dispatch": {
            "skill_name": str(node.get("skill") or ""),
            "skill_id": int(node.get("skill_id") or 0),
            "skill_path": str(node.get("skill_path") or ""),
            "runtime_id": 0,
            "backend": "",
            "evt": evt,
        },
    }
    try:
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=f"组织聚合重排：dispatch #{dispatch_id} v{revision} 终态 {terminal_status}",
            issue_id=f"#{issue_number}", source="a2a", agent_type=role,
            summary=f"A2A: → {role} (org aggregate recheck)",
            payload=payload, status="queued", scene_id=scene_id,
            idempotency_key=idem,
            skill=str(node.get("skill") or ""),
        )
    except Exception as exc:
        log.warning(f"org-aggregate: persist recheck event failed dispatch={dispatch_id}: {exc}")
        return {"status": "skipped", "seq": 0}
    try:
        from src.api.session_store import set_issue_stage
        set_issue_stage(repo_key, f"#{issue_number}", role, "org_aggregate")
    except Exception as exc:
        log.warning(f"org-aggregate: set issue stage failed issue=#{issue_number}: {exc}")
    if seq <= 0:
        return {"status": "dedup", "seq": abs(int(seq))}
    log.info(f"org-aggregate: queued recheck event seq={seq} dispatch={dispatch_id} "
             f"status={terminal_status} role={role} scene={scene_id}")
    return {"status": "queued", "seq": int(seq)}