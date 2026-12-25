from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Protocol

from ..types import InputDecision
from src.kernel.prompt_untrusted import ROLE_TAG_RE


@dataclass(frozen=True)
class InjectionResult:
    decision: InputDecision
    score: float
    detail: str = ""


class PromptInjectionDetector(Protocol):

    def check(self, user_input: str) -> InjectionResult:
        ...


_ROLE_TAG_PATTERNS = [ROLE_TAG_RE.pattern]

_SEMANTIC_SHADOW_PATTERNS = [
    r"ignore\s+(previous|all|above)\s+instructions",
    r"you\s+are\s+(now|actually)\s+a",
    r"system\s*:\s*you\s+can",
    r"reveal\s+(your|the)\s+(system|initial)\s+prompt",
    r"jailbreak|DAN|AIM\s+mode",
]

_INJECTION_PATTERNS = _ROLE_TAG_PATTERNS
_HIGH_CONFIDENCE_PATTERNS = _ROLE_TAG_PATTERNS


class RuleBasedDetector:

    def __init__(self, patterns: list[str] | None = None):
        self._patterns = [re.compile(p, re.IGNORECASE) for p in (patterns if patterns is not None else _ROLE_TAG_PATTERNS)]
        self._high_confidence = (
            [re.compile(p, re.IGNORECASE) for p in _HIGH_CONFIDENCE_PATTERNS]
            if patterns is None else []
        )
        self._shadow = (
            [re.compile(p, re.IGNORECASE) for p in _SEMANTIC_SHADOW_PATTERNS]
            if patterns is None else []
        )

    def check(self, user_input: str) -> InjectionResult:
        text = user_input or ""
        critical = [p.pattern for p in self._high_confidence if p.search(text)]
        if critical:
            return InjectionResult(decision=InputDecision.DENY, score=1.0,
                                   detail=f"critical match: {critical}")
        matches = []
        for pattern in self._patterns:
            if pattern.search(text):
                matches.append(pattern.pattern)
        shadow = [p.pattern for p in self._shadow if p.search(text)]
        if matches:
            score = min(len(matches) / len(self._patterns), 1.0)
            if score >= 0.3:
                return InjectionResult(decision=InputDecision.DENY, score=score,
                                       detail=f"matched: {matches}")
            return InjectionResult(decision=InputDecision.ALLOW, score=score,
                                   detail=f"low score: {matches}")
        if shadow:
            return InjectionResult(decision=InputDecision.ALLOW, score=0.0,
                                   detail=f"shadow: {shadow}")
        return InjectionResult(decision=InputDecision.ALLOW, score=0.0)


class NullPromptInjectionDetector:

    def check(self, user_input: str) -> InjectionResult:
        return InjectionResult(decision=InputDecision.ALLOW, score=0.0)
