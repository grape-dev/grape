from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.domains.runtime.engine import health_scorer


def _patch_row(credential_id, status, last_seen):
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = (credential_id, status, last_seen)
    db = MagicMock()
    db.cursor.return_value = mock_cursor
    lock = MagicMock()
    lock.__enter__ = MagicMock()
    lock.__exit__ = MagicMock(return_value=False)
    return db, lock


class TestStaleThreshold:
    def test_default_keeps_100s(self, monkeypatch):
        monkeypatch.delenv("HEALTH_HEARTBEAT_STALE_SECONDS", raising=False)
        monkeypatch.delenv("RUNTIME_HEARTBEAT_INTERVAL", raising=False)
        monkeypatch.delenv("HEALTH_HEARTBEAT_MISSES_THRESHOLD", raising=False)
        assert health_scorer._heartbeat_stale_threshold() >= 100

    def test_three_missed_intervals_wins(self, monkeypatch):
        monkeypatch.setenv("HEALTH_HEARTBEAT_STALE_SECONDS", "5")
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "10")
        monkeypatch.setenv("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3")
        assert health_scorer._heartbeat_stale_threshold() == 30

    def test_existing_stale_wins_when_larger(self, monkeypatch):
        monkeypatch.setenv("HEALTH_HEARTBEAT_STALE_SECONDS", "120")
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "15")
        monkeypatch.setenv("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3")
        assert health_scorer._heartbeat_stale_threshold() == 120


class TestSingleVsConsecutive:

    def _alive(self, age_seconds, monkeypatch):
        monkeypatch.setenv("HEALTH_HEARTBEAT_STALE_SECONDS", "5")
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "10")
        monkeypatch.setenv("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3")
        ts = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        db, lock = _patch_row(99, "online", ts)
        with patch.object(health_scorer, "_db", return_value=db), \
             patch.object(health_scorer, "_lock", return_value=lock):
            return health_scorer._fetch_heartbeat(3969001)[0]

    def test_single_missed_heartbeat_stays_alive(self, monkeypatch):
        assert self._alive(15, monkeypatch) is True

    def test_two_missed_intervals_stays_alive(self, monkeypatch):
        assert self._alive(25, monkeypatch) is True

    def test_three_missed_intervals_goes_offline(self, monkeypatch):
        assert self._alive(35, monkeypatch) is False


class TestSingleThresholdSource:
    """REQ-D14: health_live(mgmt) 与 health_scorer 必须共用同一阈值与判据。"""

    def test_health_live_matches_scorer_under_tuned_env(self, monkeypatch):
        from src.domains.runtime.engine import health
        monkeypatch.setenv("HEALTH_HEARTBEAT_STALE_SECONDS", "5")
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "10")
        monkeypatch.setenv("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3")
        assert health_scorer._heartbeat_stale_threshold() == 30
        assert health.heartbeat_stale_threshold() == 30
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=25)).isoformat()
        stale = (datetime.now(timezone.utc) - timedelta(seconds=35)).isoformat()
        assert health.heartbeat_live("online", fresh) is True
        assert health.heartbeat_live("online", stale) is False
        assert health.heartbeat_failure_reason("online", fresh) == ""
        assert health.heartbeat_failure_reason("online", stale) == "heartbeat_expired"
        assert health.heartbeat_failure_reason("offline", fresh) == "heartbeat_lost"
        # health_scorer 远端分支复用同一判据：同一 last_seen 结论一致。
        for ts, alive, reason in ((fresh, True, ""), (stale, False, "heartbeat_expired")):
            db, lock = _patch_row(99, "online", ts)
            with patch.object(health_scorer, "_db", return_value=db), \
                 patch.object(health_scorer, "_lock", return_value=lock):
                st = health_scorer._heartbeat_state(3969002)
            assert st["alive"] is alive
            assert st["reason"] == reason
            assert (st["reason"] == "") is health.heartbeat_live("online", ts)
