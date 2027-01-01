"""Issue-create fields ``priority`` / ``issue_type`` shared by both create paths.

GitCode carries them as ``issue_severity`` (the configured priority id as text)
and ``issue_type``. A provider that declares no native mapping rejects the field
before the write, so an unsupported field never lands as a silently ignored key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .providers import native_field_for, translate_inbound

PRIORITY = "priority"
ISSUE_TYPE = "issue_type"
ISSUE_BODY = "body"

# B2 env-required placeholder: vendor limit pending confirmation (see
# docs/issue-7926/pending-values.md); unset/invalid skips the client-side limit.
def _issue_type_max_len() -> int | None:
    raw = os.environ.get("GRAPE_ISSUE_TYPE_MAX_LEN")
    if raw is None or not str(raw).strip():
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


class IssueFieldError(ValueError):
    """A create-field value cannot be forwarded as requested."""

    def __init__(self, field: str, message: str, code: str = "invalid_issue_field"):
        self.field = field
        self.code = code
        super().__init__(message)


def _absent(value) -> bool:
    return value is None or value == ""


def normalize_priority(value):
    """Return the priority id as int; ``None`` means the field was omitted."""
    if _absent(value):
        return None
    if isinstance(value, bool):
        raise IssueFieldError(PRIORITY, "priority 必须是正整数（企业空间已配置的优先级 ID）")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise IssueFieldError(PRIORITY, "priority 必须是正整数（企业空间已配置的优先级 ID）")
        number = int(text)
    else:
        raise IssueFieldError(PRIORITY, "priority 必须是正整数（企业空间已配置的优先级 ID）")
    if number < 1:
        raise IssueFieldError(PRIORITY, "priority 必须 >= 1（企业空间已配置的优先级 ID）")
    return number


def normalize_issue_type(value):
    """Return the trimmed type name; ``""`` means the field was omitted."""
    if _absent(value):
        return ""
    if not isinstance(value, str):
        raise IssueFieldError(ISSUE_TYPE, "issue_type 必须是非空字符串（企业空间已配置的 Issue 类型名称）")
    text = value.strip()
    if not text:
        raise IssueFieldError(ISSUE_TYPE, "issue_type 不能为空（企业空间已配置的 Issue 类型名称）")
    _max_len = _issue_type_max_len()
    if _max_len is not None and len(text) > _max_len:
        raise IssueFieldError(ISSUE_TYPE, f"issue_type 不能超过 {_max_len} 个字符")
    return text


def normalize_issue_fields(priority=None, issue_type=None) -> tuple:
    return normalize_priority(priority), normalize_issue_type(issue_type)


def _assert_supported(provider: str, priority, issue_type) -> None:
    if priority is not None and not native_field_for(provider, "issues", "create", PRIORITY):
        raise IssueFieldError(
            PRIORITY,
            f"平台 {provider} 的 Issue 创建不支持 priority；已拒绝，避免静默落默认值",
            code="unsupported_issue_field")
    if issue_type and not native_field_for(provider, "issues", "create", ISSUE_TYPE):
        raise IssueFieldError(
            ISSUE_TYPE,
            f"平台 {provider} 的 Issue 创建不支持 issue_type；已拒绝，避免静默落默认值",
            code="unsupported_issue_field")


def validate_issue_fields(provider: str, priority=None, issue_type=None) -> tuple:
    """Normalize both fields and verify the provider can carry them."""
    priority, issue_type = normalize_issue_fields(priority, issue_type)
    _assert_supported(provider, priority, issue_type)
    return priority, issue_type


def _native_from_validated(provider: str, priority, issue_type) -> dict:
    neutral = {}
    if priority is not None:
        neutral[PRIORITY] = priority
    if issue_type:
        neutral[ISSUE_TYPE] = issue_type
    if not neutral:
        return {}
    return translate_inbound(provider, "issues", "create", neutral, {})


def prepare_issue_create_fields(provider: str, priority=None, issue_type=None) -> tuple:
    """Normalize/validate once and return ``(priority, issue_type, native_fields)``."""
    priority, issue_type = validate_issue_fields(provider, priority, issue_type)
    return priority, issue_type, _native_from_validated(provider, priority, issue_type)


def issue_create_native_fields(provider: str, priority=None, issue_type=None) -> dict:
    """Map validated fields to provider-native create-body keys."""
    return prepare_issue_create_fields(provider, priority, issue_type)[2]


def issue_field_not_applied_detail(issue_number, problems) -> dict:
    """422 body for a created issue whose requested fields did not persist."""
    return {
        "code": 422,
        "error_code": "issue_field_not_applied",
        "message": (f"Issue #{issue_number} 已创建，但 priority/issue_type "
                    f"未按请求落库（上游返回成功却未持久化）：{problems}"),
        "created": True,
        "issue_number": issue_number,
        "fields": problems,
    }


def verify_issue_create_fields(readback, priority=None, issue_type=None) -> dict | None:
    """Compare an upstream issue readback with the requested fields.

    Returns ``None`` when every requested field landed, otherwise a per-field
    ``{"requested": ..., "actual": ...}`` map. A non-dict readback is reported as
    ``{"readback": "unavailable"}`` so the caller can decide whether to degrade.
    """
    if not isinstance(readback, dict) or readback.get("error"):
        return {"readback": "unavailable"}
    problems = {}
    if priority is not None:
        raw = readback.get("priority")
        try:
            actual = int(raw)
        except (TypeError, ValueError):
            actual = raw
        if actual != priority:
            problems[PRIORITY] = {"requested": priority, "actual": raw}
    if issue_type:
        actual = str(readback.get("issue_type") or "")
        if actual != issue_type:
            problems[ISSUE_TYPE] = {"requested": issue_type, "actual": actual}
    return problems or None


def classify_issue_create_readback(readback, priority=None, issue_type=None) -> tuple:
    """Return ``(problems, unavailable)`` for a create-field readback.

    ``problems`` is the per-field mismatch map when values did not persist; it is
    ``None`` both when everything landed and when readback is unavailable (then
    ``unavailable`` is True and the caller only logs a warning).
    """
    problems = verify_issue_create_fields(readback, priority, issue_type)
    if problems and problems.get("readback") == "unavailable":
        return None, True
    return problems or None, False


def extract_issue_body(readback) -> tuple:
    if not isinstance(readback, dict) or readback.get("error"):
        return None, False
    for key in (ISSUE_BODY, "description"):
        if key in readback:
            return str(readback.get(key) or ""), True
    return None, False


def normalize_issue_body(text) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("<!-- grape-auto-comment -->", "")
    return "\n".join(line.rstrip() for line in value.split("\n")).strip()


def classify_issue_body_readback(readback, sent_body) -> tuple:
    actual, present = extract_issue_body(readback)
    if not present:
        return None, True
    expected = normalize_issue_body(sent_body)
    got = normalize_issue_body(actual)
    if not expected:
        return None, False
    if not got:
        return {
            "field": ISSUE_BODY,
            "reason": "empty",
            "requested_chars": len(expected),
            "actual_chars": 0,
        }, False
    if got != expected:
        return {
            "field": ISSUE_BODY,
            "reason": "mismatch",
            "requested_chars": len(expected),
            "actual_chars": len(got),
        }, False
    return None, False


@dataclass
class IssueCreateVerification:
    field_problem: dict | None = None
    body_problem: dict | None = None
    body_compensated: bool = False
    readback_unavailable: bool = False


def verify_issue_create_result(
    issue_number,
    *,
    sent_body,
    priority=None,
    issue_type=None,
    read_issue,
    update_body,
    warn,
) -> IssueCreateVerification:
    """Read back a created issue, verify requested fields/body, compensate body once.

    ``read_issue`` and ``update_body`` are provider-side callbacks supplied by the
    caller; ``warn`` records non-fatal readback degradation. An unavailable
    readback follows the Issue #7088 contract: log a warning and keep the create
    result rather than claiming the field/body failed to persist.
    """
    report = IssueCreateVerification()
    try:
        readback = read_issue()
    except Exception as exc:
        report.readback_unavailable = True
        warn(f"readback unavailable #{issue_number}: {exc}")
        return report
    if priority is not None or issue_type:
        field_problem, field_unavailable = classify_issue_create_readback(
            readback, priority, issue_type)
        if field_unavailable:
            warn(f"field readback unavailable #{issue_number}")
        report.field_problem = field_problem
    if normalize_issue_body(sent_body):
        body_problem, body_unavailable = classify_issue_body_readback(readback, sent_body)
        if body_unavailable:
            warn(f"body readback unavailable #{issue_number}")
            return report
        if body_problem:
            try:
                update_body()
            except Exception as exc:
                warn(f"body compensation failed #{issue_number}: {exc}")
                report.body_problem = body_problem
                return report
            report.body_compensated = True
            try:
                after = read_issue()
            except Exception as exc:
                warn(f"body compensation readback unavailable #{issue_number}: {exc}")
                report.body_problem = body_problem
                return report
            compensated_problem, compensated_unavailable = classify_issue_body_readback(
                after, sent_body)
            if compensated_unavailable:
                warn(f"body compensation readback unavailable #{issue_number}")
                compensated_problem = body_problem
            report.body_problem = compensated_problem
    return report


def issue_body_not_applied_detail(issue_number, problem, *, compensated: bool = False) -> dict:
    reason = (problem or {}).get("reason") or "empty"
    attempted = "已尝试补偿写入但仍" if compensated else ""
    return {
        "code": 422,
        "error_code": "issue_body_not_applied",
        "message": (f"Issue #{issue_number} 已创建，但正文未按任务描述落库"
                    f"（{attempted}不一致，reason={reason}）；"
                    "请使用 issues update 写入正文，或人工核对平台建单字段映射。"),
        "created": True,
        "issue_number": issue_number,
        "field": ISSUE_BODY,
        "problem": problem or {},
        "compensated": bool(compensated),
    }
