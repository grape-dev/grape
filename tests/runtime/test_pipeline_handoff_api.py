import asyncio
import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from src.api.main import app
from src.domains.runtime.routes import webhook
from src.domains.runtime.routes.webhook import A2AHandoffBody, pipeline_handoff_endpoint

client = TestClient(app)


def _call(body, user=None):
    return asyncio.run(pipeline_handoff_endpoint(None, body, user))


def test_contract_exposes_pipeline_handoff():
    s = client.get("/openapi.json").json()
    op = s["paths"]["/api/pipeline/handoff"]["post"]
    assert op["operationId"] == "pipeline_handoff"
    assert op["summary"]
    assert "pipeline" in op["tags"]
    assert {"apiKey": []} in op["security"]
    assert op["x-token-scope"] == "dual"


def test_missing_target_scene_id_is_400():
    with pytest.raises(HTTPException) as ei:
        _call(A2AHandoffBody(agent="coding", payload={"repository": "o/r", "issue_number": "1"}))
    assert ei.value.status_code == 400
    assert "target_scene_id" in str(ei.value.detail)


def test_blank_target_scene_id_is_400():
    with pytest.raises(HTTPException) as ei:
        _call(A2AHandoffBody(agent="coding", payload={"repository": "o/r",
                                                     "issue_number": "1",
                                                     "target_scene_id": "   "}))
    assert ei.value.status_code == 400


def test_missing_payload_is_400_not_crash():
    with pytest.raises(HTTPException) as ei:
        _call(A2AHandoffBody(agent="coding", payload={}))
    assert ei.value.status_code == 400


def test_http_route_is_wired_and_guards():
    r = client.post("/api/pipeline/handoff", json={
        "agent": "coding",
        "payload": {"repository": "o/r", "issue_number": "1"},
    })
    assert r.status_code == 400
    assert "target_scene_id" in r.text


def test_delegates_to_a2a_with_target_scene(monkeypatch):
    seen = {}

    async def fake_a2a(request, body, user):
        seen["request"] = request
        seen["body"] = body
        seen["user"] = user
        return {"status": "ok", "seq": 7, "agent": body.agent}

    monkeypatch.setattr(webhook, "a2a_endpoint", fake_a2a)

    body = A2AHandoffBody(agent="coding", payload={
        "repository": "o/r", "issue_number": "1",
        "target_scene_id": "custom-abc", "target_node": "coding",
    })
    out = _call(body, user={"id": "u1"})

    assert out == {"status": "ok", "seq": 7, "agent": "coding"}
    assert seen["body"] is body
    assert seen["user"] == {"id": "u1"}
