from __future__ import annotations

import json
import os as _b2_os
import re

from src.domains.runtime.engine.finish_reason_terms import FINISH_COMPLETED_WITH_ERRORS

OUTCOME_VALID = "valid"
OUTCOME_FAILED = "failed"
OUTCOME_BLOCKED = "blocked"
OUTCOME_EMPTY = "empty_delivery"
OUTCOME_POST_ERROR = FINISH_COMPLETED_WITH_ERRORS

CODE_STRUCTURE_INVALID = "RESULT_STRUCTURE_INVALID"
CODE_UNRELATED_OUTPUT = "RESULT_UNRELATED_OUTPUT"
CODE_EMPTY_DELIVERY = "RESULT_EMPTY_DELIVERY"
CODE_POST_UPSTREAM_ERROR = "RESULT_POST_UPSTREAM_ERROR"
RESULT_VALIDITY_CODES = (CODE_STRUCTURE_INVALID, CODE_UNRELATED_OUTPUT, CODE_EMPTY_DELIVERY)

DELIVERY_AGENT_TYPES = ("coding", "issue", "qa", "sre")

CODE_DELIVERY_AGENT_TYPES = ("coding", "qa")

KNOWN_OUTPUT_FIELDS = (
    "actions", "conclusion", "artifacts", "next_step", "issue_summary", "test_evidence",
    "verdict", "blocked_reason", "resume_entry",
)

_FIELD_TYPES = {
    "actions": list,
    "conclusion": str,
    "artifacts": list,
    "next_step": str,
    "issue_summary": str,
    "verdict": str,
    "blocked_reason": str,
    "resume_entry": str,
}

ZERO_DELIVERY_CATEGORIES = ("empty_delivery", "result_invalid", "result_blocked")

_JSON_START_RE = re.compile(r"^\{")

_POST_ERROR_RE = re.compile(
    r"^(?:[\s\[\({\uff08\u3010\"']*)"
    r"(?:[^\n:\uff1a]{0,60}?(?:error|failed|failure|exception|fatal|"
    r"\u9519\u8bef|\u5931\u8d25|\u5f02\u5e38)"
    r"[^\n:\uff1a]{0,50}?\s*[:\uff1a\-]?\s*)?"
    r"(?:"
    r"(?:(?:http|https)(?:\s+status)?|status[\s_]?code"
    r"|response[\s_]?code|http\s+error)"
    r"\s*[:=]?\s*50[0234]\b"
    r"|50[0234]\b[\s\S]{0,40}(?:bad\s*gateway|service\s*unavailable"
    r"|gateway\s*timeout|internal\s*server\s*error)"
    r"|(?:bad\s*gateway|service\s*unavailable|gateway\s*timeout"
    r"|internal\s*server\s*error)\b"
    r"|(?:upstream|provider|service|server)\s+(?:is\s+)?"
    r"(?:unavailable|bad\s*gateway|gateway\s*timeout)\b"
    r"|(?:circuit\s*(?:breaker)?\s*(?:is\s+)?open|circuit_open)\b"
    r"|(?:credential|\u51ed\u636e)[\s\S]{0,60}"
    r"(?:circuit|503|service\s*unavailable|\u7194\u65ad)"
    r"|\u7194\u65ad(?:\u5df2)?(?:\u6253\u5f00|\u5f00\u542f)"
    r"|(?:\u5df2)?(?:\u6253\u5f00|\u5f00\u542f|\u89e6\u53d1)\s*\u7194\u65ad"
    r"|(?:result_post_upstream_error|result_post_failed)\b"
    r")",
    re.I)
_POST_ERROR_SUCCESS_RE = re.compile(
    r"(?:\u5df2\u5b8c\u6210|\u5df2\u4fee\u590d|\u5df2\u6062\u590d|\u5df2\u901a\u8fc7|\u5df2\u89e3\u51b3|\u5df2\u5904\u7406|\u5df2\u5b9a\u4f4d|\u5df2\u5207\u6362|\u5df2\u91cd\u8bd5|"
    r"\u5df2\u81ea\u52a8|\u81ea\u52a8\u6062\u590d|\u81ea\u52a8\u91cd\u8bd5|\u81ea\u52a8\u5207\u6362|\u91cd\u8bd5\u540e\u6b63\u5e38|\u6062\u590d\u6b63\u5e38|\u91cd\u8bd5\u6210\u529f|"
    r"\u4fee\u590d\u5b8c\u6210|\u5ba1\u67e5\u901a\u8fc7|\u7ed3\u8bba\s*[:\uff1a]"
    r"|\b(?:fixed|resolved|recovered|succeeded|now\s+works)\b)",
    re.I)
_POST_ERROR_NEGATION_RE = re.compile(
    r"(?:\u672a|\u5c1a\u672a|\u6ca1\u6709|\u65e0\u6cd5|\u672a\u80fd|\u5e76\u975e|\u4e0d|\u6ca1"
    r"|\b(?:not|never|no|without)\b)\s*$",
    re.I)
_CREDENTIAL_CIRCUIT_RE = re.compile(
    r"(?:circuit\s*(?:breaker)?\s*(?:is\s+)?open[\s\S]{0,40}credential"
    r"|credential[\s\S]{0,40}circuit\s*(?:breaker)?"
    r"|(?:credential|凭据)[\s\S]{0,60}(?:503|service\s*unavailable|熔断))",
    re.I)
_POST_ERROR_MAX_LEN = int(
    _b2_os.environ.get("GRAPE_POST_ERROR_MAX_LEN", "600") or "600")


def _has_success_assertion(text: str) -> bool:
    for match in _POST_ERROR_SUCCESS_RE.finditer(text):
        prefix = text[max(0, match.start() - 16):match.start()]
        if _POST_ERROR_NEGATION_RE.search(prefix):
            continue
        return True
    return False


def classify_completion_write_error(result_text) -> dict | None:
    text = str(result_text or "").strip()
    if not text or len(text) > _POST_ERROR_MAX_LEN:
        return None
    if _has_success_assertion(text):
        return None
    if not _POST_ERROR_RE.search(text):
        return None
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
    return {
        "error_code": CODE_POST_UPSTREAM_ERROR,
        "outcome": OUTCOME_POST_ERROR,
        "message": first[:300],
        "reason": first[:300],
        "credential_circuit": bool(_CREDENTIAL_CIRCUIT_RE.search(text)),
    }


def error_entries(entries) -> list:
    if isinstance(entries, str):
        text = entries.strip()
        if text[:1] in "[{":
            try:
                entries = json.loads(text)
            except (TypeError, ValueError):
                pass
    if isinstance(entries, dict):
        return [entries]
    if isinstance(entries, (list, tuple, set)):
        return list(entries)
    return [entries] if entries is not None else []


def is_completion_write_error_category(value) -> bool:
    return str(value or "").strip().lower() == OUTCOME_POST_ERROR


def has_completion_write_error_signal(*, failure_category="", result_text="",
                                      errors=None, failure_info=None) -> bool:
    if is_completion_write_error_category(failure_category):
        return True
    info = failure_info if isinstance(failure_info, dict) else {}
    if is_completion_write_error_category(info.get("finish_reason")):
        return True
    if info.get("error_code") == CODE_POST_UPSTREAM_ERROR:
        return True
    for entry in error_entries(errors):
        if (isinstance(entry, dict)
                and entry.get("error_code") == CODE_POST_UPSTREAM_ERROR):
            return True
    return bool(classify_completion_write_error(result_text))


def _issue_number(issue_id) -> int:
    text = str(issue_id or "").strip().lstrip("#")
    if not text or text.lower().startswith("pr"):
        return 0
    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def _pr_number_of(issue_id, pr_number) -> int:
    try:
        if pr_number:
            return int(pr_number)
    except (TypeError, ValueError):
        pass
    text = str(issue_id or "").strip().lstrip("#").lower()
    if text.startswith("pr"):
        m = re.match(r"pr[_\-]?(\d+)", text)
        if m:
            return int(m.group(1))
    return 0


def _mentions_identity(text: str, issue_number: int, pr_number: int, branch: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    for num in (issue_number, pr_number):
        if num and re.search(rf"(?<!\d)#?{num}(?![0-9])", low):
            return True
    b = (branch or "").strip().lower()
    return bool(b) and b in low


def _strip_code_fence(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _find_json_document(text: str):
    s = _strip_code_fence(text)
    if not s:
        return None, "", False
    try:
        obj = json.loads(s)
    except (TypeError, ValueError) as full_err:
        err = str(full_err)
    else:
        return obj, "", isinstance(obj, (dict, list))
    if s[0] == "[":
        return None, err, False
    start = next((i for i, ch in enumerate(s) if ch in "{["), -1)
    if start < 0:
        return None, err, False
    try:
        obj, _end = json.JSONDecoder().raw_decode(s[start:])
    except (TypeError, ValueError):
        return None, err, bool(_JSON_START_RE.match(s))
    return obj, "", True


def _looks_like_json(text: str) -> bool:
    return _find_json_document(text)[2]


def _parse_json_document(text: str):
    obj, err, found = _find_json_document(text)
    if obj is None or not found:
        return None, err
    return obj, ""


def validate_structured_output_schema(output) -> dict:
    if output is None:
        return {"ok": True, "reason": ""}
    if not isinstance(output, dict):
        return {"ok": False, "reason": f"结构化输出应为对象，实际 {type(output).__name__}"}
    for field, expected in _FIELD_TYPES.items():
        if (field in output and output[field] is not None
                and not isinstance(output[field], expected)):
            return {"ok": False,
                    "reason": f"字段 {field} 期望 {expected.__name__}，"
                              f"实际 {type(output[field]).__name__}"}
    return {"ok": True, "reason": ""}


def _result(outcome: str, code: str, reason: str, valid: bool) -> dict:
    return {"applies": True, "valid": valid, "outcome": outcome,
            "code": code, "reason": reason}


def assess_result_validity(result_text, *, issue_id="", pr_number=None, branch="",
                           structured_output=None, agent_type="",
                           skip_identity: bool = False,
                           a2a_handoff_ok: bool = False) -> dict:
    issue_number = _issue_number(issue_id)
    pr = _pr_number_of(issue_id, pr_number)
    has_identity = bool(issue_number or pr or (branch or "").strip())
    _agent = (agent_type or "").strip().lower()
    _handoff_released = a2a_handoff_ok and _agent not in CODE_DELIVERY_AGENT_TYPES
    check_identity = (has_identity and not skip_identity and not _handoff_released)

    if structured_output is not None:
        schema = validate_structured_output_schema(structured_output)
        if not schema["ok"]:
            return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                           f"结构化收尾字段损坏：{schema['reason']}", False)
        _text = str(result_text or "").strip()
        if check_identity and not _mentions_identity(_text, issue_number, pr, branch):
            return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                           "结构化收尾字段存在但与本单编号/分支无关联，疑似输出退化",
                           False)
        return _result(OUTCOME_VALID, "", "", True)

    text = str(result_text or "").strip()
    if not text:
        if (agent_type or "").strip().lower() in DELIVERY_AGENT_TYPES:
            return _result(OUTCOME_EMPTY, CODE_EMPTY_DELIVERY,
                           "任务收尾结果为空，exit 0 但零有效交付", False)
        return _result(OUTCOME_VALID, "", "", True)

    if _looks_like_json(text):
        obj, err = _parse_json_document(text)
        if err:
            return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                           f"疑似结构化输出但 JSON 解析失败：{err[:160]}", False)
        if isinstance(obj, dict) and any(k in obj for k in KNOWN_OUTPUT_FIELDS):
            schema = validate_structured_output_schema(obj)
            if not schema["ok"]:
                return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                               f"结构化收尾字段损坏：{schema['reason']}", False)
            if check_identity and not _mentions_identity(text, issue_number, pr, branch):
                return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                               "结构化收尾字段存在但与本单编号/分支无关联，疑似输出退化",
                               False)
            return _result(OUTCOME_VALID, "", "", True)
        if check_identity and not _mentions_identity(text, issue_number, pr, branch):
            return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                           "结果为 JSON 文档但与本单编号/分支无关联，疑似输出退化", False)
        return _result(OUTCOME_VALID, "", "", True)

    if (agent_type or "").strip().lower() in DELIVERY_AGENT_TYPES:
        from src.domains.runtime.pipeline.dispatch_closure import is_opening_only
        if is_opening_only(text):
            return _result(OUTCOME_EMPTY, CODE_EMPTY_DELIVERY,
                           "任务结果仅为开场白/计划句，无实际产出", False)

    return _result(OUTCOME_VALID, "", "", True)


def is_result_invalid(result) -> bool:
    return bool(result) and result.get("valid") is False


def result_validity_demotion(result) -> dict:
    r = result or {}
    outcome = r.get("outcome") or ""
    if outcome == OUTCOME_BLOCKED:
        return {"task_status": "blocked", "failure_category": "result_blocked"}
    if outcome == OUTCOME_EMPTY:
        return {"task_status": "failed", "failure_category": "empty_delivery"}
    return {"task_status": "failed", "failure_category": "result_invalid"}


def result_validity_error_entry(result, skill: str = "") -> dict:
    r = result or {}
    return {"error_code": r.get("code") or "",
            "code": r.get("outcome") or "",
            "message": r.get("reason") or "",
            "skill": skill or ""}


def result_validity_message(result) -> str:
    r = result or {}
    labels = {
        OUTCOME_FAILED: "结果结构损坏",
        OUTCOME_BLOCKED: "结果疑似与本单无关",
        OUTCOME_EMPTY: "零有效交付",
    }
    label = labels.get(r.get("outcome") or "", "结果无效")
    return f"⚠️ {label}（{r.get('code') or r.get('outcome') or 'invalid'}）：{r.get('reason') or ''}"


def zero_delivery_categories() -> tuple:
    return ZERO_DELIVERY_CATEGORIES
