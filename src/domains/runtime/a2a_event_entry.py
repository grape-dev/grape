"""A2A 事件条目序列化（Issue #7640）。

``a2a status`` 的 a2a 事件与 dispatch 在途记录共用同一字段形状：两路若各自
维护序列化，新增字段时必然漂移，正是本 Issue 要消除的「两处视图漂移」。
``dispatch_inflight`` 只标记条目来源，字段集对两路一致；``event_type`` 保留
原始事件类型，供调用方区分 a2a 与非 a2a 在途事件。
"""
from __future__ import annotations

import json


def _payload_dict(payload_raw) -> dict:
    try:
        payload = (json.loads(payload_raw or "{}")
                   if isinstance(payload_raw, str) else payload_raw)
    except Exception:  # noqa: BLE001 - 载荷损坏按空字典展示
        return {}
    return payload if isinstance(payload, dict) else {}


def build_event_entry(*, seq, issue_id, agent, status, created_at,
                      payload_raw, idempotency_key: str = "",
                      title: str = "", summary: str = "",
                      event_type: str = "", dispatch_inflight: bool = False) -> dict:
    """把一条事件/在途派发记录整形为统一的 a2a status 条目。

    handoff 409 的 ``existing_seq`` 可能指向非 a2a 事件（跨通道阶段守卫持有
    issue_updated），只有同构条目才能被调用方按 seq 直接命中。
    """
    from src.domains.runtime.a2a_event_identity import read_a2a_identity
    from src.kernel.sha_snapshot import observed_head_sha_from_payload

    payload = _payload_dict(payload_raw)
    queue_info = payload.get("_a2a_queue")
    if not isinstance(queue_info, dict):
        queue_info = {}
    source_agent, target_agent = read_a2a_identity(payload, agent)
    queued = bool(queue_info) and status == "queued"
    return {
        "seq": int(seq or 0), "issue_id": issue_id, "agent": agent,
        "status": status, "title": title or event_type or f"A2A: {agent}",
        "summary": summary or title or f"A2A: {agent}",
        "created_at": created_at,
        "source_agent": source_agent, "target_agent": target_agent or agent,
        "a2a_trace": bool(payload.get("a2a_trace")),
        "fingerprint": payload.get("fingerprint", ""),
        "idempotency_key": payload.get("idempotency_key", "") or idempotency_key or "",
        "superseded_by_seq": int(payload.get("superseded_by_seq") or 0),
        "queued": queued,
        "existing_seq": int(queue_info.get("existing_seq") or 0),
        "queue_seq": int(seq or 0) if queued else 0,
        "queue_state": queue_info.get("state") or status,
        "queue_kind": queue_info.get("queue_kind") or "",
        "queue_reason": queue_info.get("reason") or "",
        "dedup_key": queue_info.get("dedup_key") or "",
        "ttl_seconds": int(queue_info.get("ttl_seconds") or 0),
        "expires_at": queue_info.get("expires_at") or "",
        "enqueued_at": queue_info.get("enqueued_at") or "",
        "delivered_at": queue_info.get("delivered_at") or "",
        "queue_attempts": int(queue_info.get("attempts") or 0),
        "dispatch_inflight": bool(dispatch_inflight),
        "event_type": event_type or "",
        "observed_head_sha": observed_head_sha_from_payload(payload),
    }