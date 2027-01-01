import datetime as _dt
import os
import sys
import threading

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest

RK = "gitcode:test/i7826"
SEQ = 782601


@pytest.fixture()
def setup_db(monkeypatch):
    import sqlite3
    from src.domains.runtime.engine import service as svc

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '', pool_selector TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        serial_wait_since TEXT,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT '',
        worker_version TEXT DEFAULT '', backend_status TEXT DEFAULT '',
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '', runtime_info TEXT DEFAULT '',
        display_name TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active',
        max_concurrent INTEGER DEFAULT 0
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
    );
    CREATE TABLE runtime_health_scores (
        runtime_id INTEGER PRIMARY KEY, health_score INTEGER, total_tasks INTEGER,
        failed_tasks INTEGER, completed_tasks INTEGER, consecutive_failures INTEGER,
        failure_rate REAL, last_status TEXT, window_days INTEGER, updated_at TEXT,
        failed_tasks_effective INTEGER, last_failure_at TEXT, zero_delivery_tasks INTEGER
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE devops_agent_session (
        repo_key TEXT, agent_type TEXT, runtime_id INTEGER DEFAULT 0
    );
    """)
    lock = threading.RLock()
    import src.kernel.session_manager as sm
    import src.domains.runtime.event_store as event_store
    monkeypatch.setattr(sm, "db", test_db, raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)
    monkeypatch.setattr(event_store, "db", test_db, raising=False)
    monkeypatch.setattr(event_store, "db_lock", lock, raising=False)
    monkeypatch.setattr(svc, "db", test_db, raising=False)
    monkeypatch.setattr(svc, "db_lock", lock, raising=False)
    yield test_db
    test_db.close()


def _mk_engine(c, rid, name, *, tag="coding", cred=63, busy=0, probe_status="ok",
               worker_version="1.0.0", health_score=90, total=10, failed=0,
               consecutive=0, installed=1, healthy=1):
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
        "last_seen_at, busy_slots, max_concurrent, probe_status, worker_version, "
        "backend_status, provider, runtime_type, runtime_info, display_name) "
        "VALUES (?,?, 'online', ?, ?, ?, ?, ?, 4, ?, ?, '', '', 'local', '', ?)",
        (rid, name, healthy, installed, cred, now, busy, probe_status, worker_version, name))
    c.execute(
        "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
        "VALUES (?,?,4,1)", (rid, tag))
    if cred:
        c.execute(
            "INSERT OR IGNORE INTO runtime_credentials (id, scope, max_concurrent) "
            "VALUES (?, 'global', 0)", (cred,))
    c.execute(
        "INSERT OR REPLACE INTO runtime_health_scores (runtime_id, health_score, total_tasks, "
        "failed_tasks, completed_tasks, consecutive_failures, failure_rate, last_status, "
        "window_days, updated_at, failed_tasks_effective, last_failure_at, zero_delivery_tasks) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 7, ?, ?, ?, 0)",
        (rid, health_score, total, failed, total - failed, consecutive,
         (float(failed) / total) if total else 0.0, "failed" if failed else "completed",
         now, failed, now if failed else ""))


def _mk_task(c, tid, status, *, runtime_id=0, pool_tag="coding", pool_eids="",
             seq=SEQ):
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
        "agent_session_id, issue_session_id, created_at, agent_type, event_seq, repo_key, "
        "issue_id, prompt, skill, event_type, account) "
        "VALUES (?,?,?,?,?,?, 'is', datetime('now'), 'coding', ?, ?, '5', 'do work', "
        "'skillx', 'push', 'tester')",
        (tid, status, runtime_id, pool_tag, pool_eids, "s1", seq, RK))


def _patch_common(monkeypatch):
    from unittest.mock import MagicMock
    from src.domains.runtime.routes import events as ev
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime import event_store as est
    from src.api import deps
    from src.domains.mgmt.user import db as udb

    evt = {"seq": SEQ, "repo_key": RK, "issue_id": "5", "event_type": "push",
           "status": "running", "payload": "{}", "source": "gitcode", "actor": "tester",
           "agent_type": "coding", "scene_id": ""}
    monkeypatch.setattr(ev, "_load_event", lambda s: dict(evt))
    monkeypatch.setattr(ev, "_audit_admin_action", MagicMock())
    monkeypatch.setattr(deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: True)
    from src.domains.runtime.engine import repo_dispatch_policy as rdp
    monkeypatch.setattr(rdp, "repo_is_private", lambda rk: False)
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "enqueue_task", MagicMock(return_value="t_new"))
    monkeypatch.setattr(svc, "requeue_task", MagicMock())
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    return ev


def test_redispatch_skips_low_score_worker(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 601, "bad-worker", busy=0, health_score=24, total=23, failed=21)
    _mk_engine(c, 602, "good-worker", busy=1, health_score=90, total=10, failed=0)
    _mk_task(c, "t_7826_a", "running", runtime_id=601, pool_eids="[601,602]")
    c.commit()
    ev = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(SEQ, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_7826_a'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 602
    sel = res.get("engine_selection") or {}
    assert sel.get("status") == "selected" and sel.get("runtime_id") == 602
    assert any(b.get("runtime_id") == 601 and b.get("reason_code") == "low_score"
               for b in sel.get("blocked") or [])


def test_redispatch_skips_dispatch_blocked_executor_worker(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 611, "broken-worker", busy=0, probe_status="spawn_failed")
    _mk_engine(c, 612, "healthy-worker", busy=5)
    _mk_task(c, "t_7826_b", "queued", runtime_id=0, pool_eids="[611,612]")
    c.commit()
    ev = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(SEQ, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_7826_b'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 612
    sel = res.get("engine_selection") or {}
    assert sel.get("status") == "selected" and sel.get("runtime_id") == 612
    assert any(b.get("runtime_id") == 611
               and b.get("reason_code") == "executor_unverified"
               for b in sel.get("blocked") or [])


def test_redispatch_all_candidates_blocked_reports_reason(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 621, "bad-worker-only", busy=0, health_score=20, total=23, failed=21)
    _mk_task(c, "t_7826_c", "queued", runtime_id=0, pool_eids="[621]")
    c.commit()
    ev = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(SEQ, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_7826_c'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 0
    sel = res.get("engine_selection") or {}
    assert sel.get("status") == "blocked"
    assert sel.get("reason_code") == "low_score"
    assert sel.get("reason_codes") == ["low_score"]
    assert [b.get("runtime_id") for b in sel.get("blocked") or []] == [621]
    assert sel["blocked"][0].get("health_score") == 20
    assert sel["blocked"][0].get("health_threshold") == 30
    assert [c.get("runtime_id") for c in sel.get("candidates") or []] == [621]


def test_redispatch_selection_matches_unified_dispatch_decision(setup_db, monkeypatch):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch
    from src.domains.runtime.public import machine_health_capacity_reader

    c = setup_db
    _mk_engine(c, 631, "blocked-low", busy=0, health_score=20, total=23, failed=21)
    _mk_engine(c, 632, "blocked-exec", busy=0, probe_status="spawn_failed")
    _mk_engine(c, 633, "eligible-busy", busy=2)
    _mk_engine(c, 634, "eligible-idle", busy=1)
    _mk_task(c, "t_7826_d", "queued", runtime_id=0, pool_eids="[631,632,633,634]")
    c.commit()
    ev = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(SEQ, user={"username": "admin"})

    verdicts = {
        rid: evaluate_engine_dispatch(
            rid, allow_compute=False,
            provider_capacity_reader=machine_health_capacity_reader)
        for rid in (631, 632, 633, 634)
    }
    ordered = [631, 632, 634, 633]
    expected = next(rid for rid in ordered if not verdicts[rid]["dispatch_blocked"])
    row = c.execute("SELECT runtime_id FROM agent_tasks WHERE id='t_7826_d'").fetchone()
    assert row[0] == expected == 634
    sel = res.get("engine_selection") or {}
    assert sel.get("status") == "selected" and sel.get("runtime_id") == expected
    blocked = {b.get("runtime_id"): b.get("reason_code") for b in sel.get("blocked") or []}
    for rid in (631, 632):
        assert verdicts[rid]["dispatch_blocked"] is True
        assert blocked[rid] == verdicts[rid]["dispatch_block_reason"]
    assert [cand.get("runtime_id") for cand in sel.get("candidates") or []] == ordered


def test_redispatch_merge_keeps_candidates_for_remote_and_local_fallback(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 651, "remote-low", cred=63, busy=0,
               health_score=20, total=23, failed=21)
    _mk_engine(c, 652, "local-low", cred=0, busy=0,
               health_score=20, total=23, failed=21)
    _mk_task(c, "t_7826_e", "running", runtime_id=651, pool_eids="[651,652]")
    c.commit()
    ev = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(SEQ, user={"username": "admin"})

    sel = res.get("engine_selection") or {}
    assert sel.get("status") == "blocked"
    assert {b.get("runtime_id") for b in sel.get("blocked") or []} == {651, 652}
    assert {cand.get("runtime_id") for cand in sel.get("candidates") or []} == {651, 652}


def test_terminal_reuse_plugin_select_uses_dispatch_decision(setup_db, monkeypatch):
    import json
    import threading
    from types import SimpleNamespace
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime.pipeline import redispatch_flow as rf
    from src.domains.runtime.routes import events as ev

    c = setup_db
    _mk_engine(c, 641, "reuse-low", busy=0, health_score=20, total=23, failed=21)
    _mk_engine(c, 642, "reuse-good", busy=1)
    c.commit()

    state = SimpleNamespace(
        seq=SEQ,
        old={
            "repo_key": RK, "issue_id": "5", "user_id": 0,
            "pool_tag": "coding", "pool_engine_ids": "[641,642]",
            "agent_type": "coding", "prompt": "do work", "skill": "skillx",
            "event_type": "push",
        },
        evt={"seq": SEQ, "repo_key": RK, "issue_id": "5", "agent_type": "coding",
             "scene_id": ""},
        _binding_info={},
        is_plugin_mode=lambda: True,
        _sel_mode_253=False,
        _hide_local_engine_253=False,
        _pool_253_authoritative=False,
        _pool_253="",
        _pool_ids_253="[641,642]",
        _rp_sel_253="",
        _loop_pool_ids="[641,642]",
        _loop_pool_ids_text="[641,642]",
        _loop_pool_selector="",
        _loop_pool_authoritative=False,
        _loop_selector_mode=False,
        _hide_local_engine=False,
        db=c,
        db_lock=threading.RLock(),
        _rid=0,
        _sid="",
        _evt_row_type="",
        _prompt_source="snapshot",
        _fallback_missed_reason="",
        _json=json,
    )
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "runtime_credential_id", lambda rid: 0)
    monkeypatch.setattr(ev, "_enqueue_task_verified", lambda seq, **kw: "t_new")
    monkeypatch.setattr(ev, "_build_enqueue_kwargs", lambda *a, **k: {})
    from src.domains.runtime.engine import repo_dispatch_policy as rdp
    monkeypatch.setattr(rdp, "repo_is_private", lambda rk: False)

    stopped, value = rf._redispatch_reuse_task_plugin_select(state)

    assert stopped is False and value is None
    assert state._rid == 642
    sel = state._binding_info.get("engine_selection") or {}
    assert sel.get("status") == "selected" and sel.get("runtime_id") == 642
    assert any(b.get("runtime_id") == 641 and b.get("reason_code") == "low_score"
               for b in sel.get("blocked") or [])
    assert [cand.get("runtime_id") for cand in sel.get("candidates") or []] == [641, 642]
