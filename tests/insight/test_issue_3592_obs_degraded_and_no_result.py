import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def test_overview_reports_degraded_workers(monkeypatch):
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated worker query failure")

    monkeypatch.setattr(rt_public, "dashboard_worker_rows", _boom, raising=False)

    resp = dashboard.get_ops_overview(repo="", user=_user())

    assert "workers" in resp["degraded"], resp["degraded"]
    remote = [w for w in resp["workers"]["list"] if w.get("last_ip") != "127.0.0.1"]
    assert remote == [], remote


def test_overview_degraded_is_empty_on_happy_path():
    from src.domains.insight.routes import dashboard

    resp = dashboard.get_ops_overview(repo="", user=_user())
    assert resp["degraded"] == [], resp["degraded"]
    assert resp["workers"]["total"] >= 0


def test_overview_reports_degraded_runtimes(monkeypatch):
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    orig = rt_public.dashboard_worker_rows
    monkeypatch.setattr(rt_public, "dashboard_worker_rows", orig, raising=False)

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated runtime query failure")

    monkeypatch.setattr(rt_public, "dashboard_runtime_rows", _boom, raising=False)
    resp = dashboard.get_ops_overview(repo="", user=_user())
    assert "runtimes" in resp["degraded"], resp["degraded"]
    assert resp["runtimes"]["total"] == 0


def test_timeout_sentinel_is_distinct_from_none():
    here = os.path.dirname(os.path.abspath(__file__))
    src = open(os.path.join(here, "..", "..", "src", "domains", "runtime",
                            "engine", "agent.py"), encoding="utf-8").read()

    assert "_TIMED_OUT = object()" in src
    assert "elif _result is _TIMED_OUT:" in src
    assert 'f"task timed out after {task_timeout}s"' in src
    assert "task produced no result" in src
    assert "elif _result is None:\n                            # 超时" not in src


def test_frontend_fallback_marks_workers_unknown():
    here = os.path.dirname(os.path.abspath(__file__))
    vue = open(os.path.join(here, "..", "..", "src", "api", "frontend", "app",
                            "src", "views", "ObservabilityView.vue"),
               encoding="utf-8").read()
    assert "workers: { total: 0, online: 0, offline: 0, list: [] }" not in vue
    assert "workers: null" in vue
    assert "kpiVal(" in vue
    assert "opsFailedAt" in vue


@pytest.mark.parametrize("key", ["obs_no_data", "obs_stale_since", "obs_partial"])
def test_locale_keys_exist(key):
    import json

    here = os.path.dirname(os.path.abspath(__file__))
    for loc in ("zh", "en"):
        p = os.path.join(here, "..", "..", "src", "api", "frontend", "shell",
                         "locales", loc, "observability.json")
        data = json.load(open(p, encoding="utf-8"))
        assert key in data, f"{loc} missing {key}"
