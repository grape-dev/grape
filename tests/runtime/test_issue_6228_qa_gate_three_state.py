"""Issue #6228：QA 门禁三态 + 终态 Issue 旧结论过滤，解除自动合入死锁。

复现原场景：
1. pr-auto-merge G4 在 checks total_count=0 / statuses unavailable 时无法判定而
   跳过（降级），旧门禁把「跳过」读成 QA 质量 fail → 409 死锁；
2. 门禁按 PR 引用 Issue 校验时复用已 closed/completed 历史 Issue 的旧 fail 结论
   （且 review-pass 对终态 Issue 无补正入口）→ 永久拦截。

验收：
- 三态判定 pass / skipped_degraded / fail，仅 fail 阻断；
- 已 closed/completed Issue 的旧 fail 结论不再拦截（skipped_terminal）；
- 端到端：checks total_count=0 + 跨引已关闭 Issue 合入不再 409。

跑法（仓库根目录）：
PYTHONPATH=. python -m pytest -q tests/runtime/test_issue_6228_qa_gate_three_state.py
"""
import json
import os
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:org/issue6228"
NUM = 6228
_ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                  "qa": "completed", "sre": "completed"}
_MERGE_HEAD = "a" * 40


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (REPO, "org", "issue6228", "org/issue6228", 1, "bot_issue6228_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "event_skipped", "managed_repos"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()


def _seed(status="processing", stage="sre"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, ?, NULL, NULL, '')",
            (REPO, NUM, status))
        db.commit()
    set_issue_stage(REPO, f"#{NUM}", stage, stage)


def _seed_events(statuses=None, qa_result="", qa_head=""):
    with db_lock:
        c = db.cursor()
        for _ag, _st in (statuses or _ALL_COMPLETED).items():
            _payload = (json.dumps({"delivery_sha": qa_head})
                        if (_ag == "qa" and qa_head) else None)
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
                "status, result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?)",
                (REPO, f"#{NUM}", "a2a_event", _ag, _st,
                 qa_result if _ag == "qa" else "", "", _payload))
        db.commit()


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


# ===================== 三态判定 =====================

def test_classify_pass_stays_pass():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "报告 QA 通过，无 Critical/Required") == "pass"


def test_classify_quality_fail_is_fail():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("completed", "审查完成：不通过（1 项阻塞）") == "fail"


def test_classify_skipped_degraded_from_structured():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _structured = {"conclusion": "未合入", "degraded_basis": "checks total_count=0",
                   "skip_reason": "G4 不可判定"}
    assert classify_qa_conclusion(
        "completed", "", structured=_structured) == "skipped_degraded"


def test_classify_skipped_degraded_from_text():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _text = ("G4 保守跳过：checks total_count=0 / statuses_unavailable，"
             "降级依据 mergeable_state.ci_state_passed")
    assert classify_qa_conclusion("completed", _text) == "skipped_degraded"


def test_classify_quality_fail_wins_over_skip():
    """显式质量失败词优先于降级语汇，真实质量不合规仍须拦截。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    _text = "G4 跳过但审查结论不通过（1 项阻塞）"
    assert classify_qa_conclusion("completed", _text) == "fail"


def test_classify_skipped_status():
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    assert classify_qa_conclusion("skipped", "") == "skipped_degraded"


# ===================== 门禁行为 =====================

def test_gate_does_not_block_skipped_degraded():
    """checks total_count=0 触发降级跳过 → 放行（不再被判 fail 阻塞）。"""
    _clear_annotation_cache()
    _seed(status="processing")
    _seed_events(qa_result="G4 保守跳过：checks total_count=0，降级依据 ci_state_passed")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is False, info
    assert info["conclusion"] == "skipped_degraded", info
    assert "total_count=0" in (info.get("skip_reason") or "")


def test_gate_still_blocks_real_quality_fail():
    _clear_annotation_cache()
    _seed(status="processing")
    _seed_events(qa_result="审查完成：不通过（1 项阻塞）")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is True, info
    assert info["conclusion"] == "fail"


def test_gate_skips_terminal_issue_old_fail():
    """已 completed Issue 的历史 fail 结论不再拦截（skipped_terminal）。"""
    _clear_annotation_cache()
    _seed(status="completed")
    _seed_events(qa_result="审查完成：不通过（1 项阻塞）")
    from src.domains.runtime.qa_gate import collect_qa_failures, qa_gate_check
    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is False, info
    assert info["terminal"] is True
    assert info["conclusion"] == "skipped_terminal"
    assert collect_qa_failures(REPO, [NUM]) == []


# ===================== 端到端合入 =====================

def _merge_detail():
    return {
        "number": 9,
        "body": "关闭 Issue #6228",
        "state": "open",
        "mergeable": True,
        "can_merge_check": True,
        "mergeable_state": {
            "approval_reviewers_required_passed": True,
            "merge_request_switch": {"approval_required_reviewers_count": 0},
        },
        "issues": [{"number": NUM}],
        "head": {"ref": "feat/issue-%d" % NUM, "sha": _MERGE_HEAD},
        "base": {"ref": "weekly-mys", "sha": "b"},
    }


def _run_merge():
    from src.api import git_repo_api
    from src.api.git_repo_api import PRMergeBody, merge_pull

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "GET" and "/pulls/9" in url:
            return _merge_detail()
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch.object(git_repo_api, "_provider", "gitcode"), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.run_post_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"), \
            patch("src.kernel.outbound_ledger.record_outbound"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        return merge_pull("org", "issue6228", 9, PRMergeBody(), user={
            "id": 1, "username": "tester", "auth_type": "session_token"}, p="gitcode")


def test_merge_not_blocked_for_terminal_issue():
    """复现原场景：跨引已关闭 Issue 的旧 fail 不再造成 409。"""
    from fastapi import HTTPException
    _clear_annotation_cache()
    _seed(status="completed")
    _seed_events(qa_result="审查完成：不通过（1 项阻塞）")
    try:
        out = _run_merge()
    except HTTPException as _exc:  # pragma: no cover - 失败即复现死锁
        pytest.fail(f"merge still blocked: {_exc.status_code} {_exc.detail}")
    assert out.get("merged") is True


def test_merge_still_blocked_for_real_quality_fail():
    from fastapi import HTTPException
    _clear_annotation_cache()
    _seed(status="processing")
    _seed_events(qa_result="审查完成：不通过（1 项阻塞）", qa_head=_MERGE_HEAD)
    with pytest.raises(HTTPException) as _exc:
        _run_merge()
    assert _exc.value.status_code == 409
    assert _exc.value.detail["gate"]["phase"] == "pre_merge_qa"