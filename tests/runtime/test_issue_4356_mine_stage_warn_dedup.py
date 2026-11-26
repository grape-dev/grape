"""Issue #4356（合并 #4354）：列表出口空 stage 归一告警去重（同一 key 只 WARN 一次）。

生产形态：15 行 ``issue.stage`` 空值 × 每小时列表请求数 = 174~244 条同文案 WARN（4 台
主控合计），把真实告警淹没。修复口径（#2111 归一行为不变，只降噪）：同一
``(repo_key, issue_number)`` 进程内首见 1 条 WARNING，复现降 DEBUG；容量上限 2048。

Seam：``issues_center._query_tasks``（``/mine``、repo 列表、COUNT 富化共用的出口循环）
+ 真实 sqlite 库（``db_setup.init_database()``），不 mock 内部实现。
"""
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
            except Exception:  # noqa: BLE001 - 表缺失时保持其它用例不受影响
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
    """走 /mine 同一个出口循环（归一 + 告警都在这里）。"""
    return ic._query_tasks("repo_key=?", [REPO], "created_at DESC")


def _stage_empty(caplog, level=None):
    _rows = [r for r in caplog.records if "stage empty from issue table" in r.getMessage()]
    return [r for r in _rows if level is None or r.levelno == level]


def test_repeat_requests_warn_once_per_key(caplog):
    """同一批脏行：首次请求每条 WARN 一次，重复请求只留 DEBUG（不随请求数放大）。"""
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1001, None)
    _add_issue(1002, "")
    _add_issue(1003, "qa")  # 非脏行：不产生告警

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
    """去重不吞新信号：修复后才出现的新脏行，仍会 WARN 一次（可观测性不丢）。"""
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1101, None)
    _query()
    assert len(_stage_empty(caplog, logging.WARNING)) == 1

    caplog.clear()
    _add_issue(1102, "")  # 新脏行（并发建档窗口）
    _query()
    assert len(_stage_empty(caplog, logging.WARNING)) == 1
    assert "#1102" in _stage_empty(caplog, logging.WARNING)[0].getMessage()

    caplog.clear()
    _query()
    assert _stage_empty(caplog, logging.WARNING) == []


def test_empty_stage_still_normalized_to_vod(caplog):
    """降噪不改归一语义：出口 stage 仍恒非空 vod（#2111 行为不变）。"""
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    _add_issue(1201, None)

    _items = {it["issue_number"]: it for it in _query()}

    assert _items[1201]["stage"] == "vod"