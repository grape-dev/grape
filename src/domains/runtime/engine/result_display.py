from __future__ import annotations

import copy
import json

RESULT_FIELDS = (
    "actions",
    "artifacts",
    "next_step",
    "issue_summary",
    "conclusion",
    "verdict",
    "test_evidence",
)
SUMMARY_FIELDS = ("conclusion", "issue_summary")
SUMMARY_LIST_FIELDS = ("actions", "artifacts")


def _string_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if value is None:
        return []
    text = str(value).strip()
    return [text] if text else []


def _structured_summary(parsed: dict) -> str:
    for key in SUMMARY_FIELDS:
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in SUMMARY_LIST_FIELDS:
        items = _string_list(parsed.get(key))
        if items:
            return "\n".join(items)
    return ""


def normalize_chat_result(result_text: str) -> tuple[str, dict | None]:
    raw = str(result_text or "")
    if not raw.strip():
        return "", None
    from src.domains.runtime.event_store import parse_agent_output_json

    parsed = parse_agent_output_json(raw)
    if not isinstance(parsed, dict):
        text = raw.replace("```json", "").replace("```", "").strip()
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                candidate = json.loads(text[start:end + 1])
            except (TypeError, ValueError):
                candidate = None
            if isinstance(candidate, dict):
                parsed = candidate
    if not isinstance(parsed, dict) or not any(key in parsed for key in RESULT_FIELDS):
        return raw, None
    return _structured_summary(parsed), copy.deepcopy(parsed)