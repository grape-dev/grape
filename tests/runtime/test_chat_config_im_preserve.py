import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

UID = 43101
USERNAME = "issue431_tester"


@pytest.fixture(autouse=True)
def _client():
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
        cur.execute("DELETE FROM chat_conversations WHERE im_channel_id LIKE 'cli_431_%'")
        cur.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (UID,))
        db.commit()
    _cleanup_inst()


def _ew():
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path, run_startup_migration
    run_startup_migration(default_db_path())
    return _connect, default_db_path


def _cleanup_inst(app_id=None):
    _connect, default_db_path = _ew()
    conn = _connect(default_db_path())
    try:
        if app_id:
            conn.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id=?", (app_id,))
            conn.execute("DELETE FROM grape_t_channel_lease WHERE lease_key LIKE ?", (f"%{app_id}%",))
        else:
            conn.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id LIKE 'cli_431_%'")
            conn.execute("DELETE FROM grape_t_channel_lease WHERE installation_id<>''")
        conn.commit()
    finally:
        conn.close()


def _seed_im_binding(app_id, secret="sec_431"):
    from src.domains.runtime.im.engine_wiring import sync_installation
    _ew()
    assert sync_installation("user", owner_user_id=str(UID), app_id=app_id, app_secret=secret)


def _inst_row(app_id):
    _connect, default_db_path = _ew()
    conn = _connect(default_db_path())
    try:
        return conn.execute(
            "SELECT status, config FROM grape_t_channel_installation WHERE legacy_app_id=?", (app_id,)).fetchone()
    finally:
        conn.close()


class TestSaveWithoutImKeepsBinding:
    def test_empty_body_keeps_im(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "active", f"普通保存把安装弄失效了: {row}"

    def test_engine_skill_save_keeps_im(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"backend": "opencode", "skill": "codereview", "skill_scope": "official"})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "active", f"普通保存把安装弄失效了: {row}"

    def test_im_key_without_channel_keeps_binding(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"im": {}, "backend": "opencode"})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "active", f"空 im 键被误当解绑: {row}"

    def test_get_config_still_shows_im(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"backend": "opencode"})
        assert r.status_code == 200
        data = _client.get("/api/chat/config").json()
        assert data["im"]["feishu"]["app_id"] == app_id
        assert data["im"]["feishu"]["connected"] is True
        assert data["im"]["provider"] == "feishu"

    def test_save_without_im_keeps_installation_active(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"backend": "opencode"})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "active", f"普通保存不应改动安装状态，实际 status={row and row[0]}"

    def test_normal_save_does_not_create_legacy_rows(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={})
        assert r.status_code == 200
        with db_lock:
            cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(chat_agent_session)").fetchall()]
        assert "im_app_id" not in cols, "legacy im_app_id 列应已 DROP（A2 Phase B）"


class TestExplicitUnbindStillWorks:
    def test_explicit_unbind_revokes_installation(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"im": {"feishu": {"app_id": "", "app_secret": ""}}})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "revoked", f"显式解绑应把安装置 revoked，实际={row}"
        data = _client.get("/api/chat/config").json()
        assert data["im"]["feishu"]["connected"] is False

    def test_rebind_after_normal_save(self, _client):
        app_id = "cli_431_%s" % uuid.uuid4().hex[:6]
        _seed_im_binding(app_id)
        r = _client.put("/api/chat/config", json={"backend": "opencode"})
        assert r.status_code == 200
        r = _client.put("/api/chat/config", json={"im": {"feishu": {"app_id": app_id, "app_secret": "sec_431"}}})
        assert r.status_code == 200, r.text
        row = _inst_row(app_id)
        assert row and row[0] == "active", f"重绑后安装行应回到 active，实际={row}"
        assert "sec_431" in (row[1] or ""), f"secret 应快照进安装 config，实际={row[1]}"
