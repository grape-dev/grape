"""Issue #1739：流水线 QA 失败时 Issue 不得因 PR 提交/合入被自动关闭。

覆盖三类场景 + 关闭路径：
- qa fail（status=failed）→ 自动结单不关闭、Issue 保持可处理；
- qa fail（status=completed + “不通过”文本）→ 门禁识别并阻断；
- qa pass → 正常自动结单并关闭 VCS；
- 流水线无 qa 节点 → 关闭行为不变；
- review-pass(done) 在 qa fail 时 noop:qa_failed；
- 建 PR 在 qa fail 时强制 auto_close_issues=false；
- 合入 PR 在 qa fail 时 409 阻断。
"""
import json
import os
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:org/issue1739"
_NUM = 1739
_ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                  "qa": "completed", "sre": "completed"}
_MERGE_HEAD = "a" * 40


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "issue1739", "org/issue1739", 1, "bot_issue1739_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed(status="processing", stage="sre", scene_id=""):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, "
            "completed_at, completed_reason, scene_id) VALUES (0, '', ?, ?, ?, NULL, NULL, ?)",
            (_REPO, _NUM, status, scene_id))
        db.commit()
    set_issue_stage(_REPO, f"#{_NUM}", stage, stage)


def _seed_events(statuses: dict, qa_result="", scene_id="", qa_head=""):
    with db_lock:
        c = db.cursor()
        for _ag, _st in statuses.items():
            _res = qa_result if _ag == "qa" else ""
            _payload = (json.dumps({"delivery_sha": qa_head})
                        if (_ag == "qa" and qa_head) else None)
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, scene_id, payload) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_REPO, f"#{_NUM}", "a2a_event", _ag, _st, _res, scene_id, _payload))
        db.commit()


def _add_event(agent_type: str, status: str, result: str = "", scene_id: str = ""):
    """按调用顺序追加事件（seq 递增），用于构造跨流水线时序。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, scene_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", "a2a_event", agent_type, status, result, scene_id))
        db.commit()


def _issue_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, completed_at, completed_reason, stage FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (_REPO, _NUM))
        return c.fetchone()


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


# ===================== 统一判定 =====================

def test_classify_qa_conclusion_text_forms():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "审查完成：不通过（2 项）") == "fail"
    assert classify_qa_conclusion("completed", "Spec: 1 阻塞 + 2 次要") == "fail"
    assert classify_qa_conclusion("completed", "通过（2 条非阻塞建议）") == "pass"
    assert classify_qa_conclusion("completed", "pass，无 Critical/Required") == "pass"
    assert classify_qa_conclusion("failed", "[skill_mismatch]") == "fail"
    assert classify_qa_conclusion("running", "") == "unknown"


def test_classify_qa_conclusion_cancelled_is_fail():
    """Spec：status=cancelled 视为未通过，不得放行自动关闭。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("cancelled", "") == "fail"
    assert classify_qa_conclusion("canceled", "") == "fail"


def test_classify_qa_conclusion_negation_forms():
    """否定语境不得误判 fail，“无法通过”不得误判 pass。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "无失败，0 failure，无阻塞") != "fail"
    assert classify_qa_conclusion("completed", "no fixes required") != "fail"
    assert classify_qa_conclusion("completed", "no failures") != "fail"
    assert classify_qa_conclusion("completed", "无法通过验收") == "fail"
    assert classify_qa_conclusion("completed", "not passed") == "fail"
    assert classify_qa_conclusion("completed", "no blocking issues, pass") == "pass"


def test_qa_gate_blocks_completed_but_failed_text():
    _clear_annotation_cache()
    from src.domains.runtime.qa_gate import qa_gate_check
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="PR #9 审查完成：不通过（1 项阻塞）")
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True
    assert info["conclusion"] == "fail"
    assert info["event_seq"] > 0


def test_qa_gate_blocks_cancelled_event():
    from src.domains.runtime.qa_gate import qa_gate_check
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="")
    with db_lock:
        db.cursor().execute(
            "UPDATE events SET status='cancelled' WHERE repo_key=? AND agent_type='qa'",
            (_REPO,))
        db.commit()
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True
    assert info["conclusion"] == "fail"


def test_qa_gate_ignores_other_pipeline_events():
    """跨流水线（不同 scene_id）的 qa 结论不得误拦当前流水线。"""
    from src.domains.runtime.qa_gate import qa_gate_check
    _clear_annotation_cache()
    _seed(scene_id="scene-A")
    _add_event("qa", "completed", "pass，无阻塞", scene_id="scene-A")
    _add_event("qa", "failed", "不通过", scene_id="scene-B")
    _cfg = {"nodes": [{"id": "qa", "next": "done"}]}
    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_cfg):
        info = qa_gate_check(_REPO, _NUM)
    assert info["qa_present"] is True
    assert info["blocked"] is False, info


# ===================== 自动结单 =====================

def test_auto_finalize_blocked_when_qa_failed_status():
    from src.domains.runtime.issues_center import finalize_issue_to_pending_review
    _clear_annotation_cache()
    _seed()
    _seed_events({**_ALL_COMPLETED, "qa": "failed"}, qa_result="[skill_mismatch] qa 未执行")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
        assert _res in ("pending_review_fallback", "qa_failed_blocked"), _res
        _cli.return_value.close_issue.assert_not_called()
    _st, _at, _reason, _stage = _issue_row()
    assert _st != "completed"
    assert not _at


def test_auto_finalize_blocked_when_qa_completed_but_failed_text():
    from src.domains.runtime.issues_center import finalize_issue_to_pending_review
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="PR #9 审查完成：不通过（1 项阻塞）")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
        assert _res == "qa_failed_blocked", _res
        _cli.return_value.close_issue.assert_not_called()
    _st, _at, _reason, _stage = _issue_row()
    # arch 基线（#1963 移植）口径：门禁拦截后卡片必须落 pending_review（否则既进不了
    # 待审核列也无人被通知）；本分支保留该基线行为，原期望 "processing" 已过时。
    # arch #1963（移植）：门禁拦截后 issue 状态与卡片 stage 均落 pending_review
    # （基线原为 "processing"/"sre"；不自动关闭、不误判完成——断言同上，仅口径更新）
    assert _st == "pending_review"
    assert _stage == "pending_review"
    assert not _at


def test_finalize_to_pending_review_when_qa_passed():
    from src.domains.runtime.issues_center import finalize_issue_to_pending_review
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="pass，无 Critical/Required")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _inst = _cli.return_value
        _inst.get_issue_state.return_value = "open"
        _inst.close_issue.return_value = {"ok": True}
        _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
        assert _res == "pending_review", _res
        _inst.close_issue.assert_not_called()   # 人工闸：自动路径不关 VCS
    _st, _at, _reason, _stage = _issue_row()
    assert _st == "pending_review"
    assert _stage == "pending_review"
    assert not _reason


def test_finalize_to_pending_review_when_pipeline_has_no_qa_node():
    from src.domains.runtime.issues_center import finalize_issue_to_pending_review
    _clear_annotation_cache()
    _seed()
    _seed_events({k: v for k, v in _ALL_COMPLETED.items() if k != "qa"})
    _no_qa_cfg = {"nodes": [
        {"id": "vod", "next": "issue"}, {"id": "issue", "next": "coding"},
        {"id": "coding", "next": "sre"}, {"id": "sre", "next": "done"},
    ]}
    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_no_qa_cfg), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _inst = _cli.return_value
        _inst.get_issue_state.return_value = "open"
        _inst.close_issue.return_value = {"ok": True}
        _res = finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
        assert _res == "pending_review", _res
        _inst.close_issue.assert_not_called()
    assert _issue_row()[0] == "pending_review"


# ===================== 审核收尾 =====================

def test_review_pass_done_rejected_for_agents():
    """人工闸：agent 调 review-pass target=done 一律拒绝（不论 QA 结论）。"""
    from src.domains.runtime.issues_center import _review_pass
    _clear_annotation_cache()
    _seed(status="processing", stage="sre")
    with db_lock:
        db.cursor().execute("UPDATE issue SET status='pending_review' "
                            "WHERE repo_key=? AND issue_number=?", (_REPO, _NUM))
        db.commit()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        _res = _review_pass(_REPO, _NUM, target="done", evidence="test")
    assert _res == "noop:agent_finalize_forbidden", _res
    assert _issue_row()[0] == "pending_review"


def test_review_pass_processing_not_blocked_when_qa_failed():
    """qa 失败后继续处理（resume）不应被门禁阻断。"""
    from src.domains.runtime.issues_center import _review_pass
    _clear_annotation_cache()
    _seed(status="processing", stage="coding")
    with db_lock:
        db.cursor().execute("UPDATE issue SET status='pending_review' "
                            "WHERE repo_key=? AND issue_number=?", (_REPO, _NUM))
        db.commit()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        _res = _review_pass(_REPO, _NUM, target="processing", evidence="resume")
    assert _res == "passed_processing", _res
    assert _issue_row()[0] == "processing"


# ===================== PR 创建 / 合入 =====================

def test_create_pull_forces_auto_close_false_when_qa_failed():
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull
    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 9, "html_url": "https://example/9"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch.object(git_repo_api, "_provider", "gitcode"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="close #1739", related_issue_nums=[_NUM], auto_close_issues=True),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")
    assert captured["payload"]["close_related_issue"] is False
    _comment = _cli.return_value.post_issue_comment.call_args[0][1]
    assert "QA 未通过" in _comment
    assert "不通过" in _comment
    assert "#9" in _comment


def test_annotation_dedupes_by_existing_remote_marker():
    """跨进程/重启：Issue 已有相同幂等标记的评论时不再重复标注。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    from src.domains.runtime import qa_gate
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull

    _info = qa_gate.qa_gate_check(_REPO, _NUM)
    _token = qa_gate._annotation_token(_info["event_seq"], _info["status"], _info["reason"])

    def _fake_vcs_req(provider, method, url, token, body=None):
        return {"number": 9}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = [
            {"body": f"之前的门禁评论\n{_token}"}]
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="close #1739", related_issue_nums=[_NUM], auto_close_issues=True),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")
    _cli.return_value.post_issue_comment.assert_not_called()


def test_create_pull_keeps_auto_close_true_when_qa_passed():
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="pass")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull
    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 9}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="close #1739", related_issue_nums=[_NUM], auto_close_issues=True),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")
    # Issue #6102：GitCode 创建阶段不再传关闭开关（避免提前关单），改为登记
    # 「合入后自动关闭」，由 pull_request_merged 事件原子执行。
    assert captured["payload"]["close_related_issue"] is False
    from src.domains.runtime.pr_issue_auto_close import has_pending_close_for_issue
    assert has_pending_close_for_issue("gitcode:org/issue1739", _NUM) is True


def test_merge_blocked_when_qa_failed():
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过", qa_head=_MERGE_HEAD)
    from fastapi import HTTPException

    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            return {"number": 9, "body": "关闭 Issue #1739", "state": "open",
                    "head": {"ref": "feat/issue-%d" % _NUM, "sha": _MERGE_HEAD}}
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.get_pull_base", return_value={"ref": "weekly-mys", "sha": "b"}), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        with pytest.raises(HTTPException) as _exc:
            merge_pull("org", "issue1739", 9, PRMergeBody(), user={
                "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")
    assert _exc.value.status_code == 409
    assert _exc.value.detail["gate"]["phase"] == "pre_merge_qa"
    _comment = _cli.return_value.post_issue_comment.call_args[0][1]
    assert "不通过" in _comment
    assert "#9" in _comment


def test_merge_blocked_by_pr_issue_association_without_body_ref():
    """PR body 不含 #N，但 PR 详情 issues 关联 Issue 时仍须门禁（inner_issue_nums 旁路）。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过", qa_head=_MERGE_HEAD)
    from fastapi import HTTPException

    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            return {"number": 9, "body": "仅描述改动，无 Issue 引用",
                    "issues": [{"number": _NUM}], "state": "open",
                    "head": {"ref": "feat/issue-%d" % _NUM, "sha": _MERGE_HEAD}}
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.get_pull_base", return_value={"ref": "weekly-mys", "sha": "b"}), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        with pytest.raises(HTTPException) as _exc:
            merge_pull("org", "issue1739", 9, PRMergeBody(), user={
                "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")
    assert _exc.value.status_code == 409
    assert _exc.value.detail["gate"]["issue"] == _NUM


def test_merge_fail_open_on_pr_detail_upstream_error():
    """PR 详情 404/502 属上游临时错误，门禁不得中断合入（fail-open）。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    from fastapi import HTTPException

    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            raise HTTPException(status_code=502, detail={"code": 502, "message": "upstream"})
        return {"merged": True, "sha": "abc"}

    captured = {}

    def _record_gate_log(*a, **k):
        captured["log"] = a

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.get_pull_base", return_value={"ref": "weekly-mys", "sha": "b"}), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.run_post_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log", side_effect=_record_gate_log), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        _res = merge_pull("org", "issue1739", 9, PRMergeBody(), user={
            "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")
    assert _res.get("merged") is True

# ===================== 复审补充（PR #1094 round 3） =====================

def test_classify_qa_conclusion_trailing_negation_forms():
    """英文“critical: none / not required / required: none”不得误判 fail。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "critical: none") != "fail"
    assert classify_qa_conclusion("completed", "not required") != "fail"
    assert classify_qa_conclusion("completed", "required: none") != "fail"
    assert classify_qa_conclusion("completed", "critical issue found") == "fail"


def test_qa_gate_fail_open_on_scene_resolve_error():
    """场景解析异常必须放行，不得退化为 default 流水线判定。"""
    from src.domains.runtime.qa_gate import qa_gate_check
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    with patch("src.api.session_store.get_issue_scene",
               side_effect=RuntimeError("scene store unavailable")):
        info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False, info
    assert info["qa_present"] is False


def test_github_create_pull_uses_related_when_auto_close_off():
    """qa fail 时 GitHub 关联降级为 Related，不注入 Closes（避免 UI 合入自动关闭）。"""
    from src.domains.runtime.vcs.providers import translate_inbound
    payload = translate_inbound("github", "pulls", "create", {
        "title": "t", "head": "h", "base": "b", "body": "body",
        "related_issue_nums": [1739], "auto_close_issues": False,
    }, {"owner_repo": "org/repo"})
    assert "Closes #1739" not in payload["body"]
    assert "Related to #1739" in payload["body"]
    payload2 = translate_inbound("github", "pulls", "create", {
        "title": "t", "head": "h", "base": "b", "body": "body",
        "related_issue_nums": [1739], "auto_close_issues": True,
    }, {"owner_repo": "org/repo"})
    assert "Closes #1739" in payload2["body"]


def _seed_failed_issue(issue_number: int, qa_head=""):
    with db_lock:
        c = db.cursor()
        _payload = json.dumps({"delivery_sha": qa_head}) if qa_head else None
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, scene_id, payload) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (_REPO, f"#{issue_number}", "a2a_event", "qa", "completed",
             "审查完成：不通过", "", _payload))
        db.commit()


def test_create_pull_annotates_all_failed_issues():
    """多 Issue PR：所有 qa 失败的关联 Issue 都要标注，而非只标首个。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    _seed_failed_issue(1740)
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        return {"number": 9}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="multi", related_issue_nums=[_NUM, 1740], auto_close_issues=True),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")
    _commented = [c[0][0] for c in _cli.return_value.post_issue_comment.call_args_list]
    assert _NUM in _commented and 1740 in _commented, _commented


def test_merge_annotates_all_failed_issues():
    """多 Issue PR 合入阻断：所有 qa 失败 Issue 都标注，409 列出全部。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过", qa_head=_MERGE_HEAD)
    _seed_failed_issue(1740, qa_head=_MERGE_HEAD)
    from fastapi import HTTPException

    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            return {"number": 9, "body": "close #1739, close #1740", "state": "open",
                    "issues": [{"number": _NUM}, {"number": 1740}],
                    "head": {"ref": "feat/issue-%d" % _NUM, "sha": _MERGE_HEAD}}
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.get_pull_base", return_value={"ref": "weekly-mys", "sha": "b"}), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        with pytest.raises(HTTPException) as _exc:
            merge_pull("org", "issue1739", 9, PRMergeBody(), user={
                "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")
    assert _exc.value.status_code == 409
    assert sorted(_exc.value.detail["gate"]["issues"]) == [_NUM, 1740]
    _commented = [c[0][0] for c in _cli.return_value.post_issue_comment.call_args_list]
    assert _NUM in _commented and 1740 in _commented, _commented


# ===================== 复审补充（PR #1094 round 4） =====================

def test_classify_qa_conclusion_chinese_negated_pass_is_fail():
    """中文否定式通过（没有/没/未/不）不得被“通过”吞成 pass。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "没有通过测试") == "fail"
    assert classify_qa_conclusion("completed", "没通过") == "fail"
    assert classify_qa_conclusion("completed", "没有通过") == "fail"
    assert classify_qa_conclusion("completed", "未通过") == "fail"
    assert classify_qa_conclusion("completed", "不通过") == "fail"
    assert classify_qa_conclusion("completed", "无法通过") == "fail"


def test_classify_qa_conclusion_chinese_trailing_negation():
    """中文后置否定（阻塞为零 / 阻塞 0 / 无不通过项）不得误判 fail。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "阻塞为零") != "fail"
    assert classify_qa_conclusion("completed", "阻塞 0") != "fail"
    assert classify_qa_conclusion("completed", "无不通过项") != "fail"
    assert classify_qa_conclusion("completed", "阻塞 1 项") == "fail"
    assert classify_qa_conclusion("completed", "阻断: 0 项") != "fail"


def test_github_create_pull_strips_caller_closes_when_auto_close_off():
    """调用方 body 自带 Closes #N 时，auto_close=false 必须清除并降级为 Related。"""
    from src.domains.runtime.vcs.providers import translate_inbound
    payload = translate_inbound("github", "pulls", "create", {
        "title": "t", "head": "h", "base": "b", "body": "Closes #12",
        "related_issue_nums": [12], "auto_close_issues": False,
    }, {"owner_repo": "org/repo"})
    assert "Closes #12" not in payload["body"]
    assert "Related to #12" in payload["body"]
    payload2 = translate_inbound("github", "pulls", "create", {
        "title": "t", "head": "h", "base": "b", "body": "Closes #12",
        "related_issue_nums": [12], "auto_close_issues": True,
    }, {"owner_repo": "org/repo"})
    assert payload2["body"] == "Closes #12"


def test_create_pull_gates_and_annotates_when_auto_close_default_false():
    """默认 auto_close_issues=false 时仍须校验并标注 QA 失败（AC1/AC2）。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        return {"number": 9}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="multi", related_issue_nums=[_NUM]),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")
    _cli.return_value.post_issue_comment.assert_called_once()
    _comment = _cli.return_value.post_issue_comment.call_args[0][1]
    assert "QA 未通过" in _comment


# ===================== 复审补充（PR #1094 round 5） =====================

def test_github_create_pull_keeps_closes_when_qa_passed():
    """AC3：qa 通过时 GitHub 沿用原语义，追加 Closes 而非 Related。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="pass，无 Critical/Required")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull
    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 1094}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.qa_gate.collect_qa_failures", return_value=[]), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="feat: #1739 test", related_issue_nums=[_NUM]),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="github")
    _body = captured["payload"]["body"]
    assert "Closes #1739" in _body
    assert "Related to" not in _body


def test_github_create_pull_downgrades_to_related_when_qa_failed():
    """qa 失败时 GitHub 仅 Related 关联，且清除调用方 body 自带的 Closes。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull
    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 1094}

    _info = {"blocked": True, "qa_present": True, "event_seq": 1,
             "status": "completed", "conclusion": "fail",
             "reason": "审查完成：不通过"}
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.qa_gate.collect_qa_failures",
                  return_value=[{"issue": _NUM, "info": _info}]), \
            patch("src.domains.runtime.qa_gate.annotate_qa_failures"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="Closes #1739", related_issue_nums=[_NUM]),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="github")
    _body = captured["payload"]["body"]
    assert "Closes #1739" not in _body
    assert "Related to #1739" in _body


def test_pr_link_uses_provider_specific_path():
    """GitCode 关联 PR 链接必须用 /merge_requests/{n}（/pull 会 404）。"""
    from src.domains.runtime.qa_gate import _pr_link
    assert _pr_link(_REPO, 1094).endswith("/merge_requests/1094")
    assert _pr_link("github:org/issue1739", 1094).endswith("/pull/1094")


def test_review_pass_done_skips_qa_gate_entirely():
    """人工闸：target=done 直接拒绝，连 QA 门禁都不查（不做无意义标注）。"""
    from src.domains.runtime import qa_gate
    from src.domains.runtime.issues_center import _review_pass
    _clear_annotation_cache()
    _seed(status="processing", stage="sre")
    with db_lock:
        db.cursor().execute("UPDATE issue SET status='pending_review' "
                            "WHERE repo_key=? AND issue_number=?", (_REPO, _NUM))
        db.commit()
    _seed_events(_ALL_COMPLETED, qa_result="pass")
    with patch.object(qa_gate, "gate_or_annotate",
                      wraps=qa_gate.gate_or_annotate) as _g, \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        _res = _review_pass(_REPO, _NUM, target="done", evidence="test")
    assert _res == "noop:agent_finalize_forbidden", _res
    assert _g.call_count == 0, _g.call_count


def test_merge_reuses_single_pull_detail_request():
    """合入路径 base 快照与 QA 门禁复用同一次 PR 详情请求。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="pass")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    _get_calls = []

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            _get_calls.append(url)
            return {"number": 9, "body": "close #1739", "state": "open",
                    "base": {"ref": "weekly-mys", "sha": "b"}}
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.run_post_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        _res = merge_pull("org", "issue1739", 9, PRMergeBody(), user={
            "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")
    assert _res.get("merged") is True
    assert len(_get_calls) == 1, _get_calls


# ===================== 复审补充（PR #1094 round 6） =====================

def test_classify_qa_conclusion_partial_negation_is_fail():
    """部分否定/未达标句式表示 QA 未通过，不得误判 pass 绕过门禁。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "未全部通过", "没有全部通过", "未完全通过", "未能全部通过",
        "通过率未达 100%", "未达到通过标准",
        "not all tests passed", "not fully passed",
        "tests did not all pass", "tests partially passed",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case


def test_classify_qa_conclusion_partial_pass_positive_stays_pass():
    """真正的全量通过仍判 pass（避免把“全部通过/所有测试通过”误伤为 fail）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "全部通过") == "pass"
    assert classify_qa_conclusion("completed", "所有测试通过") == "pass"
    assert classify_qa_conclusion("completed", "all tests passed") == "pass"
    assert classify_qa_conclusion("completed", "通过率 100%") == "pass"


def test_classify_qa_conclusion_required_fixes_none_not_fail():
    """英文后置否定带前置修饰（required fixes: none）不得误判 fail。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "required fixes: none") != "fail"
    assert classify_qa_conclusion("completed", "blocking issues: none") != "fail"
    assert classify_qa_conclusion("completed", "required fixes: 2") == "fail"


# ===================== 复审补充（PR #1094 round 7） =====================

def test_classify_qa_conclusion_reversed_unmet_standard_is_fail():
    """反向语序/部分否定（未达到 100% 通过率 / 测试未全通过）必须判 fail，不得被“通过”吞掉。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "未达到 100% 通过率", "未达到100%通过率", "测试未全通过",
        "未达到验收标准", "通过率未达到100%",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case
    assert classify_qa_conclusion("completed", "测试全部通过") == "pass"
    assert classify_qa_conclusion("completed", "通过率 100%") == "pass"


def test_classify_qa_conclusion_post_negation_count_zero_not_fail():
    """后置定量否定（未通过 0 项 / 0 tests failed）表示无未通过项，不得误判 fail。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _not_fail = [
        "未通过 0 项", "未通过项 0", "失败 0 项",
        "0 tests failed", "no tests failed",
    ]
    for _case in _not_fail:
        assert classify_qa_conclusion("completed", _case) != "fail", _case
    assert classify_qa_conclusion("completed", "未通过 2 项") == "fail"
    assert classify_qa_conclusion("completed", "3 tests failed") == "fail"


def test_classify_qa_conclusion_zero_count_negation_not_fail():
    """零项声明后残留否定语境（无违规/无需修复/无阻塞项）不得误判 fail。

    Issue CS3-08：零项段剔除后须先 _QA_NEGATION_RE.sub 再判失败词，
    否则「0 项（Critical），无违规」残留「违规」被误读为真实失败命中。
    """
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _pass_cases = [
        "0 项（Critical），无违规",
        "Spec 0 项，无需修复",
        "0 项（Required），无阻塞项",
        "0 项（Critical），无违规，无需修复",
    ]
    for _case in _pass_cases:
        assert classify_qa_conclusion("completed", _case) != "fail", _case


def test_classify_qa_conclusion_pass_rate_non_full_is_fail():
    """中文“通过率非 100%”变体（不是/不足/未满/低于/仅/只）必须判 fail，不得绕过门禁。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "通过率不是100%", "通过率不足100%", "通过率未满100%", "通过率低于100%",
        "通过率不是 100%", "通过率不足 100 %", "通过率仅为80%", "通过率只有50%",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case
    assert classify_qa_conclusion("completed", "通过率 100%") == "pass"
    assert classify_qa_conclusion("completed", "通过率100%") == "pass"


def test_classify_qa_conclusion_english_auxiliary_and_fail_nouns_is_fail():
    """英文部分否定含助动词/介词、失败名词复数/进行时均须判 fail，不得 fail-open。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "not all tests have passed", "not all of the tests passed",
        "not all of the tests have passed",
        "2 failures", "test failures: 2", "failures: 2",
        "tests are failing", "3 errors", "1 error",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case
    assert classify_qa_conclusion("completed", "no errors") != "fail"
    assert classify_qa_conclusion("completed", "0 errors") != "fail"


def test_github_create_pull_respects_explicit_auto_close_false():
    """调用方显式 auto_close_issues=false 时，qa 通过也不得被强制改写为 Closes。"""
    _clear_annotation_cache()
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="pass")
    from src.api import git_repo_api
    from src.api.git_repo_api import PRCreateBody, create_pull
    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 1094}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.domains.runtime.qa_gate.collect_qa_failures", return_value=[]), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient"):
        create_pull("org", "issue1739", PRCreateBody(
            title="feat: #1739 test", head="feat/issue-1739", base="weekly-mys",
            body="feat: #1739 test", related_issue_nums=[_NUM],
            auto_close_issues=False),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="github")
    _body = captured["payload"]["body"]
    assert "Closes #1739" not in _body
    assert "Related to #1739" in _body


def test_list_issue_comments_paginates_all_pages():
    """评论超过首页 100 条时须继续翻页，避免去重漏查旧标注。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    _pages = {
        1: [{"body": "a"}, {"body": "b"}],
        2: [{"body": "c"}],
    }
    _calls = []

    def _fake_github_request(method, path, data=None, **_kw):
        _calls.append(path)
        _page = 1 if "page=1" in path else 2
        return _pages.get(_page, [])

    _client = VcsApiClient("github", "tok", "org", "repo")
    with patch.object(_client, "_request", side_effect=_fake_github_request):
        _out = _client.list_issue_comments(9, per_page=2)
    assert [c["body"] for c in _out] == ["a", "b", "c"]
    assert any("page=1" in _c for _c in _calls)
    assert any("page=2" in _c for _c in _calls)


def test_list_issue_comments_stops_when_upstream_ignores_page():
    """上游忽略 page 返回同一页时停止翻页，避免重复累积。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    _same = [{"body": "a"}, {"body": "b"}]
    _client = VcsApiClient("gitcode", "tok", "org", "repo")
    with patch.object(_client, "_request", return_value=_same):
        _out = _client.list_issue_comments(9, per_page=2)
    assert [c["body"] for c in _out] == ["a", "b"]


def test_annotation_cache_is_lru_and_bounded():
    """进程内标注缓存按 LRU 淘汰最久未使用项，且不无界增长。"""
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()
    _orig_max = qa_gate._ANNOTATED_MAX
    try:
        qa_gate._ANNOTATED_MAX = 2
        _k1, _k2, _k3 = ("r", 1, "t1"), ("r", 2, "t2"), ("r", 3, "t3")
        qa_gate._remember_annotation(_k1)
        qa_gate._remember_annotation(_k2)
        assert qa_gate._is_annotated(_k1) is True
        qa_gate._remember_annotation(_k1)
        qa_gate._remember_annotation(_k3)
        assert qa_gate._is_annotated(_k2) is False
        assert qa_gate._is_annotated(_k1) is True
        assert qa_gate._is_annotated(_k3) is True
    finally:
        qa_gate._ANNOTATED_MAX = _orig_max
        qa_gate._annotated.clear()


# ===================== 复审补充（PR #1094 round 9：真实 qa 结论） =====================

def test_classify_qa_conclusion_real_qa_summaries_are_fail():
    """本 Issue 真实 qa 事件 result：项数汇总型失败结论必须判 fail（AC1 不可绕过）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _real_fail_results = [
        # seq 62266
        "Standards: 发现 3 项（merge fail-open 失效、标注去重仅进程内、门禁样板重复）；"
        "Spec: 发现 5 项（cancelled 未判 fail、合入仅读 body、未按同一流水线过滤、"
        "结论文本双向误判、验收断言缺失）；merge-danger: door=two-way / blast radius 大。",
        # seq 62328
        "Standards: 5 项（2 建议/3 判断项，最差提交粒度）；"
        "Spec: 4 项需修复（最差 GitHub 自动关闭旁路）；merge-danger: two-way / blast radius 大",
        # seq 62367（缺陷描述里出现英文 pass，不得判通过）
        "Standards: 3 项(2 判断项/1 低，样板重复)；"
        "Spec: 3 项(最差：中文否定式误判 pass 绕过门禁 + GitHub body Closes 旁路)；"
        "merge-danger: two-way/large blast radius",
        # seq 63140（违反/越界，无“失败”字面）
        "Standards 3 项（最差：变基后 23/32 文件为非本 Issue 变更，违反 CONTRIBUTING §2.2/§5）；"
        "Spec 4 项（最差：变基导致范围越界把 #1635/#1668/#1721 带入 weekly-mys；"
        "GitHub qa pass 路径由 Closes 降级 Related 改变正常关闭语义）；"
        "merge-danger: door=one-way / blast radius 大",
        # seq 63326
        "Standards 3 项（最差：GitHub auto_close 覆盖显式入参）；"
        "Spec 3 项（最差：未全部通过/未达到通过标准等句式误判 pass，绕过门禁）；"
        "merge-danger: door=two-way / blast radius 大",
        # seq 63344
        "Standards: 0 硬违规（2 判断项）；Spec: 2 项（高：未达到 100% 通过率/测试未全通过 "
        "fail→pass；中：后置否定 pass→fail）；merge-danger: door two-way / blast radius 大",
        # seq 63385
        "Standards: 0 硬违规（1 低判断项）；Spec: 2 项（高：中文通过率非100%判 pass；"
        "中高：英文部分否定/失败名词漏判）；merge-danger: two-way / #1739 相关 9 文件",
    ]
    for _case in _real_fail_results:
        assert classify_qa_conclusion("completed", _case) == "fail", _case


def test_classify_qa_conclusion_real_pass_summary_stays_pass():
    """项数为 0 / 明确通过的真实汇总结论仍判 pass（不得误伤 AC3）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion(
        "completed",
        "Standards: 0 硬违规；Spec: 0 项；结论：通过；merge-danger: none") == "pass"
    assert classify_qa_conclusion("completed", "Spec: 0 项需修复；结论：通过") == "pass"


def test_classify_qa_conclusion_standards_only_summary_is_fail():
    """仅有 Standards 轴失败项时也必须判 fail（Standards-only 汇总不可放行）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "Standards: 3 项（命名不规范、样板重复、缺换行）；Spec: 0 项",
        "Standards: 3 项（命名不规范、样板重复、缺换行）；Spec: 0 项；结论：通过",
        "Standards 2 项（硬违规：命名不规范）；Spec: 0 项",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case


def test_classify_qa_conclusion_explicit_pass_with_low_suggestions_is_pass():
    """显式通过 + 仅建议/低判断项汇总不应误拦（AC3）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _pass_cases = [
        "Spec: 1 项建议（命名可优化）；结论：通过",
        "Spec: 2 项（低：文档措辞建议）；结论：通过",
        "Standards: 0 硬违规；Spec: 1 项建议；结论：通过",
    ]
    for _case in _pass_cases:
        assert classify_qa_conclusion("completed", _case) == "pass", _case


def test_classify_qa_conclusion_english_quantifier_negation_is_fail():
    """英文量词否定（none/no/0 ... passed / not all of them passed）必须判 fail。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _fail_cases = [
        "none of the tests passed", "no tests passed", "0 tests passed",
        "not all of them passed", "not all of them have passed",
        "not all of these tests passed",
    ]
    for _case in _fail_cases:
        assert classify_qa_conclusion("completed", _case) == "fail", _case
    assert classify_qa_conclusion("completed", "all of them passed") == "pass"
    assert classify_qa_conclusion("completed", "all of the tests have passed") == "pass"


def test_classify_qa_conclusion_zero_failure_rate_is_pass():
    """失败率为 0 / 失败数为 0 表示全量通过，不得误判 fail（AC3）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _pass_cases = [
        "失败率为0", "失败率为 0%", "失败率0%", "失败数为 0", "0% 的失败率",
    ]
    for _case in _pass_cases:
        assert classify_qa_conclusion("completed", _case) == "pass", _case
    assert classify_qa_conclusion("completed", "失败率为 20%") == "fail"
    assert classify_qa_conclusion("completed", "失败率为 0%，但有 3 项阻塞") == "fail"


def test_qa_gate_prefers_structured_conclusion_over_result_text():
    """优先读取事件归档结构化 conclusion：result 显示通过、结构化结论为失败时仍须阻断。"""
    _clear_annotation_cache()
    from src.domains.runtime import qa_gate
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, "
            "scene_id, structured_output) VALUES (?,?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", "a2a_event", "qa", "completed", "全部通过", "",
             json.dumps({"conclusion": "Spec: 2 项需修复（最差：真实结论未被识别）",
                         "next_step": "a2a_coding"}, ensure_ascii=False)))
        db.commit()
    info = qa_gate.qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True
    assert info["conclusion"] == "fail"


def test_qa_gate_uses_structured_next_step_when_conclusion_empty():
    """结构化 conclusion 为空时，next_step=a2a_coding 表示需修复，兜底判 fail。"""
    _clear_annotation_cache()
    from src.domains.runtime import qa_gate
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, "
            "scene_id, structured_output) VALUES (?,?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", "a2a_event", "qa", "completed", "", "",
             json.dumps({"next_step": "a2a_coding"}, ensure_ascii=False)))
        db.commit()
    info = qa_gate.qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True


def test_qa_gate_structured_pass_does_not_block():
    """结构化结论为通过（Spec 0 项）时正常放行。"""
    _clear_annotation_cache()
    from src.domains.runtime import qa_gate
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, result, "
            "scene_id, structured_output) VALUES (?,?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", "a2a_event", "qa", "completed", "", "",
             json.dumps({"conclusion": "Standards: 0 硬违规；Spec: 0 项；结论：通过",
                         "next_step": "done"}, ensure_ascii=False)))
        db.commit()
    info = qa_gate.qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False
