"""Issue #5974：任务会话凭据写知识条目。

覆盖：tk_ 在本任务绑定仓库内可写（source=agent + 溯源字段）、越界仓库/场景 403、
缺少 knowledge:write 的凭据 403、用户凭据仍走 source=manual 且不回归。
"""
import os
import sys
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_5974.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.kernel.auth_sdk import auth_token  # noqa: E402
from src.api.db_setup import init_database  # noqa: E402
from src.api.main import app  # noqa: E402
from src.domains.mgmt.auth import grape_account_db  # noqa: E402
from src.kernel.config import WORKSPACE_DIR  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

init_database()

client = TestClient(app)

REPO = "gitcode:org/k5974"
OTHER_REPO = "gitcode:org/other5974"
SCENE = f"scene-{uuid.uuid4().hex[:8]}"
OTHER_SCENE = f"scene-other-{uuid.uuid4().hex[:8]}"


def _cleanup_knowledge():
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT file_path FROM agent_shared_knowledge WHERE repo_key IN (?, ?)",
            (REPO, OTHER_REPO),
        ).fetchall()
        for (rel,) in rows:
            path = os.path.join(WORKSPACE_DIR, rel or "")
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        c.execute(
            "DELETE FROM scene_knowledge_ref WHERE knowledge_id IN "
            "(SELECT id FROM agent_shared_knowledge WHERE repo_key IN (?, ?))",
            (REPO, OTHER_REPO),
        )
        c.execute("DELETE FROM agent_shared_knowledge WHERE repo_key IN (?, ?)", (REPO, OTHER_REPO))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id IN (?, ?)", (SCENE, OTHER_SCENE))
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't5974%'")
        db.commit()


@pytest.fixture(autouse=True)
def _env():
    _cleanup_knowledge()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, 's', '[]', 1, ?)", (SCENE, REPO))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, 's', '[]', 1, ?)", (OTHER_SCENE, OTHER_REPO))
        db.commit()
    yield
    _cleanup_knowledge()


@pytest.fixture
def agent_token():
    return auth_token.issue_session_token(
        session_key="t5974-task", repo_key=REPO, agent_type="coding")


@pytest.fixture
def user_api_key():
    account = grape_account_db.create_grape_account(
        f"u5974_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?, ?, 'org', 'k5974', 1, 1)", (account["id"], REPO))
        db.commit()
    return auth_token.generate_api_token(account["id"], name=f"t5974_{uuid.uuid4().hex[:6]}")["token"]


def _post(token, body):
    return client.post("/api/knowledge/entry", json=body,
                       headers={"Authorization": f"Bearer {token}"})


def _row(repo_key=REPO):
    with db_lock:
        row = db.cursor().execute(
            "SELECT source, created_by, issue_num, file_path, scope "
            "FROM agent_shared_knowledge WHERE repo_key=? ORDER BY id DESC LIMIT 1",
            (repo_key,)
        ).fetchone()
    return dict(zip(("source", "created_by", "issue_num", "file_path", "scope"), row)) if row else None


def _refs_enabled(repo_key=REPO):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT enabled FROM scene_knowledge_ref WHERE knowledge_id IN "
            "(SELECT id FROM agent_shared_knowledge WHERE repo_key=?) ORDER BY id",
            (repo_key,)
        ).fetchall()
    return [r[0] for r in rows]


def test_agent_session_writes_bound_repo_with_traceability(agent_token, monkeypatch):
    monkeypatch.setattr("src.domains.runtime.public.task_issue_repo", lambda tid: ("#5974", REPO))
    r = _post(agent_token, {"repo": REPO, "name": "agent note", "content": "body",
                            "scene_ids": [SCENE], "agent_type": "coding"})
    assert r.status_code == 200, r.text
    row = _row()
    assert row["source"] == "agent"
    assert row["created_by"] == "agent:t5974-task"
    assert row["issue_num"] == 5974
    assert "/project-info/agent/coding/" in row["file_path"]
    assert "/project-info/member/" not in row["file_path"]
    # agent 来源的关联默认不启用：场景归属无法由会话证明，启用即全局注入
    assert _refs_enabled() == [0]


def test_agent_session_pr_subscription_id_does_not_record_pr_number(agent_token, monkeypatch):
    # PR 订阅任务的 issue_id 形如 `#pr_<PR号>_<scene>`：首个数字是 PR 号，不能当 issue_num。
    monkeypatch.setattr("src.domains.runtime.public.task_issue_repo",
                        lambda tid: ("#pr_3571_s1", REPO))
    r = _post(agent_token, {"repo": REPO, "name": "pr note", "content": "body",
                            "scene_ids": [SCENE], "agent_type": "coding"})
    assert r.status_code == 200, r.text
    row = _row()
    assert row["source"] == "agent"
    assert row["issue_num"] == 0


def test_agent_session_cross_repo_forbidden(agent_token):
    r = _post(agent_token, {"repo": OTHER_REPO, "name": "x", "content": "y"})
    assert r.status_code == 403
    assert r.json()["detail"]["capability"] == "repo_scope"
    assert _row(OTHER_REPO) is None


def test_agent_session_cross_repo_scene_forbidden(agent_token):
    r = _post(agent_token, {"repo": REPO, "name": "x", "content": "y", "scene_ids": [OTHER_SCENE]})
    assert r.status_code == 403
    assert r.json()["detail"]["capability"] == "scene_scope"
    assert _row() is None


def test_credential_without_knowledge_scope_forbidden():
    token = auth_token.issue_takeover_token(task_id="t5974-takeover", repo_key=REPO,
                                            agent_type="coding")["token"]
    r = _post(token, {"repo": REPO, "name": "x", "content": "y"})
    assert r.status_code == 403
    assert r.json()["detail"]["capability"] == "knowledge:write"
    assert _row() is None


def test_user_credential_still_writes_manual(user_api_key):
    r = _post(user_api_key, {"repo": REPO, "name": "user note", "content": "body",
                             "scene_ids": [SCENE]})
    assert r.status_code == 200, r.text
    row = _row()
    assert row["source"] == "manual"
    assert row["issue_num"] == 0
    assert "/project-info/member/" in row["file_path"]
    assert _refs_enabled() == [1]


def _agent_entry_id(agent_token, monkeypatch):
    monkeypatch.setattr("src.domains.runtime.public.task_issue_repo", lambda tid: ("#5974", REPO))
    r = _post(agent_token, {"repo": REPO, "name": "agent note", "content": "body",
                            "scene_ids": [SCENE]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_repo_admin_can_revoke_agent_entry(agent_token, user_api_key, monkeypatch):
    # 任务会话没有可回到的创建者账号：错写的条目要能被仓库托管者整条撤销
    kid = _agent_entry_id(agent_token, monkeypatch)
    r = client.delete(f"/api/knowledge/{kid}",
                      headers={"Authorization": f"Bearer {user_api_key}"})
    assert r.status_code == 200, r.text
    assert _row() is None
    assert _refs_enabled() == []


def test_non_admin_cannot_revoke_agent_entry(agent_token, monkeypatch):
    kid = _agent_entry_id(agent_token, monkeypatch)
    account = grape_account_db.create_grape_account(
        f"u5974n_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?, ?, 'org', 'k5974', 0, 1)", (account["id"], REPO))
        db.commit()
    token = auth_token.generate_api_token(account["id"], name=f"t5974_{uuid.uuid4().hex[:6]}")["token"]
    r = client.delete(f"/api/knowledge/{kid}", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text
    assert _row() is not None