"""Issue #4354：合成卡 stage 落库 + /mine 告警治理回归。

覆盖：
- `_is_synthetic_ident` 口径（0 / 空 / pr_ / pr- / pr:）；
- 新建档显式写 stage（合成卡 synthetic/pr、真实卡缺省 vod）；
- /mine 出口对合成卡不再逐行 WARNING，输出 is_synthetic/synthetic_kind；
- 真实单号空 stage 仍可观测且按行 600s 限频；
- 存量 0 号空 stage 回填迁移幂等可重入。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from src.api import issues_center as ic
from src.domains.runtime.migrations.issue_synthetic_stage_backfill import (
    MIGRATION,
    backfill_synthetic_stage,
    verify_synthetic_stage,
)
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/issue4354synthetic"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _clean()
    ic._stage_empty_warned.clear()


def teardown_function():
    _clean()
    ic._stage_empty_warned.clear()


def _insert(issue_number, stage=None, status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage) VALUES (?,?,?,?,?,?,?,?)",
            (0, "alice", REPO, issue_number, "T", "desc", status, stage))
        db.commit()
        return c.lastrowid


def _stage_of(issue_number):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT stage FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, issue_number))
        row = c.fetchone()
    return row[0] if row else None


def test_is_synthetic_ident():
    assert ic._is_synthetic_ident(0)
    assert ic._is_synthetic_ident("0")
    assert ic._is_synthetic_ident("pr_123_abc")
    assert ic._is_synthetic_ident("pr-123")
    assert ic._is_synthetic_ident("pr:20809")
    assert ic._is_synthetic_ident(123, "#pr_9_scene")
    assert not ic._is_synthetic_ident(4354)
    assert not ic._is_synthetic_ident("IKSQ4O")


def test_new_synthetic_card_writes_stage():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=1), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, "pr_9_scene-x", title="T", event_type="a2a_event")
    assert _stage_of("pr_9_scene-x") == "synthetic/pr"


def test_new_real_card_stage_defaults_to_vod():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=1), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 4354, title="T", event_type="issue_opened")
    assert _stage_of(4354) == "vod"


def test_mine_skips_warning_for_synthetic_card():
    _insert(0, stage=None, status="processing")
    with patch.object(ic.log, "warning") as _warn:
        items = ic._query_tasks("repo_key=?", [REPO], "id DESC")
    assert not any("stage empty from issue table" in str(c.args[0])
                   for c in _warn.call_args_list if c.args)
    item = items[0]
    assert item["stage"] == "synthetic/pr"
    assert item["is_synthetic"] is True
    assert item["synthetic_kind"] == ""


def test_mine_real_empty_stage_warns_once_per_window():
    _insert(9101, stage=None, status="processing")
    with patch.object(ic.log, "warning") as _warn:
        items = [ic._query_tasks("repo_key=?", [REPO], "id DESC")[0] for _ in range(3)]
    hits = [c for c in _warn.call_args_list
            if c.args and "stage empty from issue table" in str(c.args[0])]
    assert len(hits) == 1
    assert items[0]["stage"] == "vod"
    assert items[0]["is_synthetic"] is False


def test_backfill_is_idempotent():
    _insert(0, stage=None)
    backfill_synthetic_stage()
    assert _stage_of(0) == "synthetic/pr"
    backfill_synthetic_stage()
    assert _stage_of(0) == "synthetic/pr"
    verify_synthetic_stage()
    assert MIGRATION["version"] == "202611260003"