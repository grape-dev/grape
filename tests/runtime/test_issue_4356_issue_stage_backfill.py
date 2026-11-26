"""Issue #4356：issue.stage 空值存量回填迁移（202611250010，kind=backfill）。

生产形态：15 行 ``stage`` 为 NULL/空白串的 issue 卡片（assignee/PR 订阅合成卡 + 早期建档
窗口遗留），每次列表请求都在出口被归一成 vod 并逐行 WARN（174~244 条/小时）。

本文件只锁「回填迁移」这一层：登记契约、回填 scope、events 推断、幂等、post_check。
建档 INSERT 见 ``test_issue_4356_issue_card_stage.py``；出口告警去重见
``test_issue_4356_stage_empty_exit.py`` / ``test_issue_4356_mine_stage_warn_dedup.py``。

Seam：迁移函数按 ``conn`` 注入 in-memory sqlite（与 ``tests/mgmt/test_org_backfill_migrations.py`` 同款）。
"""
from __future__ import annotations

import sqlite3

import pytest

from src.api import db_setup as ds
from src.domains.runtime.migrations import issue_stage_backfill as mig


# ── 迁移登记契约 ──────────────────────────────────────────────────────────

def _registered(name: str):
    _found = [m for m in ds._MIGRATIONS if m.name == name]
    assert len(_found) == 1, f"迁移未唯一登记: {name} -> {[m.version for m in _found]}"
    return _found[0]


def test_migration_registered_as_backfill_with_post_check():
    """版本/类型/域/后置校验：缺 post_check 会让「没回填却盖章」永久跳过。"""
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


# ── 回填行为 ──────────────────────────────────────────────────────────────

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
    """NULL / '' / 纯空白 一律回填 vod；非空 stage 一行不改（含 qa/done）。"""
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
    """能推断真实阶段的按真实阶段回填；未知 agent / 空 issue_id 回 vod。"""
    c = _conn()
    _coding = _add_issue(c, "gitcode:acme/demo", 201, None)
    _unknown = _add_issue(c, "gitcode:acme/demo", 202, "")
    _plain_ident = _add_issue(c, "gitcode:acme/demo", 203, None)  # events 里用无 '#' 形态

    # 201：先 vod 后 coding（取 seq 最大者）
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#201', 'vod', 'completed')")
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#201', 'coding', 'running')")
    # 202：只有非白名单 agent_type → 不采用
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '#202', 'unknown-agent', 'completed')")
    # 203：events.issue_id 为裸数字形态
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/demo', '203', 'sre', 'completed')")

    stats = mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _coding) == "coding", "应取最新 seq 的 agent_type，而非最早一条"
    assert _stage_of(c, _unknown) == "vod", "白名单外 agent_type 不得写入 stage"
    assert _stage_of(c, _plain_ident) == "sre", "events.issue_id 裸数字形态也要能命中"
    assert stats["by_events"] == 2
    assert stats["by_default"] == 1


def test_backfill_ignores_other_repo_events():
    """跨仓同名单号不得串阶段（推断必须带 repo_key）。"""
    c = _conn()
    _tid = _add_issue(c, "gitcode:acme/demo", 301, None)
    c.execute("INSERT INTO events (repo_key, issue_id, agent_type, status) "
              "VALUES ('gitcode:acme/other', '#301', 'qa', 'completed')")

    mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _tid) == "vod"


def test_backfill_is_idempotent():
    """重跑零写入、不改变既有值（存量库/重启会反复执行）。"""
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
    """分批上限生效（spec：≤500/批）：batch_size=1 时 3 行 = 3 批。"""
    c = _conn()
    for _n in (501, 502, 503):
        _add_issue(c, "gitcode:acme/demo", _n, None)

    stats = mig.backfill_empty_issue_stage(conn=c, batch_size=1)

    assert stats["batches"] == 3
    assert stats["backfilled"] == 3
    assert mig.count_empty_issue_stage(conn=c) == 0


def test_backfill_adds_missing_stage_column_first():
    """极老库缺 stage 列时先补列再回填（否则 1054 会让迁移永久不盖章）。"""
    c = _conn(with_stage=False)
    _tid = c.execute(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description,"
        " status) VALUES ('0','alice','gitcode:acme/demo',601,'t','d','active')").lastrowid

    mig.backfill_empty_issue_stage(conn=c)

    assert _stage_of(c, _tid) == "vod"


# ── post_check ────────────────────────────────────────────────────────────

def test_post_check_raises_until_dirty_rows_reach_zero():
    c = _conn()
    _add_issue(c, "gitcode:acme/demo", 701, None)
    mig.backfill_empty_issue_stage(conn=c)
    mig.verify_issue_stage_backfilled(conn=c)  # 归零后放行（盖章）

    _late = _add_issue(c, "gitcode:acme/demo", 702, "")  # 新脏行（并发建档窗口）
    with pytest.raises(RuntimeError) as ei:
        mig.verify_issue_stage_backfilled(conn=c)
    assert "202611250010" in str(ei.value) and "1" in str(ei.value)

    c.execute("DELETE FROM issue WHERE id=?", (_late,))
    mig.verify_issue_stage_backfilled(conn=c)


def test_post_check_reports_blank_string_rows():
    """空白串（TRIM 后为空）也必须被计入脏行，不能只认 IS NULL。"""
    c = _conn()
    _add_issue(c, "gitcode:acme/demo", 801, "  ")
    assert mig.count_empty_issue_stage(conn=c) == 1
    with pytest.raises(RuntimeError):
        mig.verify_issue_stage_backfilled(conn=c)