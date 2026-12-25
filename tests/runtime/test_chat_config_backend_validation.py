import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

UID = 50801
USERNAME = "issue508_tester"


@pytest.fixture(autouse=True)
def _client():
    from src.domains.runtime.engine.engine_select import _resolve_local_cache
    _resolve_local_cache.clear()
    with db_lock:
        cur = db.cursor()
        _rt_cols = [r[1] for r in cur.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        _rt_rows = cur.execute("SELECT * FROM agent_runtimes").fetchall()
        cur.execute("DELETE FROM agent_runtimes WHERE 1=1")
        db.commit()

    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        cur.execute("DELETE FROM agent_runtimes WHERE 1=1")
        for row in _rt_rows:
            cur.execute(
                f"INSERT INTO agent_runtimes ({','.join(_rt_cols)}) VALUES ({','.join('?' * len(_rt_cols))})", row)
        db.commit()
    _resolve_local_cache.clear()


def _mk_local_engine(name="opencode") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope) "
            "VALUES (?, 'issue508_local', 0, 1, 1, 'online', 'global')", (name,))
        rid = c.lastrowid or 0
        c.execute("INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)", (rid,))
        db.commit()
        return rid


def _seed_config(runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, skill_id, created_at, last_active_at) "
            "VALUES (?,?,?,?,?,?,datetime('now'),datetime('now'))",
            (f"sess-cfg-{UID}", UID, "", runtime_id, "", 0))
        db.commit()


def _cfg_runtime_id():
    with db_lock:
        return db.cursor().execute(
            "SELECT runtime_id FROM chat_agent_session WHERE id=?", (f"sess-cfg-{UID}",)).fetchone()


class TestBackendTypeValidation:

    def test_backend_object_rejected_400(self, _client):
        r = _client.put("/api/chat/config", json={"backend": {"type": "opencode"}})
        assert r.status_code == 400, f"对象形态 backend 应 400，得到 {r.status_code}: {r.text}"
        assert "backend" in r.text and "字符串" in r.text, f"错误提示应明确指向 backend 字符串要求: {r.text}"

    def test_backend_string_ok_200(self, _client):
        r = _client.put("/api/chat/config", json={"backend": "opencode"})
        assert r.status_code == 200, r.text
        assert r.json()["message"] == "配置已更新"

    def test_backend_malformed_all_400(self, _client):
        for bad in ({"backend": ["opencode"]},
                    {"backend": 123},
                    {"backend": {}},
                    {"backend": {"type": 123}},
                    {"backend": 1.5},
                    {"backend": True}):
            r = _client.put("/api/chat/config", json=bad)
            assert r.status_code == 400, f"畸形 backend {bad['backend']!r} 应 400，得到 {r.status_code}: {r.text}"

    def test_backend_malformed_not_saved(self, _client):
        rid = _mk_local_engine("seedengine")
        _seed_config(runtime_id=rid)
        r = _client.put("/api/chat/config", json={"backend": {"type": "opencode"}})
        assert r.status_code == 400, r.text
        row = _cfg_runtime_id()
        assert row and row[0] == rid, f"畸形输入不得改写配置指针: {row}"

    def test_backend_object_type_str_still_400(self, _client):
        r = _client.put("/api/chat/config", json={"backend": {"type": "opencode"}})
        assert r.status_code == 400, r.text

    def test_empty_body_still_200(self, _client):
        r = _client.put("/api/chat/config", json={})
        assert r.status_code == 200, r.text
        r2 = _client.put("/api/chat/config", json={"backend": ""})
        assert r2.status_code == 200, r2.text

    def test_string_backend_saved_and_get_returns_normal(self, _client):
        _mk_local_engine("opencode")
        r = _client.put("/api/chat/config", json={"backend": "opencode"})
        assert r.status_code == 200, r.text
        data = _client.get("/api/chat/config").json()
        assert data["backend"]["type"] == "opencode", f"GET 应回显字符串引擎名: {data['backend']}"


class TestSkillTypeValidation:

    def test_skill_non_string_rejected_400(self, _client):
        for bad in ({"skill": ["codereview"]},
                    {"skill": {"name": "codereview"}},
                    {"skill": 123}):
            r = _client.put("/api/chat/config", json=bad)
            assert r.status_code == 400, f"畸形 skill {bad['skill']!r} 应 400，得到 {r.status_code}: {r.text}"
            assert "skill" in r.text, f"错误提示应指向 skill 字段: {r.text}"

    def test_skill_string_path_unchanged(self, _client):
        r = _client.put("/api/chat/config", json={"skill": "codereview", "skill_scope": "official"})
        assert r.status_code == 200, r.text

    def test_skill_id_non_int_no_500(self, _client):
        r = _client.put("/api/chat/config", json={"skill_id": "abc"})
        assert r.status_code == 200, f"skill_id 畸形不应 500: {r.status_code}: {r.text}"
