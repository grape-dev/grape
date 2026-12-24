# -*- coding: utf-8 -*-
"""Issue #6880：PR 评论 note hook 事件分发四项缺陷回归。

覆盖：
- PR note 自派发抑制（标记/作者/前缀/台账）在 PR 订阅预匹配之前生效；
- 同 note 双事件（pull_request_updated 无 note id + note_hook_pr 带 note id）
  按 (repo, pr, head_sha, note_id, agent) 折叠为一次派发；
- pull_request_merged 只认 closing/linked 显式关联并校验 Issue 存在，正文编号不归因；
- issue 侧 merged 处置分支注入核验项与结论落点。
"""
import json
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/i6880"
NUM = 6880


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


def _db():
    import src.kernel.session_manager as _sm
    return _sm.db


def _clean():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM grape_t_pr_note_dispatch WHERE repo_key LIKE 'gitcode:test/i6880%'",
            "DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key LIKE 'gitcode:test/i6880%'",
        ):
            try:
                c.execute(sql)
            except Exception:
                pass
        _sm.db.commit()


def _skipped_reasons():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY rowid", (RK,))
        return [r[0] for r in c.fetchall()]


def _event_count():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,))
        return int(c.fetchone()[0])


def _pr_note_payload(note, *, author="human", note_id=6880001, noteable=3782):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i6880"},
        "object_attributes": {
            "noteable_type": "MergeRequest", "noteable_iid": noteable,
            "note": note, "id": note_id,
            "last_commit": {"id": "abc123def456"},
        },
        "user": {"username": author},
    }


def _run_note(payload):
    import src.domains.runtime.pipeline.event_pipeline as ep
    raw = json.dumps(payload).encode()
    return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                           account="test/i6880", repo_key_override=RK)


class TestNoteSelfDispatchSuppression:
    """缺陷 1：bot 自身 auto-comment 在预匹配前被抑制。"""

    def test_auto_comment_marker_suppressed_before_dispatch(self):
        _clean()
        result = _run_note(_pr_note_payload(
            "[QA Agent] 复核通过\n<!-- grape-auto-comment -->", author="human"))
        assert result.get("skipped") == "system_auto_comment", result
        assert "system_auto_comment" in _skipped_reasons(), _skipped_reasons()
        assert _event_count() == 0, "自派发评论不应落派发事件"

    def test_bot_author_suppressed(self, monkeypatch):
        _clean()
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        result = _run_note(_pr_note_payload("任务已完成", author="grape_bot"))
        assert result.get("skipped") == "bot_self_comment:grape_bot", result
        assert _event_count() == 0

    def test_agent_prefix_suppressed_for_note(self):
        _clean()
        result = _run_note(_pr_note_payload("[Coding Agent] 已修复", author="human"))
        assert result.get("skipped", "").startswith("agent_self_comment_prefix"), result
        assert _event_count() == 0

    def test_human_note_not_self_suppressed(self):
        _clean()
        result = _run_note(_pr_note_payload("请看一下这个失败用例", author="human"))
        assert not str(result.get("skipped", "")).startswith(
            ("system_auto_comment", "bot_self_comment", "agent_self_comment_prefix")), result

    def test_issue_comment_marker_not_hit_by_early_guard(self):
        """issue_comment 的代发恢复由下游等待态逻辑优先，early guard 只覆盖 PR note。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        payload = {"object_kind": "note",
                   "object_attributes": {"noteable_type": "Issue", "noteable_iid": NUM,
                                         "note": "x <!-- grape-auto-comment -->", "id": 1}}
        assert ep._note_self_dispatch_reason(RK, "issue_comment", payload, []) == ""


class TestNoteDispatchDedupe:
    """缺陷 2：同一 note 的 pull_request_updated 与 note_hook_pr 只派发一次。"""

    def test_same_note_collapses(self):
        from src.domains.runtime.pr_note_dispatch_dedupe import claim_pr_note_dispatch
        _clean()
        kind1, _ = claim_pr_note_dispatch(RK, 3782, "sha-1", "9001", "qa", 11)
        kind2, info = claim_pr_note_dispatch(RK, 3782, "sha-1", "9001", "qa", 12)
        assert kind1 == "claimed"
        assert kind2 == "duplicate", info
        assert info.get("seq") == 11

    def test_bare_update_then_note_collapses(self):
        """伴生 MR update 不带 note id：随后到达的同 head note 视为同一次审查。"""
        from src.domains.runtime.pr_note_dispatch_dedupe import claim_pr_note_dispatch
        _clean()
        assert claim_pr_note_dispatch(RK, 3782, "sha-2", "", "qa", 21)[0] == "claimed"
        assert claim_pr_note_dispatch(RK, 3782, "sha-2", "9002", "qa", 22)[0] == "duplicate"

    def test_note_then_bare_update_collapses(self):
        from src.domains.runtime.pr_note_dispatch_dedupe import claim_pr_note_dispatch
        _clean()
        assert claim_pr_note_dispatch(RK, 3782, "sha-3", "9003", "qa", 31)[0] == "claimed"
        assert claim_pr_note_dispatch(RK, 3782, "sha-3", "", "qa", 32)[0] == "duplicate"

    def test_distinct_notes_not_collapsed(self):
        from src.domains.runtime.pr_note_dispatch_dedupe import claim_pr_note_dispatch
        _clean()
        assert claim_pr_note_dispatch(RK, 3782, "sha-4", "9004", "qa", 41)[0] == "claimed"
        assert claim_pr_note_dispatch(RK, 3782, "sha-4", "9005", "qa", 42)[0] == "claimed"

    def test_retryable_event_allows_redispatch(self):
        """已失败事件的同 note 重投允许重新派发（与既有重派口径一致）。"""
        from src.domains.runtime.pr_note_dispatch_dedupe import claim_pr_note_dispatch
        _clean()
        assert claim_pr_note_dispatch(RK, 3782, "sha-5", "9006", "qa", 51)[0] == "claimed"
        import src.kernel.session_manager as _sm
        with _sm.db_lock:
            _sm.db.cursor().execute(
                "INSERT INTO events (seq, repo_key, event_type, status) "
                "VALUES (51, ?, 'note_hook_pr', 'failed')", (RK,))
            _sm.db.commit()
        assert claim_pr_note_dispatch(RK, 3782, "sha-5", "9006", "qa", 52)[0] == "claimed"


class TestMergedAttribution:
    """缺陷 3：merged 只认显式 closing/linked 关联。"""

    def test_body_reference_issues_list_ignored(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "_merged_issue_exists", lambda *a, **k: True)
        payload = {
            "object_attributes": {"iid": 3782, "action": "merge", "closing_issues": []},
            "pull_request": {"number": 3782, "title": "fix: improve entry",
                             "body": "PR #1584 引入该入口"},
            "issues": [{"number": 1584}],
        }
        assert ep.resolve_merged_issue_id(payload, RK, "") == ""

    def test_explicit_closing_issue_used(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "_merged_issue_exists", lambda *a, **k: True)
        payload = {
            "object_attributes": {"iid": 3782, "closing_issues": [{"number": 6880}]},
            "issues": [{"number": 1584}],
        }
        assert ep.resolve_merged_issue_id(payload, RK, "") == "#6880"

    def test_nonexistent_issue_rejected(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "_merged_issue_exists", lambda *a, **k: False)
        payload = {"object_attributes": {"iid": 3782,
                                         "closing_issues": [{"number": 424242}]}}
        assert ep.resolve_merged_issue_id(payload, RK, "") == ""

    def test_registered_auto_close_link_used(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.pr_issue_auto_close as ac
        monkeypatch.setattr(ac, "registered_issue_numbers", lambda rk, pr: ["6880"])
        monkeypatch.setattr(ep, "_merged_issue_exists", lambda *a, **k: True)
        payload = {"object_attributes": {"iid": 3782}}
        assert ep.resolve_merged_issue_id(payload, RK, "") == "#6880"

    def test_merged_without_explicit_link_skips_dispatch(self, monkeypatch):
        _clean()
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "_repo_token_for_linked_issue", lambda rk: "")
        monkeypatch.setattr("src.domains.runtime.pr_issue_auto_close.registered_issue_numbers",
                            lambda rk, pr: [])
        payload = {
            "object_kind": "merge_request",
            "object_attributes": {"iid": 3782, "action": "merge",
                                  "state": "merged", "title": "fix: #1584"},
            "project": {"path_with_namespace": "test/i6880"},
            "user": {"username": "human"},
            "issues": [{"number": 1584}],
        }
        raw = json.dumps(payload).encode()
        result = ep.run_pipeline(raw, {"X-GitCode-Event": "Merge Request Hook"},
                                 account="test/i6880", repo_key_override=RK)
        assert result.get("skipped") == "merged_no_explicit_issue_link", result
        assert "merged_no_explicit_issue_link" in _skipped_reasons(), _skipped_reasons()
        assert _event_count() == 0


class TestMergedIssueSideBranch:
    """缺陷 4：issue 侧 merged 处置分支（核验项 + 结论落点）。"""

    def _evt(self):
        return {
            "type": "pull_request_merged", "repository": "test/i6880",
            "repo_key": RK, "source": "gitcode",
            "payload": {
                "object_attributes": {
                    "iid": 3782, "merge_commit_sha": "deadbeef01",
                    "merged_at": "2026-12-15T08:00:00Z",
                    "merged_by": {"username": "alice"},
                    "merge_method": "merge", "target_branch": "main",
                    "source_branch": "feat/issue-6880",
                },
                "pull_request": {"number": 3782, "head": {"sha": "abc123"}},
            },
        }

    def test_verification_fields(self):
        from src.kernel.prompt_builder import _merged_verification_fields
        mv = _merged_verification_fields(self._evt())
        assert str(mv["pr_number"]) == "3782"
        assert mv["merged_by"] == "alice"
        assert mv["merged_at"] == "2026-12-15T08:00:00Z"
        assert mv["landing_sha"] == "deadbeef01"
        assert mv["source_head_sha"] == "abc123"
        assert mv["target_branch"] == "main"
        assert mv["fast_forward"] is False

    def test_issue_prompt_has_branch_and_placement(self, monkeypatch):
        from src.kernel import prompt_builder as pb
        monkeypatch.setattr(pb, "_inject_attachments_by_role",
                            lambda *a, **k: None, raising=False)
        prompt = pb.build_devops_agent_prompt(self._evt(), [], "", ["issue"],
                                              agent_type="issue")
        assert "## PR 合入处置（issue 侧，MUST FOLLOW）" in prompt
        assert "merged_by: alice" in prompt
        assert "落点 sha" in prompt
        assert "结论落点" in prompt
        assert "issues/<issue>/pr-3782/<agent>" in prompt

    def test_non_issue_agent_keeps_generic_branch(self, monkeypatch):
        from src.kernel import prompt_builder as pb
        monkeypatch.setattr(pb, "_inject_attachments_by_role",
                            lambda *a, **k: None, raising=False)
        prompt = pb.build_devops_agent_prompt(self._evt(), [], "", ["qa"],
                                              agent_type="qa")
        assert "## PR 合入处置（issue 侧，MUST FOLLOW）" not in prompt