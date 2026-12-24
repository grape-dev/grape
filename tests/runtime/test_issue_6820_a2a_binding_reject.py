"""Issue #6820 A 档端到端：A2A 显式技能 name/skill_id 错档在入队前被拒绝。

走真实 a2a_endpoint + 真实 resolve_skill_dispatch：payload 显式 name=issue6820-vod-cli /
skill_id=68202585，而该行是 issue6820-vod → 选择层上抛，端点返回结构化可重试拒绝，
不得生成错档事件/任务。
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6820_binding.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:example-org/binding-repo"
ISSUE = "6820"
BAD_ID = 68202585


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("issue", "events", "devops_pipeline_scene", "managed_repos"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM skill WHERE id=?", (BAD_ID,))
        c.execute(
            "INSERT INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO, "example-org", "binding-repo", "example-org/binding-repo"))
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, display_name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,?,1)",
            ("default", "Default", "Default", REPO,
             json.dumps([{"id": "coding", "tag": "coding",
                          "skill": "flywheel-review"}])))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)", (REPO, ISSUE, "default"))
        # 该行真实技能名是 issue6820-vod；payload 却点名 issue6820-vod-cli → 错档。
        c.execute(
            "INSERT INTO skill (id, skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,?,1)",
            (BAD_ID, "issue6820-vod", "issue6820-vod", "", "coding", "issue6820-vod",
             "grape/skills/official/issue6820-vod/issue6820-vod.zip", "official", ""))
        db.commit()


def _post(body):
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from src.api.main import app
    _session = {"session_key": "sess-6820", "user_id": 0, "username": ""}
    ctx = [
        patch("src.domains.runtime.routes.webhook._authorize_a2a",
              return_value=_session),
        patch("src.domains.runtime.routes.webhook._a2a_repo_fallback_check",
              return_value="ok"),
        patch("src.domains.runtime.routes.webhook._a2a_register_repo"),
    ]
    for _p in ctx:
        _p.start()
    try:
        return TestClient(app).post("/api/a2a", json=body)
    finally:
        for _p in reversed(ctx):
            _p.stop()


def setup_function(_fn):
    _clean()


def teardown_function(_fn):
    _clean()


def test_a2a_explicit_skill_binding_mismatch_rejected_before_enqueue():
    body = {
        "agent": "coding",
        "payload": {
            "repository": "example-org/binding-repo",
            "account": "example-org/binding-repo",
            "issue_number": ISSUE,
            "skill": "issue6820-vod-cli",
            "skill_id": BAD_ID,
            "context": "显式点名 issue6820-vod-cli 执行",
        },
    }
    resp = _post(body)
    data = resp.json()

    assert resp.status_code == 409, resp.text
    assert data["ok"] is False
    assert data["skipped"] == "skill_binding_mismatch"
    assert data["error_code"] == "SKILL_BINDING_MISMATCH"
    assert data["retryable"] is True
    assert data["queue"] is False
    assert data["details"]["binding_name"] == "issue6820-vod-cli"
    assert data["details"]["skill_id"] == BAD_ID
    assert data["details"]["row_skill_name"] == "issue6820-vod"

    with db_lock:
        c = db.cursor()
        evt = c.execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=?",
            (REPO, f"#{ISSUE}")).fetchone()
        task = c.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE repo_key=? AND skill_id=?",
            (REPO, BAD_ID)).fetchone()
    assert evt[0] == 0, "错档必须在建事件前拒绝"
    assert task[0] == 0, "错档必须在入队前拒绝"
