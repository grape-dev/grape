# -*- coding: utf-8 -*-
"""Issue #5260：已关闭 Issue 的 A2A 交办门控放宽与结构化替代指引。

覆盖 Spec 两条口径：
- 口径 A：closed Issue + 显式后续语义（payload.context 后续标记 / force=true）
  放行派发并产生 A2A 事件；无显式语义时行为不变（拒绝）。
- 口径 B：structured rejection 不再是裸 ``issue_closed`` 字符串，而是带
  hint / example / detail.alternatives（reopen / 后续语义 / force / PR 级交办）。
- 联动：a2a_terminal_guard 对 ``_closed_followup`` 标记豁免；issues_center
  ``resume_issue_for_closed_followup`` 绕过交付终态短路把 Issue 拉回 processing。
"""
import uuid

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_followup(repo_key=REPO_KEY):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_a2a_dispatch_fingerprint WHERE repo_key=?", (repo_key,))
        db.commit()


class TestFollowupSemanticsDetection:
    """纯函数：显式后续语义判定（口径 A 的可判定依据）。"""

    def test_force_is_followup(self):
        from src.api.a2a_dispatch_idempotency import (
            detect_followup_semantics, has_followup_semantics,
        )
        assert detect_followup_semantics("", force=True) == "force"
        assert has_followup_semantics("", force=True) is True

    def test_context_markers(self):
        from src.api.a2a_dispatch_idempotency import detect_followup_semantics
        for ctx in (
            "PR #7 已按审查意见完成修改，请重新审查。",
            "后续复审：合并后仍需 QA 复核",
            "post-merge followup for PR",
            "reopen the issue then re-review",
        ):
            assert detect_followup_semantics(ctx).startswith("context:"), ctx

    def test_plain_context_is_not_followup(self):
        from src.api.a2a_dispatch_idempotency import (
            detect_followup_semantics, has_followup_semantics,
        )
        assert detect_followup_semantics("closed gate") == ""
        assert detect_followup_semantics("") == ""
        assert has_followup_semantics("开始开发一个新功能") is False

    def test_should_allow_only_when_closed_and_followup(self):
        from src.api.a2a_dispatch_idempotency import should_allow_closed_dispatch
        assert should_allow_closed_dispatch(False, "复审", force=False) == (False, "")
        assert should_allow_closed_dispatch(True, "plain", force=False) == (False, "")
        allow, src = should_allow_closed_dispatch(True, "复审", force=False)
        assert allow is True and src.startswith("context:")
        assert should_allow_closed_dispatch(True, "", force=True) == (True, "force")

    def test_alternatives_cover_reopen_and_pr_level(self):
        from src.api.a2a_dispatch_idempotency import closed_issue_alternatives
        alts = closed_issue_alternatives("owner/repo", 5, "qa", 7)
        kinds = {a["kind"] for a in alts}
        assert {"followup", "force", "reopen", "pr_level"} <= kinds
        reopen = next(a for a in alts if a["kind"] == "reopen")
        assert "issues update" in reopen["command"] and '"state":"open"' in reopen["command"]
        pr_level = next(a for a in alts if a["kind"] == "pr_level")
        assert "pulls comments create" in pr_level["command"]


class TestClosedIssueFollowupDispatch(A2AGuardTestBase):
    """端点级：closed Issue 的两条口径。"""

    def _body(self, agent="coding", context="closed followup", **extra):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": "5",
            "context": context,
        }
        payload.update(extra)
        return {"agent": agent, "payload": payload}

    def setup_method(self, method):
        _clean_followup()

    def _patch_closed(self, monkeypatch):
        import src.api.a2a_dispatch_idempotency as idi
        monkeypatch.setattr(idi, "check_issue_closed", lambda rk, n: (True, "closed", "vcs"))

    def test_followup_context_dispatches_on_closed_issue(self, monkeypatch):
        self._patch_closed(monkeypatch)
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body(
            context="PR #7 已按审查意见完成修改，请复审。"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        assert data.get("handoff_result") == "ok", data
        assert len(self._events_for("coding")) == 1

    def test_force_dispatches_on_closed_issue(self, monkeypatch):
        self._patch_closed(monkeypatch)
        client = self._setup()
        body = self._body(context="manual override after close")
        body["force"] = True
        resp = client.post("/api/a2a", json=body)
        assert resp.status_code == 200, resp.text
        assert resp.json().get("seq", 0) > 0, resp.json()
        assert len(self._events_for("coding")) == 1

    def test_plain_context_rejected_with_structured_alternatives(self, monkeypatch):
        self._patch_closed(monkeypatch)
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body(context="closed gate rejected"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed"
        assert data["status"] == "skipped"
        assert data["handoff_result"] == "rejected"
        assert data["ok"] is False
        assert data.get("error_code") == "A2A_ISSUE_CLOSED"
        assert data.get("hint"), data
        assert isinstance(data.get("example"), dict) and data["example"].get("force") is True
        detail = data.get("detail") or {}
        alts = detail.get("alternatives") or []
        assert len(alts) >= 4, detail
        assert detail.get("reopen_hint"), detail
        assert detail.get("pr_level_handoff_hint"), detail
        assert self._events_for("coding") == [], "closed Issue 未声明后续语义不得建任务"
        assert any(r[0] == "issue_closed" for r in self._skips_for())


class TestTerminalGuardFollowupExemption:
    """a2a_terminal_guard：显式后续语义标记豁免终态二次短路。"""

    def test_followup_marker_exempts_terminal_guard(self, monkeypatch):
        import src.api.a2a_terminal_guard as tg
        monkeypatch.setattr(tg, "resolve_terminal_state", lambda *a, **k: {
            "terminal": True, "triggers": ["needs-human"], "carrier_pr": 7})
        marker = {"_closed_followup": "context:复审"}
        assert tg.guard_terminal_dispatch(
            "gitcode:owner/repo", "5", "coding", marker) == {}
        # 无标记时仍按原语义短路
        blocked = tg.guard_terminal_dispatch(
            "gitcode:owner/repo", "5", "coding", {})
        assert blocked.get("terminal") is True


class TestClosedFollowupReflowExemption:
    """issues_center：显式后续交办绕过交付终态，把 Issue 拉回 processing。"""

    def test_resume_completed_issue_closed(self):
        from src.domains.runtime.issues_center import resume_issue_for_closed_followup
        repo = f"gitcode:t{uuid.uuid4().hex[:6]}/r5260"
        num = 5260
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=?", (repo,))
            c.execute(
                "INSERT INTO issue (repo_key, issue_number, status, stage, owner_agent, "
                "completed_reason, user_id, assignee) VALUES (?,?,?,?,?,?,?,?)",
                (repo, num, "completed", "pending_review", "coding",
                 "issue_closed", 1, "tester"))
            db.commit()
        try:
            assert resume_issue_for_closed_followup(repo, num, "context:复审") is True
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, completed_reason FROM issue "
                    "WHERE repo_key=? AND issue_number=?", (repo, num)).fetchone()
            assert row[0] == "processing", row
            assert not row[1], row
            # 幂等：已恢复后再调用不重复翻转
            assert resume_issue_for_closed_followup(repo, num, "context:复审") is False
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM issue WHERE repo_key=?", (repo,))
                db.commit()