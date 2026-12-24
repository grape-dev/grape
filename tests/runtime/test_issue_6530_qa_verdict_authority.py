"""Issue #6530：QA 门禁以显式 verdict 为登记权威判据并修正门禁评论 PR 关联。

复现：
- QA 事件 result 首句 `verdict=PASS（...兼容/不支持...）`，平台仍按文本否定词判 fail；
- 门禁评论关联到该 Issue 无关的最近 PR（PR #34），而本单 PR 为 #26。

覆盖：
- 正文显式 verdict=PASS / QA verdict=PASS 优先于否定词扫描；
- 显式 verdict=FAIL 仍阻断；
- 多轮 QA 结论以最新一轮为准；
- 门禁评论只关联 QA 事件实际被审 PR；无唯一在途 PR 时标注「未关联」；
- 重登记 / 解除接口：解除后门禁放行，fail 重登记继续阻断。
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

_REPO = "gitcode:org/issue6530"
_NUM = 6530


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "issue6530", "org/issue6530", 1, "bot_issue6530_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "managed_repos"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', NULL, NULL, '')", (_REPO, _NUM))
        db.commit()


def _seed_event(agent, status, result="", payload=None, event_type="a2a_event"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
            "result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", event_type, agent, status, result, "",
             json.dumps(payload, ensure_ascii=False) if payload else None))
        db.commit()


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


def test_explicit_pass_with_negative_words_is_pass():
    _seed()
    _seed_event("qa", "completed",
                "verdict=PASS（文档/兼容矩阵收敛口径）：以下兼容项不支持，上一轮 2 项失败已修复")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False, info
    assert info["conclusion"] == "pass", info
    assert info["verdict_source"] == "explicit", info


def test_prefixed_qa_verdict_pass_is_pass():
    _seed()
    _seed_event("qa", "completed",
                "QA verdict=PASS：PR #26（head=82ac973）不通过项 0，兼容性不支持项已记录")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["conclusion"] == "pass" and info["blocked"] is False, info
    assert info["verdict_source"] == "explicit", info


def test_explicit_fail_still_blocks():
    _seed()
    _seed_event("qa", "completed", "verdict=FAIL：2 项需修复")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True and info["conclusion"] == "fail", info


def test_latest_round_wins():
    _seed()
    _seed_event("qa", "completed", "verdict=FAIL：首轮不通过")
    _seed_event("qa", "completed", "QA verdict=PASS：PR #26（head=82ac973）复审通过")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["conclusion"] == "pass" and info["blocked"] is False, info


def _render_annotation(qa_info, open_prs=None):
    _clear_annotation_cache()
    from src.domains.runtime import qa_gate
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        _cli.return_value.list_prs.return_value = [] if open_prs is None else open_prs
        rc = qa_gate.annotate_qa_failure(_REPO, _NUM, qa_info, pr_number=0)
        assert rc == "success", rc
        return _cli.return_value.post_issue_comment.call_args[0][1]


def test_annotation_follows_qa_event_pr_via_gate_check():
    _seed()
    _seed_event("qa", "completed", "verdict=FAIL：需修复",
                payload={"issue_number": str(_NUM), "pr_number": 26,
                         "pull_request": {"number": 26, "head": {"sha": "82ac973"}}})
    _seed_event("system", "completed", "updated",
                payload={"issue_number": str(_NUM), "pr_number": 34},
                event_type="pull_request_updated")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True and info["pr_number"] == 26, info
    _body = _render_annotation(info)
    assert "#26" in _body and "#34" not in _body, _body


def test_annotation_uses_unique_inflight_pr_when_event_has_no_pr():
    _seed()
    _seed_event("qa", "completed", "verdict=FAIL：需修复")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["pr_number"] == 0, info
    _body = _render_annotation(
        info, open_prs=[{"number": 26, "iid": 26,
                         "issues": [{"number": _NUM}], "head": {"sha": "82ac973"}}])
    assert "#26" in _body and "未关联" not in _body, _body


def test_annotation_marks_unassociated_without_unique_pr():
    _seed()
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    _body = _render_annotation(info)
    assert "未关联" in _body, _body


def test_override_clear_releases_gate_and_writes_audit_event():
    _seed()
    _seed_event("qa", "completed", "verdict=FAIL：2 项需修复")
    from src.domains.runtime.qa_gate import override_qa_conclusion, qa_gate_check
    out = override_qa_conclusion(_REPO, _NUM, "clear", reason="已人工复核，风险可接受",
                                 actor="qa", pr_number=26)
    assert out["ok"] is True and out["seq"] > 0, out
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False, info
    assert info["conclusion"] == "skipped_degraded", info


def test_override_reregister_fail_blocks_again():
    _seed()
    _seed_event("qa", "completed", "verdict=PASS：通过")
    from src.domains.runtime.qa_gate import override_qa_conclusion, qa_gate_check
    out = override_qa_conclusion(_REPO, _NUM, "fail", reason="复核实为不通过",
                                 actor="qa", pr_number=26)
    assert out["ok"] is True, out
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True and info["conclusion"] == "fail", info

def _seed_owner(owner_agent):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id, owner_agent) "
            "VALUES (0, '', ?, ?, 'processing', NULL, NULL, '', ?)",
            (_REPO, _NUM, owner_agent))
        cid = c.lastrowid
        db.commit()
    return cid


def test_qa_conclusion_route_allows_qa_when_owner_advanced_to_coding():
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app

    cid = _seed_owner("coding")
    user = {"id": "7", "username": "", "auth_type": "session_token",
            "token": "tk_x", "token_type": "session_token",
            "repo_key": _REPO, "agent_type": "qa", "session_key": "t_6530_worker"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    try:
        r = TestClient(app).post(f"/api/issues/{cid}/qa-conclusion",
                                 json={"verdict": "clear",
                                       "reason": "QA 打回后需解除旧结论"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is True, r.text
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False, info


def _run_pre_merge_gate(head_sha):
    from fastapi import HTTPException

    from src.api import git_repo_api

    pr = {"number": 26, "body": f"close #{_NUM}", "state": "open",
          "issues": [{"number": _NUM}],
          "head": {"ref": f"feat/issue-{_NUM}", "sha": head_sha},
          "base": {"ref": "weekly-mys", "sha": "c" * 40}}
    _clear_annotation_cache()
    with patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        try:
            git_repo_api._pre_merge_qa_gate(
                "org", "issue6530", 26, "gitcode", "tok", _REPO,
                pr_detail=pr, detail_loaded=True)
        except HTTPException as _exc:
            return _exc
    return None


def test_merge_409_carries_verdict_source():
    """显式 fail 拦截合入时，409 detail/message 必须带判定来源（验收 5 对账）。"""
    _seed()
    head = "d" * 40
    _seed_event("qa", "completed", "verdict=FAIL：需修复",
                payload={"delivery_sha": head, "pr_number": 26})
    exc = _run_pre_merge_gate(head)
    assert exc is not None and exc.status_code == 409, getattr(exc, "detail", exc)
    assert exc.detail["verdict_source"] == "explicit", exc.detail
    assert "source=explicit" in exc.detail["message"], exc.detail
