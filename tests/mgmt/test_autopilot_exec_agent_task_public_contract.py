import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.routes import autopilot as ap
from src.domains.runtime import public as rt
from src.kernel.session_manager import db, db_lock

RT_ID = 16991
RK = "gitcode:autopilot/pr1699"
EXEC_BASE = 1905200000
ATID = "t_pr1699_bootstrap"


def _utcnow():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM autopilot_executions WHERE id >= ? AND id < ?",
                      (EXEC_BASE, EXEC_BASE + 1000))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_pr1699%' OR repo_key=?", (RK,))
        except Exception:
            pass
        db.commit()


def _seed_task(tid, seq, event_type="autopilot_event", created_at=None):
    _created = created_at or _iso(_utcnow())
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, event_seq, "
            "skill, started_at, result_text, created_at) "
            "VALUES (?,?,?,?,?, 'vod', ?, 'running', 'do work', '', '{}', '{}', ?, '', ?, ?, ?)",
            (tid, "sess-" + tid, RT_ID, RK, "#1699", event_type, seq,
             _iso(_utcnow()), "", _created))
        db.commit()


def _seed_exec(exec_id, task_id=1699, agent_task_id=None, started_at=None):
    _started = started_at or _iso(_utcnow() - timedelta(hours=1))
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (exec_id,))
        c.execute(
            "INSERT INTO autopilot_executions "
            "(id, task_id, status, retry_count, result, error, a2a_seq, agent_task_id, "
            " started_at, created_at) "
            "VALUES (?,?,'success',0,'ok','',?,?,?,?)",
            (exec_id, task_id, exec_id, agent_task_id, _started, _started))
        db.commit()


def _find(result, exec_id):
    for row in result["executions"]:
        if row["id"] == exec_id:
            return row
    raise AssertionError(f"seeded execution {exec_id} not returned")


@pytest.fixture(autouse=True)
def _setup():
    import src.kernel.session_manager
    _clean()
    yield
    _clean()



def test_public_exec_agent_task_returns_dict_keyed_by_column():
    _seed_task(ATID, EXEC_BASE + 1)
    row = rt.exec_agent_task(EXEC_BASE + 1, ATID)
    assert isinstance(row, dict), f"public 契约必须是 dict，实测 {type(row).__name__}"
    assert row.get("id") == ATID


def test_public_exec_agent_task_tuple_index_would_raise():
    _seed_task(ATID + "_idx", EXEC_BASE + 2)
    row = rt.exec_agent_task(EXEC_BASE + 2, ATID + "_idx")
    with pytest.raises(KeyError):
        row[0]


def test_public_exec_agent_task_none_when_no_match():
    _seed_exec(EXEC_BASE + 3)
    assert rt.exec_agent_task(EXEC_BASE + 3, "", _iso(_utcnow()), _iso(_utcnow())) is None



def _stub_visible_tasks(monkeypatch, task_id):
    monkeypatch.setattr(ap, "_visible_task_ids", lambda user: [task_id], raising=False)


def test_executions_resolves_legacy_agent_task_id_via_public_dict(monkeypatch):
    exec_id = EXEC_BASE + 10
    _seed_task(ATID, exec_id)
    _seed_exec(exec_id, agent_task_id=None)
    _stub_visible_tasks(monkeypatch, 1699)

    out = ap.list_executions(user={}, task_id=None, status=None, limit=50, offset=0)

    assert _find(out, exec_id)["agent_task_id"] == ATID


def test_executions_prefers_direct_agent_task_id_column(monkeypatch):
    exec_id = EXEC_BASE + 11
    _seed_task(ATID + "_other", exec_id)
    _seed_exec(exec_id, agent_task_id=ATID)
    _stub_visible_tasks(monkeypatch, 1699)

    out = ap.list_executions(user={}, task_id=None, status=None, limit=50, offset=0)

    assert _find(out, exec_id)["agent_task_id"] == ATID
