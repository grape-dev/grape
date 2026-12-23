"""Issue #4354：合成卡 stage 落库 + /mine 告警治理回归。

覆盖：
- kernel.issue_ident 单一来源的合成判定与 stage 取值（0 / 空 / pr_ / pr- / pr:）；
- 三处建档（issues_center、routes.tasks、runtime.public）都显式写 stage；
- /mine 出口对合成卡不再逐行 WARNING，输出 is_synthetic/synthetic_kind；
- 真实单号空 stage 仍可观测（同一行首见 WARN、复现 debug，与基线 #4356 去重一致）；
- 存量 0 号空 stage 回填迁移幂等可重入（覆盖基线已回填成 vod 的行），谓词不被 MySQL 数字强转误伤。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from src.domains.runtime import issues_center as ic
from src.domains.runtime import public as rt_public
from src.domains.runtime.migrations.issue_synthetic_stage_backfill import (
    BACKFILL_WHERE,
    MIGRATION,
    backfill_synthetic_stage,
    verify_synthetic_stage,
)
from src.domains.runtime.routes import tasks as rt_tasks
from src.kernel.issue_ident import (
    DEFAULT_CARD_STAGE,
    SYNTHETIC_CARD_STAGE,
    card_stage_for_new_issue,
    is_synthetic_card_ident,
    synthetic_card_kind,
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


def _warn_hits(call_args_list):
    return [c for c in call_args_list
            if c.args and "stage empty from issue table" in str(c.args[0])]


def test_policy_single_source():
    assert ic._SYNTHETIC_STAGE is SYNTHETIC_CARD_STAGE
    assert ic._is_synthetic_ident is is_synthetic_card_ident
    assert ic._synthetic_kind is synthetic_card_kind
    assert SYNTHETIC_CARD_STAGE == "synthetic/pr"
    assert DEFAULT_CARD_STAGE == "vod"
    assert card_stage_for_new_issue(0) == SYNTHETIC_CARD_STAGE
    assert card_stage_for_new_issue(4354) == DEFAULT_CARD_STAGE
    assert card_stage_for_new_issue(4354, "coding") == "coding"
    assert synthetic_card_kind(0) == "assignee_subscription"
    assert synthetic_card_kind("pr_9_scene") == "pr_subscription"
    assert synthetic_card_kind(4354) == ""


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


def test_routes_tasks_card_writes_stage():
    with patch.object(rt_tasks, "_get_user_id_by_gitcode", return_value=1), \
         patch.object(rt_tasks, "_get_issue_title", return_value="T"), \
         patch.object(rt_tasks, "_ensure_task_conversation", return_value=""):
        rt_tasks.ensure_issue_task(REPO, "pr_88_scene", title="T", assignee="alice",
                                   event_type="a2a_event")
        rt_tasks.ensure_issue_task(REPO, 9201, title="T", assignee="alice",
                                   event_type="issue_opened")
    assert _stage_of("pr_88_scene") == "synthetic/pr"
    assert _stage_of(9201) == "vod"


def test_public_ensure_issue_card_writes_shared_stage():
    assert rt_public.ensure_issue_card(REPO, 9301) is True
    assert rt_public.ensure_issue_card(REPO, "pr_99_scene") is True
    assert _stage_of(9301) == "vod"
    assert _stage_of("pr_99_scene") == "synthetic/pr"


def test_mine_skips_warning_and_marks_synthetic_kind():
    _insert(0, stage=None, status="processing")
    _insert("pr_77_scene", stage=None, status="processing")
    with patch.object(ic.log, "warning") as _warn:
        items = ic._query_tasks("repo_key=?", [REPO], "id DESC")
    assert not _warn_hits(_warn.call_args_list)
    by_ident = {str(it["issue_number"]): it for it in items}
    assert by_ident["0"]["stage"] == "synthetic/pr"
    assert by_ident["0"]["is_synthetic"] is True
    assert by_ident["0"]["synthetic_kind"] == "assignee_subscription"
    assert by_ident["pr_77_scene"]["synthetic_kind"] == "pr_subscription"


def test_mine_real_empty_stage_warns_once_per_window():
    _insert(9101, stage=None, status="processing")
    with patch.object(ic.log, "warning") as _warn:
        items = [ic._query_tasks("repo_key=?", [REPO], "id DESC")[0] for _ in range(3)]
    assert len(_warn_hits(_warn.call_args_list)) == 1
    assert items[0]["stage"] == "vod"
    assert items[0]["is_synthetic"] is False


def test_warn_dedup_first_hit_warns_then_suppresses():
    """与基线 #4356 去重口径一致：同一 key 首见 WARN、复现 debug（不随请求数放大）。"""
    with patch.object(ic.log, "warning") as _warn:
        ic._warn_stage_empty_once(REPO, 9103)
        ic._warn_stage_empty_once(REPO, 9103)
    assert len(_warn_hits(_warn.call_args_list)) == 1


def test_backfill_is_idempotent():
    _insert(0, stage=None)
    backfill_synthetic_stage()
    assert _stage_of(0) == "synthetic/pr"
    backfill_synthetic_stage()
    assert _stage_of(0) == "synthetic/pr"
    verify_synthetic_stage()
    assert MIGRATION["version"] == "202611260006"
    assert "issue_number='0'" in BACKFILL_WHERE


def test_backfill_rewrites_vod_left_by_previous_migration():
    """基线 #4356 的 202611250010 会把 0 号空行先回填成 vod；本条须再收敛为 synthetic/pr。"""
    _insert(0, stage="vod")
    backfill_synthetic_stage()
    assert _stage_of(0) == "synthetic/pr"
    verify_synthetic_stage()
