"""Issue #2095（上游 #14）回归：存量库补齐 event_action_filter 默认规则。

验收：
- 空表 → 补满全部默认规则；
- 表里已有**部分**行（老版本只灌一半 / 用户先加了自定义规则）→ 补齐缺项，不能整表跳过
  （整表跳过 = 缺的规则命中 no_rule 按放行，webhook 事件行为与全新安装不一致且不报错）；
- 已有行（含用户改过的 allow/actor）原样保留，不被覆盖；
- 写入后仍缺 → 抛错让迁移不盖章（不假绿）。
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DEVOPS_DB_PATH", str(ROOT / "data" / "test_sessions.db"))


@pytest.fixture()
def dbs():
    import src.api.db_setup as m
    yield m


def _count(dbs):
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute("SELECT COUNT(*) FROM event_action_filter")
        return c.fetchone()[0]


def _keys(dbs):
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute("SELECT event_type, action FROM event_action_filter")
        return {(r[0], r[1]) for r in c.fetchall()}


def _reset(dbs):
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute("DELETE FROM event_action_filter")
        dbs.db.commit()


def _insert(dbs, evt, act, allow, actor="any", req="", block="", side=""):
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute(
            "INSERT INTO event_action_filter "
            "(event_type, action, allow, actor, require_changes, block_changes, "
            " handle_side_effect, priority, enabled, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,0,1,datetime('now'),datetime('now'))",
            (evt, act, allow, actor, req, block, side),
        )
        dbs.db.commit()


def _allow_of(dbs, evt, act):
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute("SELECT allow FROM event_action_filter WHERE event_type=? AND action=?", (evt, act))
        row = c.fetchone()
    return row[0] if row else None


def test_seeds_defaults_when_table_empty(dbs):
    _reset(dbs)
    assert _count(dbs) == 0
    dbs._fn_seed_event_action_filter_once()
    assert _keys(dbs) == set(dbs._EVENT_ACTION_FILTER_DEFAULT_KEYS), "空表应补满全部默认规则"
    assert _allow_of(dbs, "issue_updated", "close") == 2, "issue_updated/close 应为副作用-only(allow=2)"


def test_idempotent_when_rules_already_present(dbs):
    _reset(dbs)
    dbs._fn_seed_event_action_filter_once()
    first = _count(dbs)
    dbs._fn_seed_event_action_filter_once()
    assert _count(dbs) == first, "已有全部默认规则时再次迁移不得改变行数"


def test_backfills_missing_defaults_next_to_custom_rule(dbs):
    """自定义规则存在时，缺的默认项必须补上（旧实现整表跳过 → 这里会失败）。"""
    _reset(dbs)
    _insert(dbs, "custom_event", "custom_action", 1)
    dbs._fn_seed_event_action_filter_once()
    keys = _keys(dbs)
    assert ("custom_event", "custom_action") in keys, "自定义规则不能被删"
    missing = [k for k in dbs._EVENT_ACTION_FILTER_DEFAULT_KEYS if k not in keys]
    assert not missing, f"有自定义规则时仍须补齐默认项，实际缺 {missing}"


def test_backfills_partial_legacy_seed(dbs):
    """模拟老版本只灌了 2 条：其余 14 条必须补上。"""
    _reset(dbs)
    _insert(dbs, "issue_updated", "close", 2, side="close_issue_tasks")
    _insert(dbs, "pull_request_opened", "open", 1)
    dbs._fn_seed_event_action_filter_once()
    keys = _keys(dbs)
    missing = [k for k in dbs._EVENT_ACTION_FILTER_DEFAULT_KEYS if k not in keys]
    assert not missing, f"半套默认规则须补齐，实际缺 {missing}"
    assert len(dbs._EVENT_ACTION_FILTER_DEFAULT_KEYS) == len(keys)


def test_does_not_overwrite_user_modified_default_row(dbs):
    """用户把某条默认规则的 allow 改过 → 补种不得覆盖。"""
    _reset(dbs)
    _insert(dbs, "issue_updated", "update", 0, actor="user")
    dbs._fn_seed_event_action_filter_once()
    assert _allow_of(dbs, "issue_updated", "update") == 0, "用户改过的行不得被 INSERT OR IGNORE 之外的手段覆盖"
    assert _keys(dbs) == set(dbs._EVENT_ACTION_FILTER_DEFAULT_KEYS)


def test_raises_when_backfill_incomplete(dbs, monkeypatch):
    """写入没生效时必须抛错（否则迁移照样盖章 = 假绿）。"""
    _reset(dbs)
    monkeypatch.setattr(dbs, "_seed_event_action_filter", lambda: None)
    with pytest.raises(RuntimeError):
        dbs._fn_seed_event_action_filter_once()


def test_postcheck_passes_when_all_defaults_present(dbs):
    _reset(dbs)
    dbs._fn_backfill_event_action_filter_defaults()
    dbs._postcheck_backfill_event_action_filter_defaults()  # 不抛即通过


def test_postcheck_raises_when_a_default_is_missing(dbs):
    """盖章前校验：缺一条默认规则就不许盖章（缺项会被当 no_rule 放行）。"""
    _reset(dbs)
    dbs._fn_backfill_event_action_filter_defaults()
    with dbs.db_lock:
        c = dbs.db.cursor()
        c.execute("DELETE FROM event_action_filter WHERE event_type='pull_request_review' AND action='approve'")
        dbs.db.commit()
    with pytest.raises(RuntimeError):
        dbs._postcheck_backfill_event_action_filter_defaults()


def teardown_function(_fn):
    import src.api.db_setup as m
    _reset(m)