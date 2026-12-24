"""Issue #6466：评论语义路由 / 格式类复审退回 / 子进程活动判据。"""
from __future__ import annotations

import types

from src.api.review_format_gate import (
    format_only_review_return,
    is_format_only_review,
    review_text_from_payload,
)
from src.domains.runtime.pipeline.comment_semantic_routing import classify_comment


def _ensure_qa_gate_importable(monkeypatch):
    """qa_gate 顶部依赖 kernel 配置；测试环境缺省时注入最小桩。"""
    try:
        import src.domains.runtime.qa_gate  # noqa: F401
        return
    except Exception:
        pass
    from src.kernel import config

    monkeypatch.setattr(config, "log", types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        error=lambda *a, **k: None,
    ), raising=False)


class TestSemanticRouting:
    def test_requirement_routes_issue(self):
        out = classify_comment("请新增一个批量导出功能，交互上希望支持全选")
        assert out["category"] == "issue"

    def test_defect_routes_qa(self):
        out = classify_comment("[缺陷] 点击保存后报错，可以稳定复现")
        assert out["category"] == "qa"

    def test_environment_routes_sre(self):
        out = classify_comment("部署环境证书过期了，流水线无法发布，需要重启服务")
        assert out["category"] == "sre"

    def test_ambiguous_falls_back(self):
        assert classify_comment("看看这个")["category"] == ""
        assert classify_comment("好的")["category"] == ""

    def test_tie_prefers_environment_then_defect(self):
        assert classify_comment("部署失败")["category"] == "sre"
        assert classify_comment("功能失败")["category"] == "qa"

    def test_single_strong_term_routes(self):
        assert classify_comment("bug")["category"] == "qa"

    def test_command_not_semantic(self):
        assert classify_comment("/resume")["category"] == ""

    def test_pipeline_comment_route_uses_semantics(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.runtime.pipeline.event_pipeline as ep

        class _Cursor:
            def execute(self, *_a, **_k):
                return self

            def fetchone(self):
                return None

        class _Db:
            def cursor(self):
                return _Cursor()

        monkeypatch.setattr(ep, "_rt_db", _Db())
        monkeypatch.setattr(store, "get_issue_stage_read",
                            lambda *_a, **_k: ({"stage": "sre", "owner_agent": "sre"}, False))
        payload = {"issue": {"number": 6466},
                   "object_attributes": {"note": "请新增批量导出功能，交互上希望支持全选"}}
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "issue_comment", payload, "sre") == "issue"

    def test_pipeline_comment_stage_fallback_when_ambiguous(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.runtime.pipeline.event_pipeline as ep

        class _Cursor:
            def execute(self, *_a, **_k):
                return self

            def fetchone(self):
                return None

        class _Db:
            def cursor(self):
                return _Cursor()

        monkeypatch.setattr(ep, "_rt_db", _Db())
        monkeypatch.setattr(store, "get_issue_stage_read",
                            lambda *_a, **_k: ({"stage": "sre", "owner_agent": "sre"}, False))
        payload = {"issue": {"number": 6466},
                   "object_attributes": {"note": "好的，知道了"}}
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "issue_comment", payload, "sre") == "sre"

    def test_pending_review_owner_not_rerouted_by_semantic(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.runtime.pipeline.event_pipeline as ep

        class _Cursor:
            def execute(self, *_a, **_k):
                return self

            def fetchone(self):
                return None

        class _Db:
            def cursor(self):
                return _Cursor()

        monkeypatch.setattr(ep, "_rt_db", _Db())
        monkeypatch.setattr(store, "get_issue_stage_read",
                            lambda *_a, **_k: ({"stage": "pending_review",
                                               "owner_agent": "qa"}, False))
        payload = {"issue": {"number": 6466},
                   "object_attributes": {"note": "部署环境证书过期，流水线无法发布"}}
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "issue_comment", payload, "") == "qa"

    def test_pending_review_sentinel_owner_not_woken(self, monkeypatch):
        import src.api.session_store as store
        import src.domains.runtime.pipeline.event_pipeline as ep

        class _Cursor:
            def execute(self, *_a, **_k):
                return self

            def fetchone(self):
                return None

        class _Db:
            def cursor(self):
                return _Cursor()

        monkeypatch.setattr(ep, "_rt_db", _Db())
        monkeypatch.setattr(store, "get_issue_stage_read",
                            lambda *_a, **_k: ({"stage": "pending_review",
                                               "owner_agent": "issue_closed"}, False))
        for note in ("部署环境证书过期，流水线无法发布", "点击保存后报错崩溃"):
            payload = {"issue": {"number": 6466},
                       "object_attributes": {"note": note}}
            assert ep._resolve_issue_stage_agent(
                "gitcode:o/r", "issue_comment", payload, "") == ""


    def test_done_terminal_not_rerouted_by_semantic(self, monkeypatch):
        """done 已终态：语义分类不得把评论重新派给下游节点。"""
        import src.api.session_store as store
        import src.domains.runtime.pipeline.event_pipeline as ep

        class _Cursor:
            def execute(self, *_a, **_k):
                return self

            def fetchone(self):
                return None

        class _Db:
            def cursor(self):
                return _Cursor()

        monkeypatch.setattr(ep, "_rt_db", _Db())
        monkeypatch.setattr(store, "get_issue_stage_read",
                            lambda *_a, **_k: ({"stage": "done", "owner_agent": ""}, False))
        payload = {"issue": {"number": 6466},
                   "object_attributes": {"note": "部署环境证书过期，流水线无法发布"}}
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "issue_comment", payload, "") == ""


class TestFormatOnlyReview:
    def test_prettier_only(self):
        text = ("Review: needs_changes. Required 1 项：prettier 格式，"
                "printWidth=140；功能与断言全过。")
        assert is_format_only_review(text) is True

    def test_format_with_functional_failure(self):
        text = ("needs_changes: Required 2 项：1) prettier 格式；"
                "2) 保存接口功能失败，断言未通过。")
        assert is_format_only_review(text) is False

    def test_functional_only(self):
        assert is_format_only_review("needs_changes: 修复崩溃缺陷") is False

    def test_single_negated_pass_is_functional_failure(self):
        for text in (
            "needs_changes: prettier 格式；断言未通过",
            "needs_changes: prettier 格式；测试未通过。",
            "needs_changes: prettier 格式；功能不通过",
            "needs_changes: prettier 格式；测试用例未通过",
            "needs_changes: prettier 格式；功能没有通过",
            "needs_changes: prettier 格式；tests not passed.",
        ):
            assert is_format_only_review(text) is False, text

    def test_pass_conclusion_not_return(self):
        assert is_format_only_review("格式检查通过，功能全部通过") is False

    def test_payload_extracts_nested_context(self):
        payload = {"context": {"note": "needs_changes: prettier printWidth"}}
        assert "prettier" in review_text_from_payload(payload)
        assert format_only_review_return(payload, "coding") is True
        assert format_only_review_return(payload, "qa") is False


class TestTerminalGuardExemption:
    def test_format_only_review_return_bypasses_terminal_guard(self, monkeypatch):
        import src.api.a2a_terminal_guard as guard

        called = {"resolve": 0}

        def _resolve(*_a, **_k):
            called["resolve"] += 1
            return {"terminal": True, "reason": "needs_human_terminal"}

        monkeypatch.setattr(guard, "resolve_terminal_state", _resolve)
        payload = {"context": "needs_changes: prettier 格式 printWidth=140"}
        out = guard.guard_terminal_dispatch(
            "gitcode:o/r", 6466, "coding", payload)
        assert out == {}
        assert called["resolve"] == 0

    def test_functional_review_still_terminal(self, monkeypatch):
        import src.api.a2a_terminal_guard as guard

        monkeypatch.setattr(guard, "resolve_terminal_state", lambda *a, **k: {
            "terminal": True, "reason": "needs_human_terminal", "labels": []})
        monkeypatch.setattr(guard, "mark_issue_manual", lambda *a, **k: "awaiting_input")
        monkeypatch.setattr(guard, "_record_skip", lambda *a, **k: "detail")
        payload = {"context": "needs_changes: 保存接口功能失败，断言未通过"}
        out = guard.guard_terminal_dispatch(
            "gitcode:o/r", 6466, "coding", payload)
        assert out.get("reason") == "needs_human_terminal"


class TestFormatGateInQaConclusion:
    def test_format_only_downgraded_to_pass(self, monkeypatch):
        _ensure_qa_gate_importable(monkeypatch)
        from src.domains.runtime.qa_gate import _classify_qa_text

        text = ("结论：needs_changes。Required 1 项：prettier 格式，"
                "printWidth=140；功能与断言全过。")
        assert _classify_qa_text(text) == "pass"

    def test_functional_failure_still_fail(self, monkeypatch):
        _ensure_qa_gate_importable(monkeypatch)
        from src.domains.runtime.qa_gate import _classify_qa_text

        text = "结论：needs_changes。Required 2 项：prettier 格式；保存接口功能失败。"
        assert _classify_qa_text(text) == "fail"

    def test_negated_pass_not_downgraded(self, monkeypatch):
        _ensure_qa_gate_importable(monkeypatch)
        from src.domains.runtime.qa_gate import _classify_qa_text

        text = "结论：needs_changes。Required 1 项：prettier 格式；断言未通过。"
        assert _classify_qa_text(text) == "fail"


class TestChildActivityProbe:
    def test_tick_delta_means_active(self, monkeypatch):
        import src.domains.runtime.engine.child_activity as ca

        ca._CACHE.clear()
        seq = iter([(10, False), (12, False), (15, False)])

        def _snapshot(_tid):
            return next(seq)

        monkeypatch.setattr(ca, "_task_snapshot", _snapshot)
        monkeypatch.setattr(ca.time, "sleep", lambda _s: None)
        monkeypatch.setenv("CHILD_ACTIVITY_PROBE", "1")
        assert ca.child_activity_active("t_child") is True
        assert ca.child_activity_active("t_child") is True

    def test_idle_child_not_active(self, monkeypatch):
        import src.domains.runtime.engine.child_activity as ca

        ca._CACHE.clear()
        seq = iter([(10, False), (10, False)])
        monkeypatch.setattr(ca, "_task_snapshot", lambda _tid: next(seq))
        monkeypatch.setattr(ca.time, "sleep", lambda _s: None)
        monkeypatch.setenv("CHILD_ACTIVITY_PROBE", "1")
        assert ca.child_activity_active("t_idle") is False

    def test_no_process_means_not_active(self, monkeypatch):
        import src.domains.runtime.engine.child_activity as ca

        ca._CACHE.clear()
        monkeypatch.setattr(ca, "_task_snapshot", lambda _tid: (0, False))
        assert ca.child_activity_active("t_missing") is False