from __future__ import annotations
import logging

from src.domains.runtime.agents.common.audit import AuditListener, NullAuditLogger, AuditEvent, AuditKind, now_iso
from .guard.prompt_injection import PromptInjectionDetector, NullPromptInjectionDetector, InjectionResult
from .guard.command_guard import CommandGuard, NullCommandGuard, GuardResult
from .types import Decision, InputDecision

log = logging.getLogger("devops-bot")


class PolicyManager:

    def __init__(self, *,
                 detector: PromptInjectionDetector = NullPromptInjectionDetector(),
                 guard: CommandGuard = NullCommandGuard(),
                 audit: AuditListener = NullAuditLogger()):
        self._detector = detector
        self._guard = guard
        self._audit = audit

    def check_input(self, user_input: str, task_id: str = "") -> InjectionResult:
        try:
            result = self._detector.check(user_input)
        except Exception as e:
            log.error(f"prompt injection detector error, fail-closed: {e}")
            result = InjectionResult(decision=InputDecision.DENY, score=-1.0,
                                     detail=f"detector error (fail-closed): {e}")
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=task_id,
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail={"check": "prompt_injection", "score": -1.0,
                        "detail": f"detector error: {e}"}))
        if result.decision is InputDecision.DENY:
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=task_id,
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail={"check": "prompt_injection", "score": result.score,
                        "detail": result.detail}))
        return result

    def check_command(self, cmd: list[str], task_id: str = "") -> GuardResult:
        try:
            result = self._guard.check(cmd)
        except Exception as e:
            log.error(f"command guard error, fail-closed: {e}")
            result = GuardResult(decision=Decision.DENY, cmd=[], reason=f"guard error (fail-closed): {e}")
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=task_id,
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail={"check": "command_guard", "reason": f"guard error: {e}"}))
        if result.decision is Decision.DENY:
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=task_id,
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail={"check": "command_guard", "reason": result.reason}))
        return result

    @property
    def is_null(self) -> bool:
        return (isinstance(self._detector, NullPromptInjectionDetector)
                and isinstance(self._guard, NullCommandGuard))
