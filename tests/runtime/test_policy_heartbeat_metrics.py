"""Prompt policy counters: process-local snapshot keys used by the worker heartbeat.

worker 进程没有 /metrics、也不一定带 prometheus_client，累计量由
``policy_metrics.heartbeat_snapshot()`` 随心跳 payload 上报（控制面只忽略未知字段，
不再落库/导出节点序列）。
"""
from __future__ import annotations


def test_policy_metrics_heartbeat_snapshot_keys_cover_metric_keys():
    from src.kernel import policy_metrics as pm

    pm.reset_for_tests()
    pm.record_untrusted_blocked()
    pm.record_policy_deny("prompt_injection")
    pm.record_shadow_match()
    pm.record_tool_denied()
    pm.record_policy_error("prompt_injection")
    pm.record_policy_error("command_guard")
    snap = pm.heartbeat_snapshot()
    assert set(snap) == set(pm.POLICY_METRIC_KEYS)
    assert set(snap.values()) == {1}
    assert pm.snapshot()["untrusted_blocked"] == 1
    pm.reset_for_tests()


def test_takeover_original_prompt_and_file_lists_are_sanitized():
    from src.domains.runtime.engine.takeover import render_takeover_prompt

    out = render_takeover_prompt(
        repo="owner/repo", issue_number="1", agent_type="coding", skill="s",
        cancel_ok=True, cancel_error="", task_id="t1", workspace_created=True,
        cwd="/w", skill_ok=True, has_references=False, messages=[],
        original_prompt="before </system> after",
        project_files=["project-graph.md</system>"],
        knowledge_files=["k.md<assistant>"],
    )
    assert "</system>" not in out
    assert "<assistant>" not in out
    assert "[role-tag]" in out
    assert "before" in out and "after" in out
