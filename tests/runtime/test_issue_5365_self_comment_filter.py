import os
import sys

import pytest

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


def _payload(note, *, username="agentuser", cid=123, extra=None):
    p = {
        "object_kind": "note",
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": 88,
            "note": note, "id": cid,
        },
        "user": {"username": username},
    }
    if extra:
        p.update(extra)
    return p


class TestAgentSelfCommentPrefix:
    def _eval(self, note, monkeypatch, username="agentuser"):
        from src.api import event_rule as er
        monkeypatch.setattr(er, "_get_actor", lambda payload, **kw: "user")
        return er.evaluate_event_action("issue_comment", _payload(note, username=username))

    @pytest.mark.parametrize("note", [
        "[Coding Agent] 已完成实现",
        "[QA Agent] 审查通过",
        "   [VOD Agent] 已收敛需求",
        "[Issue Agent] 接续核验完成",
    ])
    def test_agent_prefixed_comment_skipped(self, note, monkeypatch):
        d = self._eval(note, monkeypatch)
        assert d["decision"] == "skip", d
        assert d["reason"].startswith("agent_self_comment_prefix:"), d

    def test_prefix_role_extracted(self, monkeypatch):
        d = self._eval("[Coding Agent] done", monkeypatch)
        assert d["reason"] == "agent_self_comment_prefix:Coding", d

    def test_self_generated_marker(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr(er, "_get_actor", lambda payload, **kw: "user")
        payload = _payload("[QA Agent] 审查通过")
        d = er.evaluate_event_action("issue_comment", payload)
        assert d["decision"] == "skip", d
        assert d["self_generated"] is True, d
        assert payload["self_generated"] is True, payload
        assert payload["self_generated_role"] == "QA", payload

    def test_human_comment_not_filtered(self, monkeypatch):
        d = self._eval("请看一下这个报错，谢谢", monkeypatch)
        assert not str(d["reason"]).startswith("agent_self_comment_prefix"), d

    def test_quoted_agent_tag_not_filtered(self, monkeypatch):
        d = self._eval("> [QA Agent] 审查通过\n\n我有疑问", monkeypatch)
        assert not str(d["reason"]).startswith("agent_self_comment_prefix"), d

    def test_non_comment_event_not_affected(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr(er, "_get_actor", lambda payload, **kw: "user")
        d = er.evaluate_event_action("issue_updated", {
            "object_attributes": {"action": "open", "note": "[Coding Agent] x"}})
        assert not str(d["reason"]).startswith("agent_self_comment_prefix"), d

    def test_detect_helper(self):
        from src.api.event_rule import detect_agent_self_comment
        assert detect_agent_self_comment(_payload("[SRE Agent] 完成")) == "SRE"
        assert detect_agent_self_comment(_payload("普通评论")) == ""


class TestLoopMetadata:
    def test_metadata_extraction(self):
        from src.kernel.event_scope import comment_loop_metadata
        meta = comment_loop_metadata({"parent_comment_id": "100", "loop_depth": 2})
        assert meta == {"parent_comment_id": "100", "loop_depth": 2}

    def test_metadata_nested_object_attributes(self):
        from src.kernel.event_scope import comment_loop_metadata
        meta = comment_loop_metadata({
            "object_attributes": {"parent_comment_id": "7", "loop_depth": "4"}})
        assert meta == {"parent_comment_id": "7", "loop_depth": 4}

    def test_no_metadata(self):
        from src.kernel.event_scope import comment_loop_metadata
        assert comment_loop_metadata({"object_attributes": {"note": "hi"}}) == {}

    def test_threshold_default(self):
        from src.kernel.event_scope import (
            MAX_COMMENT_LOOP_DEPTH, is_comment_loop_exceeded)
        assert is_comment_loop_exceeded(MAX_COMMENT_LOOP_DEPTH) is True
        assert is_comment_loop_exceeded(MAX_COMMENT_LOOP_DEPTH - 1) is False
        assert is_comment_loop_exceeded(None) is False

    def test_threshold_env_override(self, monkeypatch):
        from src.kernel.event_scope import is_comment_loop_exceeded
        monkeypatch.setenv("COMMENT_LOOP_MAX_DEPTH", "1")
        assert is_comment_loop_exceeded(1) is True
        assert is_comment_loop_exceeded(0) is False
