# -*- coding: utf-8 -*-
"""Issue #5365：issue_comment 自写回执来源过滤 / 环路元数据 / 去重粒度回归。

覆盖（单元层）：
- AC1 正文 ``[<Role> Agent]`` 前缀的 Agent 自写回执评论在 L1 判定为 skip，
  即便 actor 不在 bot 名单（账号级自循环护栏的兜底）；
- 真人正文（无前缀 / 引用块 > [Role Agent]）不被误滤；
- AC4 命中原因可读（``agent_self_comment_prefix:<role>``）；
- loop/parent 元数据与阈值（``comment_loop_exceeded``）；
- AC2 去重键纳入触发评论 id（issue+触发评论+Agent 域粒度）。
"""
import hashlib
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

    def test_human_comment_not_filtered(self, monkeypatch):
        d = self._eval("请看一下这个报错，谢谢", monkeypatch)
        assert not str(d["reason"]).startswith("agent_self_comment_prefix"), d

    def test_quoted_agent_tag_not_filtered(self, monkeypatch):
        # 引用块里的 [QA Agent] 不在正文起始，不应误滤真人转述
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


class TestFingerprintCommentGranularity:
    def _fp(self, payload):
        from src.api.a2a_dispatch_idempotency import compute_dispatch_fingerprint
        return compute_dispatch_fingerprint("owner/repo", "88", "coding", payload)

    def test_trigger_comment_id_extraction(self):
        from src.api.a2a_dispatch_idempotency import trigger_comment_id
        assert trigger_comment_id({"trigger_comment_id": "555"}) == "555"
        assert trigger_comment_id({"object_attributes": {"id": 777}}) == "777"
        assert trigger_comment_id({"comment": {"id": "9"}}) == "9"
        assert trigger_comment_id({"issue_number": "1"}) == ""

    def test_different_trigger_comment_differs(self):
        base = {"issue_number": "88", "context": "same text"}
        a = self._fp({**base, "trigger_comment_id": "100"})
        b = self._fp({**base, "trigger_comment_id": "200"})
        assert a != b

    def test_same_trigger_comment_same_fp(self):
        p = {"issue_number": "88", "context": "x", "comment_id": "100"}
        assert self._fp(p) == self._fp(dict(p))

    def test_no_comment_id_backward_compatible(self):
        from src.api.a2a_dispatch_idempotency import (
            canonical_payload, compute_dispatch_fingerprint)
        payload = {"issue_number": "88", "context": "x"}
        raw = ("owner/repo|88|coding|" + canonical_payload(payload))
        expected = "a2afp:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        assert compute_dispatch_fingerprint(
            "owner/repo", "88", "coding", payload) == expected