"""Issue #5354：市场货架插件 manifest.credentials 对象形态保存凭据不再 500。

覆盖：
- 对象形态 {"KEY": {...}} 与数组形态 [{"key": "KEY", ...}] 归一化为同一份声明键
- 保存只落声明键，未声明键丢弃；读回只回键名不回明文
- 读取路径复用同一归一化结果判定 required 完整性（含市场插件 registry 无行）
"""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.kernel.id_gen import uuid7_str  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)

_uid = None
_headers = {}
_plugin_names: list[str] = []


def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_username
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    _uname = f"test_plugin_cred_{uuid.uuid4().hex[:8]}"
    _uid = create_grape_account(_uname, "", "test123") or get_grape_account_by_username(_uname)
    if not _uid:
        raise RuntimeError(f"create_grape_account({_uname}) failed")
    _token = create_access_token(_uid["id"], _uid["username"], get_token_version(_uid["id"]))
    _headers = {"Authorization": f"Bearer {_token}"}


def teardown_module():
    with db_lock:
        c = db.cursor()
        for name in _plugin_names:
            c.execute("DELETE FROM grape_t_plugin WHERE name=?", (name,))
            c.execute("DELETE FROM user_credentials WHERE provider=?", (f"plugin:{name}",))
        db.commit()


def _market_plugin(credentials) -> str:
    """写入市场表（registry 无行），manifest.credentials 使用给定形态。"""
    name = f"mkt-cred-{uuid.uuid4().hex[:8]}"
    manifest = {
        "schema_version": "1.0",
        "name": name,
        "version": "1.0.0",
        "display_name": name,
        "description": "",
        "author": "tester",
        "category": "other",
        "credentials": credentials,
    }
    with db_lock:
        db.execute(
            "INSERT INTO grape_t_plugin (id, name, version, display_name, description, manifest, "
            "manifest_hash, category_id, author, scope, owner_id, created_by, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid7_str(), name, "1.0.0", name, "", json.dumps(manifest, ensure_ascii=False),
             "", "", "tester", "user", str(_uid["id"]), str(_uid["id"]), "active"))
        db.commit()
    _plugin_names.append(name)
    return name


def _save(name: str, config: dict):
    return client.post(f"/api/plugins/{name}/credentials",
                       json={"config": config}, headers=_headers)


def _get(name: str):
    return client.get(f"/api/plugins/{name}/credentials", headers=_headers)


def test_object_form_credentials_save_ok_and_only_declared_keys():
    name = _market_plugin({
        "API_KEY": {"label": "API Key", "required": True},
        "SECRET": {"label": "Secret", "required": False},
    })
    r = _save(name, {"API_KEY": "v1", "SECRET": "v2", "INJECTED": "evil"})
    assert r.status_code == 200, r.text
    assert r.json()["configured_keys"] == ["API_KEY", "SECRET"]

    g = _get(name)
    assert g.status_code == 200, g.text
    body = g.json()
    assert body["configured_keys"] == ["API_KEY", "SECRET"]
    assert body["complete"] is True
    assert "v1" not in g.text and "v2" not in g.text


def test_array_form_credentials_save_behavior_unchanged():
    name = _market_plugin([
        {"key": "API_KEY", "label": "API Key", "required": True},
        {"key": "SECRET", "label": "Secret", "required": False},
    ])
    r = _save(name, {"API_KEY": "v1", "SECRET": "v2", "INJECTED": "evil"})
    assert r.status_code == 200, r.text
    assert r.json()["configured_keys"] == ["API_KEY", "SECRET"]

    g = _get(name)
    assert g.status_code == 200, g.text
    assert g.json()["complete"] is True


def test_object_form_required_completeness():
    name = _market_plugin({
        "API_KEY": {"required": True},
        "SECRET": {"required": True},
    })
    r = _save(name, {"API_KEY": "v1"})
    assert r.status_code == 200, r.text
    g = _get(name)
    assert g.status_code == 200, g.text
    assert g.json()["complete"] is False


def test_empty_value_returns_to_unconfigured():
    name = _market_plugin({"API_KEY": {"required": True}})
    assert _save(name, {"API_KEY": "v1"}).status_code == 200
    assert _save(name, {"API_KEY": ""}).status_code == 200
    g = _get(name)
    assert g.status_code == 200, g.text
    assert g.json()["configured_keys"] == []


def test_config_not_object_and_unknown_plugin():
    name = _market_plugin({"API_KEY": {}})
    r = client.post(f"/api/plugins/{name}/credentials",
                    json={"config": "not-an-object"}, headers=_headers)
    assert r.status_code == 400
    assert _save(f"no-such-{uuid.uuid4().hex[:8]}", {"A": "1"}).status_code == 404


@pytest.mark.parametrize("raw,expected", [
    (None, []),
    ({}, []),
    ([], []),
    ("bad", []),
    ({"K": {"required": True}}, [{"key": "K", "name": "K", "required": True}]),
    ([{"name": "N"}], [{"name": "N"}]),
])
def test_normalize_declared_creds_unit(raw, expected):
    from src.domains.mgmt.routes.plugins import _normalize_declared_creds
    assert _normalize_declared_creds(raw) == expected