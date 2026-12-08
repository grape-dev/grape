"""A2A dispatch 阶段失败自动补偿（Issue #6003）。

语义：
1. 事件已创建、dispatch 阶段失败时，按事件 ``idempotency_key`` 复用 #2741
   重派语义自动补偿**恰好一次**；
2. 补偿成功 → 事件继续 running，下游正常领取（最终由下游收敛 completed）；
3. 补偿用尽仍失败 → 调用方走 ``_fail_event`` 落 phase=dispatch、异常摘要、
   「需人工重派」标记与建议命令。

「恰好一次」由事件 payload 中的 ``_a2a_dispatch_compensation`` 标记保证：
claim 是 db_lock 内的读-改-写短事务，并发/重复进入只有第一个拿到 claim。
标记记录 ``idempotency_key``，与 #2741 的幂等键维度保持一致，便于审计对齐。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from src.kernel.config import log

COMPENSATION_KEY = "_a2a_dispatch_compensation"
MAX_COMPENSATION_ATTEMPTS = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_event(seq: int):
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (int(seq),)).fetchone()


def _update_marker(seq: int, patch: dict) -> dict:
    """在 db_lock 内合并写回补偿标记；返回最新标记（失败返回空 dict）。"""
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return {}
        try:
            payload = json.loads(row[0] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        marker = payload.get(COMPENSATION_KEY)
        if not isinstance(marker, dict):
            marker = {}
        marker.update(patch)
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), int(seq)))
        db.commit()
        return dict(marker)


def claim_dispatch_compensation(seq: int, idempotency_key: str = "") -> dict | None:
    """原子 claim 一次自动补偿；已 claim 过/事件已终态返回 None。"""
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return None
    if _seq <= 0:
        return None
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (_seq,)).fetchone()
        if not row:
            return None
        status = str(row[0] or "")
        if status in ("completed", "failed", "cancelled"):
            return None
        try:
            payload = json.loads(row[1] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if isinstance(payload.get(COMPENSATION_KEY), dict):
            return None
        marker = {
            "attempts": 1,
            "max_attempts": MAX_COMPENSATION_ATTEMPTS,
            "idempotency_key": str(idempotency_key or ""),
            "phase": "dispatch",
            "claimed_at": _now_iso(),
            "outcome": "pending",
        }
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), _seq))
        db.commit()
        log.info(f"A2A #6003: claimed dispatch compensation seq={_seq} "
                 f"idem={marker['idempotency_key'] or '-'}")
        return dict(marker)


def record_compensation_outcome(seq: int, outcome: str, *,
                                status: str = "", error: str = "") -> dict:
    """记录补偿结果（dispatched/failed/exception），供审计与诊断读取。"""
    patch = {
        "outcome": str(outcome or ""),
        "finished_at": _now_iso(),
    }
    if status:
        patch["dispatch_status"] = str(status)
    if error:
        patch["error"] = str(error)[:500]
    return _update_marker(seq, patch)


def compensation_marker(seq: int) -> dict:
    """读取事件上的补偿标记（无则空 dict）。"""
    try:
        row = _load_event(int(seq or 0))
    except Exception:
        return {}
    if not row:
        return {}
    try:
        payload = json.loads(row[1] or "{}")
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    marker = payload.get(COMPENSATION_KEY)
    return dict(marker) if isinstance(marker, dict) else {}


def manual_redispatch_hint(seq: int) -> str:
    """补偿用尽后的建议重派命令（API 路径为权威；CLI 未有对应命令）。"""
    return (f"POST /api/events/{int(seq or 0)}/redispatch "
            f"(operation_id=events_redispatch)")
