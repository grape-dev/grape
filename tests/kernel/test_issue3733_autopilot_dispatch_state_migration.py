import sqlite3

import pytest

from src.domains.mgmt.migrations.autopilot_dispatch_state import (
    backfill_dispatch_state as _backfill_autopilot_dispatch_state,
)
from src.domains.mgmt.public import AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION

_LEGACY_DDL = """
CREATE TABLE autopilot_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    repo_key        TEXT NOT NULL DEFAULT '',
    agent_type      TEXT NOT NULL DEFAULT 'issue',
    instruction     TEXT NOT NULL DEFAULT '',
    skill_name      TEXT NOT NULL DEFAULT '',
    cron            TEXT NOT NULL DEFAULT '*/30 * * * *',
    max_retry       INTEGER NOT NULL DEFAULT 3,
    enabled         INTEGER NOT NULL DEFAULT 1,
    last_run_at     TEXT DEFAULT '',
    next_run_at     TEXT DEFAULT '',
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now')),
    created_by      INTEGER DEFAULT 0
)
"""

_ROWS = [
    ("issue-patrol", "", 1),
    ("blank", "   ", 1),
    ("real", "跑一次构建", 1),
    ("off-empty", "", 0),
]


def _legacy_db(tmp_path):
    db = sqlite3.connect(str(tmp_path / "autopilot_3733.db"))
    c = db.cursor()
    c.execute(_LEGACY_DDL)
    c.executemany(
        "INSERT INTO autopilot_tasks (name, instruction, enabled) VALUES (?, ?, ?)", _ROWS)
    db.commit()
    return db


def _row(c, name):
    return c.execute(
        "SELECT dispatch_state, dispatch_state_reason, dispatch_state_at, enabled "
        "FROM autopilot_tasks WHERE name=?", (name,)).fetchone()


def test_backfill_adds_state_columns_and_marks_empty_instruction_rows(tmp_path):
    db = _legacy_db(tmp_path)
    c = db.cursor()

    marked = _backfill_autopilot_dispatch_state(c)
    db.commit()

    assert marked == 2, "只应标记 enabled=1 且指令为空的两行"
    state, reason, at, enabled = _row(c, "issue-patrol")
    assert state == AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION
    assert reason, "原因出参不得为空（界面按 code 取语言包，空值无从回退）"
    assert reason == AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION, (
        "原因出参是稳定 code 而非中文文案（D1 国际化守卫，dfcb3f80a）："
        "后端下发文案会让 en 界面出现 CJK，本条断言随之从「含『指令』」改为等于 code")
    assert at, "状态进入时间必须落库（跨进程判重权威）"
    assert enabled == 1, "不得改动 enabled——停用会掩盖空转事实"
    assert _row(c, "blank")[0] == AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION
    assert _row(c, "real") == ("", "", "", 1)
    assert _row(c, "off-empty") == ("", "", "", 0)


def test_backfill_is_idempotent(tmp_path):
    db = _legacy_db(tmp_path)
    c = db.cursor()

    assert _backfill_autopilot_dispatch_state(c) == 2
    at_first = _row(c, "issue-patrol")[2]

    assert _backfill_autopilot_dispatch_state(c) == 0
    assert _row(c, "issue-patrol")[2] == at_first
    assert _row(c, "issue-patrol")[0] == AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION


def test_backfill_does_not_resurrect_cleared_state(tmp_path):
    db = _legacy_db(tmp_path)
    c = db.cursor()
    _backfill_autopilot_dispatch_state(c)
    c.execute("UPDATE autopilot_tasks SET instruction='补齐后的巡检步骤', dispatch_state='', "
              "dispatch_state_reason='', dispatch_state_at='' WHERE name='issue-patrol'")
    db.commit()

    assert _backfill_autopilot_dispatch_state(c) == 0
    assert _row(c, "issue-patrol") == ("", "", "", 1)


def test_backfill_requires_strict_column_add(monkeypatch):
    from src.api import db_setup as _ds
    from src.domains.mgmt.migrations import autopilot_dispatch_state as mig

    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE autopilot_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, instruction TEXT DEFAULT '', "
        "enabled INTEGER DEFAULT 1, dispatch_state TEXT NOT NULL DEFAULT '', "
        "dispatch_state_reason TEXT NOT NULL DEFAULT '', dispatch_state_at TEXT NOT NULL DEFAULT '')")

    seen = []

    def _fake_ensure(c, tbl, col, ddl, **kw):
        seen.append((tbl, col, kw))

    monkeypatch.setattr(_ds, "_ensure_column", _fake_ensure, raising=False)
    mig.backfill_dispatch_state(db.cursor())

    assert [col for _tbl, col, _kw in seen] == [col for col, _ddl in mig.STATE_COLUMNS]
    assert all(_tbl == mig.TABLE for _tbl, _col, _kw in seen)
    assert all(kw.get("strict") is True and kw.get("raise_on_guard") is True
               for _tbl, _col, kw in seen), "补列失败必须抛错（不盖章），否则列缺失且永不重试"
    assert all(kw.get("allow_copy") is True for _tbl, _col, kw in seen), \
        "带 DEFAULT 的 TEXT 列在 MySQL 上需允许 COPY 降级"


def test_migration_registered_for_mgmt_domain():
    from src.api import db_setup

    mers = [m for m in db_setup._MIGRATIONS if m.version == "202611240007"]
    assert len(mers) == 1, [m.version for m in db_setup._MIGRATIONS if "2026112200" in m.version]
    assert mers[0].name == "autopilot-task-dispatch-state"
    assert tuple(mers[0].domains) == ("mgmt",)
