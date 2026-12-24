"""Issue #6133：QA 会话因沙箱驱逐（SIGHUP）/ exit_code=-1 中断时，
verdict 归一化为可重试的 ``infra_error``，不得落 ``verdict=fail``、
不得触发 coding 整改式重派。

覆盖：
- classify_qa_conclusion：infra 信号（SIGHUP / cause=sandbox_evict / exit_code<0）
  命中且无 review finding → infra_error；有 finding / 普通失败 → 维持原语义；
- 结构化原因码与 duration 提取；
- A2A coding 派发门禁：最新 QA 为 infra_error 时阻断整改重派并留痕；
- watchdog 终态预检：最新 QA 段 infra_error 跳过 coding 重派、建议重试 qa；
- gate_or_annotate 节点失败分支：infra_error 不落「QA 未通过」标注。
"""
import json

from src.domains.runtime.qa_gate import (
    QA_VERDICT_INFRA_ERROR,
    classify_qa_conclusion,
    detect_qa_infra_termination,
)
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "6133"
HEAD = "6133abc0aa11bb22cc33dd44ee55ff6677889900"
HEAD_SHORT = HEAD[:7]


class TestClassifyInfraSignal:
    def test_sighup_sandbox_evict_is_infra_error(self):
        verdict = classify_qa_conclusion(
            "failed", "SIGHUP(cause=sandbox_evict) exit_code=-1 duration=152.1s")
        assert verdict == QA_VERDICT_INFRA_ERROR

    def test_negative_exit_code_is_infra_error(self):
        verdict = classify_qa_conclusion(
            "failed", "failed (exit_code=-1)", exit_code=-1)
        assert verdict == QA_VERDICT_INFRA_ERROR

    def test_failure_info_cause_is_infra_error(self):
        verdict = classify_qa_conclusion(
            "failed", "任务失败", failure_info={"cause": "sandbox_evict"})
        assert verdict == QA_VERDICT_INFRA_ERROR

    def test_real_review_finding_wins_over_signal(self):
        # 已有真实审查结论时优先按审查结论处理（不误吞整改需求）。
        verdict = classify_qa_conclusion(
            "failed", "审查不通过：2 条 Required 未修复，cause=sandbox_evict")
        assert verdict == "fail"

    def test_structured_conclusion_wins_over_signal(self):
        verdict = classify_qa_conclusion(
            "failed", "SIGHUP(cause=sandbox_evict)",
            structured={"conclusion": "有 1 条 Critical 未处理"})
        assert verdict == "fail"

    def test_positive_exit_plain_failure_is_still_fail(self):
        verdict = classify_qa_conclusion(
            "failed", "执行失败 (exit_code=1)", exit_code=1)
        assert verdict == "fail"

    def test_cancelled_unchanged(self):
        assert classify_qa_conclusion("cancelled", "") == "fail"

    def test_completed_pass_unchanged(self):
        assert classify_qa_conclusion("completed", "结论：通过") == "pass"

    def test_workspace_error_not_infra(self):
        verdict = classify_qa_conclusion(
            "failed", "workspace_unavailable", exit_code=-1,
            failure_info={"error_type": "WorkspaceSetupError", "phase": "workspace"})
        assert verdict == "fail"

    def test_reason_code_and_duration(self):
        info = detect_qa_infra_termination(
            "failed", "SIGHUP(cause=sandbox_evict) duration≈152.1s")
        assert info["infra"] is True
        assert info["cause"] == "sandbox_evict"
        assert info["reason_code"] == "infra.sandbox_evict"
        assert info["duration"] == 152.1


class TestCodingDispatchGateInfra(A2AGuardTestBase):
    def _body(self, context="Issue #6133 门禁测试"):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": PR,
                "context": context,
            },
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/issue-6133", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, status="failed", failure_info=None,
                 exit_code=None):
        import json as _json
        from src.domains.runtime.event_store import append_event
        payload = {"issue_number": "5", "pr_number": PR,
                   "context": result, "_review_head_sha": head}

        def _on_insert(c, seq):
            if failure_info is not None:
                c.execute("UPDATE events SET failure_info=? WHERE seq=?",
                          (_json.dumps(failure_info, ensure_ascii=False), seq))
            if exit_code is not None:
                c.execute("UPDATE events SET exit_code=? WHERE seq=?", (exit_code, seq))

        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload=payload, status=status, result=result,
            on_insert=_on_insert)

    def test_infra_error_blocks_coding_remediation(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        seq = self._seed_qa(
            "QA 会话被基础设施中断",
            failure_info={"cause": "sandbox_evict", "exit_code": -1,
                          "duration": 152.1},
            exit_code=-1)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_infra_error_retry", data
        assert data["reason"] == f"qa_verdict_infra_error_retry:{seq}", data
        assert data["seq"] == 0
        assert self._events_for("coding") == []
        skips = self._skips_for()
        assert any(r[0] == f"qa_verdict_infra_error_retry:{seq}" for r in skips), skips
        assert data.get("verdict") == "infra_error"
        assert data.get("retryable") is True
        assert data.get("next_step") == "retry_qa"
        assert (data.get("detail") or {}).get("reason_code") == "infra.sandbox_evict"
        assert (data.get("detail") or {}).get("retry_agent") == "qa"
        # 顶层 reason_code/message 不得被 _A2A_SKIP_RESERVED_KEYS 过滤降级。
        assert data.get("reason_code") == "infra.sandbox_evict", data
        assert "infrastructure" in (data.get("message") or ""), data

    def test_real_fail_still_dispatches_coding(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("有 1 条 Critical 未处理，需整改", status="completed")

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        assert len(self._events_for("coding")) == 1


class TestWatchdogInfraRetry:
    def test_infra_segment_marks_qa_infra_error(self):
        from src.api import watchdog_redispatch_guard as guard

        segments = [(10, "coding", "completed", "", None, ""),
                    (11, "qa", "failed",
                     "SIGHUP(cause=sandbox_evict) exit_code=-1", None, "")]
        state = guard.evaluate_pipeline_terminal(segments=segments)
        assert state["terminal"] is False
        assert state.get("qa_infra_error") is True
        assert "seq=11" in state["criteria_source"]

    def test_guard_skips_coding_and_retries_qa(self, monkeypatch):
        from src.api import watchdog_redispatch_guard as guard

        monkeypatch.setattr(
            guard, "resolve_pipeline_terminal_state",
            lambda *a, **k: {"terminal": False, "qa_infra_error": True,
                             "criteria_source": "pipeline.segment.seq=11"})
        recorded = []
        monkeypatch.setattr(
            guard, "record_redispatch_skip",
            lambda repo, num, agent, reason, detail="": recorded.append(reason))
        payload = {"redispatch_mode": "watchdog", "context": "x"}
        out = guard.guard_watchdog_redispatch(
            "gitcode:owner/repo", "5", "coding", payload)
        assert out["reason"] == guard.QA_INFRA_ERROR_RETRY_REASON
        assert out["retry_agent"] == "qa"
        assert recorded == [guard.QA_INFRA_ERROR_RETRY_REASON]


class TestGateAnnotateInfra:
    def test_node_failure_infra_not_annotated(self, monkeypatch):
        import src.domains.runtime.qa_gate as qg

        monkeypatch.setattr(
            qg, "qa_gate_check",
            lambda repo, num: {"blocked": False, "qa_present": True,
                               "event_seq": 11, "status": "failed",
                               "conclusion": QA_VERDICT_INFRA_ERROR,
                               "reason": "", "reason_code": "infra.sandbox_evict"})
        called = []
        monkeypatch.setattr(qg, "annotate_qa_failure",
                            lambda *a, **k: called.append(1))
        info = qg.gate_or_annotate(
            "gitcode:owner/repo", "5",
            node_failure={"status": "failed", "reason": "qa 节点失败"})
        assert info["conclusion"] == QA_VERDICT_INFRA_ERROR
        assert called == []

# 服务端停机兜底文案（src/domains/runtime/agents/executor.py 的
# _SHUTDOWN_EVENT_REASON）：中文停机语料必须与 infra 信号同口径剥离，
# 否则“未完成”会命中未闭环规则被误判为 review finding。
SHUTDOWN_TEXT = "任务被系统重启/停机中断，可能未完成，请重派"


class TestDaemonShutdownText:
    def test_plain_shutdown_reason_is_infra_error(self):
        assert classify_qa_conclusion(
            "failed", SHUTDOWN_TEXT, exit_code=-1) == QA_VERDICT_INFRA_ERROR

    def test_shutdown_reason_with_signal_prefix_is_infra_error(self):
        text = f"SIGHUP(cause=sandbox_evict) exit_code=-1 | {SHUTDOWN_TEXT}"
        assert classify_qa_conclusion(
            "failed", text, exit_code=-1) == QA_VERDICT_INFRA_ERROR

    def test_shutdown_reason_with_failure_info_is_infra_error(self):
        info = {"error_type": "ServiceShutdown", "phase": "terminated",
                "message": SHUTDOWN_TEXT, "exit_code": -1}
        assert classify_qa_conclusion(
            "failed", SHUTDOWN_TEXT, failure_info=info) == QA_VERDICT_INFRA_ERROR

    def test_short_english_finding_is_not_swallowed(self):
        # QA 复审 item：只剥离终止语料，"2 tests failed" 仍应判真实 finding。
        assert classify_qa_conclusion(
            "failed", "2 tests failed", exit_code=-1,
            failure_info={"cause": "sandbox_evict"}) == "fail"

    def test_short_chinese_finding_is_not_swallowed(self):
        assert classify_qa_conclusion(
            "failed", "测试失败，需返工", exit_code=-1) == "fail"


class TestQaGateExtendedColumns:
    def _patch_gate(self, monkeypatch):
        import src.domains.runtime.qa_gate as qg
        monkeypatch.setattr(qg, "_issue_tags", lambda num: ("#5", "5"))
        monkeypatch.setattr(qg, "_issue_scene_key", lambda *a, **k: "default")
        monkeypatch.setattr(qg, "pipeline_has_qa_node", lambda *a, **k: True)

    def _patch_row(self, monkeypatch, row):
        import src.domains.runtime.public as runtime_public
        monkeypatch.setattr(
            runtime_public, "qa_gate_latest_event_any",
            lambda *a, **k: row)

    def test_latest_event_reads_extended_columns(self, monkeypatch):
        import src.domains.runtime.qa_gate as qg
        self._patch_gate(monkeypatch)
        row = (11, "failed", SHUTDOWN_TEXT, "", None, -1, 12.5,
               json.dumps({"cause": "sandbox_evict"}))
        self._patch_row(monkeypatch, row)

        evt = qg.latest_qa_event("gitcode:owner/repo", 5)
        assert evt["exit_code"] == -1
        assert evt["duration"] == 12.5
        assert evt["failure_info"] == {"cause": "sandbox_evict"}

    def test_qa_gate_check_uses_structured_evidence(self, monkeypatch):
        import src.domains.runtime.qa_gate as qg
        self._patch_gate(monkeypatch)
        row = (11, "failed", SHUTDOWN_TEXT, "", None, -1, 12.5,
               json.dumps({"cause": "sandbox_evict"}))
        self._patch_row(monkeypatch, row)

        info = qg.qa_gate_check("gitcode:owner/repo", 5)
        assert info["blocked"] is False
        assert info["conclusion"] == QA_VERDICT_INFRA_ERROR
        assert info["reason_code"] == "infra.sandbox_evict"
        assert info["duration"] == 12.5


class TestWatchdogStructuredEvidence:
    def test_segment_exit_code_without_text_is_infra(self):
        from src.api import watchdog_redispatch_guard as guard

        segments = [(11, "qa", "failed", "failed", None, "", -1, "", None)]
        state = guard.evaluate_pipeline_terminal(segments=segments)
        assert state["terminal"] is False
        assert state.get("qa_infra_error") is True

    def test_qa_infra_precedes_issue_terminal_status(self):
        from src.api import watchdog_redispatch_guard as guard

        segments = [(11, "qa", "failed", "", None, "", -1,
                     '{"cause": "sandbox_evict"}', 9.0)]
        state = guard.evaluate_pipeline_terminal(status="failed", segments=segments)
        assert state["terminal"] is False
        assert state.get("qa_infra_error") is True
        assert "seq=11" in state["criteria_source"]

    def test_real_finding_in_segment_stays_fail(self):
        from src.api import watchdog_redispatch_guard as guard

        segments = [(11, "qa", "failed", "2 tests failed", None, "", -1,
                     '{"cause": "sandbox_evict"}', 9.0)]
        state = guard.evaluate_pipeline_terminal(segments=segments)
        assert state["terminal"] is False
        assert not state.get("qa_infra_error")


class TestSegmentFallbackShapes:
    """回退形态的列序必须与消费端下标一致（Issue #6133 QA 复审）。"""

    def _patch_query(self, monkeypatch, rows_by_len):
        from src.domains.runtime import public as runtime_public
        seen = []

        def _fake(select, where="", params=(), order_by="", limit=0, offset=0):
            n = len([c for c in select.split(",") if c.strip()])
            seen.append(n)
            if n in rows_by_len:
                return rows_by_len[n]
            raise RuntimeError(f"column missing: select arity {n}")

        monkeypatch.setattr(runtime_public, "query_events_any", _fake)
        return seen

    def test_eight_col_fallback_preserves_duration(self, monkeypatch):
        from src.api import watchdog_redispatch_guard as guard

        row = (11, "qa", "failed", "failed", None,
               "2026-12-07 10:00:00", -1, 9.0)
        seen = self._patch_query(monkeypatch, {8: [row]})
        rows = guard._query_segment_rows(
            "gitcode:owner/repo", 5, "default", default_scene=True)
        assert seen[:2] == [9, 8]
        assert rows == [(11, "qa", "failed", "failed", None,
                         "2026-12-07 10:00:00", -1, None, 9.0)]
        state = guard.evaluate_pipeline_terminal(segments=rows)
        assert state.get("qa_infra_error") is True

    def test_seven_col_fallback_preserves_negative_exit_code(self, monkeypatch):
        from src.api import watchdog_redispatch_guard as guard

        row = (11, "qa", "failed", "failed", "2026-12-07 10:00:00", -1, 9.0)
        seen = self._patch_query(monkeypatch, {7: [row]})
        rows = guard._query_segment_rows(
            "gitcode:owner/repo", 5, "default", default_scene=True)
        assert seen[:3] == [9, 8, 7]
        assert rows == [(11, "qa", "failed", "failed", None,
                         "2026-12-07 10:00:00", -1, None, 9.0)]
        state = guard.evaluate_pipeline_terminal(segments=rows)
        assert state.get("qa_infra_error") is True

    def test_five_col_fallback_text_only(self, monkeypatch):
        from src.api import watchdog_redispatch_guard as guard

        row = (11, "qa", "completed", "结论：通过", "2026-12-07 10:00:00")
        seen = self._patch_query(monkeypatch, {5: [row]})
        rows = guard._query_segment_rows(
            "gitcode:owner/repo", 5, "default", default_scene=True)
        assert seen[:4] == [9, 8, 7, 5]
        assert rows == [(11, "qa", "completed", "结论：通过", None,
                         "2026-12-07 10:00:00", None, None, None)]
        state = guard.evaluate_pipeline_terminal(segments=rows)
        assert state.get("qa_passed") is True


class TestQaGateLatestEventMidFallback:
    def test_mid_fallback_keeps_exit_code_and_duration(self, monkeypatch):
        from src.domains.runtime import public as runtime_public

        def _fake_read(name, params):
            if name.endswith("_full"):
                raise RuntimeError("Unknown column 'failure_info'")
            if name.endswith("_mid"):
                return (11, "failed", SHUTDOWN_TEXT, "", None, -1, 12.5)
            raise AssertionError(f"unexpected query {name}")

        monkeypatch.setattr(runtime_public, "read_one_any", _fake_read)
        row = runtime_public.qa_gate_latest_event_any(
            "gitcode:owner/repo", ("#5", "5"), "default", default_scene=True)
        assert len(row) == 7
        assert row[5] == -1
        assert row[6] == 12.5


class TestQaGateSevenColConsumer:
    def test_latest_event_seven_col_row_keeps_exit_code(self, monkeypatch):
        import src.domains.runtime.qa_gate as qg

        monkeypatch.setattr(qg, "_issue_tags", lambda num: ("#5", "5"))
        monkeypatch.setattr(qg, "_issue_scene_key", lambda *a, **k: "default")
        monkeypatch.setattr(qg, "pipeline_has_qa_node", lambda *a, **k: True)
        from src.domains.runtime import public as runtime_public
        row = (11, "failed", SHUTDOWN_TEXT, "", None, -1, 12.5)
        monkeypatch.setattr(
            runtime_public, "qa_gate_latest_event_any", lambda *a, **k: row)

        evt = qg.latest_qa_event("gitcode:owner/repo", 5)
        assert evt["exit_code"] == -1
        assert evt["duration"] == 12.5
        assert evt["failure_info"] == {}
