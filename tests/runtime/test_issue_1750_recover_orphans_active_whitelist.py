import asyncio
import os
import sys
import threading
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


@pytest.fixture()
def setup_db(monkeypatch):
    import sqlite3
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.routes.runtime as rt

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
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
        attempts INTEGER DEFAULT 0, pool_agent_type TEXT DEFAULT '',
        affinity_runtime_id INTEGER DEFAULT 0, pool_tag TEXT DEFAULT '',
        pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '',
        started_at TEXT, completed_at TEXT, created_at TEXT
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.Lock())
    monkeypatch.setattr(rt, "db", test_db)
    monkeypatch.setattr(rt, "db_lock", svc.db_lock)
    import src.session_manager as _sm
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", svc.db_lock)
    yield test_db
    test_db.close()


def _seed(c, tid, status="running", runtime_id=700, attempts=0,
          messages_ago=None, started_seconds_ago=600, created_seconds_ago=600):
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    created = (now - dt.timedelta(seconds=created_seconds_ago)).isoformat()
    started = (now - dt.timedelta(seconds=started_seconds_ago)).isoformat()
    c.execute("INSERT INTO agent_tasks (id, status, runtime_id, attempts, agent_type, "
              "pool_agent_type, agent_session_id, runtime_session_id, created_at, started_at) "
              "VALUES (?,?,?,?,?,'',?,?,?,?)",
              (tid, status, runtime_id, attempts, "coding", "s-" + tid, "ses-" + tid,
               created, started))
    if messages_ago is not None:
        ts = (now - dt.timedelta(seconds=messages_ago)).isoformat()
        c.execute("INSERT INTO task_messages (task_id, created_at, content) VALUES (?,?,?)",
                  (tid, ts, "alive"))


def _row(c, tid):
    return c.execute("SELECT status, attempts, runtime_id FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _call(runtime_id, active_task_ids=None):
    from src.domains.runtime.routes.runtime import runtime_recover_orphans, RecoverOrphansBody
    body = None if active_task_ids is None else RecoverOrphansBody(active_task_ids=active_task_ids)
    return runtime_recover_orphans(runtime_id, body=body, credential_id=0)



def test_a1_silent_task_in_whitelist_skipped_active(setup_db):
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (700,'codex','online',1,1)")
    _seed(c, "t_silent", started_seconds_ago=3600, messages_ago=None, attempts=1)
    c.commit()

    resp = _call(700, active_task_ids=["t_silent"])

    assert resp["skipped_active"] == ["t_silent"]
    assert resp["skipped_active_reason"]["t_silent"] == "active_whitelist"
    assert resp["recovered"] == [] and resp["force_failed"] == []
    status, attempts, rid = _row(c, "t_silent")
    assert status == "running" and attempts == 1 and rid == 700, "白名单命中不得改动任务"


def test_a1_whitelist_priority_over_grace_gate(setup_db):
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (701,'codex','online',1,1)")
    _seed(c, "t_young_active", runtime_id=701, started_seconds_ago=30, created_seconds_ago=40)
    c.commit()

    resp = _call(701, active_task_ids=["t_young_active"])

    assert resp["skipped_active"] == ["t_young_active"]
    assert resp["skipped_young"] == [], "白名单应优先于年龄闸门"
    assert _row(c, "t_young_active")[0] == "running"



def test_a2_true_orphan_recovered_with_empty_whitelist(setup_db):
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (702,'codex','online',1,1)")
    _seed(c, "t_orphan", runtime_id=702, started_seconds_ago=3600, messages_ago=None)
    c.commit()

    resp = _call(702, active_task_ids=None)

    assert resp["recovered"] == ["t_orphan"]
    status, attempts, rid = _row(c, "t_orphan")
    assert status == "queued" and attempts == 1 and rid == 0



def test_a3_whitelisted_task_not_pooled(setup_db):
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (703,'codex','online',1,3)")
    _seed(c, "t_double", runtime_id=703, started_seconds_ago=7200, messages_ago=None)
    c.commit()

    _call(703, active_task_ids=["t_double"])
    _call(703, active_task_ids=["t_double"])

    status, attempts, rid = _row(c, "t_double")
    assert (status, attempts, rid) == ("running", 0, 703)



def test_a4_attempts_single_increment(setup_db):
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (704,'codex','online',1,1)")
    _seed(c, "t_att", runtime_id=704, started_seconds_ago=3600, messages_ago=None)
    c.commit()

    _call(704)
    assert _row(c, "t_att")[1] == 1, "第一次回收 attempts 应 +1"

    import datetime as dt
    c.execute("UPDATE agent_tasks SET status='running', started_at=?, runtime_id=704 WHERE id='t_att'",
              ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=3600)).isoformat(),))
    c.commit()
    _call(704)
    assert _row(c, "t_att")[1] == 2, "第二次回收应再 +1（单次递增，不跳 +2）"



class _FakeClient:
    def __init__(self, ids):
        self.ids = ids
        self.recovered = []
        self.register_calls = 0

    async def reset_session(self):
        pass

    async def register(self, runtimes, device_name="", cli_version="", local_skills=None):
        self.register_calls += 1
        return self.ids, "probe-url"

    async def recover_orphans(self, runtime_id, active_task_ids=None):
        self.recovered.append((runtime_id, active_task_ids))


def test_a5_periodic_reregister_does_not_recover(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    client = _FakeClient([801, 802])
    with patch.object(agent_mod, "_discover_local_runtimes", return_value=[]):
        result = asyncio.run(agent_mod._reregister(
            client, prev_installed=[], device_name="dev", recover_orphans=False))
    assert result[0] == [801, 802]
    assert client.register_calls == 1
    assert client.recovered == [], "周期重注册不得回收"


def test_a5_reregister_defaults_to_no_recovery(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    client = _FakeClient([801])
    with patch.object(agent_mod, "_discover_local_runtimes", return_value=[]):
        result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="dev"))
    assert result[0] == [801]
    assert client.recovered == [], "默认 recover_orphans=False，不得无显式声明回收"


def test_a5_explicit_empty_whitelist_recovers(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    client = _FakeClient([801])
    with patch.object(agent_mod, "_discover_local_runtimes", return_value=[]):
        result = asyncio.run(agent_mod._reregister(
            client, prev_installed=[], device_name="dev", recover_orphans=True))
    assert result[0] == [801]
    assert client.recovered == [(801, None)], "显式要求回收时应空白名单"


def test_a5_rid_change_recovers_with_whitelist(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    client = _FakeClient([901, 902])
    changed = asyncio.run(agent_mod._recover_orphans_on_rid_change(
        client, prev_ids=[901], new_ids=[901, 902], active_tasks={"t_live": object()}))
    assert changed is True
    assert client.recovered == [(901, ["t_live"]), (902, ["t_live"])]


def test_a5_rid_unchanged_does_not_recover(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    client = _FakeClient([901])
    changed = asyncio.run(agent_mod._recover_orphans_on_rid_change(
        client, prev_ids=[901], new_ids=[901], active_tasks={"t_live": object()}))
    assert changed is False
    assert client.recovered == []


def test_a5_heartbeat_failure_reregister_keeps_whitelist(setup_db):
    from unittest.mock import AsyncMock
    from src.domains.runtime.engine import agent as agent_mod

    async def _drive(coro, duration=0.25):
        t = asyncio.ensure_future(coro)
        await asyncio.sleep(duration)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    client = AsyncMock()
    client.get_tags.return_value = []
    client.claim_by_tag.return_value = None
    client.claim.return_value = None
    client.heartbeat.return_value = None
    with patch.object(agent_mod, "_reregister",
                      new=AsyncMock(return_value=([2001], {}, []))) as m_rr:
        asyncio.run(_drive(agent_mod._run_loop(
            client, [1001], poll_interval=0.01, heartbeat_interval=0.01,
            max_concurrent=4, _test_active_tasks={"t_hb_live": "sid"})))
    assert m_rr.await_args.kwargs.get("recover_orphans") is False, \
        "心跳失败重注册不得默认空白名单无条件回收"
    client.recover_orphans.assert_awaited_with(2001, active_task_ids=["t_hb_live"])



def test_a6_silent_task_survives_periodic_cycle_loop_simulation(setup_db):
    from src.domains.runtime.engine import agent as agent_mod
    c = setup_db
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots) VALUES (1001,'codex','online',1,1)")
    _seed(c, "t_e2e", runtime_id=1001, started_seconds_ago=5000, messages_ago=None)
    c.commit()

    client = _FakeClient([1001])
    asyncio.run(agent_mod._recover_orphans_on_rid_change(
        client, prev_ids=[1001], new_ids=[1001], active_tasks={"t_e2e": "sid"}))
    assert client.recovered == []
    assert _row(c, "t_e2e")[0] == "running"

    resp = _call(1001, active_task_ids=["t_e2e"])
    assert resp["skipped_active"] == ["t_e2e"]
    assert _row(c, "t_e2e") == ("running", 0, 1001)

    c.execute("UPDATE agent_tasks SET status='completed' WHERE id='t_e2e'")
    c.commit()
    assert _row(c, "t_e2e")[0] == "completed"



class _FakeResp:
    def __init__(self, status=200, body=None):
        self.status = status
        self._body = body if body is not None else {}

    async def json(self):
        return self._body

    async def text(self):
        return ""


class _Ctx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


def _client():
    from unittest.mock import AsyncMock, MagicMock
    from src.domains.runtime.engine.client import RuntimeClient
    c = RuntimeClient("https://srv", "tok", timeout=1)
    c._session = AsyncMock()
    c._session.closed = False
    req = MagicMock()
    req.return_value = _Ctx(_FakeResp())
    c._session.request = req
    return c


def test_client_recover_orphans_default_body_empty():
    c = _client()
    out = asyncio.run(c.recover_orphans(5))
    assert c._session.request.call_args.kwargs["json"] == {}
    assert out == {}


def test_client_recover_orphans_passes_whitelist():
    c = _client()
    asyncio.run(c.recover_orphans(5, active_task_ids=["t1", "t2"]))
    assert c._session.request.call_args.kwargs["json"] == {"active_task_ids": ["t1", "t2"]}


def test_client_recover_orphans_returns_response_dict():
    c = _client()
    c._session.request.return_value = _Ctx(_FakeResp(body={"skipped_active": ["t1"]}))
    out = asyncio.run(c.recover_orphans(5, active_task_ids=["t1"]))
    assert out["skipped_active"] == ["t1"]
