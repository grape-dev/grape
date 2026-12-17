# -*- coding: utf-8 -*-
"""Issue #6720：完成证据判定器的边界用例。

端到端收尾（覆盖行为）在 test_issue_6720_completion_end_to_end.py 验证；
本文件只保留纯判定器上、端到端难以构造的边界：合成诊断不算一手错误帧、
未知 next_step 不构成完成证据、空自述维持 none、自指 next_step 不推进。
"""
from __future__ import annotations

import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.domains.runtime.engine import completion_evidence as ce  # noqa: E402


def test_synthetic_diagnostics_not_real_error():
    v = ce.evaluate_completion_evidence(
        result_text="产物已交付", handoff_status="ok",
        error_frames=[{"message": "agent_logs tail (last 50 lines/4KB):\n...",
                       "synthetic": True},
                      {"message": "opencode exited rc=1", "synthetic": True}])
    assert v["state"] == ce.COMPLETE


def test_unknown_next_step_not_complete():
    for nxt in ("retry", "continue", "pending", "foo", "wait"):
        v = ce.evaluate_completion_evidence(
            structured_output={"next_step": nxt}, agent_type="coding")
        assert v["state"] == ce.PENDING_VERIFY, nxt


def test_next_step_self_is_not_complete():
    v = ce.evaluate_completion_evidence(
        structured_output={"next_step": "coding"}, agent_type="coding")
    assert v["state"] == ce.PENDING_VERIFY


def test_empty_result_none():
    v = ce.evaluate_completion_evidence(result_text="", structured_output=None)
    assert v["state"] == ce.NONE
