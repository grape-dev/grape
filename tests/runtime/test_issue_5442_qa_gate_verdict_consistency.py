"""Issue #5442：QA Gate 门评论头体矛盾回归。

复现：QA 复审通过（结论含“复审通过”）后门评论头部仍为“QA 未通过 / 请整改”，
正文引用却是“复审通过”。修复要求以最新 QA 终态事件的最终 verdict 为唯一事实源，
头部结论与正文引用由同一 verdict 单次取值派生，并在语义冲突时回退 verdict 权威值。

覆盖：
- 复审通过终态 → 不阻断、不产生未通过/整改文案；
- QA 未通过终态 → 阻断且头体均为未通过；
- next_step 缺失/截断/与 verdict 冲突 → verdict 优先，不产生头体矛盾；
- 头体一致性兜底：正文引用与 verdict 相反时回退权威措辞。
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

_REPO = "gitcode:org/issue5442"
_NUM = 5442
_ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                  "qa": "completed", "sre": "completed"}
_REVIEW_PASS_TEXT = "复审通过：2 项 Required 已修复"


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "issue5442", "org/issue5442", 1, "bot_issue5442_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "managed_repos"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed(stage="sre", status="processing"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, ?, NULL, NULL, '')", (_REPO, _NUM, status))
        db.commit()
    set_issue_stage(_REPO, f"#{_NUM}", stage, stage)


def _seed_events(statuses: dict, qa_result: str = "",
                 qa_structured: dict | None = None):
    with db_lock:
        c = db.cursor()
        _has_structured = _column_exists(c, "structured_output")
        for _ag, _st in statuses.items():
            _res = qa_result if _ag == "qa" else ""
            _struct = (json.dumps(qa_structured, ensure_ascii=False)
                       if _ag == "qa" and qa_structured is not None else None)
            if _has_structured:
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
                    "status, result, scene_id, structured_output) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (_REPO, f"#{_NUM}", "a2a_event", _ag, _st, _res, "", _struct))
            else:
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
                    "status, result, scene_id) VALUES (?,?,?,?,?,?,?)",
                    (_REPO, f"#{_NUM}", "a2a_event", _ag, _st, _res, ""))
        db.commit()


def _column_exists(cursor, name: str) -> bool:
    cursor.execute("PRAGMA table_info(events)")
    return name in {row[1] for row in cursor.fetchall()}


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


# ===================== verdict 单一事实源 =====================

def test_review_pass_terminal_not_blocked():
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result=_REVIEW_PASS_TEXT,
                 qa_structured={"conclusion": _REVIEW_PASS_TEXT,
                                "next_step": "done"})
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False, info
    assert info["conclusion"] == "pass", info


def test_review_pass_with_truncated_next_step_not_blocked():
    """next_step 缺失/截断时不得凭其否掉已通过的结论。"""
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result=_REVIEW_PASS_TEXT,
                 qa_structured={"conclusion": _REVIEW_PASS_TEXT,
                                "next_step": "a2a_cod"})
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False and info["conclusion"] == "pass", info


def test_explicit_verdict_wins_over_conflicting_next_step():
    """显式 verdict=pass 与 next_step=a2a_coding 冲突 → verdict 优先。"""
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result=_REVIEW_PASS_TEXT,
                 qa_structured={"verdict": "pass",
                                "conclusion": _REVIEW_PASS_TEXT,
                                "next_step": "a2a_coding"})
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is False and info["conclusion"] == "pass", info


def test_qa_fail_terminal_blocked():
    _seed()
    _seed_events(_ALL_COMPLETED, qa_result="审查完成：不通过（2 项需修复）")
    from src.domains.runtime.qa_gate import qa_gate_check
    info = qa_gate_check(_REPO, _NUM)
    assert info["blocked"] is True and info["conclusion"] == "fail", info


# ===================== 门评论头体一致性 =====================

def _render_annotation(qa_info: dict) -> str:
    """驱动真实 annotate_qa_failure 并捕获 Issue 门评论正文。"""
    _clear_annotation_cache()
    _seed()
    from src.domains.runtime import qa_gate
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        rc = qa_gate.annotate_qa_failure(_REPO, _NUM, qa_info, pr_number=0)
        assert rc == "success", rc
        return _cli.return_value.post_issue_comment.call_args[0][1]


def test_pass_header_has_no_fail_or_remediation_wording():
    _body = _render_annotation({"conclusion": "pass", "status": "completed",
                                "reason": _REVIEW_PASS_TEXT, "event_seq": 68295})
    assert "QA 已通过" in _body
    assert "QA 未通过" not in _body
    assert "暂不自动关闭" not in _body
    assert "整改" not in _body


def test_fail_header_and_body_are_consistent():
    _body = _render_annotation({"conclusion": "fail", "status": "completed",
                                "reason": "复审通过：" + "x" * 320,
                                "event_seq": 68295})
    assert "QA 未通过" in _body
    # 正文引用若与失败 verdict 相反，必须回退为权威措辞，不得引用“复审通过”。
    assert "复审通过" not in _body
    assert "请完成整改" in _body


def test_fail_body_keeps_fail_conclusion():
    _body = _render_annotation({"conclusion": "fail", "status": "completed",
                                "reason": "审查完成：不通过（2 项需修复）",
                                "event_seq": 68295})
    assert "QA 未通过" in _body
    assert "不通过" in _body