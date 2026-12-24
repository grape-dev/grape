from __future__ import annotations

import inspect
import logging

import pytest

from src.domains.runtime import issues_center as ic


@pytest.fixture(autouse=True)
def _reset_warn_cache():
    ic._stage_empty_warned.clear()
    yield
    ic._stage_empty_warned.clear()


def _stage_empty_records(caplog):
    return [r for r in caplog.records if "stage empty from issue table" in r.getMessage()]


def test_warn_once_per_key_then_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")

    ic._warn_stage_empty_once("gitcode:acme/demo", 901)
    ic._warn_stage_empty_once("gitcode:acme/demo", 901)
    ic._warn_stage_empty_once("gitcode:acme/demo", 901)

    _hits = _stage_empty_records(caplog)
    assert [r.levelno for r in _hits].count(logging.WARNING) == 1, "同 key 只允许一条 WARN"
    assert sum(1 for r in _hits if r.levelno == logging.DEBUG) == 2, "复现应降为 debug"


def test_warn_distinguishes_repo_and_issue_key(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")

    ic._warn_stage_empty_once("gitcode:acme/demo", 902)
    ic._warn_stage_empty_once("gitcode:acme/other", 902)
    ic._warn_stage_empty_once("gitcode:acme/demo", 903)

    assert sum(1 for r in _stage_empty_records(caplog) if r.levelno == logging.WARNING) == 3


def test_warn_cache_bounded(caplog):
    caplog.set_level(logging.DEBUG, logger="devops-bot")

    for _i in range(ic._STAGE_EMPTY_WARNED_MAX):
        ic._warn_stage_empty_once("gitcode:acme/demo", _i)
    assert len(ic._stage_empty_warned) == ic._STAGE_EMPTY_WARNED_MAX

    ic._warn_stage_empty_once("gitcode:acme/demo", 100000)
    assert len(ic._stage_empty_warned) == 1, "超限后应清空重建，而不是继续追加"


def test_query_tasks_loop_uses_dedup_helper():
    _src = inspect.getsource(ic._query_tasks)
    assert "_warn_stage_empty_once(_rk, r[3])" in _src
    assert "stage empty from issue table" not in _src, "告警文案应只在去重函数里出现一次"
