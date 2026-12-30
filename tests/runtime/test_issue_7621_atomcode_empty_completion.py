"""Issue #7621：AtomCode 空文本完成重试与上游 ProviderError 结构化信息。

覆盖：
- 无副作用空 completion 按同会话重试一次，成功不判失败；
- 重试仍空（still_invalid）置 exit=1，error_frames 带 provider_empty_response，副作用按两轮合并；
- 重试失败（still_failed，含已产出文本/其他错误）保留真实错误帧与分类，不误标 provider_empty_response；
- 上游 URL/状态码/attempts 解析边界（尾部标点、IPv6、非 HTTP 数字）；
- 上游 ProviderError 证据进入 failure_info 并可 round-trip。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine.provider_check import extract_upstream_error_details
from src.domains.runtime.engine.atomcode import AtomCodeRuntime


class _FakePipe:
    def __init__(self, data=b""):
        self._data = data

    def readline(self, chunk=b""):
        if self._data:
            line, self._data = self._data.split(b"\n", 1)
            return line + b"\n"
        return b""

    def read(self, *a, **k):
        return self._data

    def close(self):
        pass


def _make_popen(calls):
    class FakePopen:
        engine_calls = 0
        engine_args = 0
        engine_argv = []

        def __init__(self, *args, **kwargs):
            cmd = args[0] if args else kwargs.get("args") or []
            is_engine = (isinstance(cmd, list) and cmd
                         and str(cmd[0]) == "/usr/bin/atomcode")
            if is_engine:
                idx = self.__class__.engine_calls
                self.__class__.engine_calls += 1
                self.__class__.engine_argv.append([str(x) for x in cmd])
                spec = calls[min(idx, len(calls) - 1)]
            else:
                idx = self.__class__.engine_calls
                spec = {"returncode": 0, "stdout": "", "stderr": ""}
            self.returncode = spec.get("returncode", 0)
            self._stdout_pipe = _FakePipe(spec.get("stdout", "").encode("utf-8"))
            self._stderr_pipe = _FakePipe(spec.get("stderr", "").encode("utf-8"))
            self.pid = 710000 + idx

        @property
        def stdout(self):
            return self._stdout_pipe

        @property
        def stderr(self):
            return self._stderr_pipe

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            pass

    FakePopen.engine_calls = 0
    FakePopen.engine_args = 0
    FakePopen.engine_argv = []
    return FakePopen


def _stream(calls):
    from unittest.mock import patch
    from src.domains.runtime.engine import stream_runtime

    FakePopen = _make_popen(calls)
    with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
         patch("src.domains.runtime.engine.os_adapter.find_cli",
               return_value="/usr/bin/atomcode"):
        events = list(stream_runtime("p", os.getcwd(), session_id="",
                                     backend_name="atomcode"))
    done = [d for et, d in events if et == "done"][0]
    return done, FakePopen


START = '{"type":"run.started","schema_version":1,"session_id":"s-7621"}\n'
EMPTY_DONE = '{"type":"turn.completed","exit_code":0}\n'
TEXT_DONE = ('{"type":"message.delta","text":"completed"}\n'
             '{"type":"turn.completed","exit_code":0}\n')
TOOL_THEN_EMPTY = ('{"type":"tool.started","name":"git","arguments":"{}"}\n'
                   + EMPTY_DONE)


def test_atomcode_empty_completion_retries_same_session_and_recovers():
    done, fake = _stream([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + TEXT_DONE, "stderr": ""},
    ])
    assert fake.engine_calls == 2
    assert "--resume" in fake.engine_argv[1]
    assert "s-7621" in fake.engine_argv[1]
    assert done["exit_code"] == 0, done
    assert done["text"].strip() == "completed"
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["retry_outcome"] == "recovered", records
    assert len(records) == 1, records
    assert any("recovered after AtomCode empty completion" in str(e)
               for e in done.get("errors") or [])


def test_atomcode_empty_completion_still_invalid_sets_structured_failure():
    done, fake = _stream([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
    ])
    assert fake.engine_calls == 2
    assert done["exit_code"] == 1, done
    frames = [f for f in (done.get("error_frames") or [])
              if isinstance(f, dict) and f.get("error_kind")]
    assert frames, done.get("error_frames")
    assert frames[-1]["error_kind"] == "provider_empty_response"
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["retry_outcome"] == "still_invalid", records
    assert len(records) == 1, records
    assert records[-1]["side_effects"] == "none"
    assert any("AtomCode completed without a text response" in str(e)
               for e in done.get("errors") or [])


def test_atomcode_still_failed_preserves_retry_error_evidence():
    retry_error = (
        '{"type":"error","message":"open failed: error sending request for url '
        '(https://opengw.clouddeveloper.club/v1/chat/completions): '
        'tcp connect error: deadline has elapsed (attempts 6/6)"}\n')
    done, fake = _stream([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + retry_error + EMPTY_DONE, "stderr": ""},
    ])
    assert fake.engine_calls == 2
    assert done["exit_code"] == 1, done
    frames = [f for f in (done.get("error_frames") or [])
              if isinstance(f, dict) and f.get("error_kind")]
    assert not any(f.get("error_kind") == "provider_empty_response" for f in frames), frames
    raw_frames = [f for f in (done.get("error_frames") or [])
                  if isinstance(f, dict) and f.get("upstream_gateway")]
    assert raw_frames, done.get("error_frames")
    assert raw_frames[-1]["upstream_gateway"] == "opengw.clouddeveloper.club"
    assert raw_frames[-1]["upstream_retry_attempts"] == 6
    assert not any("AtomCode completed without a text response" in str(e)
                   for e in done.get("errors") or [])
    assert any("opengw.clouddeveloper.club" in str(e)
               for e in done.get("errors") or [])
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["retry_outcome"] == "still_failed", records
    invalid_records = [d for d in records
                       if "invalid completion (exit=0, empty text)" in str(d.get("message") or "")]
    assert len(invalid_records) == 1, invalid_records
    assert records[-1]["side_effects"] == "none"
    assert records[-1]["upstream_gateway"] == "opengw.clouddeveloper.club"


def test_atomcode_still_failed_text_with_nonzero_exit_not_empty_classified():
    retry_failed = ('{"type":"message.delta","text":"completed"}\n'
                    '{"type":"turn.completed","exit_code":1,'
                    '"stop_reason":"MaxTokens"}\n')
    done, fake = _stream([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + retry_failed, "stderr": ""},
    ])
    assert fake.engine_calls == 2
    assert done["exit_code"] != 0, done
    assert done["text"].strip() == "completed"
    assert not any(f.get("error_kind") == "provider_empty_response"
                   for f in (done.get("error_frames") or [])
                   if isinstance(f, dict)), done.get("error_frames")
    assert not any("AtomCode completed without a text response" in str(e)
                   for e in done.get("errors") or [])
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["retry_outcome"] == "still_failed", records
    assert records[-1]["side_effects"] == "unknown"
    assert records[-1]["retry_text_count"] >= 1


def test_atomcode_empty_completion_retry_tool_side_effects_merged():
    done, fake = _stream([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + TOOL_THEN_EMPTY, "stderr": ""},
    ])
    assert fake.engine_calls == 2
    assert done["exit_code"] == 1, done
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["retry_outcome"] == "still_invalid", records
    assert records[-1]["side_effects"] == "unknown"
    assert records[-1]["tool_count"] == 1
    assert records[-1]["retry_tool_count"] == 1
    assert records[-1]["first_tool_count"] == 0


def test_atomcode_tool_side_effects_no_auto_retry():
    done, fake = _stream([
        {"returncode": 0, "stdout": START + TOOL_THEN_EMPTY, "stderr": ""},
    ])
    assert fake.engine_calls == 1
    assert done["exit_code"] == 1, done
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert records and records[-1]["side_effects"] == "unknown", records
    assert records[-1]["tool_count"] == 1
    assert records[-1]["retry_outcome"] == "no-retry"


def test_atomcode_retry_without_done_reports_initiated_retry():
    from unittest.mock import patch
    import src.domains.runtime.agents.executor as executor_mod
    from src.domains.runtime.engine import stream_runtime

    FakePopen = _make_popen([
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
        {"returncode": 0, "stdout": START + EMPTY_DONE, "stderr": ""},
    ])
    real_passthrough = executor_mod._run_once_passthrough

    def passthrough_without_done(run_once, session_id):
        gen = real_passthrough(run_once, session_id)
        while True:
            try:
                yield next(gen)
            except StopIteration:
                return None

    with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
         patch("src.domains.runtime.engine.os_adapter.find_cli",
               return_value="/usr/bin/atomcode"), \
         patch.object(executor_mod, "_run_once_passthrough",
                      passthrough_without_done):
        events = list(stream_runtime("p", os.getcwd(), session_id="",
                                     backend_name="atomcode"))
    done = [d for et, d in events if et == "done"][0]
    assert FakePopen.engine_calls == 2
    assert done["exit_code"] == 1, done
    records = [d for d in (done.get("diagnostics") or [])
               if isinstance(d, dict) and d.get("error_code") == "ENGINE_EXECUTION_ANOMALY"]
    assert len(records) == 1, records
    assert records[0]["retry_attempt"] == 1
    assert records[0]["retry_outcome"] == "error"
    assert records[0]["side_effects"] == "unknown"
    assert records[0]["text_count"] == 0


def test_upstream_error_details_extract_and_failure_info_roundtrip():
    text = ("open failed: error sending request for url "
            "(https://opengw.clouddeveloper.club:443/v1/chat/completions?key=SECRET): "
            "HTTP status 502 (attempts 6/6)")
    details = extract_upstream_error_details(text)
    assert details["upstream_gateway"] == "opengw.clouddeveloper.club", details
    assert details["upstream_http_status"] == 502, details
    assert details["upstream_retry_attempts"] == 6
    assert details["upstream_retry_max"] == 6
    assert "SECRET" not in json.dumps(details)

    parsed = AtomCodeRuntime().parse_output(json.dumps({
        "type": "turn.completed", "exit_code": 1,
        "stop_reason": "ProviderError", "snapshot_error": text,
    }))
    assert parsed["upstream_gateway"] == "opengw.clouddeveloper.club"

    from src.domains.runtime.agents.failure_info import (
        failure_info_for_exit, parse_failure_info)
    info = failure_info_for_exit(
        errors=[], result="", exit_code=1,
        error_frames=[{**parsed, "error_kind": "provider_empty_response"}])
    assert info["upstream_gateway"] == "opengw.clouddeveloper.club", info
    assert info["upstream_http_status"] == 502, info
    assert info["upstream_retry_attempts"] == 6
    assert info["upstream_retry_max"] == 6
    reparsed = parse_failure_info(json.dumps(info))
    assert reparsed["upstream_gateway"] == "opengw.clouddeveloper.club"
    assert reparsed["upstream_http_status"] == 502


def test_upstream_error_details_boundaries():
    trailing = ("open failed for url https://gateway.example.test:443/v1/chat, "
                "HTTP status 503, attempts 2/4.")
    details = extract_upstream_error_details(trailing)
    assert details["upstream_gateway"] == "gateway.example.test", details
    assert details["upstream_http_status"] == 503
    assert details["upstream_retry_attempts"] == 2 and details["upstream_retry_max"] == 4

    ipv6 = "request failed: https://[2001:db8::1]:8443/v1/completions HTTP/1.1 504"
    details = extract_upstream_error_details(ipv6)
    assert details["upstream_gateway"] == "2001:db8::1", details
    assert details["upstream_http_status"] == 504

    non_http = "process killed with code 137"
    assert "upstream_http_status" not in extract_upstream_error_details(non_http)
