import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def test_ops_overview_does_not_hold_global_db_lock(monkeypatch):
    """The read-only ops overview must not hold the global db_lock.

    Holding it while its task aggregations run starved other API requests behind
    their 2s lock budget and produced 503 db_lock_acquire_timeout on endpoints
    such as /api/obs/runtimes/history.
    """
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public
    from src.kernel import db_registry

    lock_held_during_query = []

    def _spy_avg_durations(*args, **kwargs):
        lock_held_during_query.append(bool(db_registry.db_lock_held()))
        return []

    monkeypatch.setattr(rt_public, "dashboard_avg_durations", _spy_avg_durations, raising=True)
    monkeypatch.setattr(rt_public, "dashboard_runtime_rows", lambda *a, **k: [], raising=True)
    monkeypatch.setattr(dashboard, "get_probe_results", lambda: {}, raising=True)
    monkeypatch.setattr(rt_public, "get_health_score", lambda *a, **k: {}, raising=True)

    user = {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}
    result = dashboard.get_ops_overview(repo="", user=user)

    assert "tasks" in result
    assert lock_held_during_query == [False]