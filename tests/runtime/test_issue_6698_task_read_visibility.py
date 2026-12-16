"""Issue #6698：runtime 任务读取面归属校验口径统一。

验证 task_access.py 的用户面可见性谓词（任务所有者 / 任务仓成员 / 平台管理员 /
引擎凭据或设备所有者）被 detail、status、两个 list 端点共用，形成
「list 可见 ⇒ detail 可读」不变量；非归属调用方 list 不出现该行、detail/status
仍为同形 404（不泄露存在性、不回他人 result_text）。

覆盖：
1. 四锚放行：任务所有者 / 仓成员 / 平台管理员 / 引擎凭据所有者；
2. credential_id=0 本机直连引擎按 device_name 挂载放行；
3. 非归属 list 过滤、detail/status 同形 404；
4. 不变量：list 返回的每个 task_id 调 detail 均 200；
5. status 不再向非归属调用方返回 result_text。
"""
import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

_TASK_PREFIX = "t6698-%"
_REPO = "gitcode:6698/demo"
_OTHER_REPO = "gitcode:6698/other"
_SEQ_BASE = 669860


def _insert_credential(name, owner_id, owner_name, device_name, scope="user"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, owner_id, status) VALUES (?,?,?,?,?,?, 'active')",
            ("h-" + name, name, device_name, scope, owner_name, owner_id))
        cid = c.lastrowid
        db.commit()
        return cid


def _insert_runtime(name, credential_id, host_name=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
            "status, host_name) VALUES (?,?,?,1,'online',?)",
            (credential_id, name, name, host_name))
        rid = c.lastrowid
        db.commit()
        return rid


def _insert_task(task_id, runtime_id, user_id, account, repo_key=_REPO,
                 result_text="secret-result"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "result_text, account, user_id, repo_key, agent_type) "
            "VALUES (?,?,?,?, 'completed', ?,?,?,?, 'coding')",
            (task_id, "s-" + task_id, runtime_id, "p", result_text, account, user_id,
             repo_key))
        db.commit()


def _insert_fallback_task(task_id, event_seq, status="failed"):
    """runtime_id=0 terminal task attributed only by its event-side engine."""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "result_text, account, user_id, repo_key, agent_type, event_seq, "
            "created_at, completed_at) "
            "VALUES (?,?,0,'p',?,?, '', '', ?, 'coding', ?, "
            "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:10+00:00')",
            (task_id, "s-" + task_id, status, "fallback-result", _REPO, event_seq))
        db.commit()


def _insert_event(seq, runtime_name):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
            "summary, result, runtime) VALUES (?,?,?,'coding','failed','s','',?)",
            (seq, _REPO, "a2a_event", runtime_name))
        db.commit()


def _instance_name(runtime_id):
    from src.domains.runtime.engine.instances import runtime_instance_name
    return runtime_instance_name(runtime_id)


def _insert_repo_member(user_id, repo_key=_REPO):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (repo_key, "6698", "demo", "6698/demo"))
        c.execute(
            "INSERT INTO user_repos (repo_key, user_id, is_join, is_admin) "
            "VALUES (?,?,1,0)", (repo_key, user_id))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'b6698-%'")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'b6698-%'")
            c.execute("DELETE FROM user_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
            c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?",
                      (_SEQ_BASE, _SEQ_BASE + 100))
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def make_client():
    from src.api.deps import (require_no_session_token, require_no_session_token_or_admin,
                              require_runtime_read)
    from src.api.main import app

    def _make(user):
        app.dependency_overrides[require_no_session_token] = lambda: user
        app.dependency_overrides[require_no_session_token_or_admin] = lambda: user
        app.dependency_overrides[require_runtime_read] = lambda: user
        return TestClient(app)

    yield _make
    app.dependency_overrides.pop(require_no_session_token, None)
    app.dependency_overrides.pop(require_no_session_token_or_admin, None)
    app.dependency_overrides.pop(require_runtime_read, None)


@pytest.fixture
def world():
    """engineowner 拥有引擎凭据；alice 是任务所有者；bob 无任何归属。"""
    w = {}
    w["cid"] = _insert_credential("b6698-engine", "9001", "engineowner", "dev-engine")
    w["rid"] = _insert_runtime("b6698-engine", w["cid"])
    w["alice"] = {"id": "1001", "username": "alice6698"}
    w["bob"] = {"id": "2002", "username": "bob6698"}
    w["engineowner"] = {"id": "9001", "username": "engineowner"}
    w["admin"] = {"id": "admin-6698", "token_type": "admin"}
    return w


class TestDetailAndStatusAnchors:
    def test_engine_credential_owner_reads_task(self, world, make_client):
        _insert_task("t6698-engine", world["rid"], "1001", "alice6698")
        client = make_client(world["engineowner"])
        detail = client.get("/api/runtime/tasks/t6698-engine/detail")
        assert detail.status_code == 200, detail.text
        status = client.get("/api/runtime/tasks/t6698-engine/status")
        assert status.status_code == 200, status.text
        assert status.json()["result_text"] == "secret-result"

    def test_task_owner_reads_task(self, world, make_client):
        _insert_task("t6698-owner", world["rid"], "1001", "alice6698")
        r = make_client(world["alice"]).get("/api/runtime/tasks/t6698-owner/detail")
        assert r.status_code == 200, r.text

    def test_repo_member_reads_task(self, world, make_client):
        _insert_task("t6698-member", world["rid"], "1001", "alice6698")
        _insert_repo_member("u6698-mem")
        r = make_client({"id": "u6698-mem", "username": "member6698"}).get(
            "/api/runtime/tasks/t6698-member/detail")
        assert r.status_code == 200, r.text

    def test_platform_admin_reads_task(self, world, make_client):
        _insert_task("t6698-admin", world["rid"], "1001", "alice6698")
        r = make_client(world["admin"]).get("/api/runtime/tasks/t6698-admin/detail")
        assert r.status_code == 200, r.text

    def test_device_owner_reads_local_engine_task(self, world, make_client):
        _insert_credential("b6698-device", "7007", "dave6698", "host-6698")
        rid = _insert_runtime("b6698-local", 0, host_name="host-6698")
        _insert_task("t6698-local", rid, "1001", "alice6698")
        r = make_client({"id": "7007", "username": "dave6698"}).get(
            "/api/runtime/tasks/t6698-local/detail")
        assert r.status_code == 200, r.text

    def test_non_owner_detail_and_status_same_shape_404(self, world, make_client):
        _insert_task("t6698-deny", world["rid"], "1001", "alice6698")
        client = make_client(world["bob"])
        detail = client.get("/api/runtime/tasks/t6698-deny/detail")
        missing = client.get("/api/runtime/tasks/t6698-missing/detail")
        status = client.get("/api/runtime/tasks/t6698-deny/status")
        assert detail.status_code == 404
        assert missing.status_code == 404
        assert status.status_code == 404
        assert detail.json() == missing.json() == status.json() == {"detail": "not found"}
        assert "secret-result" not in status.text


class TestListVisibilityInvariant:
    def test_runtime_tasks_list_filters_non_owner_and_detail_matches(self, world, make_client):
        _insert_task("t6698-l1", world["rid"], "1001", "alice6698")
        client = make_client(world["bob"])
        listed = client.get(f"/api/runtime/runtimes/{world['rid']}/tasks")
        assert listed.status_code == 200, listed.text
        # 非归属调用方：list 不出现该任务，detail 仍 404
        assert listed.json()["tasks"] == []
        assert client.get("/api/runtime/tasks/t6698-l1/detail").status_code == 404

    def test_engine_owner_list_visible_then_detail_readable(self, world, make_client):
        _insert_task("t6698-l2", world["rid"], "1001", "alice6698")
        client = make_client(world["engineowner"])
        listed = client.get(f"/api/runtime/runtimes/{world['rid']}/tasks")
        assert listed.status_code == 200, listed.text
        ids = [t["id"] for t in listed.json()["tasks"]]
        assert "t6698-l2" in ids
        for task_id in ids:
            assert client.get(f"/api/runtime/tasks/{task_id}/detail").status_code == 200

    def test_credential_tasks_filters_non_owner(self, world, make_client):
        _insert_task("t6698-l3", world["rid"], "1001", "alice6698")
        denied = make_client(world["bob"]).get(
            f"/api/runtime/credentials/{world['cid']}/tasks")
        assert denied.status_code == 200, denied.text
        assert denied.json()["tasks"] == []
        allowed = make_client(world["engineowner"]).get(
            f"/api/runtime/credentials/{world['cid']}/tasks")
        assert allowed.status_code == 200, allowed.text
        assert any(t["id"] == "t6698-l3" for t in allowed.json()["tasks"])


class TestFallbackListDetailInvariant:
    """#4846 runtime_id=0 终态任务：设备/凭据视图按事件侧引擎归属可见，
    detail/status 必须走同一引擎锚放行，否则「list 可见 ⇒ detail 可读」失效。
    """

    def _seed(self, world, seq_offset, task_id):
        _insert_event(_SEQ_BASE + seq_offset, _instance_name(world["rid"]))
        _insert_fallback_task(task_id, _SEQ_BASE + seq_offset)

    def test_device_owner_fallback_list_visible_then_detail_readable(self, world, make_client):
        self._seed(world, 1, "t6698-fb-dev")
        client = make_client(world["engineowner"])
        listed = client.get(f"/api/runtime/runtimes/{world['rid']}/tasks")
        assert listed.status_code == 200, listed.text
        assert "t6698-fb-dev" in [t["id"] for t in listed.json()["tasks"]]
        assert client.get("/api/runtime/tasks/t6698-fb-dev/detail").status_code == 200
        assert client.get("/api/runtime/tasks/t6698-fb-dev/status").status_code == 200

    def test_credential_owner_fallback_list_visible_then_detail_readable(self, world, make_client):
        self._seed(world, 2, "t6698-fb-cred")
        client = make_client(world["engineowner"])
        listed = client.get(f"/api/runtime/credentials/{world['cid']}/tasks")
        assert listed.status_code == 200, listed.text
        assert "t6698-fb-cred" in [t["id"] for t in listed.json()["tasks"]]
        assert client.get("/api/runtime/tasks/t6698-fb-cred/detail").status_code == 200

    def test_non_owner_fallback_list_hidden_and_detail_404(self, world, make_client):
        self._seed(world, 3, "t6698-fb-deny")
        client = make_client(world["bob"])
        listed = client.get(f"/api/runtime/runtimes/{world['rid']}/tasks")
        assert listed.status_code == 200, listed.text
        assert "t6698-fb-deny" not in [t["id"] for t in listed.json()["tasks"]]
        assert client.get("/api/runtime/tasks/t6698-fb-deny/detail").status_code == 404

    def test_non_terminal_fallback_task_not_attributed(self, world, make_client):
        _insert_event(_SEQ_BASE + 4, _instance_name(world["rid"]))
        _insert_fallback_task("t6698-fb-active", _SEQ_BASE + 4, status="running")
        client = make_client(world["engineowner"])
        listed = client.get(f"/api/runtime/runtimes/{world['rid']}/tasks")
        assert "t6698-fb-active" not in [t["id"] for t in listed.json()["tasks"]]
        assert client.get("/api/runtime/tasks/t6698-fb-active/detail").status_code == 404