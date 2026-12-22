"""审计哈希链 v2：v1 行按旧字段集校验，新行用带版本的全字段集。

字段集必须稳定：同一条记录反复计算结果一致；新增字段只能靠 hash_version 升级，
不能改变已有版本的内容，否则历史行验证会整体失败。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

V2_FIELDS = (
    "event_type", "user_id", "operator_id", "ip", "detail", "created_at",
    "ts_utc", "trace_id", "span_id", "request_id", "method", "route",
    "operation_id", "status", "result", "duration_ms", "actor_type", "actor_id",
    "subject_id", "target_type", "target_id", "repo_key", "error_code", "source",
    "event_uid", "user_agent", "domain",
)
V1_FIELDS = ("event_type", "user_id", "operator_id", "ip", "detail",
             "prev_hash", "created_at")


def canonical(version: int, row: dict[str, Any], prev_hash: str) -> str:
    if version == 1:
        payload = {
            "seq": row.get("seq"),
            "event_type": row.get("event_type"),
            "user_id": row.get("user_id"),
            "operator_id": row.get("operator_id"),
            "ip": row.get("ip"),
            "detail": row.get("detail") or {},
            "prev_hash": prev_hash,
            "created_at": row.get("created_at"),
        }
    elif version == 2:
        payload = {name: row.get(name) for name in V2_FIELDS}
        payload["seq"] = row.get("seq")
        payload["detail"] = row.get("detail") or {}
        payload["prev_hash"] = prev_hash
    else:
        raise ValueError(f"unsupported hash_version: {version}")
    if isinstance(payload.get("detail"), str):
        try:
            payload["detail"] = json.loads(payload["detail"])
        except (TypeError, ValueError):
            pass
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def compute_hash(version: int, row: dict[str, Any], prev_hash: str) -> str:
    return hashlib.sha256(canonical(version, row, prev_hash).encode("utf-8")).hexdigest()


def verify_chain(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """按输入顺序校验链。rows 需含 seq/curr_hash/prev_hash/hash_version 及字段。

    返回 {"ok": bool, "checked": int, "broken_at": seq|None, "reason": str}。
    历史行（hash_version 缺省）按 v1 校验；跨删除容忍：prev_hash 指向被清理的
    最后一条仍能通过当前行自校验，但不校验"缺失段"。
    """
    checked = 0
    prev_expected: str | None = None
    for row in rows:
        version = int(row.get("hash_version") or 1)
        if prev_expected is not None and row.get("prev_hash") != prev_expected:
            return {"ok": False, "checked": checked,
                    "broken_at": row.get("seq"), "reason": "prev_hash mismatch"}
        want = compute_hash(version, row, row.get("prev_hash") or "")
        if row.get("curr_hash") != want:
            return {"ok": False, "checked": checked,
                    "broken_at": row.get("seq"), "reason": "curr_hash mismatch"}
        prev_expected = row.get("curr_hash")
        checked += 1
    return {"ok": True, "checked": checked, "broken_at": None, "reason": ""}
