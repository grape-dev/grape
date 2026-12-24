import json

import pytest

from src.domains.runtime.engine import model_failure as mf
from src.domains.runtime.engine import transient_retry as tr
from src.domains.runtime.engine import service


QUOTA = (
    '429: {"message":"您当日免费模型Token额度已用完，每日零点刷新额度，'
    '您也可点击 自定义模型 配置您自己的模型API-Key 继续使用","code":"42901"}'
)
TIMEOUT = "upstream model request timed out after 120s (HTTP 504 gateway timeout)"
NETWORK = "stream aborted: connection reset by peer (ECONNRESET)"


@pytest.mark.parametrize("text,expected,retryable,status", [
    (QUOTA, mf.CATEGORY_QUOTA, False, 429),
    (TIMEOUT, mf.CATEGORY_TIMEOUT, True, 504),
    (NETWORK, mf.CATEGORY_NETWORK, True, None),
    ("quota exhausted for today, please retry", mf.CATEGORY_QUOTA, False, None),
    ("HTTP 429: daily token quota exceeded", mf.CATEGORY_QUOTA, False, 429),
    ("weird unrelated failure", mf.CATEGORY_UNKNOWN, False, None),
])
def test_classify_three_categories(text, expected, retryable, status):
    r = mf.classify_model_failure(text, exit_code=1)
    assert r["category"] == expected
    assert r["retryable"] is retryable
    assert r["upstream_status"] == status


def test_quota_wins_over_retry_and_timeout_words():
    r = mf.classify_model_failure(QUOTA + " retry later; request timeout", exit_code=1)
    assert r["category"] == mf.CATEGORY_QUOTA
    assert r["retryable"] is False


def test_model_failure_messages_are_distinct_and_actionable():
    quota = mf.format_user_message({"category": mf.CATEGORY_QUOTA, "upstream_status": 429})
    timeout = mf.format_user_message(
        {"category": mf.CATEGORY_TIMEOUT, "upstream_status": 504},
        attempts=1, max_retries=1, elapsed_ms=1500, model="opencode")
    network = mf.format_user_message(
        {"category": mf.CATEGORY_NETWORK}, attempts=1, max_retries=1, model="opencode")
    unknown = mf.format_user_message({"category": mf.CATEGORY_UNKNOWN, "reason": "abc"})
    assert "额度已用尽" in quota and "自定义模型" in quota
    assert "超时" in timeout and "504" in timeout and "1.5s" in timeout
    assert "连接中断" in network and "网络" in network
    assert "abc" in unknown
    for text in (quota, timeout, network, unknown):
        assert "模型不响应" not in text


def test_log_failure_has_structured_searchable_fields():
    captured = []

    class _L:
        def warning(self, msg):
            captured.append(msg)

    mf.log_failure({"category": mf.CATEGORY_TIMEOUT, "upstream_status": 504,
                    "retryable": True, "reason": TIMEOUT},
                   session_id="sess-1", model="opencode", elapsed_ms=1234,
                   attempts=2, source="test", log=_L())
    line = captured[0]
    assert mf.LOG_TAG in line
    for field in ("session_id=sess-1", "model=opencode",
                  "category=upstream_timeout", "upstream_status=504",
                  "elapsed_ms=1234", "attempts=2"):
        assert field in line


def test_transient_retry_carries_category_without_breaking_error_class():
    timeout = tr.classify_stream_failure(1, TIMEOUT, has_output=False)
    assert timeout["error_class"] == tr.TRANSIENT
    assert timeout["transient"] is True
    assert timeout["category"] == mf.CATEGORY_TIMEOUT

    network = tr.classify_stream_failure(-1, NETWORK, has_output=False)
    assert network["error_class"] == tr.TRANSIENT
    assert network["category"] == mf.CATEGORY_NETWORK

    quota = tr.classify_stream_failure(1, QUOTA, has_output=False)
    assert quota["error_class"] == tr.QUOTA_EXHAUSTED
    assert quota["transient"] is False
    assert quota["category"] == mf.CATEGORY_QUOTA


def test_stream_failure_summary_distinguishes_timeout_and_network():
    timeout = tr.format_stream_failure_result(
        tr.TRANSIENT, 1, 1, reason=TIMEOUT, category=mf.CATEGORY_TIMEOUT,
        upstream_status=504, elapsed_ms=2000, model="opencode")
    network = tr.format_stream_failure_result(
        tr.TRANSIENT, 1, 1, reason=NETWORK, category=mf.CATEGORY_NETWORK,
        model="opencode")
    assert "上游模型响应超时" in timeout and "504" in timeout and "2.0s" in timeout
    assert "连接中断" in network
    assert "已自动重试 1/1" in timeout
    assert "已自动重试 1/1" in network
    assert timeout != network


@pytest.mark.parametrize("errors,expected_hint,expected_action_word", [
    ('["429: daily token quota exhausted (42901)"]', "额度已用尽", "自定义模型"),
    ('["upstream model timed out (HTTP 504)"]', "超时", "重试"),
    ('["stream aborted: connection reset by peer"]', "连接中断", "网络"),
])
def test_friendly_failure_hint_three_categories(errors, expected_hint, expected_action_word):
    hint, action = service.friendly_failure_hint({
        "errors": errors, "result_text": "", "stderr": "", "exit_code": 1,
        "agent_session_id": "sess-9", "engine_name_snapshot": "opencode",
    })
    assert expected_hint in hint
    assert expected_action_word in action
    assert "模型不响应" not in hint


def test_friendly_failure_hint_preserves_unknown_and_engine_categories():
    hint, _ = service.friendly_failure_hint({
        "errors": '["weird custom failure abc"]', "result_text": "",
        "stderr": "", "exit_code": 2,
    })
    assert "abc" in hint

    hint2, action2 = service.friendly_failure_hint({
        "errors": '["engine exit_code=1, errors: SQLiteError: no such column: replacement_seq"]',
        "result_text": "", "stderr": "", "exit_code": 1,
    })
    assert "引擎执行异常" in hint2 and action2


def test_chat_task_manager_propagates_error_category():
    from src.api.chat_task_manager import ChatTaskManager

    tid = "chat_6009_test"
    task = ChatTaskManager.register_idle(tid, "conv-1", "u1", "tester")
    try:
        ChatTaskManager.publish(tid, "error", {
            "text": "上游模型响应超时", "error_code": mf.CATEGORY_TIMEOUT,
            "category": mf.CATEGORY_TIMEOUT, "upstream_status": 504,
            "elapsed_ms": 1000, "retryable": True,
        })
        buffered = [json.loads(x) for x in task.events]
        assert any(e.get("type") == "error"
                   and e.get("category") == mf.CATEGORY_TIMEOUT
                   and e.get("upstream_status") == 504
                   for e in buffered), buffered
        assert ChatTaskManager.get_status(tid)["error_code"] == mf.CATEGORY_TIMEOUT
    finally:
        with ChatTaskManager._lock:
            ChatTaskManager._tasks.pop(tid, None)

def test_model_retry_backoff_env_helpers_default_and_overrides(monkeypatch):
    from src.domains.runtime.agents import executor as ex
    assert ex._model_retry_backoff_base() == 2
    assert ex._model_retry_backoff_max() == 8.0
    monkeypatch.setenv("GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE", "3")
    monkeypatch.setenv("GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX", "20")
    assert ex._model_retry_backoff_base() == 3
    assert ex._model_retry_backoff_max() == 20.0
    monkeypatch.setenv("GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE", "junk")
    monkeypatch.setenv("GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX", "-1")
    assert ex._model_retry_backoff_base() == 2
    assert ex._model_retry_backoff_max() == 8.0


def test_model_retry_backoff_delay_formula_matches_env():
    from src.domains.runtime.agents.executor import (
        _model_retry_backoff_base, _model_retry_backoff_max)
    for ra in range(1, 6):
        assert min(_model_retry_backoff_base() ** (ra - 1),
                   _model_retry_backoff_max()) == min(2 ** (ra - 1), 8)
