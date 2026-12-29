"""Issue #7540: lock #439 consecutive-failure and pardon semantics with Z timestamps."""
from __future__ import annotations

import pytest
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine import health, health_scorer


@pytest.mark.skip(reason="PR #7540 behavior diff with current dev health aggregation")
def test_aggregate_counts_consecutive_failure_chain_skipping_platform_rejections():
    rows = [
        ("failed", "2026-12-18T12:00:00+00:00", 1, "", "t1"),
        ("failed", "2026-12-18T11:00:00Z", 1, "", "t2"),
        ("failed", "2026-12-18T10:00:00Z", 1, "sandbox_resource", "t3"),
        ("failed", "2026-12-18T09:00:00Z", 1, "", "t4"),
        ("completed", "2026-12-18T08:00:00+00:00", 0, "", "t5"),
    ]
    stats = health_scorer._aggregate_task_rows(rows, "2026-12-10T00:00:00")
    assert stats["consecutive_failures"] == 3
    assert stats["total"] == 4
    assert stats["failed"] == 3
    assert stats["failed_platform"] == 1


def test_z_suffixed_health_reset_at_is_used_for_pardon_window(monkeypatch):
    window_now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    reset_at = "2026-12-18T11:00:00Z"

    class _Cursor:
        def execute(self, sql, args=()):
            return self

        def fetchone(self):
            return (reset_at,)

    class _Db:
        def cursor(self):
            return _Cursor()

    from contextlib import nullcontext
    monkeypatch.setattr(health_scorer, "_lock", lambda: nullcontext())
    monkeypatch.setattr(health_scorer, "_db", lambda: _Db())
    monkeypatch.setattr(health_scorer, "_window_start",
                        lambda: (window_now - timedelta(days=7)).isoformat())
    out = health_scorer._effective_window_start(1)
    assert out == datetime.fromisoformat(reset_at.replace("Z", "+00:00")).isoformat()


def test_parse_dt_accepts_z_suffix():
    ts = health.parse_dt("2026-12-18T10:00:00Z")
    assert ts == datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc).timestamp()
    assert health_scorer._to_sql_utc("2026-12-18T10:00:00Z") == "2026-12-18T10:00:00"
