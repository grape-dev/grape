import os
import sys
import hashlib

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6073.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_USER_ID = 6073001
_USER_NAME = "t6073user"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_ID, _USER_NAME))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        db.commit()


class _FakeRequest:
    headers = {}
    client = None


def _create_user_cred(name="t6073-worker"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, "
            "owner_id, repo_key, org_id, status) VALUES (?,?,?,?,?,?,?,NULL,'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, name, "user", _USER_NAME, "", ""))
        cid = c.lastrowid
        db.commit()
        return cid


def _register(cid, engine="t6073-opencode"):
    from src.domains.runtime.routes.runtime import runtime_register, RuntimeRegBody
    body = RuntimeRegBody(device_name="t6073-dev", runtimes=[{"name": engine, "version": "v1"}])
    return runtime_register(body, _FakeRequest(), credential_id=cid)


def _force_org_id(rid, value):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET org_id=? WHERE id=?", (value, rid))
        db.commit()


def _stored_org_id(rid):
    with db_lock:
        return db.cursor().execute(
            "SELECT org_id, typeof(org_id) FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()


class TestOrgIdTypeMismatch:
    def test_text_zero_does_not_emit_false_sync(self, caplog):
        cid = _create_user_cred()
        rid = _register(cid)["runtimes"][0]["id"]
        _force_org_id(rid, "0")
        assert _stored_org_id(rid) == ("0", "text"), "前置：列值应为 TEXT '0'"

        with caplog.at_level("INFO"):
            _register(cid)

        assert not any("engine_scope_synced" in r.message for r in caplog.records), \
            "TEXT '0' 与归一字符串哨兵 '' 同值，不应误报 engine_scope_synced"
        assert _stored_org_id(rid) == ("0", "text"), "同值注册不得回写 org_id"

    def test_real_org_drift_still_emits_event(self, caplog):
        cid = _create_user_cred()
        rid = _register(cid)["runtimes"][0]["id"]
        _force_org_id(rid, "5")

        with caplog.at_level("INFO"):
            _register(cid)

        assert any("engine_scope_synced" in r.message for r in caplog.records), \
            "真实 org_id 漂移必须仍输出 engine_scope_synced"
        assert _stored_org_id(rid) == ("", "text"), "真实漂移必须回写为字符串哨兵 ''"

    def test_uuid_org_id_preserved_not_collapsed_to_zero(self, caplog):
        cid = _create_user_cred()
        uuid_org = "0193f0aa-7c2b-7a3e-8d1f-abcdef012345"
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET org_id=? WHERE id=?", (uuid_org, cid))
            db.commit()

        rid = _register(cid)["runtimes"][0]["id"]
        assert _stored_org_id(rid) == (uuid_org, "text"), "uuid 组织 org_id 必须原样落库，不得折叠为 0"

        with caplog.at_level("INFO"):
            _register(cid)
        assert not any("engine_scope_synced" in r.message for r in caplog.records), \
            "uuid 组织同值注册不应误报 engine_scope_synced"
        assert _stored_org_id(rid) == (uuid_org, "text"), "uuid 组织同值注册不得回写 org_id"



def _online_engine_rows():
    with db_lock:
        cur = db.cursor()
        cur.execute("SELECT id, name, org_id FROM agent_runtimes "
                    "WHERE status='online' AND healthy=1 ORDER BY id")
        return list(cur.fetchall() or [])


def _onboarding(user):
    from unittest.mock import patch
    import src.domains.mgmt.public as _mgmt_public
    import src.domains.runtime.engine.executor as _engine_exec
    from src.domains.runtime.routes.runtime import runtime_engine_onboarding
    with patch.object(_mgmt_public, "get_server_base_url", return_value="https://t6073"), \
         patch.object(_engine_exec, "discover_backends", return_value=[]):
        return runtime_engine_onboarding(repo="", user=user)


class TestRegisteredEngineVisibleToConsumers:
    def test_registered_engine_visible_to_readers(self):
        from src.domains.runtime.pipeline.event_pipeline import _select_online_engine_for_org
        cid = _create_user_cred()
        rid = _register(cid, engine="t6073-onboard")["runtimes"][0]["id"]
        assert _stored_org_id(rid) == ("", "text"), "前置：注册链路应把未归属 org_id 落 ''"

        r = _onboarding({"username": _USER_NAME, "id": _USER_ID, "org_id": 0})
        assert r["needs_worker"] is False, "在线引擎存在仍误报 needs_worker（读侧 org 过滤分叉）"
        assert [e["id"] for e in r["remote_engines"]] == [rid]

        rows = _online_engine_rows()
        picked = _select_online_engine_for_org(rows, 0, True)
        assert picked is not None and picked[0] == rid, "未归属 ''/个人组织分支应选中该在线引擎"

        uuid_org = "0193f0aa-7c2b-7a3e-8d1f-abcdef012345"
        assert _select_online_engine_for_org([(rid, "x", uuid_org)], uuid_org, False)[0] == rid
        assert _select_online_engine_for_org([(rid, "x", "")], uuid_org, False) is None
        assert _select_online_engine_for_org([(rid, "x", "other-org")], uuid_org, False) is None
