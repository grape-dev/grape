from __future__ import annotations

import logging

import pytest

from src.domains.runtime import issues_center as ic
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/issue4356mine"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        for _sql in ("DELETE FROM issue WHERE repo_key=?", "DELETE FROM events WHERE repo_key=?"):
            try:
                c.execute(_sql, (REPO,))
            except Exception:
                pass
        db.commit()
    ic._stage_empty_warned.clear()
    yield
    ic._stage_empty_warned.clear()


def _add_issue(number: int, stage):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, stage)"
            " VALUES (0, 'tester', ?, ?, 't', 'active', ?)", (REPO, number, stage))
        db.commit()


def _query():
    return ic._query_tasks("repo_key=?", [REPO], "created_at DESC")


def _stage_empty(caplog, level=None):
    _rows = [r for r in caplog.records if "stage empty from issue table" in r.getMessage()]
    return [r for r in _rows if level is None or r.levelno == level]


def test_repeat_requests_warn_once_per_key(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1001, None)
    _add_issue(1002, "")
    _add_issue(1003, "qa")

    _query()
    _first = _stage_empty(caplog, logging.WARNING)
    assert len(_first) == 2, f"首轮应每条脏行 1 条 WARN（实际 {len(_first)}）"
    _msgs = " | ".join(r.getMessage() for r in _first)
    assert "#1001" in _msgs and "#1002" in _msgs and "#1003" not in _msgs

    caplog.clear()
    _query()
    _query()
    assert _stage_empty(caplog, logging.WARNING) == [], "重复请求不得再刷 WARNING"
    assert len(_stage_empty(caplog, logging.DEBUG)) == 4, "复现应降为 DEBUG 留痕（保留可观测性）"


def test_new_dirty_row_after_fix_still_warns(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1101, None)
    _query()
    assert len(_stage_empty(caplog, logging.WARNING)) == 1

    caplog.clear()
    _add_issue(1102, "")
    _query()
    assert len(_stage_empty(caplog, logging.WARNING)) == 1
    assert "#1102" in _stage_empty(caplog, logging.WARNING)[0].getMessage()

    caplog.clear()
    _query()
    assert _stage_empty(caplog, logging.WARNING) == []


def test_empty_stage_still_normalized_to_vod(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1201, None)

    _items = {it["issue_number"]: it for it in _query()}

    assert _items[1201]["stage"] == "vod"
