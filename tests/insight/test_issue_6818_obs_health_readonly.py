"""Issue #6818：obs/events 读路径健康分读写分离（读现值，不现算落表）。"""

from datetime import datetime, timedelta, timezone


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _row(rid, name, cid, status, last_seen, healthy, installed, probe_status="pending",
         probe_error="", cred_status=None, cred_pk=None, host="host-a"):
    """按 dashboard_runtime_rows 的列序构造一行（末列 = installed，Issue #4228 新增）。"""
    return (
        rid, name, cid, status, last_seen, name, healthy, 0, 2, "1.0.0",
        None, None, cred_status, cred_pk, host,
        probe_status, 0, "", probe_error, 0, installed,
    )


def _overview(monkeypatch, rows, probe_results, health_score):
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "dashboard_runtime_rows",
                        lambda *a, **k: list(rows), raising=True)
    monkeypatch.setattr(dashboard, "get_probe_results",
                        lambda: dict(probe_results), raising=True)
    calls = []

    def _spy(rid, *a, **k):
        calls.append((rid, k))
        return health_score

    monkeypatch.setattr(rt_public, "get_health_score", _spy, raising=True)
    out = dashboard.get_ops_overview(repo="", user=_user())
    return out, calls


def test_ops_overview_health_readonly(monkeypatch):
    """健康分取值必须只读（allow_compute=False）：请求路径不现算、不落表。"""
    rows = [_row(424242, "hermes", 0, "online", _iso(0.1), healthy=1, installed=1,
                 probe_status="ok")]
    probe = {"hermes": {"status": "ok", "latency": 0.4, "last_probe": _iso(0.1), "error": ""}}

    out, calls = _overview(monkeypatch, rows, probe,
                           {"health_score": 88, "consecutive_failures": 0,
                            "heartbeat_alive": True})

    assert calls, "健康分 seam 未被调用"
    for _, kwargs in calls:
        assert kwargs.get("allow_compute") is False, \
            f"读路径仍允许现算落表: {kwargs}"
    assert out["runtimes"]["list"][0]["health_score"] == 88


def test_ops_overview_health_no_record_fallback(monkeypatch):
    """无档（allow_compute=False 返回 None）→ health_score 空值回退展示，不抛错。"""
    rows = [_row(424243, "hermes", 0, "online", _iso(0.1), healthy=1, installed=1,
                 probe_status="ok")]
    probe = {"hermes": {"status": "ok", "latency": 0.4, "last_probe": _iso(0.1), "error": ""}}

    out, calls = _overview(monkeypatch, rows, probe, None)

    assert calls
    assert out["runtimes"]["list"][0]["health_score"] is None
