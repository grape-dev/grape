"""Issue #6083：task detail / takeover-context 归属校验与 env_extra 脱敏。

覆盖：
1. 跨账号读取他人任务 → 404（与任务不存在同形，响应不含任务/凭据任何键）；
2. 任务不存在 → 404 同一形态；
3. 任务所属用户读取 → 200，env_extra 敏感键（GRAPEKEY/GRAPE_SESSION_TOKEN/
   GRAFANAKEY）值为占位符，非敏感键保留；
4. 仓库成员（非任务所属人）读取同仓任务 → 200（仓库成员可读）；
5. 平台管理员读取 → 200（管理员兜底）；
6. 同类明文面收口：`GET /api/runtime/issues/takeover-context` 同样做归属校验
   （越权与不存在同形 404）并对解密后的 env_extra 脱敏，不再是绕过点。
"""
import json

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

_TASK_PREFIX = "t6083-%"
_REPO = "gitcode:6083/demo"
_SECRETS = (
    "GRAPEKEY", "GRAPE_SESSION_TOKEN", "GRAFANAKEY",
)


def _insert_task(task_id, user_id, account, repo_key=_REPO, env_extra=None,
                 issue_id=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "account, user_id, repo_key, agent_type, cwd, issue_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, 0, "p", "running", account, user_id, repo_key,
             "coding", "/tmp", issue_id),
        )
        if env_extra is not None:
            c.execute("UPDATE agent_tasks SET env_extra=? WHERE id=?",
                      (json.dumps(env_extra, ensure_ascii=False), task_id))
        db.commit()


def _insert_repo_member(user_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (_REPO, "6083", "demo", "6083/demo"))
        c.execute(
            "INSERT INTO user_repos (repo_key, user_id, is_join, is_admin) "
            "VALUES (?,?,1,0)", (_REPO, user_id))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (_REPO,))
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def make_client():
    from src.api.main import app
    from src.api.deps import require_no_session_token_or_admin

    def _make(user):
        app.dependency_overrides[require_no_session_token_or_admin] = lambda: user
        return TestClient(app)

    yield _make
    app.dependency_overrides.pop(require_no_session_token_or_admin, None)


@pytest.fixture
def make_takeover_client():
    from src.api.main import app
    from src.api.deps import require_no_session_token

    def _make(user):
        app.dependency_overrides[require_no_session_token] = lambda: user
        return TestClient(app)

    yield _make
    app.dependency_overrides.pop(require_no_session_token, None)


def _detail(client, task_id):
    return client.get(f"/api/runtime/tasks/{task_id}/detail")


def _takeover_context(client, issue_number):
    return client.get("/api/runtime/issues/takeover-context",
                      params={"repo_key": _REPO, "issue_number": issue_number})


def _env_extra(body):
    raw = body.get("env_extra")
    return json.loads(raw) if isinstance(raw, str) else (raw or {})


class TestDetailAccessDenied:
    def test_cross_account_denied_same_shape_as_not_found(self, make_client):
        _insert_task("t6083-cross", "u6083-alice", "alice")
        denied = _detail(make_client({"id": "u6083-bob", "username": "bob"}), "t6083-cross")
        missing = _detail(make_client({"id": "u6083-bob", "username": "bob"}), "t6083-missing")
        assert denied.status_code == 404
        assert missing.status_code == 404
        assert denied.json() == missing.json() == {"detail": "not found"}
        flat = denied.text.lower()
        for key in ("alice", "env_extra", "grapkey", "token", "credential"):
            assert key not in flat

    def test_non_member_same_repo_denied(self, make_client):
        _insert_task("t6083-nonmember", "u6083-alice", "alice")
        r = _detail(make_client({"id": "u6083-bob", "username": "bob"}), "t6083-nonmember")
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}


class TestDetailAccessAllowed:
    def test_owner_reads_with_env_extra_redacted(self, make_client):
        env = {
            "ACCOUNT": "alice",
            "GRAPEKEY": "grape_" + "a" * 60,
            "GRAPE_SESSION_TOKEN": "tk_" + "b" * 46,
            "GRAFANAKEY": "grafana_" + "c" * 32,
            "GRAPE_WORK_BRANCH": "arch-weekly-11-yaw",
        }
        _insert_task("t6083-owner", "u6083-alice", "alice", env_extra=env)
        r = _detail(make_client({"id": "u6083-alice", "username": "alice"}), "t6083-owner")
        assert r.status_code == 200, r.text
        got = _env_extra(r.json())
        for key in _SECRETS:
            assert got[key] == "[REDACTED]", (key, got[key])
        assert got["ACCOUNT"] == "alice"
        assert got["GRAPE_WORK_BRANCH"] == "arch-weekly-11-yaw"
        for key in _SECRETS:
            assert env[key] not in r.text

    def test_repo_member_reads_task(self, make_client):
        _insert_task("t6083-member", "u6083-alice", "alice",
                     env_extra={"GRAPE_SESSION_TOKEN": "tk_" + "d" * 46})
        _insert_repo_member("u6083-bob")
        r = _detail(make_client({"id": "u6083-bob", "username": "bob"}), "t6083-member")
        assert r.status_code == 200, r.text
        assert _env_extra(r.json())["GRAPE_SESSION_TOKEN"] == "[REDACTED]"

    def test_platform_admin_reads_task(self, make_client):
        _insert_task("t6083-admin", "u6083-alice", "alice",
                     env_extra={"GRAPEKEY": "grape_" + "e" * 60})
        r = _detail(make_client({"id": "admin-6083", "token_type": "admin"}),
                    "t6083-admin")
        assert r.status_code == 200, r.text
        assert _env_extra(r.json())["GRAPEKEY"] == "[REDACTED]"


class TestTakeoverContextAccessClosed:
    """Issue #6083 Required：旧 takeover-context 端点不得成为同类未收口明文面。"""

    def test_cross_account_denied_same_shape_as_not_found(self, make_takeover_client):
        _insert_task("t6083-tk-cross", "u6083-alice", "alice", issue_id="#6083")
        denied = _takeover_context(
            make_takeover_client({"id": "u6083-bob", "username": "bob"}), "6083")
        missing = _takeover_context(
            make_takeover_client({"id": "u6083-bob", "username": "bob"}), "9999")
        assert denied.status_code == 404
        assert missing.status_code == 404
        # 越权与空态同形同文：差异只允许是调用方自己传入的 issue_number 回显，
        # 不能因「任务存在但不可见」而改变结构或 code。
        assert set(denied.json()) == set(missing.json())
        assert set(denied.json()["detail"]) == set(missing.json()["detail"])
        assert denied.json()["detail"]["code"] == missing.json()["detail"]["code"] == 404
        assert "6083" in denied.json()["detail"]["message"]
        assert "9999" in missing.json()["detail"]["message"]
        flat = denied.text.lower()
        for key in ("alice", "env_extra", "grapkey", "token", "credential"):
            assert key not in flat

    def test_owner_reads_with_env_extra_redacted(self, make_takeover_client):
        env = {
            "ACCOUNT": "alice",
            "GRAPEKEY": "grape_" + "a" * 60,
            "GRAPE_SESSION_TOKEN": "tk_" + "b" * 46,
            "GRAFANAKEY": "grafana_" + "c" * 32,
        }
        _insert_task("t6083-tk-owner", "u6083-alice", "alice",
                     env_extra=env, issue_id="#6083")
        r = _takeover_context(
            make_takeover_client({"id": "u6083-alice", "username": "alice"}), "6083")
        assert r.status_code == 200, r.text
        got = _env_extra(r.json())
        for key in _SECRETS:
            assert got[key] == "[REDACTED]", (key, got[key])
        assert got["ACCOUNT"] == "alice"
        for key in _SECRETS:
            assert env[key] not in r.text

    def test_platform_admin_reads_task(self, make_takeover_client):
        _insert_task("t6083-tk-admin", "u6083-alice", "alice",
                     env_extra={"GRAPEKEY": "grape_" + "e" * 60}, issue_id="#6083")
        r = _takeover_context(
            make_takeover_client({"id": "admin-6083", "token_type": "admin"}), "6083")
        assert r.status_code == 200, r.text
        assert _env_extra(r.json())["GRAPEKEY"] == "[REDACTED]"