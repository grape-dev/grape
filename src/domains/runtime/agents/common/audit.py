from __future__ import annotations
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
