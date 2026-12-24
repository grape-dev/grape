from __future__ import annotations

import sqlite3

import pytest

from src.api import db_setup as ds
from src.domains.runtime.migrations import issue_stage_backfill as mig



def _registered(name: str):
    _found = [m for m in ds._MIGRATIONS if m.name == name]
    assert len(_found) == 1, f"迁移未唯一登记: {name} -> {[m.version for m in _found]}"
    return _found[0]


def test_migration_registered_as_backfill_with_post_check():
    m = _registered("issue-stage-empty-backfill")
    assert m.version == "202611250010", "版本号须避开基线已占用的 202611250001..009、012..015"
    assert m.kind == "backfill"
    assert tuple(m.domains) == ("runtime",), "issue/events 归 runtime，须由 runtime 进程执行"
    assert callable(m.fn)
    assert callable(m.post_check), "回填迁移必须带 post_check（脏行计数=0 才盖章）"


def test_migration_version_does_not_collide_with_neighbour():
    _versions = [m.version for m in ds._MIGRATIONS]
    assert _versions.count("202611250010") == 1
    assert "202611250006" in _versions, "同批前置迁移（obs webhook 索引）应仍在册"



def _conn(with_stage: bool = True) -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    _stage_col = ", stage TEXT" if with_stage else ""
    c.executescript(
        "CREATE TABLE issue (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, assignee TEXT,"
        " repo_key TEXT, issue_number, title TEXT, task_description TEXT, status TEXT,"
        f" is_subtask_mode INTEGER, parent_issue_number, parent_issue_id TEXT, created_by TEXT{_stage_col});"
        "CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT,"
        " issue_id TEXT, agent_type TEXT, status TEXT);"
    )
    return c


def _add_issue(c, repo_key: str, number, stage) -> int:
    _cur = c.execute(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description,"
        " status, stage) VALUES ('0','alice',?,?,'t','d','active',?)",
        (repo_key, number, stage))
    return _cur.lastrowid


def _stage_of(c, issue_id: int):
    return c.execute("SELECT stage FROM issue WHERE id=?", (issue_id,)).fetchone()[0]


def test_backfill_fills_null_and_blank_rows_only():
    c = _conn()
    _null = _add_issue(c, "gitcode:acme/demo", 101, None)
    _empty = _add_issue(c, "gitcode:acme/demo", 102, "")
    _spaces = _add_issue(c, "gitcode:acme/demo", 103, "   ")
    _qa = _add_issue(c, "gitcode:acme/demo", 104, "qa")
    _done = _add_issue(c, "gitcode:acme/demo", 105, "done")

    stats = mig.backfill_empty_issue_stage(conn=c)

    assert (_stage_of(c, _null), _stage_of(c, _empty), _stage_of(c, _spaces)) == ("vod", "vod", "vod")
    assert (_stage_of(c, _qa), _stage_of(c, _done)) == ("qa", "done"), "非空 stage 不得被改写"
    assert stats["backfilled"] == 3
    assert stats["by_default"] == 3
    assert mig.count_empty_issue_stage(conn=c) == 0


def test_backfill_prefers_latest_events_agent_type():
    c = _conn()
    _coding = _add_issue(c, "gitcode:acme/demo", 201, None)
    _unknown = _add_issue(c, "gitcode:acme/demo", 202, "")
    _plain_ident = _add_issue(c, "gitcode:acme/demo", 203, None)

    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#201', 'vod', 'completed')")
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#201', 'coding', 'running')")
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#202', 'unknown-agent', 'completed')")
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '203', 'sre', 'completed')")

    stats = mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _coding) == "coding", "应取最新 seq 的 agent_type，而非最早一条"
    assert _stage_of(c, _unknown) == "vod", "白名单外 agent_type 不得写入 stage"
    assert _stage_of(c, _plain_ident) == "sre", "events.issue_id 裸数字形态也要能命中"
    assert stats["by_events"] == 2
    assert stats["by_default"] == 1


def test_backfill_ignores_other_repo_events():
    c = _conn()
    _tid = _add_issue(c, "gitcode:acme/demo", 301, None)
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/other', '#301', 'qa', 'completed')")

    mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _tid) == "vod"


def test_backfill_is_idempotent():
    c = _conn()
    _tid = _add_issue(c, "gitcode:acme/demo", 401, None)
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#401', 'qa', 'completed')")

    first = mig.backfill_empty_issue_stage(conn=c)
    second = mig.backfill_empty_issue_stage(conn=c)

    assert first["backfilled"] == 1 and _stage_of(c, _tid) == "qa"
    assert second["backfilled"] == 0 and second["scanned"] == 0
    assert _stage_of(c, _tid) == "qa"


def test_backfill_honours_batch_size():
    c = _conn()
    for _n in (501, 502, 503):
        _add_issue(c, "gitcode:acme/demo", _n, None)

    stats = mig.backfill_empty_issue_stage(conn=c, batch_size=1)

    assert stats["batches"] == 3
    assert stats["backfilled"] == 3
    assert mig.count_empty_issue_stage(conn=c) == 0


def test_backfill_adds_missing_stage_column_first():
    c = _conn(with_stage=False)
    _tid = c.execute(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description,"
        " status) VALUES ('0','alice','gitcode:acme/demo',601,'t','d','active')").lastrowid

    mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _tid) == "vod"



def test_post_check_raises_until_dirty_rows_reach_zero():
    c = _conn()
    _add_issue(c, "gitcode:acme/demo", 701, None)
    mig.backfill_empty_issue_stage(conn=c)
    mig.verify_issue_stage_backfilled(conn=c)

    _late = _add_issue(c, "gitcode:acme/demo", 702, "")
    with pytest.raises(RuntimeError) as ei:
        mig.verify_issue_stage_backfilled(conn=c)
    assert "202611250010" in str(ei.value) and "1" in str(ei.value)

    c.execute("DELETE FROM issue WHERE id=?", (_late,))
    mig.verify_issue_stage_backfilled(conn=c)


def test_post_check_reports_blank_string_rows():
    c = _conn()
    _add_issue(c, "gitcode:acme/demo", 801, "  ")
    assert mig.count_empty_issue_stage(conn=c) == 1
    with pytest.raises(RuntimeError):
        mig.verify_issue_stage_backfilled(conn=c)
