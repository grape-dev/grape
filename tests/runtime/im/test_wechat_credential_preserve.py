"""微信渠道：保存不再抹掉扫码凭证 + 换机器人退役旧安装并带上身份绑定。

背景：通道页微信只有一个只读 bot_id 输入框，任何一次「保存」都会把
config 重建为 {app_id, app_secret(=app_id), bot_token(=app_id)}，扫码拿到的
bot_token/baseurl/ilink_user_id 被抹成 19 位占位符 → 首次拉消息必 ret=-14，重扫也没用。
同时每次扫码都是新 bot_id ⇒ 新安装行，旧行仍 active、身份绑定挂在旧行上
⇒ 控制台重复渠道 + 用户反复绑定。

验收：
- 保存（不带令牌）后 config 仍保留 bot_token / baseurl / ilink_user_id；
- 首次手工录入（库里没有真令牌）仍能用 app_id 建安装；
- 扫码换了新机器人：同一微信号的旧安装置 revoked，身份绑定迁到新安装；
- 占位符旧行退役；其它微信号的 active 安装不动。
"""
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
    """模拟扫码 confirmed 落库的安装行（真凭证形状）。"""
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
    """每个用例前装一个已登录的 TestClient（模块级钩子，避免 autouse 装饰器）。"""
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

    # 前端只回传只读 bot_id（app_secret 缺省），这正是线上「保存」的形状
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
    # 首次手工录入沿用 #1728 兜底：secret 位 = app_id（渠道工厂读 bot_token 缺省回落 app_secret）
    assert row[2]["app_secret"] == app_id
    assert "baseurl" not in row[2]


def test_rescan_supersedes_same_account_and_migrates_identity():
    old_app = _PREFIX + "old_" + uuid.uuid4().hex[:8]
    new_app = _PREFIX + "new_" + uuid.uuid4().hex[:8]
    other_app = _PREFIX + "other_" + uuid.uuid4().hex[:8]
    _seed_scanned(old_app, "wxuser_same")                 # 同一微信号，旧机器人
    _seed_scanned(other_app, "wxuser_other")               # 另一个微信号，合法并存

    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.im.engine_wiring import (
        supersede_prior_wechat_installs,
    )

    old_id = _row(old_app)[0]
    mgmt_public.sender_identity_bind(str(old_id), "wechat_contact", "", str(UID))

    _seed_scanned(new_app, "wxuser_same")                  # 新扫码（同微信号，顶掉旧的）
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
    # 占位符形状：token == app_id、没有 baseurl（历史保存覆盖的产物）
    assert sync_installation("user", owner_user_id=str(UID), app_id=ph_app,
                             app_secret=ph_app, channel_type="wechat",
                             extra_config={"bot_token": ph_app})
    from src.domains.runtime.im.engine_wiring import supersede_prior_wechat_installs
    supersede_prior_wechat_installs(str(UID), keep_app, "wxuser_k2")
    assert _row(ph_app)[1] == "revoked"
    assert _row(keep_app)[1] == "active"

def test_placeholder_installation_listed_as_unbound():
    """占位符安装行（bot_token == app_id）→ 通道页标为未完成绑定，而非风控暂停。"""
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
    """非 dict/坏 JSON 与连接侧同一判定（Issue #5100 审查）：坏配置是没有扫到 token，
    按未完成绑定处理，不能出现「连接侧拒连、列表侧认为已绑定」。"""
    from src.domains.runtime.im.adapters.wechat.credentials import (
        credentials_incomplete,
        installation_binding_incomplete,
    )
    assert installation_binding_incomplete("wechat", "{bad json") is True
    assert installation_binding_incomplete("wechat", "[1, 2]") is True
    assert credentials_incomplete([1, 2]) is True
    assert installation_binding_incomplete("feishu", "{bad json") is False
