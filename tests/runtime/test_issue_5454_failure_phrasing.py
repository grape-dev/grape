"""Issue #5454：工具失败话术统一三段式 + 提问即进入等待确认。

覆盖：
- 三类原因（只读/受保护、权限不足、安全策略）归类 + 未归类兜底；
- 用户侧三段式（对象/原因/≥2 动作）且不含工具名/原始错误码/内部路径；
- 跨技能话术一致（同 payload 不同 tool 用户话术相等）；
- 日志侧保留技术细节（工具名/原始错误码/原始路径/原始报错）；
- 范围开关：chat/autopilot 保持原风格；
- 等待确认载荷 + `declare_issue_awaiting_input` 落既有 awaiting_input 且幂等。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.agents import failure_phrasing as fp
from src.domains.runtime.agents.failure_attribution import failure_summary


def _readonly_payload(**extra):
    data = {
        "tool": "str_replace_editor",
        "code": "EROFS",
        "path": "/data/workspaces/runtime/issues/2/coding/skills/demo/SKILL.md",
        "line": 42,
        "summary": "把示例命令改成新版本",
    }
    data.update(extra)
    return data


class TestClassifyReason:
    def test_readonly_by_code(self):
        assert fp.classify_reason(code="EROFS") == fp.REASON_READONLY

    def test_readonly_by_message(self):
        assert fp.classify_reason(message="read-only file system") == fp.REASON_READONLY

    def test_protected_path_is_readonly(self):
        assert fp.classify_reason(message="target is a protected path") == fp.REASON_READONLY

    def test_permission_by_code(self):
        assert fp.classify_reason(code="403") == fp.REASON_PERMISSION

    def test_permission_by_message(self):
        assert fp.classify_reason(message="edit failed: permission denied (EACCES)") == fp.REASON_PERMISSION

    def test_security_policy(self):
        assert fp.classify_reason(message="blocked by security policy guard") == fp.REASON_SECURITY_POLICY

    def test_security_policy_chinese(self):
        assert fp.classify_reason(message="命中安全策略拦截") == fp.REASON_SECURITY_POLICY

    def test_unclassified_fallback(self):
        assert fp.classify_reason(message="unexpected syntax error") == fp.REASON_UNCLASSIFIED

    def test_unclassified_does_not_guess(self):
        assert fp.classify_reason(message="编辑操作被拒绝") == fp.REASON_UNCLASSIFIED

    def test_all_reasons_have_two_actions(self):
        for reason in fp.REASONS:
            assert len(fp.action_set(reason)) >= 2

    def test_lowercase_kind_hits_code_map(self):
        assert fp.classify_reason(kind="erofs") == fp.REASON_READONLY
        assert fp.classify_reason(kind="security_policy") == fp.REASON_SECURITY_POLICY

    def test_readonly_takes_precedence_over_permission_text(self):
        assert fp.classify_reason(message="read-only path, permission denied") == fp.REASON_READONLY


class TestRenderUser:
    def test_three_part_object_reason_actions(self):
        text = fp.render_user(_readonly_payload())
        assert "skills/demo/SKILL.md:42" in text
        assert fp.REASON_LABELS[fp.REASON_READONLY] in text
        assert "需要你选" in text
        assert "①" in text and "②" in text
        assert "收到选择前我不会继续" in text
        assert "不代表你已否决方案" in text

    def test_no_tool_name_no_raw_code_no_internal_prefix(self):
        text = fp.render_user(_readonly_payload())
        assert "str_replace_editor" not in text
        assert "EROFS" not in text
        assert "data/workspaces" not in text
        assert "/data/" not in text

    def test_line_extracted_from_message(self):
        text = fp.render_user({"message": "cannot edit src/app.py:18: read-only",
                               "tool": "t", "code": "EROFS"})
        assert "src/app.py:18" in text

    def test_resource_fallback_when_no_path(self):
        text = fp.render_user({"message": "permission denied", "resource": "deploy/nginx.conf"})
        assert "deploy/nginx.conf" in text

    def test_actions_follow_fixed_mapping(self):
        text = fp.render_user({"message": "403 permission denied", "path": "a.py", "line": 1})
        assert fp.action_set(fp.REASON_PERMISSION)[0] in text


class TestCrossSkillConsistency:
    def test_same_failure_same_user_wording_across_tools(self):
        a = fp.render_user(_readonly_payload(tool="skill_editor"))
        b = fp.render_user(_readonly_payload(tool="another_tool"))
        assert a == b


class TestRenderLog:
    def test_log_keeps_technical_details(self):
        log = fp.render_log(_readonly_payload(stderr="fatal: unable to write"))
        assert "str_replace_editor" in log
        assert "EROFS" in log
        assert "/data/workspaces/" in log
        assert "fatal: unable to write" in log

    def test_render_pair_dual_channel(self):
        pair = fp.render_pair(_readonly_payload())
        assert set(pair) == {"user", "log", "reason"}
        assert "str_replace_editor" not in pair["user"]
        assert "str_replace_editor" in pair["log"]


class TestScopeSwitch:
    def test_chat_scope_keeps_legacy_text(self):
        payload = _readonly_payload(legacy_text="原始失败话术", scope=fp.SCOPE_CHAT)
        assert fp.render_user(payload) == "原始失败话术"

    def test_autopilot_scope_keeps_legacy_text(self):
        payload = _readonly_payload(legacy_text="原始失败话术", scope=fp.SCOPE_AUTOPILOT)
        assert fp.render_user(payload) == "原始失败话术"

    def test_default_scope_is_pipeline(self, monkeypatch):
        monkeypatch.delenv(fp.SCOPE_ENV, raising=False)
        assert fp.resolve_scope() == fp.SCOPE_PIPELINE
        assert fp.is_new_phrasing_scope() is True


class TestAwaitingInput:
    def test_classified_needs_decision(self):
        assert fp.needs_user_decision(_readonly_payload()) is True
        assert fp.needs_user_decision({"message": "permission denied"}) is True

    def test_unclassified_does_not_auto_wait(self):
        assert fp.needs_user_decision({"message": "weird error"}) is False

    def test_awaiting_payload_has_questions(self):
        payload = fp.awaiting_input_payload(_readonly_payload())
        assert payload["questions"].strip()
        assert "需要你选" in payload["questions"]
        assert payload["reason"] == fp.REASON_LABELS[fp.REASON_READONLY]


class TestFailureSummaryIntegration:
    def test_readonly_error_uses_three_part(self):
        text = failure_summary(["edit src/app.py:7: read-only file system"], 1)
        assert "src/app.py:7" in text
        assert "需要你选" in text

    def test_unclassified_error_keeps_legacy_summary(self):
        text = failure_summary(["unexpected syntax error"], 1)
        assert text.startswith("任务失败")
        assert "需要你选" not in text

    def test_explicit_unclassified_payload_uses_generic_fallback(self):
        text = failure_summary(
            ["unexpected syntax error"], 1,
            payload={"message": "unexpected syntax error", "path": "src/app.py", "line": 3})
        assert fp.REASON_LABELS[fp.REASON_UNCLASSIFIED] in text
        assert "src/app.py:3" in text
        assert "需要你选" in text
        assert fp.action_set(fp.REASON_UNCLASSIFIED)[0] in text

    def test_chat_scope_keeps_legacy_summary(self):
        text = failure_summary(["read-only file system"], 1, scope=fp.SCOPE_CHAT)
        assert text.startswith("任务失败")


class TestFailureSummaryStructuredGate:
    """Issue #5454 复审 Standards 1：普通未归类技术失败不得被误渲染成三段式（#494 兼容）。"""

    def test_built_payload_from_timeout_keeps_legacy(self):
        from src.domains.runtime.agents.failure_attribution import build_failure_payload
        payload = build_failure_payload(["执行超时（120s）"], 1)
        text = failure_summary(["执行超时（120s）"], 1, payload=payload)
        assert text.startswith("任务失败")
        assert "需要你选" not in text
        assert "未能归类" not in text

    def test_structured_error_dict_renders_three_part(self):
        from src.domains.runtime.agents.failure_attribution import build_failure_payload
        errs = [{"tool": "str_replace_editor", "code": "EROFS",
                 "path": "/data/workspaces/x/issues/2/coding/src/app.py", "line": 7}]
        payload = build_failure_payload(errs, 1)
        text = failure_summary(errs, 1, payload=payload)
        assert "src/app.py:7" in text
        assert "需要你选" in text
        assert "str_replace_editor" not in text


class TestDualChannelNoFieldLoss:
    """Issue #5454 复审 Standards 2：日志保留原始摘要，用户侧省略派生摘要、保留显式摘要。"""

    def test_log_keeps_derived_summary_user_omits_it(self):
        from src.domains.runtime.agents.failure_attribution import build_failure_payload
        errs = ["edit src/app.py:7: read-only file system"]
        payload = build_failure_payload(errs, 1)
        log = fp.render_log(payload)
        assert "read-only file system" in log
        user = fp.render_user(payload)
        assert "src/app.py:7" in user
        # 派生自原始报错的摘要不应作为「拟改内容」出现在用户侧括注
        assert "read-only file system" not in user

    def test_user_keeps_explicit_content_summary(self):
        text = fp.render_user(_readonly_payload(summary="把示例命令改成新版本"))
        assert "把示例命令改成新版本" in text

    def test_user_summary_redacts_internal_prefix(self):
        text = fp.render_user(_readonly_payload(
            summary="修改 /data/workspaces/x/issues/2/coding/skills/demo/SKILL.md 的示例"))
        assert "/data/workspaces" not in text


class TestPermissionTextNo403:
    """Issue #5454 复审 Standards 3：文本侧 403 不误判权限，仅机器码精确匹配。"""

    def test_path_with_403_not_permission(self):
        assert fp.classify_reason(message="edit src/issue403_handler.py:403: failed") == fp.REASON_UNCLASSIFIED

    def test_code_403_still_permission(self):
        assert fp.classify_reason(code="403") == fp.REASON_PERMISSION



class TestDeclareAwaitingInput:
    def _seed(self, status="processing", issue_number=5454, repo_key="gitcode:org/test"):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                      (repo_key, issue_number))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (?,?,?,?,?,?)",
                ("1", "tester", repo_key, issue_number, "demo", status))
            db.commit()

    def _status(self, repo_key="gitcode:org/test", issue_number=5454):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number)).fetchone()[0]

    def test_moves_to_awaiting_input(self):
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        self._seed()
        res = declare_issue_awaiting_input(
            "gitcode:org/test", 5454, fp.awaiting_input_questions(_readonly_payload()),
            notify=False)
        assert res["changed"] is True
        assert res["status"] == "awaiting_input"
        assert self._status() == "awaiting_input"

    def test_idempotent_second_call(self):
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        self._seed(status="awaiting_input")
        res = declare_issue_awaiting_input("gitcode:org/test", 5454, "q", notify=False)
        assert res["changed"] is False
        assert self._status() == "awaiting_input"

    def test_completed_not_reopened(self):
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        self._seed(status="completed")
        res = declare_issue_awaiting_input("gitcode:org/test", 5454, "q", notify=False)
        assert res["changed"] is False
        assert self._status() == "completed"

    def test_missing_questions_noop(self):
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        self._seed()
        res = declare_issue_awaiting_input("gitcode:org/test", 5454, " ", notify=False)
        assert res["changed"] is False
        assert res["reason"] == "missing_questions"
        assert self._status() == "processing"


class TestAwaitingInputResume:
    """端到端：失败 → 落 awaiting_input → 用户回复 → 既有恢复分支回 processing。"""

    _REPO = "gitcode:org/test"
    _NUM = 5454

    def _seed(self, status="processing"):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                      (self._REPO, self._NUM))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (?,?,?,?,?,?)",
                ("1", "tester", self._REPO, self._NUM, "demo", status))
            db.commit()

    def _status(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (self._REPO, self._NUM)).fetchone()[0]

    def test_classified_failure_enters_then_resumes(self):
        from src.domains.runtime.issues_center import (
            _resume_issue_waiting, declare_issue_awaiting_input)
        self._seed()
        payload = _readonly_payload()
        assert fp.needs_user_decision(payload) is True
        question = fp.awaiting_input_payload(payload)["questions"]
        res = declare_issue_awaiting_input(self._REPO, self._NUM, question, notify=False)
        assert res["changed"] is True
        assert self._status() == "awaiting_input"
        # 用户回复评论 → event_pipeline 复用的既有恢复分支
        assert _resume_issue_waiting(self._REPO, self._NUM, preserve_review=True) is True
        assert self._status() == "processing"

    def test_unclassified_failure_does_not_enter_waiting(self):
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        self._seed()
        payload = {"message": "unexpected syntax error"}
        assert fp.needs_user_decision(payload) is False
        # 不满足判断条件时调用方不落等待态（保持 processing 原状）。
        assert self._status() == "processing"
        # 显式缺省不调用；辅助断言 declare 仍只处理显式问题。
        assert declare_issue_awaiting_input(self._REPO, self._NUM, "", notify=False)["changed"] is False

class TestWaitingReplySelection:
    """Issue #5454 复审 Spec 2：用户回复所选分支由 event_pipeline 恢复分支消费。"""

    _REPO = "gitcode:org/test"
    _NUM = 5454

    def _seed(self, status="awaiting_input"):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                      (self._REPO, self._NUM))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (?,?,?,?,?,?)",
                ("1", "tester", self._REPO, self._NUM, "demo", status))
            db.commit()

    def _status(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (self._REPO, self._NUM)).fetchone()[0]

    def test_parses_explicit_selection_markers(self):
        from src.domains.runtime.pipeline import event_pipeline as ep
        assert ep._waiting_selection_from_reply("② 仅输出建议，由你提交") == "2"
        assert ep._waiting_selection_from_reply("我选选项1，授权修改") == "1"
        assert ep._waiting_selection_from_reply("1. 授权修改并提交 PR") == "1"
        assert ep._waiting_selection_from_reply("好的，继续") == ""

    def test_resume_branch_consumes_selection(self):
        from src.domains.runtime.pipeline import event_pipeline as ep
        self._seed()
        resumed, selection = ep._resume_issue_from_waiting_reply(
            self._REPO, self._NUM, "② 仅输出建议")
        assert resumed is True
        assert selection == "2"
        assert self._status() == "processing"


class TestWorkerFailurePhrasing:
    """Issue #5454 复审 Spec 1：worker/complete_task 失败收口也接入统一话术与等待确认。"""

    def test_worker_path_renders_and_declares_waiting(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        import src.domains.runtime.issues_center as issues_center
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured = {}

        def _fake_declare(repo_key, issue_number, questions, notify=True):
            captured.update(repo_key=repo_key, issue_number=issue_number,
                            questions=questions, notify=notify)
            return {"changed": True, "status": "awaiting_input", "reason": ""}

        monkeypatch.setattr(issues_center, "declare_issue_awaiting_input", _fake_declare)
        monkeypatch.setattr(ep, "_issue_num_from", lambda issue_id: "5454")
        task = {"id": "task-5454", "issue_id": "#5454", "agent_type": "coding",
                "repo_key": "gitcode:org/test"}
        out = svc._worker_failure_phrasing(
            task, "edit src/app.py:7: read-only file system", "", 1)
        assert "需要你选" in out
        assert "src/app.py:7" in out
        assert captured.get("issue_number") == "5454"
        assert captured.get("questions", "").strip()
