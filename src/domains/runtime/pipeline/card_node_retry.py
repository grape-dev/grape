from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine.failure_accounting import (
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_BACKOFF_CAP_SECONDS,
    compute_backoff_seconds,
    next_consecutive,
)

DEFAULT_RETRY_LIMIT = 3

FAILURE_STATUSES = ("failed", "timeout")

NON_NODE_EVENT_TYPES = ("runtime_blocked", "admin_action", "receipt", "system_note")

GATE_ERROR_CODE_BACKOFF = "CARD_RETRY_BACKOFF"
GATE_ERROR_CODE_CIRCUIT = "CARD_RETRY_CIRCUIT"
GATE_ERROR_CODES = (GATE_ERROR_CODE_BACKOFF, GATE_ERROR_CODE_CIRCUIT)


def _env_int(name: str, default: int) -> int:
    try:
        raw = os.environ.get(name, "")
        if str(raw).strip() == "":
            return default
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def retry_limit() -> int:
    return _env_int("GRAPE_CARD_NODE_RETRY_LIMIT", DEFAULT_RETRY_LIMIT)


def backoff_base_seconds() -> int:
    return _env_int("GRAPE_CARD_NODE_BACKOFF_BASE_SECONDS", DEFAULT_BACKOFF_BASE_SECONDS)


def backoff_cap_seconds() -> int:
    return _env_int("GRAPE_CARD_NODE_BACKOFF_CAP_SECONDS", DEFAULT_BACKOFF_CAP_SECONDS)


def scan_window(limit: int) -> int:
    return max(int(limit or 0) + 1, 2)


def node_rows_filter() -> tuple:
    types = NON_NODE_EVENT_TYPES
    clauses = [f"event_type NOT IN ({','.join('?' for _ in types)})"]
    params: list = list(types)
    for code in GATE_ERROR_CODES:
        clauses.append("IFNULL(failure_info,'') NOT LIKE ?")
        params.append(f"%{code}%")
    return " AND ".join(clauses), tuple(params)


def error_code_of(failure_info) -> str:
    data = failure_info
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data or "{}")
        except (TypeError, ValueError):
            return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("error_code") or data.get("code") or "").strip()


def account_from_rows(rows) -> dict:
    ordered = sorted(
        (r for r in (rows or []) if isinstance(r, dict)),
        key=lambda r: int(r.get("seq") or 0), reverse=True)
    consecutive = 0
    last_code = ""
    last_seq = 0
    last_at = ""
    for row in ordered:
        status = str(row.get("status") or "").strip()
        if status not in FAILURE_STATUSES:
            break
        code = error_code_of(row.get("failure_info"))
        if consecutive and code != last_code:
            break
        consecutive = next_consecutive(last_code, consecutive, code)
        if consecutive == 1:
            last_code = code
            last_seq = int(row.get("seq") or 0)
            last_at = str(row.get("completed_at") or "")
    return {"consecutive": consecutive, "last_error_code": last_code,
            "last_failed_seq": last_seq, "last_failed_at": last_at}


def _parse_ts(raw) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    dt = None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def evaluate(account: dict, now: datetime | None = None, *,
             limit: int | None = None, base_seconds: int | None = None,
             cap_seconds: int | None = None) -> dict:
    _limit = retry_limit() if limit is None else int(limit)
    _base = backoff_base_seconds() if base_seconds is None else int(base_seconds)
    _cap = backoff_cap_seconds() if cap_seconds is None else int(cap_seconds)
    consecutive = int((account or {}).get("consecutive") or 0)
    out = {"allow": True, "circuit": False, "reason": "ok",
           "consecutive": consecutive, "limit": _limit,
           "backoff_seconds": 0, "retry_after_seconds": 0, "backoff_until": "",
           "last_error_code": str((account or {}).get("last_error_code") or "")}
    if _limit <= 0:
        out["reason"] = "disabled"
        return out
    if consecutive <= 0:
        return out
    if consecutive >= _limit:
        out.update({"allow": False, "circuit": True, "reason": "circuit"})
        return out
    delay = compute_backoff_seconds(consecutive, _base, _cap)
    _now = now if now is not None else datetime.now(timezone.utc)
    if _now.tzinfo is None:
        _now = _now.replace(tzinfo=timezone.utc)
    _since = _parse_ts((account or {}).get("last_failed_at"))
    out["backoff_seconds"] = delay
    if _since is None:
        return out
    until = _since + timedelta(seconds=delay)
    out["backoff_until"] = until.isoformat()
    remaining = int((until - _now).total_seconds())
    if remaining > 0:
        out.update({"allow": False, "reason": "backoff",
                    "retry_after_seconds": remaining})
    return out


def rejection_text(card_id: str, agent_type: str, decision: dict) -> str:
    _card = str(card_id or "—")
    _node = str(agent_type or "—")
    count = int((decision or {}).get("consecutive") or 0)
    limit = int((decision or {}).get("limit") or 0)
    if (decision or {}).get("circuit"):
        return (f"卡片节点重派熔断：卡片 {_card} 节点 {_node} 连续同因失败 {count} 次"
                f"（上限 {limit}），已停止自动重派，需人工确认后恢复。"
                f"最近失败类别：{(decision or {}).get('last_error_code') or '未分类'}")
    remaining = int((decision or {}).get("retry_after_seconds") or 0)
    until = str((decision or {}).get("backoff_until") or "")
    return (f"卡片节点重派退避中：卡片 {_card} 节点 {_node} 连续同因失败 {count} 次"
            f"（上限 {limit}），本次未派发，退避剩余 {remaining}s"
            f"（可派发时间 {until or '—'}）。")
