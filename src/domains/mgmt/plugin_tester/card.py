from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from src.domains.mgmt.plugin_tester.gate import GateDecision
from src.domains.mgmt.plugin_tester.runner import BenchmarkReport

CARD_FIELD_REGRESSION = "regression_score"


def build_card_score_payload(report: BenchmarkReport, decision: GateDecision) -> Dict[str, Any]:
    return {
        "plugin": report.plugin,
        "plugin_version": report.plugin_version,
        CARD_FIELD_REGRESSION: report.score,
        "gate_status": "passed" if decision.passed else "blocked",
        "gate_threshold": decision.threshold,
        "gate_reasons": list(decision.reasons),
        "trigger": decision.trigger,
        "benchmark_version": report.benchmark_version,
        "categories": {
            cat: {"passed": passed, "total": total}
            for cat, (passed, total) in report.category_stats().items()
        },
        "run_at": datetime.now(timezone.utc).isoformat(),
    }
