"""Issue #7537: reject issue-create payloads whose non-ASCII text was lost to '?'.

The guard is verified directly on the detector and end-to-end through
POST /api/issues/{owner}/{repo}, asserting rejection before any downstream create,
event write, or pipeline dispatch.
"""
import asyncio
import os
import sys
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.api.deps import require_no_session_token  # noqa: E402
from src.api.main import app  # noqa: E402
from src.domains.runtime.routes.issues import require_org_member  # noqa: E402
from src.domains.runtime.text_integrity import (  # noqa: E402
    assert_text_integrity,
    detect_mojibake_text,
)
from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:owner/issue7537-test"
USER = {"id": 1, "username": "tester", "auth_type": "api_key", "org_id": ""}
CREATED = {"ok": True, "issue_id": 11, "task_id": 11, "issue_number": 7,
           "created": True, "message": "created"}


def _cleanup():
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key=?",
            "DELETE FROM issue WHERE repo_key=?",
            "DELETE FROM agent_tasks WHERE repo_key=?",
        ):
            try:
                c.execute(sql, (REPO,))
            except Exception:
                pass
        db.commit()


def _event_count() -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO,))
        return int(c.fetchone()[0] or 0)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # B2: thresholds are purely env-driven (no hardcoded defaults).
    # Module constants are read at import time, so patch them directly.
    from src.domains.runtime import text_integrity as _ti
    monkeypatch.setattr(_ti, "MIN_TEXT_LENGTH", 8)
    monkeypatch.setattr(_ti, "MIN_QUESTION_RATIO", 0.8)
    monkeypatch.setattr(_ti, "MIN_QUESTION_RUN", 4)
    monkeypatch.setattr(
        "src.api.org_context.validate_org_scene_entry",
        lambda *a, **k: {"is_org": False})
    _cleanup()
    yield
    _cleanup()


@contextmanager
def _http_client():
    app.dependency_overrides[require_org_member] = lambda: dict(USER)
    app.dependency_overrides[require_no_session_token] = lambda: dict(USER)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("text", [
    "??????????",
    "???? ???? ????",
    "????a????",
])
def test_detector_rejects_question_replacement(text):
    assert detect_mojibake_text(text) is True


@pytest.mark.parametrize("text", [
    "",
    "short",
    "why? what is this?",
    "https://example.com/search?q=foo&lang=en",
    "if (a ?? b) return test;",
    "这是一个完全正常的中文标题和正文",
    "中文????????????",
    "???????",
    "???a???b",
])
def test_detector_allows_normal_text_and_boundary(text):
    assert detect_mojibake_text(text) is False


def test_detector_thresholds_are_configurable():
    assert detect_mojibake_text("????????", min_length=9) is False
    assert detect_mojibake_text("????????", min_question_run=9) is False
    assert detect_mojibake_text("????????", min_question_ratio=0.99) is True
    assert detect_mojibake_text("????????", min_question_ratio=1.0) is True


def test_assert_text_integrity_error_contract():
    with pytest.raises(HTTPException) as exc_info:
        assert_text_integrity("??????????", "normal description")
    exc = exc_info.value
    assert exc.status_code == 400
    detail = exc.detail
    assert detail["code"] == "issue_text_encoding_lost"
    assert detail.get("hint")
    assert detail.get("message")


def test_shared_create_entry_rejects_bypass_callers():
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue

    body = TaskCreateBody(
        repo_key=REPO, title="??????????", description="??????????")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(create_task_via_issue(body, USER))
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "issue_text_encoding_lost"


@pytest.mark.parametrize("payload", [
    {"title": "??????????", "description": "??????????"},
    {"title": "??????????", "description": "正常中文正文内容"},
    {"title": "正常中文标题内容", "description": "??????????"},
    {"title": "正常中文标题内容", "body": "???? ???? ????"},
])
def test_http_rejects_polluted_payload_without_side_effects(payload):
    body = {**payload, "repo_key": REPO}
    with _http_client() as client, patch(
        "src.domains.runtime.issues_center.create_task_via_issue",
        new=AsyncMock(return_value=CREATED),
    ) as create_mock, patch(
        "src.domains.runtime.pipeline.event_pipeline.run_pipeline",
        return_value={"seq": 1},
    ) as pipeline_mock:
        resp = client.post("/api/issues/owner/issue7537-test", json=body)
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "issue_text_encoding_lost"
    assert detail.get("hint")
    create_mock.assert_not_awaited()
    pipeline_mock.assert_not_called()
    assert _event_count() == 0
    assert body == {**payload, "repo_key": REPO}


def test_http_allows_chinese_issue():
    with _http_client() as client, patch(
        "src.domains.runtime.issues_center.create_task_via_issue",
        new=AsyncMock(return_value=CREATED),
    ) as create_mock:
        resp = client.post(
            "/api/issues/owner/issue7537-test",
            json={"repo_key": REPO, "title": "中文标题测试",
                  "description": "这是一段正常的中文需求描述。"})
    assert resp.status_code == 200, resp.text
    create_mock.assert_awaited_once()
    created_body = create_mock.await_args.args[0]
    assert created_body.title == "中文标题测试"
    assert created_body.description == "这是一段正常的中文需求描述。"


@pytest.mark.parametrize("payload", [
    {"title": "Why did this fail?", "description": "Investigate why? and how?"},
    {"title": "Fix URL query handling",
     "description": "See https://example.com/search?q=foo&page=2 for details."},
])
def test_http_allows_english_with_question_marks(payload):
    with _http_client() as client, patch(
        "src.domains.runtime.issues_center.create_task_via_issue",
        new=AsyncMock(return_value=CREATED),
    ) as create_mock:
        resp = client.post(
            "/api/issues/owner/issue7537-test",
            json={**payload, "repo_key": REPO})
    assert resp.status_code == 200, resp.text
    create_mock.assert_awaited_once()


@pytest.mark.parametrize("payload", [
    {"title": "???????", "description": "正常的中文正文内容"},
    {"title": "???a???b", "description": "??? ??? ??"},
])
def test_http_allows_boundary_thresholds(payload):
    with _http_client() as client, patch(
        "src.domains.runtime.issues_center.create_task_via_issue",
        new=AsyncMock(return_value=CREATED),
    ) as create_mock:
        resp = client.post(
            "/api/issues/owner/issue7537-test",
            json={**payload, "repo_key": REPO})
    assert resp.status_code == 200, resp.text
    create_mock.assert_awaited_once()