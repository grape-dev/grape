import os

os.environ.setdefault("GRAPE_MODE", "cluster")

from fastapi.routing import APIRoute

from src.api.grape_server import app
from src.api.openapi import _iter_routes


def test_mgmt_contract_includes_a2a_handoff():
    schema = app.openapi()
    paths = schema["paths"]
    assert "/api/a2a" in paths, "Mgmt 契约缺 /api/a2a，CLI 将无法生成 a2a handoff 命令"
    post = paths["/api/a2a"]["post"]
    assert post["operationId"] == "a2a_handoff"
    assert post.get("x-token-scope") == "dual"
    assert "requestBody" in post

    assert "/api/a2a/status" in paths
    get_op = paths["/api/a2a/status"]["get"]
    assert get_op["operationId"] == "a2a_status"
    assert get_op.get("x-token-scope") == "dual"


def test_a2a_is_contract_only_not_a_mgmt_route():
    a2a_routes = [
        r.path
        for route in app.routes
        for r in _iter_routes(route)
        if isinstance(r, APIRoute) and r.path.startswith("/api/a2a")
    ]
    assert a2a_routes == []
