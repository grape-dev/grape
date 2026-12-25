import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.domains.runtime.engine.service import _collect_server_env
from src.domains.runtime.engine.env_extra_security import detect_static_ov_conf


def _mk_user(prefix: str) -> dict:
    import uuid
    return grape_account_db.create_grape_account(f"{prefix}_{uuid.uuid4().hex[:8]}",
                                                 email=None, password="pw")


@pytest.fixture(autouse=True)
def _clean():
    _uids = []
    yield _uids
    with db_lock:
        c = db.cursor()
        for uid in _uids:
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
        db.commit()


def test_ov_plugin_credentials_not_lifted(_clean):
    user = _mk_user("ovlift")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "plugin:hd-openviking",
                           {"ov_api_key": "ov-secret-1", "ov_base_url": "http://ov.test"})
    env = _collect_server_env(user["id"], "")
    assert "OV_API_KEY" not in env
    assert "OV_BASE_URL" not in env
    assert "ov-secret-1" not in env.values()


def test_ov_provider_credentials_not_lifted(_clean):
    user = _mk_user("ovprov")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "openviking",
                           {"ov_api_key": "ov-secret-2", "note": "x"})
    env = _collect_server_env(user["id"], "")
    assert "OV_API_KEY" not in env


def test_secret_named_keys_not_lifted(_clean):
    user = _mk_user("seckey")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "custom-tool",
                           {"deploy_hook": "https://hook.example/x",
                            "deploy_token": "tok-1", "api_key": "k-1",
                            "app_secret": "s-1", "password": "p-1"})
    env = _collect_server_env(user["id"], "")
    assert env.get("DEPLOY_HOOK") == "https://hook.example/x"
    assert "DEPLOY_TOKEN" not in env
    assert "API_KEY" not in env
    assert "APP_SECRET" not in env
    assert "PASSWORD" not in env


def test_oauth_identity_provider_not_lifted(_clean):
    user = _mk_user("oauthprov")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "gitcode", {"token": "pat-abc123"})
    env = _collect_server_env(user["id"], "")
    assert "TOKEN" not in env
    assert "pat-abc123" not in env.values()


def test_whitelisted_cloud_ak_sk_visible_to_sre_node(_clean):
    user = _mk_user("cloudak")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "huawei_cloud", {"ak": "ak-1", "sk": "sk-1"})
    user_db.set_credential(user["id"], "codearts", {"ak": "ca-1", "sk": "cs-1"})
    env = _collect_server_env(user["id"], "", agent_type="sre")
    assert env.get("HUAWEICLOUD_SDK_AK") == "ak-1"
    assert env.get("HUAWEICLOUD_SDK_SK") == "sk-1"
    assert env.get("CODEARTS_CLI_AK") == "ca-1"
    assert env.get("CODEARTS_CLI_SK") == "cs-1"


@pytest.mark.parametrize("agent_type", ["vod", "issue", "coding", "qa", ""])
def test_cloud_ak_sk_not_visible_to_non_sre_nodes(_clean, agent_type):
    user = _mk_user("cloudhide")
    _clean.append(user["id"])
    user_db.set_credential(user["id"], "huawei_cloud", {"ak": "ak-2", "sk": "sk-2"})
    user_db.set_credential(user["id"], "codearts", {"ak": "ca-2", "sk": "cs-2"})
    env = _collect_server_env(user["id"], "", agent_type=agent_type)
    for k in ("HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK",
              "CODEARTS_CLI_AK", "CODEARTS_CLI_SK"):
        assert k not in env, f"{k} 不应对 agent_type={agent_type!r} 上行"
    assert "ak-2" not in env.values() and "cs-2" not in env.values()



def test_detect_static_ov_conf_present(monkeypatch, tmp_path):
    (tmp_path / ".openviking").mkdir()
    (tmp_path / ".openviking" / "ovcli.conf").write_text("api_key=shared-static")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert detect_static_ov_conf() == os.path.join(str(tmp_path), ".openviking", "ovcli.conf")


def test_detect_static_ov_conf_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert detect_static_ov_conf() == ""
