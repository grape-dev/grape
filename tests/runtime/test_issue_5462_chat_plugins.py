import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import (
    db, db_lock, add_message, create_conversation, get_messages, get_chat_config,
)
from src.domains.runtime.routes.chat import (
    _resolve_effective_plugins, _validate_plugins,
)

UID = 546201
USERNAME = "issue5462_tester"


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
        cur.execute("DELETE FROM chat_conversations WHERE user_id=?", (UID,))
        cur.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        cur.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'issue5462_%'")
        db.commit()


class TestConfigPluginsPersistence:
    def test_put_config_persists_and_get_echoes(self, _client):
        r = _client.put("/api/chat/config", json={"plugins": ["issue5462_a", "issue5462_b"]})
        assert r.status_code == 200, r.text
        cfg = _client.get("/api/chat/config").json()
        assert cfg.get("plugins") == ["issue5462_a", "issue5462_b"]
        assert get_chat_config(UID).get("plugins") == ["issue5462_a", "issue5462_b"]

    def test_empty_plugins_clears_default(self, _client):
        _client.put("/api/chat/config", json={"plugins": ["issue5462_a"]})
        _client.put("/api/chat/config", json={"plugins": []})
        assert _client.get("/api/chat/config").json().get("plugins") == []

    def test_non_string_plugins_rejected(self, _client):
        r = _client.put("/api/chat/config", json={"plugins": ["ok", 1]})
        assert r.status_code == 400
        assert "plugins" in r.json()["detail"]["message"]

    def test_plugins_dedup_and_trim(self, _client):
        r = _client.put("/api/chat/config", json={"plugins": [" issue5462_a ", "issue5462_a", ""]})
        assert r.status_code == 200
        assert _client.get("/api/chat/config").json().get("plugins") == ["issue5462_a"]


class TestMessagePluginsRecording:
    def test_message_plugins_roundtrip(self):
        cid = create_conversation(UID, "gitcode:org/issue5462")
        add_message(cid, "user", "hi", task_id="t1", generate_status=1)
        add_message(cid, "agent", "done", task_id="t1", generate_status=2,
                    plugins=["issue5462_a", "issue5462_b"])
        msgs = get_messages(cid, limit=10)
        agent = [m for m in msgs if m["role"] == "agent"][0]
        assert agent["plugins"] == ["issue5462_a", "issue5462_b"]
        user = [m for m in msgs if m["role"] == "user"][0]
        assert user["plugins"] == []


class TestSubmitPluginValidation:
    def test_resolve_falls_back_to_default(self):
        cfg = {"plugins": ["issue5462_default"]}
        assert _resolve_effective_plugins(None, cfg) == ["issue5462_default"]
        assert _resolve_effective_plugins([], cfg) == []
        assert _resolve_effective_plugins(["issue5462_x"], cfg) == ["issue5462_x"]

    def test_validate_missing_only_warns(self):
        with db_lock:
            c = db.cursor()
            name = "issue5462_known_" + uuid.uuid4().hex[:6]
            c.execute(
                "INSERT OR REPLACE INTO grape_t_plugin (id, name, version, scope, status) "
                "VALUES (?,?,?,?,?)", (name, name, "1.0.0", "official", "active"))
            db.commit()
        missing = _validate_plugins([name, "issue5462_missing_xyz"], "gitcode:org/issue5462")
        assert missing == ["issue5462_missing_xyz"]
        assert _validate_plugins([name], "") == []

    def test_validate_empty_is_noop(self):
        assert _validate_plugins([], "") == []
        assert _validate_plugins(None, "") == []

    def test_send_enqueue_uses_resolved_plugins(self):
        import inspect
        from src.domains.runtime.routes.chat import send_message
        src = inspect.getsource(send_message)
        assert "body.video_data, _plugins)" in src
        assert "body.video_data, body.plugins)" not in src
