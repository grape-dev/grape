"""Issue #6585：pre-merge QA gate 关联解析收敛 + 被审 head 校验。

验收四类：
- 仅含引用性 #N（参照/参见）的 PR 不再被这些单旧 fail 结论拦截；
- rebase 后 head 变化时旧 head 的 qa fail 不拦截当前 head（stale 放行）；
- 显式关联单且被审 head == 当前 head 的真实 fail 仍 409，detail 带两段 sha；
- qa 事件 head 缺失时按 stale-unknown 放行。

跑法（仓库根目录）：
PYTHONPATH=. python -m pytest -q tests/runtime/test_issue_6585_pre_merge_qa_head.py
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:org/issue6585"
NUM = 6585
HEAD = "a" * 40
OLD_HEAD = "b" * 40
_FAIL_TEXT = "审查完成：不通过（1 项阻塞）"


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (REPO, "org", "issue6585", "org/issue6585", 1, "bot_issue6585_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "event_skipped", "managed_repos"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()


def _seed_issue(num=NUM, status="processing"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, ?, NULL, NULL, '')", (REPO, num, status))
        db.commit()
    set_issue_stage(REPO, f"#{num}", "sre", "sre")


def _seed_qa_fail(num, head_sha):
    payload = json.dumps({"delivery_sha": head_sha}) if head_sha else None
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
            "status, result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?)",
            (REPO, f"#{num}", "a2a_event", "qa", "completed", _FAIL_TEXT, "",
             payload))
        db.commit()


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


def _detail(body="", issues=None, head_ref="feat/issue-%d" % NUM, head_sha=HEAD):
    return {"number": 9, "body": body, "state": "open",
            "issues": issues or [],
            "head": {"ref": head_ref, "sha": head_sha},
            "base": {"ref": "weekly-mys", "sha": "c" * 40}}


def _run_gate(detail):
    from fastapi import HTTPException

    from src.api import git_repo_api
    _clear_annotation_cache()
    with patch("src.api.merge_gate.record_gate_log") as _log, \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        try:
            git_repo_api._pre_merge_qa_gate(
                "org", "issue6585", 9, "gitcode", "tok", REPO,
                pr_detail=detail, detail_loaded=True)
        except HTTPException as _exc:
            return _exc, _log
    return None, _log


def test_reference_only_numbers_do_not_gate():
    """正文「参照 #833」不把 #833 的旧 fail 带进当前 PR 门禁。"""
    _seed_issue(num=833)
    _seed_qa_fail(833, HEAD)
    _seed_issue(num=NUM)
    _exc, _log = _run_gate(_detail(
        body="实现本 PR；参照 #833、参见 #840 作为背景。",
        head_ref="feat/issue-%d" % NUM, head_sha=HEAD))
    assert _exc is None, getattr(_exc, "detail", _exc)
    _log.assert_not_called()


def test_explicit_association_same_head_still_blocks_with_shas():
    """显式关联 + 被审 head == 当前 head + fail → 409，detail 结构化含两段 sha。"""
    _seed_issue(num=NUM)
    _seed_qa_fail(NUM, HEAD)
    _exc, _log = _run_gate(_detail(
        body="close #6585", issues=[{"number": NUM}], head_sha=HEAD))
    assert _exc is not None
    assert _exc.status_code == 409
    _d = _exc.detail
    assert _d["issue_number"] == NUM
    assert _d["reviewed_head"] == HEAD
    assert _d["current_head"] == HEAD
    assert _d["stale"] is False
    assert _d["verdict"] == "fail"
    assert _d["seq"]
    assert HEAD in _d["message"]
    assert _d["gate"]["phase"] == "pre_merge_qa"


def test_stale_head_after_rebase_does_not_block():
    """rebase 后当前 head 与 qa 被审 head 不同 → stale 放行并记录两段 sha。"""
    _seed_issue(num=NUM)
    _seed_qa_fail(NUM, OLD_HEAD)
    _exc, _log = _run_gate(_detail(
        body="close #6585", issues=[{"number": NUM}], head_sha=HEAD))
    assert _exc is None, getattr(_exc, "detail", _exc)
    _log.assert_called_once()
    _args = _log.call_args[0]
    assert _args[2] == "pre_merge_qa"
    assert _args[3] == "stale_passed"
    _hit = _args[4]["stale_issues"][0]
    assert _hit["reviewed_head"] == OLD_HEAD
    assert _hit["current_head"] == HEAD


def test_missing_reviewed_head_does_not_block():
    """qa 事件无被审 head 字段 → stale-unknown 放行，不误拦。"""
    _seed_issue(num=NUM)
    _seed_qa_fail(NUM, "")
    _exc, _log = _run_gate(_detail(
        body="close #6585", issues=[{"number": NUM}], head_sha=HEAD))
    assert _exc is None, getattr(_exc, "detail", _exc)
    _log.assert_called_once()
    assert _log.call_args[0][3] == "stale_passed"


def test_declarative_extractor_ignores_reference_mentions():
    from src.domains.runtime.vcs.issue_ref_filter import (
        extract_declarative_issue_nums,
    )
    assert extract_declarative_issue_nums("参照 #1、参见 #2、见 #3") == []
    assert extract_declarative_issue_nums(
        "fixes #4, closes #5, 修复 #6, 关联 #7, 关闭 Issue #8") == [4, 5, 6, 7, 8]