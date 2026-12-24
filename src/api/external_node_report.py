from __future__ import annotations

import re

__all__ = [
    "EXTERNAL_SOURCE",
    "NODE_EVENT_TYPE",
    "external_report_idempotency_key",
    "build_external_node_event",
]

EXTERNAL_SOURCE = "external"

NODE_EVENT_TYPE = "a2a_event"

_KEY_SAFE_RE = re.compile(r"[^A-Za-z0-9_:.\-]")
_KEY_MAX_LEN = 128


def _normalize_issue_number(issue_number) -> str:
    return str(issue_number or "").strip().lstrip("#")


def _issue_number_value(issue_number):
    _num = _normalize_issue_number(issue_number)
    return int(_num) if _num.isdigit() else _num


def external_report_idempotency_key(issue_number, node: str, session: str = "") -> str:
    raw = f"ext-{_normalize_issue_number(issue_number)}-{node or ''}-{session or ''}"
    key = _KEY_SAFE_RE.sub("-", raw)
    return key[:_KEY_MAX_LEN]


def build_external_node_event(issue_number, node: str, result_text: str, *,
                              task_id: int = 0, session: str = "",
                              actor: str = "", title: str = "") -> dict:
    _num = _normalize_issue_number(issue_number)
    _node = str(node or "").strip()
    return {
        "event_type": NODE_EVENT_TYPE,
        "title": title or f"外部执行结论：{_node}",
        "issue_id": f"#{_num}" if _num else "",
        "source": EXTERNAL_SOURCE,
        "agent_type": _node,
        "actor": actor or "",
        "summary": f"外部执行结论上报: node={_node}",
        "payload": {
            "external": True,
            "source": EXTERNAL_SOURCE,
            "node": _node,
            "issue_number": _issue_number_value(issue_number),
            "task_id": int(task_id or 0),
            "session": str(session or ""),
        },
        "status": "completed",
        "result": result_text or "",
        "idempotency_key": external_report_idempotency_key(_num, _node, session),
    }
