import os, sys, json
from unittest.mock import patch, MagicMock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock



def _mock_runtimes(rows):
    mock_cursor = MagicMock()
    mock_cursor.execute = MagicMock()
    mock_cursor.fetchall.return_value = rows
    mock_db = MagicMock()
    mock_db.cursor.return_value = mock_cursor
    return mock_db


_LOCAL_IDS = []


def _seed_runtimes(rows):
    global _LOCAL_IDS
    _LOCAL_IDS = [r[0] for r in rows]
    names = [r[4] if len(r) > 4 else "lf-%d" % r[0] for r in rows]
    with db_lock:
        c = db.cursor()
        _ph = ",".join("?" * len(names))
        c.execute(f"DELETE FROM agent_runtimes WHERE name IN ({_ph})", tuple(names))
        for r in rows:
            eid, cred, status, healthy = r[0], r[1], r[2], r[3]
            name = r[4] if len(r) > 4 else "lf-%d" % eid
            scope = r[5] if len(r) > 5 else "global"
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, credential_id, healthy, busy_slots, max_concurrent, agent_tags, scope) "
                "VALUES (?,?,?,?,?,0,4,'[\"all\"]',?)",
                (eid, name, status, cred, healthy, scope))
        db.commit()


def _cleanup_runtimes():
    global _LOCAL_IDS
    if _LOCAL_IDS:
        with db_lock:
            c = db.cursor()
            for eid in _LOCAL_IDS:
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (eid,))
            db.commit()
        _LOCAL_IDS = []



def test_pool_only_local_direct_all_local():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2001, 0, "online", 1, "opencode", "global"),
                        (2002, 0, "online", 1, "codearts", "global")])
        rid = ep._pool_only_local_direct()
        assert rid in (2001, 2002)
    finally:
        _cleanup_runtimes()


def test_pool_only_local_direct_with_remote_returns_local():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2003, 0, "online", 1, "opencode", "global"),
                        (2004, 99, "online", 1, "opencode", "repo")])
        rid = ep._pool_only_local_direct()
        assert rid == 2003
    finally:
        _cleanup_runtimes()


def test_pool_only_local_direct_no_online_none():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2005, 0, "offline", 0, "opencode", "global"),
                        (2006, 0, "offline", 0, "codearts", "global")])
        assert ep._pool_only_local_direct() is None
    finally:
        _cleanup_runtimes()



def test_pool_only_local_direct_only_remote_repo_worker_none():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2011, 99, "online", 1, "opencode", "repo")])
        assert ep._pool_only_local_direct() is None
    finally:
        _cleanup_runtimes()


def test_pool_only_local_direct_remote_bot_local_repo_none():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2012, 0, "online", 1, "opencode", "repo")])
        assert ep._pool_only_local_direct() is None
    finally:
        _cleanup_runtimes()



def test_pool_only_local_direct_global_beats_local():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2013, 0, "online", 1, "opencode", "local"),
                        (2014, 0, "online", 1, "codearts", "global")])
        assert ep._pool_only_local_direct() == 2014
    finally:
        _cleanup_runtimes()



def test_pool_only_local_direct_priority_opencode_first():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2015, 0, "online", 1, "codearts", "global"),
                        (2016, 0, "online", 1, "opencode", "global")])
        assert ep._pool_only_local_direct() == 2016
    finally:
        _cleanup_runtimes()



def test_pool_only_local_direct_mixed_remotes_still_local():
    from src.domains.runtime.pipeline import event_pipeline as ep
    try:
        _seed_runtimes([(2017, 99, "online", 1, "hermes", "repo"),
                        (2018, 99, "online", 1, "opencode", "repo"),
                        (2019, 0, "online", 1, "opencode", "global")])
        assert ep._pool_only_local_direct() == 2019
    finally:
        _cleanup_runtimes()



def test_enqueue_broadcast_self_run_when_only_local():
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import event_archive as ea
    from src.domains.runtime.engine import service as svc
    from src.kernel.prompt_builder import build_devops_agent_prompt as _bdap

    fake_tid = "t_selftest"
    kwargs = {
        "repo_key": "gitcode:org/selftest", "seq": 9901, "agent_type": "vod",
        "backend": "opencode", "skill_name": "vod-cli",
        "evt": {"issue_id": "#9", "type": "issue_opened", "repository": "org/selftest",
                "payload": {}, "account": "u", "scene_id": ""},
        "skill_id": 0, "skill_path": "/s", "runtime_id": 0, "issue_id": "#9",
        "pool_engine_ids": "", "user_id": 0,
    }
    with patch.object(ep, "is_plugin_mode", return_value=True), \
         patch.object(ea, "init_event_json", return_value=None), \
         patch.object(_bdap, "__module__", "x"), \
         patch.object(ep, "prompt_ok" , create=True):
        with patch("src.kernel.prompt_builder.build_devops_agent_prompt", return_value="P"), \
             patch.object(svc, "enqueue_task", return_value=fake_tid), \
             patch.object(ep, "_pool_only_local_direct", return_value=24), \
             patch.object(ep, "start_direct_agent", return_value=None) as m_sda, \
             patch.object(ep, "get_agent_workdir", return_value="/ws"), \
             patch("src.api.session_store.get_or_create_agent_session", return_value={"id": "es1"}), \
             patch("src.api.session_store.get_or_create_issue_session", return_value={"id": "is1", "runtime_session_id": ""}), \
             patch("src.domains.runtime.event_store.update_event_config", return_value=None):
            ep._enqueue_pipeline_task(**kwargs)
    assert m_sda.called
    call_arg = m_sda.call_args[0][1]
    assert call_arg[1] == 9901
    assert call_arg[6] == 24
    assert call_arg[7] == fake_tid
