from __future__ import annotations

import os
from typing import List, Optional

from src.domains.mgmt.plugin_tester.runner import BenchmarkReport


REGRESSION_TRIGGER_CORE_UPDATE = "core_update"
REGRESSION_TRIGGER_RELEASE = "release"
REGRESSION_TRIGGERS = (REGRESSION_TRIGGER_CORE_UPDATE, REGRESSION_TRIGGER_RELEASE)

DEFAULT_GATE_THRESHOLD = 80.0
_GATE_THRESHOLD_ENV = "PLUGIN_QA_GATE_THRESHOLD"


def _resolve_threshold(threshold: Optional[float]) -> float:
    if threshold is None:
        raw = os.environ.get(_GATE_THRESHOLD_ENV)
        threshold = float(raw) if raw not in (None, "") else DEFAULT_GATE_THRESHOLD
    threshold = float(threshold)
    if not (0.0 <= threshold <= 100.0):
        raise ValueError("门禁阈值越界: %s（应在 0-100）" % threshold)
    return threshold


def _resolve_trigger(trigger: Optional[str]) -> str:
    if not isinstance(trigger, str) or not trigger.strip():
        raise ValueError("回归触发点缺失（应为 %s）" % "/".join(REGRESSION_TRIGGERS))
    if trigger not in REGRESSION_TRIGGERS:
        raise ValueError("未知回归触发点: %r（合法：%s）" % (trigger, "/".join(REGRESSION_TRIGGERS)))
    return trigger


class GateDecision:

    __slots__ = ("passed", "score", "threshold", "trigger", "reasons", "plugin", "benchmark_version")

    def __init__(self, passed: bool, score: float, threshold: float, trigger: str, reasons: List[str],
                 plugin: str, benchmark_version: str):
        self.passed = passed
        self.score = score
        self.threshold = threshold
        self.trigger = trigger
        self.reasons = reasons
        self.plugin = plugin
        self.benchmark_version = benchmark_version

    def as_dict(self):
        return {
            "passed": self.passed,
            "score": self.score,
            "threshold": self.threshold,
            "trigger": self.trigger,
            "reasons": list(self.reasons),
            "plugin": self.plugin,
            "benchmark_version": self.benchmark_version,
        }


def evaluate_gate(
    report: BenchmarkReport,
    threshold: Optional[float] = None,
    trigger: Optional[str] = None,
) -> GateDecision:
    resolved_threshold = _resolve_threshold(threshold)
    resolved_trigger = _resolve_trigger(trigger if trigger is not None else report.trigger)

    reasons: List[str] = []
    if report.score < resolved_threshold:
        reasons.append(
            "回归分数 %.1f 低于门禁阈值 %.1f（触发点：%s）" % (report.score, resolved_threshold, resolved_trigger)
        )
        for failed in report.failed_cases():
            reasons.append("失败用例 %s（%s）：%s" % (failed.case_id, failed.category, failed.detail))

    return GateDecision(
        passed=not reasons,
        score=report.score,
        threshold=resolved_threshold,
        trigger=resolved_trigger,
        reasons=reasons,
        plugin=report.plugin,
        benchmark_version=report.benchmark_version,
    )
