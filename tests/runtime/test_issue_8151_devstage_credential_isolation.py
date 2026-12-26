import shlex
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import devstage as ds_route
from src.domains.runtime.public import purge_env_credential_any
from src.kernel.session_manager import db, db_lock

ENV_NAME_FOREIGN = "issue8151-foreign"
ENV_NAME_GLOBAL = "issue8151-global"
ENV_NAME_OWNED = "issue8151-owned"
CID_FOREIGN = 9811
CID_GLOBAL = 9812
CID_OWNED = 9813
RID_FOREIGN = 9811
RID_GLOBAL = 9812
RID_OWNED = 9813


def _exec(sql, params=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, params)
        db.commit()


def _query(sql, params=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, params)
        return c.fetchall()


def _seed_credential(cid, name, scope, owner_name):
    _exec(
        "INSERT OR REPLACE INTO runtime_credentials "
        "(id, token_hash, name, owner_name, scope, status) "
        "VALUES (?,?,?,?,?,'active')",
        (cid, f"hash8151-{cid}", name, owner_name, scope))


def _seed_runtime(rid, cid, name):
    _exec(
        "INSERT OR REPLACE INTO agent_runtimes "
        "(id, credential_id, name, installed, healthy, status, scope, owner_id) "
        "VALUES (?,?,?,1,1,'online','user','')",
        (rid, cid, name))


def _cleanup():
    for cid in (CID_FOREIGN, CID_GLOBAL, CID_OWNED):
        _exec("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        _exec("DELETE FROM runtime_credentials WHERE token_hash=?", (f"hash8151-{cid}",))
    for rid in (RID_FOREIGN, RID_GLOBAL, RID_OWNED):
        _exec("DELETE FROM agent_runtimes WHERE id=?", (rid,))


@pytest.fixture(autouse=True)
def _clean_db():
    _cleanup()
    yield
    _cleanup()


def _mock_user(username="alice"):
    return {"username": username, "id": 1}


def _delete_with_envs(env_name, username):
    with patch.object(ds_route, "_get_ak_sk", return_value=("AK", "SK")), \
            patch.object(ds_route, "_list_envs", return_value=[{"id": "env-1", "name": env_name}]), \
            patch.object(ds_route, "_delete_env", return_value={"result": "ok"}):
        return ds_route.delete_environment(devstage_id="env-1", user=_mock_user(username))


def test_delete_keeps_foreign_and_global_credentials_with_same_name():
    _seed_credential(CID_FOREIGN, ENV_NAME_FOREIGN, "user", "bob")
    _seed_runtime(RID_FOREIGN, CID_FOREIGN, ENV_NAME_FOREIGN)
    _seed_credential(CID_GLOBAL, ENV_NAME_GLOBAL, "global", "")
    _seed_runtime(RID_GLOBAL, CID_GLOBAL, ENV_NAME_GLOBAL)

    _delete_with_envs(ENV_NAME_FOREIGN, "alice")
    _delete_with_envs(ENV_NAME_GLOBAL, "alice")

    assert _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_FOREIGN,)), "他人凭据不得被清理"
    assert _query("SELECT id FROM agent_runtimes WHERE id=?", (RID_FOREIGN,)), "他人 runtime 不得被清理"
    assert _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_GLOBAL,)), "全局凭据不得被清理"
    assert _query("SELECT id FROM agent_runtimes WHERE id=?", (RID_GLOBAL,)), "全局 runtime 不得被清理"


def test_delete_purges_owned_user_credential():
    _seed_credential(CID_OWNED, ENV_NAME_OWNED, "user", "alice")
    _seed_runtime(RID_OWNED, CID_OWNED, ENV_NAME_OWNED)

    result = _delete_with_envs(ENV_NAME_OWNED, "alice")

    assert result == {"result": "ok"}
    assert not _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_OWNED,))
    assert not _query("SELECT id FROM agent_runtimes WHERE id=?", (RID_OWNED,))


def test_purge_by_credential_id_verifies_owner_and_scope():
    _seed_credential(CID_FOREIGN, ENV_NAME_FOREIGN, "user", "bob")
    _seed_credential(CID_GLOBAL, ENV_NAME_GLOBAL, "global", "alice")
    _seed_runtime(RID_FOREIGN, CID_FOREIGN, ENV_NAME_FOREIGN)
    _seed_credential(CID_OWNED, ENV_NAME_OWNED, "user", "alice")
    _seed_runtime(RID_OWNED, CID_OWNED, ENV_NAME_OWNED)

    assert purge_env_credential_any("", "alice", CID_FOREIGN)["found"] is False
    assert purge_env_credential_any("", "alice", CID_GLOBAL)["found"] is False
    assert _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_FOREIGN,))
    assert _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_GLOBAL,))

    assert purge_env_credential_any("", "alice", CID_OWNED)["found"] is True
    assert not _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_OWNED,))


def test_purge_without_owner_is_noop():
    _seed_credential(CID_OWNED, ENV_NAME_OWNED, "user", "alice")
    _seed_runtime(RID_OWNED, CID_OWNED, ENV_NAME_OWNED)

    assert purge_env_credential_any(ENV_NAME_OWNED)["found"] is False
    assert _query("SELECT id FROM runtime_credentials WHERE id=?", (CID_OWNED,))


def _call_create(name="env-1", grape_server="", grape_token=""):
    body = ds_route.CreateEnvBody(name=name, grape_server=grape_server, grape_token=grape_token)
    with patch.object(ds_route, "_get_ak_sk", return_value=("AK", "SK")), \
            patch.object(ds_route, "_create_env_call_args", return_value={
                "template_id": "tpl", "flavor_id": "f", "cores": 4, "memory": 8, "arch": "ARM",
            }), \
            patch.object(ds_route, "_create_env", return_value="ds-new") as mock_create, \
            patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=""):
        result = ds_route.create_environment(body=body, user=_mock_user())
    return result, mock_create


@pytest.mark.parametrize("name", ["bad name", "bad;name", "bad$(id)", "a" * 65, ""])
def test_create_rejects_unsafe_name(name):
    with pytest.raises(HTTPException) as exc_info:
        _call_create(name=name)
    assert exc_info.value.status_code == 400


@pytest.mark.parametrize("token", [
    "rta_abc def", "rta_abc;rm -rf /", "rta_abc$(id)", "rta_abc'quote", 'rta_abc"quote',
])
def test_create_rejects_unsafe_token(token):
    with pytest.raises(HTTPException) as exc_info:
        _call_create(grape_server="https://grape.example.com", grape_token=token)
    assert exc_info.value.status_code == 400


@pytest.mark.parametrize("server", [
    "ftp://grape.example.com", "https://grape.example.com/path",
    "https://user:pass@grape.example.com", "https://grape.example.com/?q=1",
    "https://grape.example.com;id", "https://grape.example.com:99999",
])
def test_create_rejects_invalid_grape_server(server):
    with pytest.raises(HTTPException) as exc_info:
        _call_create(grape_server=server, grape_token="rta_valid-token_1")
    assert exc_info.value.status_code == 400


def test_create_quotes_init_script_arguments():
    token = "rta_abc~def"
    server = "https://grape.example.com:8443/"
    result, mock_create = _call_create(name="env-1", grape_server=server, grape_token=token)

    assert result["devstage_id"] == "ds-new"
    kwargs = mock_create.call_args.kwargs
    init_scripts = kwargs["init_scripts"]
    expected_curl = f"curl -fsSL {shlex.quote('https://grape.example.com:8443/api/runtime/install')} -o /tmp/install.sh"
    expected_bash = (
        f"bash /tmp/install.sh --token {shlex.quote(token)}"
        f" --server {shlex.quote('https://grape.example.com:8443')}"
        f" --device {shlex.quote('env-1')} --root"
    )
    assert init_scripts[0]["command"] == expected_curl
    assert init_scripts[1]["command"] == expected_bash
    assert "'rta_abc~def'" in init_scripts[1]["command"]