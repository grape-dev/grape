"""Issue #4802：云沙箱引擎 error 帧空载荷被吞，失败原因被 no done event 覆盖。

覆盖：
- 空载荷 error 帧 → 非空可读 `_error`（含 `empty payload` / raw_type / 截断原始帧）
- `None` / 空容器按空载荷归因（不再被 `str(None)=="None"` 算成 engine_error）
- 非空载荷 error 帧 `("error", "boom")` 行为不变
- 结果判定「收到 error 帧即失败」不再仅凭 `_error` 真值，且生产侧/消费侧共用同一判据
- `agent._run_loop` 消费面：只置 `_error_frame`（`_error` 为空）的结果必须走 failed，
  不得回落到 no done event 兜底
- 空载荷帧按 engine/error_code 计数（worker_error_frame_empty_total），
  含 registry 锚点复用与注册失败降级两条分支
- 对外 failure_info 里的 raw frame / stderr 先脱敏再截尾（含截断边界），
  且 `_error_code` 随 fail 上报与补报重放透传
- agent 兜底消息补 result.keys()/sandbox_id，保留 no done event 关键词
"""
import asyncio
import inspect
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.engine import agent
from src.domains.runtime.engine import result_flags as rf


def test_empty_payload_error_frame_yields_readable_reason():
    result = cw._build_error_frame_result("")
    assert result["_error"], "empty error frame must not produce empty _error"
    assert "empty payload" in result["_error"]
    assert "raw_type=str" in result["_error"]
    assert result["_error_frame"] is True
    assert result["_error_frame_empty"] is True
    assert result["_error_code"] == "empty_payload"


def test_empty_payload_error_frame_truncates_raw_frame():
    result = cw._build_error_frame_result({})
    assert len(result["_raw_frame"]) <= 500
    # dict 无 message/error → 仍视为空载荷
    assert result["_error_frame_empty"] is True
    assert "empty payload" in result["_error"]
    # 非空 dict payload 不是空载荷
    non_empty = cw._build_error_frame_result({"message": "boom"})
    assert non_empty["_error_frame_empty"] is False
    assert "boom" in non_empty["_error"]


def test_none_and_blank_payloads_count_as_empty():
    # str(None) == "None" 不是可读失败原因，必须归因 empty_payload（复审 Optional）。
    for blank in (None, [], (), b"", set()):
        result = cw._build_error_frame_result(blank)
        assert result["_error_frame_empty"] is True, repr(blank)
        assert result["_error_code"] == "empty_payload", repr(blank)
        assert "empty payload" in result["_error"], repr(blank)
    # 非空非 dict 载荷行为不变（仍走原文路径）
    assert cw._build_error_frame_result(["boom"])["_error_frame_empty"] is False


def test_raw_frame_and_stderr_are_redacted_before_report():
    # 对外 failure_info 携带的原始帧 / stderr 不得泄露凭据（复审 Optional）。
    token_bearing = {"error": "auth failed token=tk_fixture_probe_value0001",
                     "stderr": "secret=fixture-value"}
    result = cw._build_error_frame_result(token_bearing)
    blob = result["_error"] + result["_raw_frame"]
    assert "tk_fixture_probe_value0001" not in blob
    assert "fixture-value" not in blob
    assert "***REDACTED***" in result["_error"]


def test_non_empty_error_frame_behavior_unchanged():
    result = cw._build_error_frame_result("boom")
    assert result["_error"] == "boom"
    assert result["_error_frame"] is True
    assert result["_error_frame_empty"] is False
    assert result["_error_code"] == "engine_error"


def test_empty_payload_appends_stderr_tail():
    stderr = "y" * 5000
    result = cw._build_error_frame_result(
        {"error_code": "oom", "stderr": stderr})
    assert "empty payload" in result["_error"]
    assert "| stderr: " in result["_error"]
    # stderr 尾部截断 ≤2000B
    assert len(result["_error"].split("| stderr: ", 1)[1]) <= 2000
    assert result["_error_code"] == "oom"


def test_result_is_error_by_error_frame_flag():
    # 即使 _error 为空，只要收到过 error 帧也判失败（不再仅凭真值）
    assert cw._result_is_error({"_error": "", "_error_frame": True}) is True
    assert cw._result_is_error({"_error": "boom"}) is True
    assert cw._result_is_error({"_error": ""}) is False
    assert cw._result_is_error({"exit_code": 0, "text": "ok"}) is False
    assert cw._result_is_error(None) is False
    assert cw._result_is_error("boom") is False


def test_normalize_error_code_allowlist():
    assert cw._normalize_error_code("empty_payload") == "empty_payload"
    assert cw._normalize_error_code("OOM") == "oom"
    assert cw._normalize_error_code("weird_unknown_code") == "other"
    assert cw._normalize_error_code("") == "other"


class _FakeCounter:
    def __init__(self):
        self.calls = []

    def labels(self, **kw):
        self.calls.append(kw)
        return self

    def inc(self):
        self.calls.append("inc")
        return self


def test_empty_frame_metric_counts_by_engine_and_error_code():
    fake = _FakeCounter()
    with mock.patch.object(cw, "_worker_error_frame_empty_total", fake):
        cw._inc_error_frame_empty("devbox", "empty_payload")
        cw._inc_error_frame_empty("", "weird")
    label_calls = [c for c in fake.calls if isinstance(c, dict)]
    assert label_calls[0] == {"engine": "devbox", "error_code": "empty_payload"}
    assert label_calls[1] == {"engine": "unknown", "error_code": "other"}
    assert fake.calls.count("inc") == 2


def test_agent_no_done_event_message_keeps_keyword_and_context():
    msg = agent._format_no_done_event_message(
        {"_error": "", "sandbox_id": "sb-123", "text": "x"})
    assert "no done event" in msg
    assert "sandbox_id=sb-123" in msg
    assert "result.keys()=" in msg
    # 非 dict 结果也保留关键词
    assert "no done event" in agent._format_no_done_event_message(None)

# ---------- PR #2744 复审 Required-1：判据同源（生产侧 / 消费侧共用一份） ----------

def test_result_is_error_single_source_across_worker_and_run_loop():
    # 消费面（agent）直接引用中立模块的同一对象；生产侧（cloud_worker）只做转发。
    assert agent._result_is_error is rf.result_is_error
    wrapper_src = inspect.getsource(cw._result_is_error)
    assert "return result_is_error(result)" in wrapper_src
    # 生产侧不得再自带一份 flags 判断（否则就是第二套判据分叉）
    assert not any(marker in wrapper_src for marker in
                   ('_result.get("_error")', "result.get('_error')"))
    # 消费面 _run_loop 必须走共享判据，且不得再只看 `_error` 真值
    loop_src = inspect.getsource(agent._run_loop)
    assert "_result_is_error(_result)" in loop_src
    assert '_result.get("_error")' not in loop_src


def test_result_failure_reason_synthesizes_for_flag_only_result():
    # 只置 `_error_frame` 的结果必须有非空可读原因，不能再次产出空文案。
    reason = rf.result_failure_reason(
        {"_error": "", "_error_frame": True, "_raw_frame": "raw-abc"})
    assert reason.startswith(rf.EMPTY_ERROR_FRAME_REASON)
    assert "raw-abc" in reason
    # `_error` 优先，行为不变
    assert rf.result_failure_reason({"_error": "boom", "_error_frame": True}) == "boom"
    # 既无 `_error` 也无标志位 → 空（不伪造原因）
    assert rf.result_failure_reason({"exit_code": 0}) == ""


# ---------- PR #2744 复审 Optional-1：截断边界处的脱敏顺序 ----------

def test_stderr_redaction_survives_tail_truncation_boundary():
    # 复现复审实跑：stderr="token=<18 位值>"+1990×"z"（总长 2016，
    # 若先截尾则截断点落在值内部、键名被截掉，值片段外泄）。
    value = "TVALUE1234abcdefgh"
    stderr = "token=" + value + "z" * 1990
    result = cw._build_error_frame_result({"error_code": "engine_error", "stderr": stderr})
    blob = result["_error"] + result["_raw_frame"]
    for start in range(0, len(value) - 5):
        assert value[start:start + 6] not in blob, value[start:start + 6]
    assert "***REDACTED***" in result["_error"]
    # 长度上限不变（尾部 hint ≤2000B）
    assert len(result["_error"].split("| stderr: ", 1)[1]) <= 2000


def test_agent_stderr_hint_is_redacted_and_capped():
    hint = agent._failure_stderr_hint({"stderr": "token=TVALUE1234abcdefgh" + "z" * 3000})
    assert "TVALUE1234" not in hint
    assert "***REDACTED***" in hint
    assert len(hint) <= 2000
    # 无 stderr / 非 dict 结果 → 空 hint（不追加无意义后缀）
    assert agent._failure_stderr_hint({}) == ""
    assert agent._failure_stderr_hint(None) == ""


# ---------- PR #2744 复审 Optional-3：计数锚点复用 / 降级分支 ----------

class _FakeRegistry:
    pass


def test_error_frame_counter_reuses_registry_anchor():
    # 重导入复用 registry 上的锚点，不再新建 Counter（避免 DuplicateTimeseries）。
    sentinel = _FakeCounter()
    registry = _FakeRegistry()
    setattr(registry, cw._WORKER_ERROR_FRAME_EMPTY_ANCHOR, sentinel)
    try:
        with mock.patch.object(cw, "_worker_error_frame_empty_total", None), \
             mock.patch("src.domains.insight.public.prometheus_registry",
                        return_value=registry):
            assert cw._get_error_frame_empty_counter() is sentinel
            assert cw._worker_error_frame_empty_total is sentinel
    finally:
        cw._worker_error_frame_empty_total = None


def test_error_frame_counter_degrades_without_blocking_dispatch():
    # 观测面不可用 → 计数降级 None，失败判定/上报不受影响。
    try:
        with mock.patch.object(cw, "_worker_error_frame_empty_total", None), \
             mock.patch("src.domains.insight.public.prometheus_registry",
                        side_effect=RuntimeError("registry down")):
            assert cw._get_error_frame_empty_counter() is None
            cw._inc_error_frame_empty("devbox", "empty_payload")  # 静默，不抛
    finally:
        cw._worker_error_frame_empty_total = None


# ---------- PR #2744 复审 Required-1：run_loop 消费面集成用例 ----------

class _FakeQueue:
    """补报队列替身：只记录条目，避免测试落盘到 ~/.grape。"""

    def __init__(self):
        self.entries = []

    def add(self, entry):
        self.entries.append(dict(entry))
        return True

    def remove(self, task_id):
        pass

    def pending(self):
        return []

    def prune_expired(self):
        return 0


def _run_loop_once(result):
    """用 _execute_fn 注入一次云端结果，驱动真实 _run_loop 的 complete/fail 判定面。"""
    client = mock.AsyncMock()
    client.get_tags.return_value = []
    client.claim_by_tag.return_value = None
    client.claim.return_value = {
        "task": {"id": "t4802", "issue_session_id": "s4802",
                 "agent_session_id": "a4802", "started_at": "rt-4802"},
        "scan_request": False,
    }
    client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
    client.task_start.return_value = {"status": "ok"}
    fake_q = _FakeQueue()
    execute_fn = mock.AsyncMock(return_value=result)

    async def _drive():
        loop_task = asyncio.ensure_future(agent._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
            _execute_fn=execute_fn))
        await asyncio.sleep(0.4)
        loop_task.cancel()
        try:
            await loop_task
        except (asyncio.CancelledError, Exception):
            pass

    with mock.patch.object(agent, "_report_queue", lambda: fake_q), \
         mock.patch.object(agent, "_start_worker_probe", mock.MagicMock()), \
         mock.patch.object(agent, "_report_replay_loop", mock.AsyncMock()), \
         mock.patch.object(agent, "_presence_heartbeat_loop", mock.AsyncMock()):
        asyncio.run(_drive())
    return client, fake_q, execute_fn


def test_run_loop_fails_on_error_frame_without_error_text():
    # 只置 `_error_frame`、`_error` 为空：必须走 failed 且带可读原因，
    # 绝不能回落到 no done event 兜底（#4802 原症状）。
    client, fake_q, execute_fn = _run_loop_once({
        "_error": "", "_error_frame": True, "_error_frame_empty": True,
        "_error_code": "empty_payload", "_raw_frame": "raw-abc", "sandbox_id": "sb-9",
    })
    execute_fn.assert_awaited()
    fail_calls = [c for c in client.fail.await_args_list
                  if "no done event" not in str(c.args[1])]
    assert fail_calls, "error frame result must be reported as failed"
    text = str(fail_calls[0].args[1])
    assert rf.EMPTY_ERROR_FRAME_REASON in text
    # Optional-3：枚举 error_code 随 fail 透传（对外 failure_info 可按枚举归因）
    assert fail_calls[0].kwargs.get("error_code") == "empty_payload"
    # 补报条目同样持久化 error_code（否则重放丢掉枚举归因）
    assert any(e.get("error_code") == "empty_payload" for e in fake_q.entries)


def test_run_loop_appends_redacted_stderr_tail():
    client, _fake_q, _execute_fn = _run_loop_once(
        {"_error": "boom", "stderr": "token=TVALUE1234abcdefgh", "sandbox_id": "sb-9"})
    texts = [str(c.args[1]) for c in client.fail.await_args_list]
    assert texts
    hit = [t for t in texts if "boom" in t]
    assert hit, texts
    assert "| stderr: " in hit[0]
    assert "TVALUE1234" not in hit[0]
    assert "***REDACTED***" in hit[0]
