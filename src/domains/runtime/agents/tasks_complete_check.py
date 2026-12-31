from __future__ import annotations

import json
import logging
import re

from src.domains.runtime.agents.failure_info import (
    ERROR_KIND_MISSING_TASKS_COMPLETE)

_log = logging.getLogger("devops-bot")

MISSING_TASKS_COMPLETE = "MissingTasksComplete"
_WRAPPER_ARG = r"[^\s;&|(]+"
_SHELL_WRAPPER_RE = re.compile(
    r"(?:"
    rf"[A-Za-z_][A-Za-z0-9_]*={_WRAPPER_ARG}"
    rf"|timeout\s+{_WRAPPER_ARG}"
    r"|(?:/bin/)?(?:bash|sh|zsh)\s+-[A-Za-z]*c\s+['\"]?"
    r"|sudo|env|time|nohup"
    r")",
    re.IGNORECASE,
)
_TASKS_COMPLETE_RE = re.compile(
    r"(?:[\w./-]*/)?grape\s+tasks\s+complete\b",
    re.IGNORECASE,
)
_COMMAND_START_RE = re.compile(r"[;&|(\n]")
_CHECK_AGENT_TYPES = ("coding",)
_MAX_SUMMARY = 800


def _decode(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _clip(text: str, limit: int = _MAX_SUMMARY) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _embedded_command(text) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    try:
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            cmd = (_decode(parsed.get("input")).get("command")
                   or parsed.get("command"))
            if cmd:
                return str(cmd).strip()
    except (TypeError, ValueError):
        _log.debug("command_of: JSON parse failed for value, falling back to regex")
    match = re.search(r"['\"]command['\"]\s*:\s*(['\"])(.*?)\1", value, re.DOTALL)
    return match.group(2).strip() if match else ""


def _command_of(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    candidates = []
    data = entry.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("command"))
        candidates.append(_decode(data.get("input")).get("command"))
    candidates.append(_decode(entry.get("input")).get("command"))
    if entry.get("input_json"):
        candidates.append(_decode(entry.get("input_json")).get("command"))
    candidates.append(_embedded_command(entry.get("msg")))
    for value in candidates:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _content_of(entry) -> str:
    if not isinstance(entry, dict):
        return str(entry or "")
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        return content
    msg = entry.get("msg")
    if isinstance(msg, str) and msg.strip():
        return msg
    data = entry.get("data")
    if isinstance(data, dict):
        for key in ("text", "content"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
    elif isinstance(data, str) and data.strip():
        return data
    return ""


def _skip_ws(value: str, index: int) -> int:
    length = len(value)
    while index < length and value[index].isspace():
        index += 1
    return index


def _is_complete_call(text) -> bool:
    value = str(text or "")
    lowered = value.lower()
    if "grape" not in lowered or "complete" not in lowered:
        return False
    length = len(value)
    start = _skip_ws(value, 0)
    while start < length:
        if _TASKS_COMPLETE_RE.match(value, start):
            return True
        wrapper = _SHELL_WRAPPER_RE.match(value, start)
        if wrapper is not None:
            start = _skip_ws(value, wrapper.end())
            continue
        separator = _COMMAND_START_RE.search(value, start)
        if separator is None:
            return False
        start = _skip_ws(value, separator.end())
    return False


def count_tasks_complete_calls(messages) -> int:
    count = 0
    for entry in (messages or []):
        if _is_complete_call(_command_of(entry)):
            count += 1
            continue
        entry_type = str(entry.get("type") or "").lower() if isinstance(entry, dict) else ""
        if entry_type in ("tool_use", "tool_call") and _is_complete_call(_content_of(entry)):
            count += 1
    return count


def _from_agent(entry) -> bool:
    return str(entry.get("actor") or "agent").lower() in ("agent", "")


def last_agent_message(messages) -> str:
    entries = [e for e in (messages or []) if isinstance(e, dict) and _from_agent(e)]
    for entry in reversed(entries):
        if str(entry.get("type") or "").lower() == "text":
            text = _clip(_content_of(entry))
            if text:
                return text
    for entry in reversed(entries):
        text = _clip(_content_of(entry))
        if text:
            return text
    return ""


def _is_failure_exit(exit_code) -> bool:
    try:
        return int(exit_code) != 0
    except (TypeError, ValueError):
        return False


def _is_delivery_root_cause(info) -> bool:
    if not isinstance(info, dict):
        return False
    try:
        from src.domains.runtime.engine.delivery_verify import (
            DELIVERY_NOT_DELIVERED_PREFIX, DELIVERY_QUERY_TIMEOUT_MARKER,
            DELIVERY_ROOT_CAUSE_ERROR_CODES)
    except Exception:
        return False
    if str(info.get("error_code") or "") in DELIVERY_ROOT_CAUSE_ERROR_CODES:
        return True
    text = " ".join(str(info.get(k) or "") for k in
                    ("message", "upstream_message", "reason"))
    return (DELIVERY_NOT_DELIVERED_PREFIX in text
            or DELIVERY_QUERY_TIMEOUT_MARKER in text
            or "交付未核验" in text)


def apply_missing_tasks_complete(info, *, messages, exit_code, agent_type) -> dict:
    if not info:
        return info
    if str(info.get("error_type") or "") == MISSING_TASKS_COMPLETE:
        return info
    if _is_delivery_root_cause(info):
        return info
    if str(agent_type or "").lower() not in _CHECK_AGENT_TYPES:
        return info
    if not _is_failure_exit(exit_code):
        return info
    if not messages:
        return info
    if count_tasks_complete_calls(messages) > 0:
        return info
    summary = last_agent_message(messages)
    original_type = str(info.get("error_type") or "")
    original_message = str(info.get("message") or "")
    enriched = dict(info)
    enriched["error_type"] = MISSING_TASKS_COMPLETE
    enriched["error_kind"] = ERROR_KIND_MISSING_TASKS_COMPLETE
    enriched["task_complete_calls"] = 0
    if summary:
        enriched["last_agent_message"] = summary
        enriched["message"] = summary
    if original_type and original_type != MISSING_TASKS_COMPLETE \
            and not str(enriched.get("upstream_error_type") or "").strip():
        enriched["upstream_error_type"] = original_type
    if original_message and original_message != enriched.get("message"):
        enriched["upstream_message"] = original_message
    return enriched


def annotate_result(result: str, info) -> str:
    if not info or str(info.get("error_type") or "") != MISSING_TASKS_COMPLETE:
        return result
    if MISSING_TASKS_COMPLETE in str(result or ""):
        return result
    label = info.get("phase_label") or info.get("phase") or ""
    head = f"[{MISSING_TASKS_COMPLETE}/{label}] 未调用 tasks complete 收尾"
    summary = str(info.get("last_agent_message") or "")
    tail = str(result or "").strip()
    if summary and summary not in tail:
        head = f"{head}：{summary}"
    return f"{head}｜{tail}" if tail else head
