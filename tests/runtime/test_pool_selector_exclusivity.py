import json
import sqlite3
import threading

import pytest

import src.api.db_setup as db_setup_mod
import src.domains.mgmt.user.db as user_db_mod
import src.domains.runtime.engine.service as service_mod
from src.api.db_setup import init_database


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import src.session_manager as sm

    db_path = str(tmp_path / "exclusivity.db")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
               "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("DEVOPS_DB_PATH", db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", lock, raising=True)
    monkeypatch.setattr(db_setup_mod, "db", conn, raising=True)
    monkeypatch.setattr(db_setup_mod, "db_lock", lock, raising=True)
    monkeypatch.setattr(service_mod, "db", conn, raising=True)
    monkeypatch.setattr(service_mod, "db_lock", lock, raising=True)
    monkeypatch.setattr(user_db_mod, "db", conn, raising=True)
    monkeypatch.setattr(user_db_mod, "db_lock", lock, raising=True)
    init_database()
    yield conn
    conn.close()


def _enqueue(pool_engine_ids="", pool_selector=""):
    return service_mod.enqueue_task(
        agent_session_id="sess-excl", runtime_id=0, prompt="exclusivity",
        repo_key="gitcode:x/y", agent_type="qa", skill="",
        pool_agent_type="qa", pool_tag="qa",
        pool_engine_ids=pool_engine_ids, pool_selector=pool_selector)


def _row(conn, task_id):
    return conn.execute(
        "SELECT pool_engine_ids, pool_selector FROM agent_tasks WHERE id=?",
        (task_id,)).fetchone()


def test_both_pools_collapse_to_id_pool(env):
    tid = _enqueue(pool_engine_ids="[17382]",
                   pool_selector=json.dumps({"tags": ["scope:global"]}))
    ids, sel = _row(env, tid)
    assert ids == "[17382]"
    assert sel == "", "id 池非空时必须丢弃残留 selector（双闸门互斥）"


def test_pure_selector_untouched(env):
    sel_in = json.dumps({"tags": ["scope:repo"]})
    tid = _enqueue(pool_engine_ids="", pool_selector=sel_in)
    ids, sel = _row(env, tid)
    assert (ids or "") == ""
    assert json.loads(sel) == {"tags": ["scope:repo"]}


def test_empty_pool_placeholders_do_not_trigger_drop(env):
    sel_in = json.dumps({"tags": ["scope:repo"]})
    tid = _enqueue(pool_engine_ids="[]", pool_selector=sel_in)
    ids, sel = _row(env, tid)
    assert (ids or "") == "[]"
    assert json.loads(sel) == {"tags": ["scope:repo"]}
