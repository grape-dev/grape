"""Issue #6993：takeover-context 在无运行任务时返回语义明确的 404 空态。

空态必须携带空态文案并回显 issue_number，不能退化成无信息的 not found。
"""
from fastapi.testclient import TestClient

from src.api.deps import require_no_session_token
from src.api.main import app


def _client():
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": "u6993", "username": "tester", "auth_type": "api_key",
    }
    return TestClient(app)


def test_pr924_takeover_context_no_running_task_is_404():
    client = _client()
    try:
        r = client.get(
            "/api/runtime/issues/takeover-context",
            params={"repo_key": "gitcode:issue6993/none", "issue_number": "103"})
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)

    assert r.status_code == 404, r.text
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert "没有找到" in detail["message"]
    assert "103" in detail["message"]


def test_takeover_context_normalizes_issue_number_prefix():
    client = _client()
    try:
        r = client.get(
            "/api/runtime/issues/takeover-context",
            params={"repo_key": "gitcode:issue6993/none", "issue_number": "#103"})
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)

    assert r.status_code == 404, r.text
    message = r.json()["detail"]["message"]
    assert "Issue #103" in message
    assert "##" not in message
