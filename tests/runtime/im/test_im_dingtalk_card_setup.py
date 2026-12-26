import json
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key

UID = 43199
USERNAME = "card_setup_guard"
PREFIX = "cli_cardsetup_"
APP_ID = PREFIX + "probe"
_TPL = "tpl-card-setup-guard"


@pytest.fixture(autouse=True)
def client():
    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    tc = TestClient(app)
    yield tc
    app.dependency_overrides.clear()
    _drop_installations()


def _wiring():
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path, run_startup_migration
    path = default_db_path()
    run_startup_migration(path)
    return _connect, path


def _drop_installations():
    _connect, path = _wiring()
    conn = _connect(path)
    try:
        conn.execute(
            "DELETE FROM grape_t_channel_installation WHERE legacy_app_id LIKE ?", (PREFIX + "%",))
        conn.commit()
    finally:
        conn.close()


def _seed_install(app_id: str, app_secret: str = "sec_cardsetup") -> str:
    from src.domains.runtime.im.engine_wiring import sync_installation
    _wiring()
    assert sync_installation("user", owner_user_id=str(UID), app_id=app_id,
                             app_secret=app_secret, channel_type="dingtalk")
    _connect, path = _wiring()
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT id FROM grape_t_channel_installation WHERE legacy_app_id=?", (app_id,)).fetchone()
        assert row, "seeded installation missing"
        return str(row[0])
    finally:
        conn.close()


def _config_of(installation_id: str) -> dict:
    _connect, path = _wiring()
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT config FROM grape_t_channel_installation WHERE id=?",
            (installation_id,)).fetchone()
        return json.loads(row[0] or "{}") if row else {}
    finally:
        conn.close()


def _mock_probe(monkeypatch, ok: bool, data: dict):
    async def _fake_create(self, template_id, out_track_id, data):
        return ok, data
    monkeypatch.setattr(
        "src.domains.runtime.im.adapters.dingtalk.cards.DingtalkCardClient.create_instance",
        _fake_create)


def test_get_card_setup_defaults(client):
    inst = _seed_install(APP_ID)
    r = client.get("/api/im/dingtalk/card-setup", params={"installation_id": inst})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("configured") is False and body.get("enabled") is False, "未配置时必须显示未启用"
    assert body.get("mode") == "action_card", "未启用互动卡片时回落文字卡模式"
    assert body.get("installation_id") == inst


def test_post_empty_template_disables_cards(client):
    inst = _seed_install(APP_ID)
    r = client.post("/api/im/dingtalk/card-setup", json={"installation_id": inst, "template_id": ""})
    assert r.status_code == 200, r.text
    assert r.json().get("enabled") is False, "空 template_id = 关闭互动卡片"
    cfg = _config_of(inst)
    assert cfg.get("cards_enabled") is False


def test_post_with_template_probe_ok_enables(client, monkeypatch):
    inst = _seed_install(APP_ID)
    _mock_probe(monkeypatch, True, {})
    r = client.post("/api/im/dingtalk/card-setup",
               json={"installation_id": inst, "template_id": _TPL})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("configured") is True and body.get("enabled") is True, "探活成功必须启用"
    assert body.get("mode") == "interactive"
    cfg = _config_of(inst)
    assert cfg.get("dingtalk_cards", {}).get("card") == _TPL, "模板 ID 必须落安装配置"
    assert cfg.get("cards_enabled") is True


def test_post_with_template_probe_fail_is_400(client, monkeypatch):
    inst = _seed_install(APP_ID)
    _mock_probe(monkeypatch, False, {"status": 403})
    r = client.post("/api/im/dingtalk/card-setup",
               json={"installation_id": inst, "template_id": _TPL})
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("message") == "模板/权限校验失败"
    assert detail.get("hint"), "400 必须带修复 hint"
    cfg = _config_of(inst)
    assert not cfg.get("cards_enabled"), "探活失败不得落半开配置"


def test_post_installation_not_found_is_404(client):
    r = client.post("/api/im/dingtalk/card-setup",
               json={"installation_id": "no-such-install", "template_id": _TPL})
    assert r.status_code == 404, r.text


REPO_KEY = "gitcode:org/card-setup-repo"
REPO_APP_ID = PREFIX + "repo_probe"


def _seed_repo_install(app_id: str, repo_key: str = REPO_KEY,
                       cfg: dict | None = None) -> str:
    from src.domains.runtime.im.engine_wiring import sync_installation
    _wiring()
    assert sync_installation("repo", repo_key=repo_key, app_id=app_id,
                             app_secret="sec_repo", channel_type="dingtalk",
                             extra_config=cfg or {})
    _connect, path = _wiring()
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT id FROM grape_t_channel_installation WHERE legacy_app_id=? AND scope='repo'",
            (app_id,)).fetchone()
        assert row, "seeded repo installation missing"
        return str(row[0])
    finally:
        conn.close()


def _patch_repo_identity(monkeypatch, *, readable: bool, writable: bool):
    import src.api.deps as deps
    import src.domains.mgmt.repo_hosting as repo_hosting
    from src.api import authz_pep
    monkeypatch.setattr(deps.user_db, "get_managed_repos", lambda uid: [])
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership",
                        lambda *a, **k: readable)
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation",
                        lambda *a, **k: writable)
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "authorize",
                        lambda **kw: (writable, {"reason": "NOT_MEMBER"}))


def test_repo_readonly_get_allowed_post_forbidden_without_side_effects(client, monkeypatch):
    inst = _seed_repo_install(
        REPO_APP_ID,
        cfg={"dingtalk_cards": {"card": "tpl-existing"}, "cards_enabled": True})
    _patch_repo_identity(monkeypatch, readable=True, writable=False)
    writes = []
    monkeypatch.setattr(
        "src.domains.runtime.im.adapters.dingtalk.cards.set_card_mode_file",
        lambda enabled: writes.append(enabled))

    r_get = client.get("/api/im/dingtalk/card-setup", params={"installation_id": inst})
    assert r_get.status_code == 200, r_get.text
    assert r_get.json().get("template_id") == "tpl-existing"

    r_post = client.post("/api/im/dingtalk/card-setup",
                         json={"installation_id": inst, "template_id": ""})
    assert r_post.status_code == 403, r_post.text
    assert writes == [], "403 不得写入卡片模式开关文件"
    cfg = _config_of(inst)
    assert cfg.get("dingtalk_cards", {}).get("card") == "tpl-existing", "403 不得改写安装配置"
    assert cfg.get("cards_enabled") is True, "403 不得改写卡片开关配置"


def test_repo_writer_post_allowed(client, monkeypatch):
    inst = _seed_repo_install(REPO_APP_ID)
    _patch_repo_identity(monkeypatch, readable=True, writable=True)
    r = client.post("/api/im/dingtalk/card-setup",
                    json={"installation_id": inst, "template_id": ""})
    assert r.status_code == 200, r.text
    assert r.json().get("enabled") is False
    cfg = _config_of(inst)
    assert cfg.get("cards_enabled") is False


def _patch_runtime_install(monkeypatch, cfg: dict):
    writes = []
    mode_writes = []
    monkeypatch.setattr(
        "src.domains.mgmt.public.installation_detail_by_id_any",
        lambda rid: ("dingtalk", "repo", "", REPO_KEY, json.dumps(cfg)))
    monkeypatch.setattr(
        "src.domains.mgmt.public.installation_set_config_and_fingerprint_any",
        lambda cfg_json, fp, rid: writes.append(json.loads(cfg_json)) or 1)
    monkeypatch.setattr(
        "src.domains.mgmt.public.installation_active_configs_by_type_any",
        lambda channel_type: [])
    monkeypatch.setattr("src.domains.mgmt.public.log_audit", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.domains.runtime.im.adapters.dingtalk.cards.set_card_mode_file",
        lambda enabled: mode_writes.append(enabled))
    return writes, mode_writes


def _runtime_request():
    from types import SimpleNamespace
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))


def test_runtime_route_readonly_post_denied_without_side_effects(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from src.domains.runtime.routes import im as rt

    cfg = {"app_id": REPO_APP_ID, "app_secret": "sec_repo",
           "dingtalk_cards": {"card": "tpl-existing"}, "cards_enabled": True}
    writes, mode_writes = _patch_runtime_install(monkeypatch, cfg)
    _patch_repo_identity(monkeypatch, readable=True, writable=False)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(rt.im_dingtalk_card_setup_save(
            rt.DingtalkCardSetupBody(installation_id="inst-readonly", template_id=""),
            _runtime_request(), user={"id": UID, "username": USERNAME}))
    assert ei.value.status_code == 403
    assert writes == [], "403 不得改写安装配置"
    assert mode_writes == [], "403 不得写入卡片模式开关文件"


def test_runtime_route_writer_post_allowed(monkeypatch):
    import asyncio
    from src.domains.runtime.routes import im as rt

    cfg = {"app_id": REPO_APP_ID, "app_secret": "sec_repo",
           "dingtalk_cards": {"card": "tpl-existing"}, "cards_enabled": True}
    writes, mode_writes = _patch_runtime_install(monkeypatch, cfg)
    _patch_repo_identity(monkeypatch, readable=True, writable=True)

    out = asyncio.run(rt.im_dingtalk_card_setup_save(
        rt.DingtalkCardSetupBody(installation_id="inst-writer", template_id=""),
        _runtime_request(), user={"id": UID, "username": USERNAME}))
    assert out.get("enabled") is False
    assert out.get("installation_id") == "inst-writer"
    assert len(writes) == 1 and writes[0].get("cards_enabled") is False
    assert writes[0].get("dingtalk_cards", {}).get("card") == "tpl-existing"
    assert mode_writes == [False]
