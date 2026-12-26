from decimal import Decimal
from unittest.mock import patch

from src.domains.runtime.engine.health_scorer import (
    _compute_health_score,
    _consecutive_failure_penalty,
    _fetch_task_stats,
)


class TestDecimalCrashFix:
    def test_T1_pure_decimal_inputs(self):
        assert _compute_health_score(Decimal("20"), Decimal("6"), Decimal("3")) == 40

    def test_T2_mixed_types(self):
        assert _compute_health_score(6, Decimal("2"), 3) == 38
        assert _compute_health_score(Decimal("6"), 2, Decimal("3")) == 38

    def test_T3_none_inputs_return_100(self):
        assert _compute_health_score(None, None, None) == 100

    def test_T4_zero_total_decimal(self):
        assert _compute_health_score(Decimal("0"), Decimal("0"), Decimal("0")) == 100

    def test_T5_numeric_semantics(self):
        assert _compute_health_score(Decimal("20"), Decimal("6"), Decimal("3")) == 40
        assert _compute_health_score(6, 2, 3) == 38
        assert _compute_health_score(6, 2, 5) == 8
        assert _compute_health_score(6, 2, 6) == 0
        assert _compute_health_score(6, 0, 0) == 100

    def test_T6_penalty_normalization(self):
        assert _consecutive_failure_penalty(Decimal("3")) == 45
        assert _consecutive_failure_penalty(None) == 0
        assert _consecutive_failure_penalty(Decimal("0")) == 0

    def test_T7_fetch_task_stats_counts_are_int(self):
        from datetime import datetime, timezone
        _now = datetime.now(timezone.utc).isoformat()

        class _FakeCursor:
            def __init__(self):
                self._rows = []

            def execute(self, sql, params=()):
                if "FROM agent_tasks" in sql and params:
                    if "completed_at IS NULL" in sql:
                        self._rows = []
                    else:
                        self._rows = rows_by_status.get(params[0], [])
                else:
                    self._rows = []

            def fetchone(self):
                return ("completed",)

            def fetchall(self):
                return self._rows

        class _FakeDb:
            def cursor(self):
                return _FakeCursor()

        with patch("src.domains.runtime.engine.health_scorer._db", return_value=_FakeDb()), \
             patch("src.domains.runtime.engine.health_scorer._effective_window_start", return_value="2026-10-16T00:00:00"):
            stats = _fetch_task_stats(1)
        assert stats["total"] == 3 and isinstance(stats["total"], int)
        assert stats["failed"] == 2 and isinstance(stats["failed"], int)
        assert stats["completed"] == 1 and isinstance(stats["completed"], int)
        assert stats["consecutive_failures"] == 2
        assert stats["last_status"] == "completed"

    def test_T8_compute_health_score_normalizes_decimal_to_int(self):
        score = _compute_health_score(Decimal("20"), Decimal("6"), Decimal("3"))
        assert score == 40 and isinstance(score, int)
        penalty = _consecutive_failure_penalty(Decimal("3"))
        assert penalty == 45 and isinstance(penalty, int)
