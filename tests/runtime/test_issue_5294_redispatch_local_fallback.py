"""Issue #5294 QA 第 4 轮 Required（REQ-D14）：重派入口不得在开关开启时回退本机直连引擎。

背景：`src/domains/runtime/routes/events.py` 的插件模式重派（dispatched/running 与 queued
两条分支）先查远端引擎（``credential_id > 0``），查不到时自动回退 ``credential_id = 0`` 的
本机直连行，并随后直接 ``start_direct_agent`` 本机执行。开关 ``disable_recognize_local_engine``
开启时本机 ``local_claimer`` 已停止认领，该回退把任务送进无人认领的黑洞并绕过「主控只做
调度面」语义。

覆盖：
- UT-1 开关开启 + 仅本机在线 + dispatched/running 重派 → 不做本机回退（runtime_id=0，
  不触发本地直跑，WARNING 点名开关与 engine_unavailable）；
- UT-2 开关开启 + 远端与端机同时在线 → 仍优先远端（不回退、不直跑本机）；
- UT-3 开关开启 + 仅本机在线 + queued 池任务重派 → runtime_id=0，不触发本地直跑；
- UT-4 开关关闭（默认）→ 保留既有本机回退与直跑行为（回归对照）。
"""
import os
import sys
import threading

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest

RK = "gitcode:test/i5294r"
ENV = "GRAPE_DISABLE_LOCAL_ENGINE"


@pytest.fixture()
def setup_db(monkeypatch):
    """独立内存库：agent_tasks / agent_runtimes / runtime_credentials /
    engine_capabilities / events / devops_agent_session。"""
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
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '', runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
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
    _lock = threading.RLock()
    # redispatch_event 内部均为函数级 import：patch 模块属性即可全部生效
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db, raising=False)
    monkeypatch.setattr(_sm, "db_lock", _lock, raising=False)
    monkeypatch.setattr(_es, "db", test_db, raising=False)
    monkeypatch.setattr(_es, "db_lock", _lock, raising=False)
    monkeypatch.setattr(svc, "db", test_db, raising=False)
    monkeypatch.setattr(svc, "db_lock", _lock, raising=False)
    yield test_db
    test_db.close()


def _mk_engine(c, rid, name, tag, cred=63):
    import datetime as _dt
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
              "last_seen_at, busy_slots, max_concurrent, probe_status) "
              "VALUES (?,?, 'online', 1, 1, ?, ?, 0, 4, 'ok')",
              (rid, name, cred, _dt.datetime.now(_dt.timezone.utc).isoformat()))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (?,?,4,1)",
              (rid, tag))
    if cred:
        c.execute("INSERT INTO runtime_credentials (id, scope) VALUES (?, 'global')", (cred,))


def _mk_task(c, tid, status, runtime_id=0, pool_tag="", pool_eids="", seq=9601):
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
        "agent_session_id, issue_session_id, created_at, agent_type, event_seq, repo_key, "
        "issue_id, prompt, skill, event_type, account) "
        "VALUES (?,?,?,?,?,?, 'is', datetime('now'), 'coding', ?, ?, '5', 'do work', "
        "'skillx', 'push', 'tester')",
        (tid, status, runtime_id, pool_tag, pool_eids, "s1", seq, RK))


def _evt(seq=9601):
    return {"seq": seq, "repo_key": RK, "issue_id": "5", "event_type": "push",
            "status": "running", "payload": "{}", "source": "gitcode", "actor": "tester",
            "agent_type": "coding", "scene_id": ""}


def _patch_common(monkeypatch, seq=9601):
    from unittest.mock import MagicMock
    from src.domains.runtime.routes import events as ev
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import direct_executor as de
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime import event_store as est
    from src.api import deps as _deps
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_evt(seq)))
    monkeypatch.setattr(ev, "_audit_admin_action", MagicMock())
    monkeypatch.setattr(_deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(_deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: True)
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "enqueue_task", MagicMock(return_value="t_new"))
    monkeypatch.setattr(svc, "requeue_task", MagicMock())
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    start_direct = MagicMock()
    monkeypatch.setattr(de, "start_direct_agent", start_direct)
    return ev, svc, start_direct


# ===== UT-1：开关开启 + 仅本机在线 + running 重派 → 不回退本机、不直跑 =====

def test_running_redispatch_no_local_fallback_when_switch_on(setup_db, monkeypatch, caplog):
    c = setup_db
    monkeypatch.setenv(ENV, "1")
    _mk_engine(c, 77, "local-main", tag="coding", cred=0)  # 唯一在线引擎 = 本机直连
    _mk_task(c, "t_run1", "running", runtime_id=77, pool_tag="coding", pool_eids="[77]")
    setup_db.commit()
    ev, svc, start_direct = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(9601, user={"username": "admin"})

    assert res["task_id"] == "t_run1"
    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_run1'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 0, f"开关开启时不得回退本机直连，runtime_id 应为 0，实际 {row[1]}"
    start_direct.assert_not_called()
    assert any("engine_unavailable" in r.message and "disable_recognize_local_engine" in r.message
               for r in caplog.records), "应显式记录 engine_unavailable 并点明开关"


# ===== UT-2：开关开启 + 远端/本机同时在线 → 仍选远端 =====

def test_running_redispatch_prefers_remote_when_switch_on(setup_db, monkeypatch):
    c = setup_db
    monkeypatch.setenv(ENV, "1")
    _mk_engine(c, 77, "local-main", tag="coding", cred=0)
    _mk_engine(c, 301, "worker-a", tag="coding", cred=63)
    _mk_task(c, "t_run2", "running", runtime_id=77, pool_tag="coding", pool_eids="[77,301]")
    setup_db.commit()
    ev, svc, start_direct = _patch_common(monkeypatch)

    ev.redispatch_event_internal(9601, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_run2'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 301, f"应选远端引擎 301，实际 {row[1]}"
    start_direct.assert_not_called()


# ===== UT-3：开关开启 + 仅本机在线 + queued 池任务重派 → runtime_id=0、不直跑 =====

def test_queued_pool_redispatch_no_local_fallback_when_switch_on(setup_db, monkeypatch, caplog):
    c = setup_db
    monkeypatch.setenv(ENV, "1")
    _mk_engine(c, 77, "local-main", tag="coding", cred=0)
    _mk_task(c, "t_q3", "queued", runtime_id=0, pool_tag="coding", pool_eids="[77]")
    setup_db.commit()
    ev, svc, start_direct = _patch_common(monkeypatch)

    res = ev.redispatch_event_internal(9601, user={"username": "admin"})

    assert res["task_id"] == "t_q3"
    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_q3'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 0, f"queued 重派不得回退本机直连，runtime_id 应为 0，实际 {row[1]}"
    start_direct.assert_not_called()
    assert any("engine_unavailable" in r.message for r in caplog.records)


# ===== UT-3b：开关开启 + queued 任务旧绑定本机 + 无池标签 → 绑定失效、不直跑 =====

def test_queued_bound_local_direct_trigger_suppressed_when_switch_on(setup_db, monkeypatch):
    c = setup_db
    monkeypatch.setenv(ENV, "1")
    _mk_engine(c, 77, "local-main", tag="coding", cred=0)
    _mk_task(c, "t_q3b", "queued", runtime_id=77)  # 旧任务钉在本机直连行，无 pool_tag
    setup_db.commit()
    ev, svc, start_direct = _patch_common(monkeypatch)

    ev.redispatch_event_internal(9601, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_q3b'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 0, f"旧本机绑定应失效置 0，实际 {row[1]}"
    start_direct.assert_not_called()


# ===== UT-4：开关关闭（默认）→ 保留既有本机回退 + 直跑（回归对照） =====

def test_running_redispatch_keeps_local_fallback_when_switch_off(setup_db, monkeypatch):
    c = setup_db
    monkeypatch.delenv(ENV, raising=False)
    _mk_engine(c, 77, "local-main", tag="coding", cred=0)
    _mk_task(c, "t_run4", "running", runtime_id=77, pool_tag="coding", pool_eids="[77]")
    setup_db.commit()
    ev, svc, start_direct = _patch_common(monkeypatch)

    ev.redispatch_event_internal(9601, user={"username": "admin"})

    row = c.execute("SELECT status, runtime_id FROM agent_tasks WHERE id='t_run4'").fetchone()
    assert row[0] == "queued"
    assert row[1] == 77, f"开关关闭时应保留既有本机回退（rid=77），实际 {row[1]}"
    assert start_direct.call_count == 1, "开关关闭时应保留本机直跑触发（现状行为）"