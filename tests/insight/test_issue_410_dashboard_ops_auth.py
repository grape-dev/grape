import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

OPS_ENDPOINTS = [
    "/api/dashboard/ops/probe-now",
    "/api/dashboard/ops/error-logs/sources",
    "/api/dashboard/ops/error-logs",
    "/api/dashboard/ops/timeline",
    "/api/dashboard/ops/a2a-health",
]


def test_anonymous_ops_endpoints_return_401():
    from fastapi.testclient import TestClient
    from src.api.main import app

    with TestClient(app) as cli:
        for path in OPS_ENDPOINTS:
            r = cli.get(path)
            assert r.status_code == 401, \
                f"{path}: expected 401, got {r.status_code}: {r.text[:200]}"


def test_anonymous_probe_now_does_not_trigger_probe():
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from src.api.main import app

    with patch("src.domains.insight.observability.engine_probe.probe_all_now") as mock_probe:
        with TestClient(app) as cli:
            r = cli.get("/api/dashboard/ops/probe-now")
            assert r.status_code == 401
            mock_probe.assert_not_called()


def test_authed_ops_endpoints_behavior_unchanged():
    import time as _t
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    import src.domains.insight.observability.engine_probe as _ep

    user = {"id": 41001, "username": "ops-user", "org_id": 0, "org_role": "owner", "is_admin": 1}
    app.dependency_overrides[require_org_member] = lambda: user
    app.dependency_overrides[require_admin] = lambda: user

    try:
        with TestClient(app) as cli:
            with patch.object(_ep, "_last_probe_time", _t.time()):
                r = cli.get("/api/dashboard/ops/probe-now")
                assert r.status_code == 200, r.text
                assert r.json()["status"] == "throttled"

            r = cli.get("/api/dashboard/ops/error-logs/sources")
            assert r.status_code == 200, r.text
            assert "sources" in r.json()

            r = cli.get("/api/dashboard/ops/error-logs", params={"limit": 10})
            assert r.status_code == 200, r.text
            body = r.json()
            assert "entries" in body and "count" in body

            r = cli.get("/api/dashboard/ops/timeline")
            assert r.status_code == 200, r.text
            assert "issues" in r.json()

            with patch("src.domains.mgmt.user.db.get_server_base_url", return_value="http://127.0.0.1:1"):
                r = cli.get("/api/dashboard/ops/a2a-health")
                assert r.status_code == 200, r.text
                body = r.json()
                assert "reachable" in body and "recent_a2a" in body
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)