import inspect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.routing import APIRoute

from src.api.main import app

FAMILIES = (
    "/api/obs/",
    "/api/dashboard/ops/",
    "/api/settings/event-action-filters",
    "/api/patrol/",
)

EXEMPT_GUARDS = {
    ("GET", "/api/obs/alerts"): "check_repo_access",
    ("POST", "/api/obs/alerts/{event_id}/silence"): "silence_event",
    ("POST", "/api/obs/alerts/serial-pr/release"): "visible_repo_keys",
    ("POST", "/api/obs/alerts/test-notify"): "send_test_notification",
    ("GET", "/api/dashboard/ops/timeline"): "_ops_repo_scope",
    ("GET", "/api/dashboard/ops/engine-select-explain"): "_ops_repo_scope",
    ("GET", "/api/dashboard/ops/overview"): "_ops_repo_scope",
}

EXCLUDED_GUARDS = {
    ("POST", "/api/obs/logs/ingest"): "require_credential",
    ("GET", "/api/patrol/findings"): "require_no_session_token",
    ("POST", "/api/patrol/findings/{finding_id}/dismiss"): "require_no_session_token",
}


def _dep_names(dependant):
    names = []
    for dep in dependant.dependencies:
        call = getattr(dep, "call", None)
        names.append(getattr(call, "__name__", str(call)))
        names.extend(_dep_names(dep))
    return names


def _family_routes():
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        if not any(path.rstrip("/") == f.rstrip("/") or path.startswith(f) for f in FAMILIES):
            continue
        for method in sorted(route.methods):
            yield method, route


def test_route_guard_contract_covers_all_family_routes():
    seen = set()
    failures = []
    for method, route in _family_routes():
        key = (method, route.path)
        seen.add(key)
        deps = _dep_names(route.dependant)
        source = inspect.getsource(route.endpoint)
        if key in EXCLUDED_GUARDS:
            token = EXCLUDED_GUARDS[key]
            if token not in deps:
                failures.append(f"{key} missing excluded guard {token}: {deps}")
        elif key in EXEMPT_GUARDS:
            token = EXEMPT_GUARDS[key]
            if "require_org_member" not in deps:
                failures.append(f"{key} missing require_org_member: {deps}")
            if token not in source:
                failures.append(f"{key} missing scope guard {token}")
            if "require_admin" in deps:
                failures.append(f"{key} unexpectedly requires admin: {deps}")
        else:
            if "require_admin" not in deps:
                failures.append(f"{key} missing require_admin: {deps}")
    assert not failures, "\n".join(failures)
    for key in list(EXEMPT_GUARDS) + list(EXCLUDED_GUARDS):
        assert key in seen, f"declared route not registered: {key}"


def test_ops_repo_scope_enforces_repo_and_access():
    from src.domains.insight.routes import dashboard
    source = inspect.getsource(dashboard._ops_repo_scope)
    assert "is_platform_admin_user" in source
    assert "check_repo_access" in source
    assert "403" in source


def _ordinary_headers():
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    token = create_access_token(810401, "ordinary-8104", 0)
    return {"Authorization": f"Bearer {token}"}


def _admin_headers():
    import uuid
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.kernel.session_manager import db, db_lock
    name = f"adm8104_{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super, token_version) VALUES (?, '', 1, 0)",
            (name,),
        )
        db.commit()
        aid = c.lastrowid
    return {"Authorization": f"Bearer {create_access_token(aid, name, 0, '', 'admin')}"}, aid


def _call_matrix():
    return [
        ("GET", "/api/dashboard/ops/error-logs", None, None),
        ("GET", "/api/dashboard/ops/error-logs/sources", None, None),
        ("GET", "/api/dashboard/ops/probe-now", None, None),
        ("GET", "/api/dashboard/ops/a2a-health", None, None),
        ("GET", "/api/obs/overview", None, None),
        ("GET", "/api/obs/logs", None, None),
        ("GET", "/api/obs/events", None, None),
        ("GET", "/api/obs/slo", None, None),
        ("GET", "/api/obs/lock-hold", None, None),
        ("POST", "/api/obs/trace/stamp", None, None),
        ("POST", "/api/obs/alerts/rules/1/toggle", {"enabled": "false"}, None),
        ("POST", "/api/obs/alerts/rules/1/threshold", {"threshold": "1"}, None),
        ("POST", "/api/obs/alerts/rules/1/notify", {"channels": ""}, None),
        ("POST", "/api/obs/incident-issue", None, {"dedup_key": "x", "issue_url": ""}),
        ("GET", "/api/settings/event-action-filters", None, None),
        ("POST", "/api/settings/event-action-filters", None, {"event_type": "x", "action": "y"}),
        ("PUT", "/api/settings/event-action-filters/1", None, {"enabled": 1}),
        ("DELETE", "/api/settings/event-action-filters/1", None, None),
        ("POST", "/api/patrol/scan", None, None),
        ("POST", "/api/patrol/pipeline-advance", None, {}),
    ]


def test_ordinary_user_jwt_gets_403_on_global_ops_endpoints():
    from fastapi.testclient import TestClient
    base = _ordinary_headers()
    variants = [base, {**base, "X-Org-ID": "personal-8104"}]
    with TestClient(app) as cli:
        for headers in variants:
            for method, path, params, body in _call_matrix():
                kwargs = {"headers": headers, "params": params}
                if body is not None:
                    kwargs["json"] = body
                r = cli.request(method, path, **kwargs)
                assert r.status_code == 403, f"{method} {path} headers={list(headers)} -> {r.status_code}: {r.text[:200]}"


def test_platform_admin_keeps_access_to_global_ops_endpoints():
    import uuid
    from fastapi.testclient import TestClient
    from src.kernel.session_manager import db, db_lock
    headers, aid = _admin_headers()
    try:
        with TestClient(app) as cli:
            for path in ("/api/settings/event-action-filters", "/api/obs/lock-hold",
                         "/api/dashboard/ops/error-logs/sources"):
                r = cli.get(path, headers=headers)
                assert r.status_code == 200, f"{path} -> {r.status_code}: {r.text[:200]}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM admin_accounts WHERE id=?", (aid,))
            db.commit()