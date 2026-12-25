"""Issue #6791：静默续期额度任务级化 + 工具/推理双阈值判死 + 判死终态快照。

覆盖验收点：
1. 任务级 ``AGENT_SILENT_EXTEND_CAP`` 与 ``AGENT_SILENT_WINDOW`` 同源
   （任务 env > 进程 env > 档位派生），且由 ``apply_policy_env`` 注入 worker；
2. executor 读取任务级 env，进程级兜底，缺省按 max_exec_seconds/档位默认；
3. ``silence_verdict`` 双阈值：工具/推理任一仍在推进则不判死；
4. 超时判死 result 含可解析的 ``progress_snapshot``，不再只剩半截 collected_text。
"""
import io
import os
import sys
import threading

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import timeout_policy as tp


class TestExtendCapResolution:
    def test_task_env_wins_and_is_tagged(self):
        p = tp.resolve_policy(task={"skill": "coding",
                                    "env": {"AGENT_SILENT_EXTEND_CAP": "42"}},
                              env={})
        assert p["extend_cap"] == 42.0
        assert p["extend_cap_source"] == "task-env"

    def test_task_env_overrides_process_env(self):
        p = tp.resolve_policy(task={"skill": "coding"},
                              env={"AGENT_SILENT_EXTEND_CAP": "77"})
        assert p["extend_cap"] == 77.0
        assert p["extend_cap_source"] == "env"

    def test_legacy_limit_name_accepted(self):
        p = tp.resolve_policy(task={"env": {"AGENT_SILENT_LIMIT": "33"}}, env={})
        assert p["extend_cap"] == 33.0
        assert p["extend_cap_source"] == "task-env"

    @pytest.mark.parametrize("skill,expected", [("coding", 2400.0), ("unknown", 600.0)])
    def test_tier_derived_when_unconfigured(self, skill, expected):
        p = tp.resolve_policy(task={"skill": skill}, env={})
        assert p["extend_cap"] == expected
        assert p["extend_cap_source"] == f"tier:{p['tier']}"

    def test_apply_policy_env_injects_extend_cap(self):
        env = {}
        pol = tp.apply_policy_env(env, task={"skill": "coding"})
        assert pol is not None
        assert env["AGENT_SILENT_EXTEND_CAP"] == str(int(round(pol["extend_cap"])))

    def test_apply_policy_env_keeps_explicit_task_value(self):
        env = {"AGENT_SILENT_EXTEND_CAP": "15"}
        tp.apply_policy_env(env, task={"skill": "coding"})
        assert env["AGENT_SILENT_EXTEND_CAP"] == "15"


class TestProgressInflightThreshold:
    def test_always_exceeds_process_alive_kill_point(self):
        # 进程存活续期的实际判死点约 2×window；阈值必须显著更大，判据才可达。
        for window, cap in ((600.0, 600.0), (600.0, 50.0), (600.0, 4800.0)):
            thr = tp.progress_inflight_threshold(window, cap)
            assert thr > 2.0 * window

    def test_scales_with_extend_cap(self):
        base = tp.progress_inflight_threshold(600.0, 600.0)
        larger = tp.progress_inflight_threshold(600.0, 5000.0)
        assert larger > base

    def test_missing_cap_uses_three_windows(self):
        assert tp.progress_inflight_threshold(600.0, None) == 1800.0


class TestDualThresholdVerdict:
    THR = 1800.0  # 3×window：executor 可达阈值

    def test_inflight_tool_keeps_alive_past_cap(self):
        v = tp.silence_verdict(
            silent_elapsed=900, silent_window=600, process_alive=True,
            extension_exhausted=True,
            last_tool_call_age=900, last_reasoning_age=1400,
            progress_threshold=self.THR)
        assert v["terminate"] is False
        assert v["progress_active"] is True

    def test_inflight_reasoning_keeps_alive_past_cap(self):
        v = tp.silence_verdict(
            silent_elapsed=900, silent_window=600, process_alive=True,
            extension_exhausted=True,
            last_tool_call_age=1400, last_reasoning_age=900,
            progress_threshold=self.THR)
        assert v["terminate"] is False
        assert v["progress_active"] is True

    def test_both_progress_ages_beyond_threshold_terminates(self):
        v = tp.silence_verdict(
            silent_elapsed=1900, silent_window=600, process_alive=True,
            extension_exhausted=True,
            last_tool_call_age=1900, last_reasoning_age=1900,
            progress_threshold=self.THR)
        assert v["terminate"] is True
        assert v["reason"] == "silence_extend_cap_exhausted"
        assert v["progress_active"] is False

    def test_missing_progress_events_fall_back_to_old_verdict(self):
        v = tp.silence_verdict(
            silent_elapsed=700, silent_window=600, process_alive=False,
            last_heartbeat_age=None)
        assert v["terminate"] is True
        assert v["progress_active"] is False


class _OneLineThenSilentStdout:
    def __init__(self, release, line):
        self._release = release
        self._line = line
        self._sent = False

    def readline(self):
        if not self._sent:
            self._sent = True
            return self._line
        self._release.wait(5)
        return b""

    def settimeout(self, *_a, **_kw):
        pass

    def read(self):
        return b""

    def close(self):
        pass


class _AliveProc:
    def __init__(self, line=b"", stderr=b"engine noise\n"):
        self._release = threading.Event()
        self.stdout = _OneLineThenSilentStdout(self._release, line)
        self.stderr = io.BytesIO(stderr)
        self.stdin = None
        self.returncode = None
        self.pid = 99999998

    def poll(self):
        return None

    def wait(self, timeout=None):
        raise __import__("subprocess").TimeoutExpired(cmd="opencode", timeout=timeout)

    def terminate(self):
        pass

    def kill(self):
        pass


def _terminate_now(proc, label="", grace_seconds=10.0):
    proc.returncode = -9
    proc._release.set()
    return None


class TestExecutorExtendCapAndSnapshot:
    def test_task_env_extend_cap_overrides_process_env(self, monkeypatch):
        """任务级 cap=5 生效：首个超窗时续期额度未耗尽（旧实现读 os.environ=0 会立即判死）。"""
        import subprocess
        import src.domains.runtime.agents.executor as ex

        seen = {}
        _real_verdict = tp.silence_verdict

        def _spy(**kw):
            seen.setdefault("extension_exhausted", kw.get("extension_exhausted"))
            return _real_verdict(**kw)

        line = b'{"type":"text","part":{"type":"text","text":"working"}}\n'
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveProc(line))
        monkeypatch.setattr(ex, "_terminate_proc", _terminate_now)
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0")
        monkeypatch.setattr(tp, "silence_verdict", _spy)
        clock = [1000.0]
        monkeypatch.setattr(ex.time, "time", lambda: clock[0])
        monkeypatch.setattr(ex.time, "sleep", lambda sec: clock.__setitem__(
            0, clock[0] + float(sec)))

        events = list(ex.stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            env_extra={"AGENT_SILENT_WINDOW": "20",
                       "AGENT_SILENT_EXTEND_CAP": "5"},
            max_exec_seconds=20))
        assert seen.get("extension_exhausted") is False, "任务级 cap=5 应覆盖进程级 cap=0"
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] == -9

    def test_silent_kill_result_carries_progress_snapshot(self, monkeypatch):
        import subprocess
        import src.domains.runtime.agents.executor as ex

        line = b'{"type":"text","part":{"type":"text","text":"I will read the issue"}}\n'
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveProc(line))
        monkeypatch.setattr(ex, "_terminate_proc", _terminate_now)
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0")

        events = list(ex.stream_agent(
            "prompt", "/workspace/nonrepo", session_id="", backend_name="opencode",
            env_extra={"AGENT_SILENT_WINDOW": "0.5"}, max_exec_seconds=1))
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] == -9
        done = dones[0]
        assert done.get("progress_snapshot") is not None
        assert "[progress_snapshot]" in done["text"], done["text"]
        assert "I will read the issue" in done["text"]

    def test_live_tool_progress_extends_past_extend_cap(self, monkeypatch):
        """工具在途：cap 耗尽后仍判活跃，直到超过 progress 阈值才判死。

        旧实现 progress_threshold 取 silent_window，进入判死分支时 tool age 恒
        ≥ elapsed_silent > 阈值，progress_active 恒 False（判据不可达）。本用例走
        executor 真实循环，断言 cap 耗尽后仍出现 progress_active=True。
        """
        import subprocess
        import src.domains.runtime.agents.executor as ex

        tool_line = (b'{"type":"tool_use","part":{"tool":"bash",'
                     b'"state":{"input":{}}}}\n')
        verdicts = []
        _real_verdict = tp.silence_verdict

        def _spy(**kw):
            v = _real_verdict(**kw)
            verdicts.append(v)
            return v

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveProc(tool_line))
        monkeypatch.setattr(ex, "_terminate_proc", _terminate_now)
        monkeypatch.delenv("AGENT_SILENT_EXTEND_CAP", raising=False)
        monkeypatch.delenv("AGENT_SILENT_LIMIT", raising=False)
        monkeypatch.setattr(tp, "silence_verdict", _spy)

        events = list(ex.stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            env_extra={"AGENT_SILENT_WINDOW": "0.5",
                       "AGENT_SILENT_EXTEND_CAP": "0.1"},
            max_exec_seconds=600))
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] == -9, "在途工具最终仍按上限判死"
        exhausted = [v for v in verdicts if v["extension_exhausted"]]
        assert exhausted, "应在续期额度耗尽后复核判死"
        assert any(v["progress_active"] for v in exhausted), (
            "工具在途时 cap 耗尽后仍应判为活跃（双阈值可达）")