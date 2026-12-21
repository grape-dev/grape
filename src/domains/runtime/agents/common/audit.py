from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol


class AuditKind(Enum):
    SANDBOX_ACCESS = "sandbox_access"
    NETWORK_DECISION = "network_decision"
    CREDENTIAL_INJECT = "credential_inject"
    COMMAND_GUARD = "command_guard"
    POLICY_DECISION = "policy_decision"
    SECURITY_ALERT = "security_alert"


@dataclass
class AuditEvent:
    ts: str
    task_id: str
    kind: AuditKind
    outcome: str
    host: str = ""
    method: str = ""
    path: str = ""
    detail: dict = field(default_factory=dict)


class AuditListener(Protocol):

    def log(self, event: AuditEvent) -> None:
        ...


class NullAuditLogger:

    def log(self, event: AuditEvent) -> None:
        pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|credential|authorization|cookie|api[_-]?key|private[_-]?key)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api[_-]?key|authorization)\s*[:=]\s*[^\s,;]+"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:sk|ghp|gho|ghs|glpat|xoxb|xoxp|AKIA)[A-Za-z0-9_-]{8,}\b")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

# 五源注释（审计字段截断上限）：
#   1. 取值来源：本批新增（安全审计脱敏上限），非既有配置迁移
#   2. 上游约束：无，审计写入本地 JSONL，不向外部协议透传长度
#   3. 影响面：过短→请求/异常定位信息被截断；过长→单条 JSONL 体积膨胀
#   4. 回退路径：改值须发版，无 env 覆盖
#   5. 定案证据：<undecided: 需要单条审计记录可接受体积与请求文本/任务标识长度分布测量>
# 当前 500 / 200 为临时工作值，登记见 docs/security/untrusted-prompt-pending-values.md。
AUDIT_TEXT_MAX_LEN = 500  # <undecided: pending-values>
AUDIT_TASK_ID_MAX_LEN = 200  # <undecided: pending-values>


def anonymize_task_id(value) -> str:
    return anonymize_text(value, AUDIT_TASK_ID_MAX_LEN)


def anonymize_text(value, max_len: int = AUDIT_TEXT_MAX_LEN) -> str:
    """Mask credentials, identities and internal addresses before logging."""
    text = _CONTROL_RE.sub("", str(value or "")).replace("\r", " ").replace("\n", " ")
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _KV_SECRET_RE.sub(r"\1=[REDACTED]", text)
    text = _JWT_RE.sub("[jwt]", text)
    text = _TOKEN_PREFIX_RE.sub("[REDACTED]", text)
    text = _EMAIL_RE.sub("[email]", text)
    text = _IPV4_RE.sub("[ip]", text)
    if len(text) > max_len:
        suffix = "...[truncated]"
        if max_len <= len(suffix):
            text = suffix[:max(0, max_len)]
        else:
            text = text[:max_len - len(suffix)] + suffix
    return text


def anonymize_detail(value):
    """Recursively anonymize audit detail values without leaking secrets."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[k] = "[REDACTED]"
            else:
                out[k] = anonymize_detail(v)
        return out
    if isinstance(value, (list, tuple)):
        return [anonymize_detail(v) for v in value]
    if isinstance(value, str):
        return anonymize_text(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return anonymize_text(str(value))
