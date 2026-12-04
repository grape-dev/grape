"""Issue #5934: 历史 a2a 事件重派 prompt 空快照的 payload 重建 / 兜底诊断回归。

覆盖：
- snapshot 空 + 事件 payload context 可重建 → prompt_source=event_payload，prompt 非空
- snapshot 空 + payload/summary 均空 + 同 event_seq 历史兜底 miss → prompt_source=none，
  fallback_missed_reason 显式记录（不静默）
- 历史兜底查询异常 → 来源 none 且 fallback_missed_reason 带异常类型
- dependency_check 空 prompt 诊断字段上浮到 DependencyError / blocked_reason
"""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

RK = "gitcode:grape-dev/grape"


def _evt(context="", summary="", title="", seq=107211):
    payload = {}
    if context:
        payload["context"] = context
    return {
        "seq": seq,
        "repo_key": RK,
        "issue_id": "#4303",
        "agent_type": "qa",
        "event_type": "a2a_event",
        "source": "a2a",
        "summary": summary,
        "title": title,
        "payload": payload,
    }


def _old(prompt=""):
    return {
        "id": "t_prior",
        "repo_key": RK,
        "issue_id": "#4303",
        "agent_type": "qa",
        "skill": "qa-cli",
        "prompt": prompt,
        "runtime_id": 0,
    }


def test_snapshot_empty_rebuild_from_event_payload_context():
    from src.domains.runtime.routes.events import _resolve_redispatch_prompt

    evt = _evt(context="请复核 #4303 的 qa 结论并推进重派")
    task, source, miss = _resolve_redispatch_prompt(
        evt, _old(), lambda _seq: None)

    assert source == "event_payload"
    assert miss == ""
    assert task["prompt"].strip()
    assert "请复核 #4303 的 qa 结论并推进重派" in task["prompt"]


def test_snapshot_empty_payload_empty_history_miss_is_diagnosed():
    from src.domains.runtime.routes.events import _resolve_redispatch_prompt

    task, source, miss = _resolve_redispatch_prompt(
        _evt(summary="", title=""), _old(), lambda _seq: None)

    assert source == "none"
    assert task["prompt"] == ""
    assert "event_context_and_summary_empty" in miss
    assert "history_snapshot_empty" in miss


def test_history_lookup_exception_is_recorded_not_swallowed(caplog):
    from src.domains.runtime.routes.events import _resolve_redispatch_prompt

    def _boom(_seq):
        raise RuntimeError("db down")

    with caplog.at_level("WARNING"):
        task, source, miss = _resolve_redispatch_prompt(
            _evt(summary="", title=""), _old(), _boom)

    assert source == "none"
    assert task["prompt"] == ""
    assert "history_query_error:RuntimeError" in miss
    assert any("historical prompt lookup failed" in r.message for r in caplog.records)


def test_non_empty_snapshot_keeps_source_snapshot():
    from src.domains.runtime.routes.events import _resolve_redispatch_prompt

    task, source, miss = _resolve_redispatch_prompt(
        _evt(), _old(prompt="已有 prompt"), lambda _seq: None)
    assert source == "snapshot"
    assert miss == ""
    assert task["prompt"] == "已有 prompt"


def test_dependency_check_reports_prompt_source_and_miss_reason():
    from src.domains.runtime.engine.dependency_check import (
        DependencyError,
        validate_task_dependencies,
    )

    diag = {
        "prompt_source": "none",
        "fallback_missed_reason": "event_context_and_summary_empty;history_snapshot_empty",
    }
    task = {
        "id": "t_5934",
        "agent_type": "qa",
        "repo_key": RK,
        "prompt": "",
        "skill": "qa-cli",
        "issue_session_id": "sess",
        "cwd": "",
        "env_extra": {"_GRAPE_PROMPT_DIAG": json.dumps(diag, ensure_ascii=False)},
    }
    with pytest.raises(DependencyError) as ei:
        validate_task_dependencies(task)
    text = str(ei.value)
    assert "prompt_source=none" in text
    assert "fallback_missed_reason=event_context_and_summary_empty;history_snapshot_empty" in text


def test_blocked_reason_lifts_prompt_diagnostics():
    from src.domains.runtime.engine.stall_observe import classify_blocking_error

    reason = classify_blocking_error(
        "dependency check failed: prompt is empty (task=t_5934, prompt_source=none, "
        "fallback_missed_reason=event_context_and_summary_empty;history_snapshot_empty)")
    assert reason is not None
    assert reason["error_code"] == "BLOCKED_CONFIG"
    assert reason["prompt_source"] == "none"
    assert reason["fallback_missed_reason"] == (
        "event_context_and_summary_empty;history_snapshot_empty")