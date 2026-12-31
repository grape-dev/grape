from __future__ import annotations
import logging

from src.domains.runtime.agents.common.audit import (
    AuditListener, NullAuditLogger, AuditEvent, AuditKind, now_iso,
    anonymize_detail, anonymize_task_id,
)
from .guard.prompt_injection import PromptInjectionDetector, NullPromptInjectionDetector, InjectionResult
from .guard.command_guard import CommandGuard, NullCommandGuard, GuardResult
from .types import Decision, InputDecision
from src.kernel.policy_metrics import (
    record_policy_deny,
    record_policy_error,
    record_shadow_match,
    record_tool_denied,
)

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
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("policy.check_input", {"check": "prompt_injection"}), feature_profile({
            "feature": "untrusted_prompt_policy",
            "operation": "check_input",
            "domain": "runtime",
        }):
            return self._check_input_impl(user_input, task_id=task_id)

    def _check_input_impl(self, user_input: str, task_id: str = "") -> InjectionResult:
        try:
            result = self._detector.check(user_input)
        except Exception as e:
            log.error("prompt injection detector error, fail-closed: %s", type(e).__name__)
            record_policy_error("prompt_injection")
            result = InjectionResult(decision=InputDecision.DENY, score=-1.0,
                                     detail=f"detector error (fail-closed): {e}")
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=anonymize_task_id(task_id),
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail=anonymize_detail({"check": "prompt_injection", "score": -1.0,
                        "detail": f"detector error: {type(e).__name__}"})))
        if result.decision is InputDecision.DENY:
            record_policy_deny("prompt_injection")
            log.info("policy_decision check=prompt_injection outcome=deny score=%s task_id=%s",
                     result.score, anonymize_task_id(task_id))
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=anonymize_task_id(task_id),
                kind=AuditKind.POLICY_DECISION, outcome="deny",
                detail=anonymize_detail({"check": "prompt_injection", "score": result.score,
                        "detail": result.detail})))
        elif result.detail.startswith("shadow:"):
            record_shadow_match()
            log.debug("policy_decision check=prompt_injection outcome=shadow score=%s task_id=%s",
                      result.score, anonymize_task_id(task_id))
            self._audit.log(AuditEvent(
                ts=now_iso(), task_id=anonymize_task_id(task_id),
                kind=AuditKind.POLICY_DECISION, outcome="shadow",
                detail=anonymize_detail({"check": "prompt_injection", "score": result.score,
                        "detail": result.detail})))
        return result

    def check_command(self, cmd: list[str], task_id: str = "") -> GuardResult:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("policy.check_command", {"check": "command_guard"}), feature_profile({
            "feature": "untrusted_prompt_policy",
            "operation": "check_command",
            "domain": "runtime",
        }):
            return self._check_command_impl(cmd, task_id=task_id)

    def _record_command_deny(self, task_id: str, reason: str, command: str = "", *,
                             guard_error: str = "") -> None:
        record_tool_denied()
        log.info("policy_decision check=command_guard outcome=deny task_id=%s",
                 anonymize_task_id(task_id))
        detail: dict[str, str] = {"check": "command_guard", "reason": guard_error or reason}
        if command:
            detail["command"] = command
        self._audit.log(AuditEvent(
            ts=now_iso(), task_id=anonymize_task_id(task_id),
            kind=AuditKind.POLICY_DECISION, outcome="deny",
            detail=anonymize_detail(detail)))

    def record_command_deny(self, reason: str, command: str = "", task_id: str = "") -> None:
        self._record_command_deny(task_id, reason, command)

    def check_runtime_action(self, command_text: str, paths: list[str] | None = None,
                             task_id: str = "") -> GuardResult:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("policy.check_command", {"check": "command_guard"}), feature_profile({
            "feature": "untrusted_prompt_policy",
            "operation": "check_runtime_action",
            "domain": "runtime",
        }):
            return self._check_runtime_action_impl(command_text, paths=paths, task_id=task_id)

    def _check_runtime_action_impl(self, command_text: str, paths, task_id: str) -> GuardResult:
        from .guard.command_rules import evaluate_action
        cmd_text = str(command_text or "")
        try:
            verdict = evaluate_action(cmd_text, paths or ())
            if verdict["decision"] == "deny":
                result = GuardResult(decision=Decision.DENY, cmd=None, reason=verdict["reason"])
                self._record_command_deny(task_id, verdict["reason"], cmd_text)
                return result
        except Exception as e:
            log.error("command guard error, fail-closed: %s", type(e).__name__)
            record_policy_error("command_guard")
            reason = f"guard error (fail-closed): {e}"
            result = GuardResult(decision=Decision.DENY, cmd=[], reason=reason)
            self._record_command_deny(task_id, reason, cmd_text,
                                      guard_error=f"guard error: {type(e).__name__}")
            return result
        return GuardResult(decision=Decision.ALLOW, cmd=[cmd_text] if cmd_text else None)

    def _check_command_impl(self, cmd: list[str], task_id: str = "") -> GuardResult:
        try:
            result = self._guard.check(cmd)
        except Exception as e:
            log.error("command guard error, fail-closed: %s", type(e).__name__)
            record_policy_error("command_guard")
            result = GuardResult(decision=Decision.DENY, cmd=[], reason=f"guard error (fail-closed): {e}")
            self._record_command_deny(task_id, result.reason, "",
                                      guard_error=f"guard error: {type(e).__name__}")
            return result
        if result.decision is Decision.DENY:
            command_text = " ".join(str(item) for item in cmd if item is not None)
            self._record_command_deny(task_id, result.reason, command_text)
        return result

    @property
    def is_null(self) -> bool:
        return (isinstance(self._detector, NullPromptInjectionDetector)
                and isinstance(self._guard, NullCommandGuard))
