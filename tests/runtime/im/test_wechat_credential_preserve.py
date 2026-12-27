import json
import uuid

from fastapi.testclient import TestClient

from src.api.deps import get_current_user, get_current_user_or_api_key
from src.api.main import app

UID = 379901
USERNAME = "wechat_save_tester"
_PREFIX = "3799_"
REAL_TOKEN = "w" * 58


def _conn():
    from src.domains.runtime.im.engine_wiring import (
        _connect,
        default_db_path,
        run_startup_migration,
    )
    run_startup_migration(default_db_path())
    return _connect(default_db_path())


def _row(app_id):
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id, status, config FROM grape_t_channel_installation "
            "WHERE legacy_app_id=? AND scope='user' AND owner_user_id=?",
            (app_id, str(UID))).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return row[0], row[1], json.loads(row[2] or "{}")


def _seed_scanned(app_id, ilink_uid, base_url="https://ilink.example", token=REAL_TOKEN):
    from src.domains.runtime.im.engine_wiring import sync_installation
    assert sync_installation(
        "user", owner_user_id=str(UID), app_id=app_id, app_secret=token,
        channel_type="wechat",
        extra_config={"bot_token": token, "baseurl": base_url,
                      "ilink_user_id": ilink_uid, "bound_at": "2026-11-30T00:00:00"})


_CLIENT = None


def _fake_user():
    return {"id": UID, "username": USERNAME}


def setup_function(_fn):
    global _CLIENT
    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    _CLIENT = TestClient(app)


def teardown_function(_fn):
    app.dependency_overrides.clear()
    conn = _conn()
    try:
        conn.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id LIKE ?",
                     (_PREFIX + "%",))
        conn.execute("DELETE FROM grape_t_channel_sender_identity WHERE installation_id NOT IN "
                     "(SELECT id FROM grape_t_channel_installation)")
        conn.commit()
    finally:
        conn.close()


def test_save_keeps_scanned_credentials():
    app_id = _PREFIX + "keep_" + uuid.uuid4().hex[:8]
    _seed_scanned(app_id, "wxuser_keep")
    before = _row(app_id)[2]
    assert before["bot_token"] == REAL_TOKEN and before.get("baseurl")

    resp = _CLIENT.put("/api/chat/config", json={
        "im": {"provider": "wechat", "app_id": app_id},
    })
    assert resp.status_code == 200, resp.text

    after = _row(app_id)[2]
    assert after["app_id"] == app_id
    assert after.get("bot_token") == REAL_TOKEN, "保存不得把 bot_token 覆盖成 bot_id"
    assert after.get("baseurl") == "https://ilink.example"
    assert after.get("ilink_user_id") == "wxuser_keep"
    assert after.get("bound_at")


def test_first_manual_save_still_creates_installation():
    app_id = _PREFIX + "manual_" + uuid.uuid4().hex[:8]
    resp = _CLIENT.put("/api/chat/config", json={
        "im": {"provider": "wechat", "app_id": app_id},
    })
    assert resp.status_code == 200, resp.text
    row = _row(app_id)
    assert row is not None
    assert row[2]["app_secret"] == app_id
    assert "baseurl" not in row[2]


def test_rescan_supersedes_same_account_and_migrates_identity():
    old_app = _PREFIX + "old_" + uuid.uuid4().hex[:8]
    new_app = _PREFIX + "new_" + uuid.uuid4().hex[:8]
    other_app = _PREFIX + "other_" + uuid.uuid4().hex[:8]
    _seed_scanned(old_app, "wxuser_same")
    _seed_scanned(other_app, "wxuser_other")

    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.im.engine_wiring import (
        supersede_prior_wechat_installs,
    )

    old_id = _row(old_app)[0]
    mgmt_public.sender_identity_bind(str(old_id), "wechat_contact", "", str(UID))

    _seed_scanned(new_app, "wxuser_same")
    retired = supersede_prior_wechat_installs(str(UID), new_app, "wxuser_same")

    assert retired >= 1
    assert _row(old_app)[1] == "revoked"
    assert _row(other_app)[1] == "active"
    new_id = _row(new_app)[0]
    assert mgmt_public.sender_identity_user(str(new_id), "wechat_contact") == str(UID)


def test_placeholder_row_is_superseded():
    keep_app = _PREFIX + "keeper_" + uuid.uuid4().hex[:8]
    ph_app = _PREFIX + "placeholder_" + uuid.uuid4().hex[:8]
    _seed_scanned(keep_app, "wxuser_k2")
    from src.domains.runtime.im.engine_wiring import sync_installation
    assert sync_installation("user", owner_user_id=str(UID), app_id=ph_app,
                             app_secret=ph_app, channel_type="wechat",
                             extra_config={"bot_token": ph_app})
    from src.domains.runtime.im.engine_wiring import supersede_prior_wechat_installs
    supersede_prior_wechat_installs(str(UID), keep_app, "wxuser_k2")
    assert _row(ph_app)[1] == "revoked"
    assert _row(keep_app)[1] == "active"

def test_placeholder_installation_listed_as_unbound():
    ph_app = _PREFIX + "unbound_" + uuid.uuid4().hex[:8]
    bound_app = _PREFIX + "bound_" + uuid.uuid4().hex[:8]
    from src.domains.runtime.im.engine_wiring import sync_installation
    assert sync_installation("user", owner_user_id=str(UID), app_id=ph_app,
                             app_secret=ph_app, channel_type="wechat",
                             extra_config={"bot_token": ph_app})
    _seed_scanned(bound_app, "wxuser_bound")

    resp = _CLIENT.get("/api/im/installations")
    assert resp.status_code == 200, resp.text
    by_app = {r["config"]["app_id"]: r
              for r in resp.json()["installations"] if r.get("config")}
    assert by_app[ph_app]["unbound"] is True
    assert by_app[bound_app]["unbound"] is False


def test_malformed_config_is_unbound_like_the_channel_side():
    from src.domains.runtime.im.adapters.wechat.credentials import (
        credentials_incomplete,
        installation_binding_incomplete,
    )
    assert installation_binding_incomplete("wechat", "{bad json") is True
    assert installation_binding_incomplete("wechat", "[1, 2]") is True
    assert credentials_incomplete([1, 2]) is True
    assert installation_binding_incomplete("feishu", "{bad json") is False
