import json
import logging
import os
import sys

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="fake CLI 依赖 posix shebang 可执行脚本")

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from src.domains.runtime.engine.agent import _backend_for_engine
import src.kernel.config
import src.domains.runtime.agents.hermes_acp as ha
import src.domains.runtime.agents.hwcloud_acp as hwa
import src.domains.runtime.agents.executor as ex
from src.domains.runtime.engine import stream_runtime

_BWRAP_PREFIX = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-all", "--share-net", "--"]
_FAIL_SUBSTR = "bwrap wrap failed, running unsandboxed"
_WRAP_OK_SUBSTR = "sandboxed via bwrap"


def _bwrap_fail_records(records):
    return [r for r in records if _FAIL_SUBSTR in r.getMessage()]



FAKE_ACP_SCRIPT = r'''
import json, sys, threading

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in iter(sys.stdin.readline, ""):
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    method = msg.get("method", "")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_500"}})
    elif method == "session/prompt":
        threading.Thread(target=lambda: (
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"text": "done\n"}}}}),
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}}),
        ), daemon=True).start()
'''


def _run_acp_backend(mod, backend_cls, monkeypatch, tmp_path, popen_cmds):
    script = tmp_path / "fake_acp_cli.py"
    script.write_text(FAKE_ACP_SCRIPT)
    wrapper = tmp_path / "fake_acp_bin"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)

    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setattr(mod.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "fake_hermes_home"))
    monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
    for k in ("HERMES_INIT_TIMEOUT", "HERMES_INIT_RETRIES",
              "HERMES_STDERR_TAIL_BYTES", "HERMES_SILENT_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)

    real_popen = mod.subprocess.Popen

    def rec_popen(cmd, *a, **k):
        popen_cmds.append(list(cmd))
        return real_popen(cmd, *a, **k)

    monkeypatch.setattr(mod.subprocess, "Popen", rec_popen)

    backend = backend_cls()
    done = None
    for evt_type, data in backend.stream_execute(
        "prompt", str(tmp_path), session_id="",
        max_exec_seconds=120, agent_label="[t] ",
    ):
        if evt_type == "done":
            done = data
            break
    assert done is not None, "应产出 done 事件"
    return done


def _agent_cmds(popen_cmds):
    return [c for c in popen_cmds if c and (c[-1] in ("acp", "--acp"))]


def _assert_three_states(runner, extract_cmds, cmd_tail_check, monkeypatch, tmp_path, caplog):
    for _mod in (ha, hwa, ex):
        monkeypatch.setattr(_mod, "_bwrap_fail_notified", False, raising=False)

    def run(sandbox_on, break_import):
        popen_cmds = []
        caplog.clear()
        # Issue #5380: the real bwrap gate reads the single ConfigSync/env
        # criterion, not the kernel import-time constant.
        monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on" if sandbox_on else "off")
        if break_import:
            monkeypatch.delattr("src.domains.runtime.agents.sandbox.build_bwrap_cmd", raising=False)
        else:
            monkeypatch.setattr(
                "src.domains.runtime.agents.sandbox.build_bwrap_cmd",
                lambda cwd, backend_name="": list(_BWRAP_PREFIX), raising=False)
        runner(popen_cmds)
        return extract_cmds(popen_cmds), list(caplog.records)

    cmds, records = run(False, True)
    assert cmds, "应捕获 agent 子进程 argv"
    for c in cmds:
        assert c[0] != _BWRAP_PREFIX[0], f"关闭态不得包装: {c}"
        cmd_tail_check(c)
    assert not _bwrap_fail_records(records), \
        f"关闭态应 0 条 wrap failed 告警，实得 {[r.getMessage() for r in _bwrap_fail_records(records)]}"

    cmds, records = run(True, False)
    assert cmds and all(c[:len(_BWRAP_PREFIX)] == _BWRAP_PREFIX for c in cmds), \
        f"开启态命令应带 bwrap 前缀: {cmds}"
    assert not _bwrap_fail_records(records), "开启成功不应有 wrap failed 告警"
    assert any(_WRAP_OK_SUBSTR in r.getMessage() for r in records), \
        "开启成功应有 sandboxed via bwrap 提示"

    popen_cmds = []
    caplog.clear()
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    monkeypatch.delattr("src.domains.runtime.agents.sandbox.build_bwrap_cmd", raising=False)
    runner(popen_cmds)
    runner(popen_cmds)
    cmds = extract_cmds(popen_cmds)
    assert len(cmds) >= 2, "应执行两次以验证 log-once"
    for c in cmds:
        assert c[0] != _BWRAP_PREFIX[0], f"失败态应降级 unsandboxed: {c}"
        cmd_tail_check(c)
    warns = [r for r in _bwrap_fail_records(caplog.records) if r.levelno == logging.WARNING]
    assert len(warns) == 1, \
        f"失败告警应恰好 1 条（log-once），实得 {len(warns)}: {[r.getMessage() for r in warns]}"
    debugs = [r for r in _bwrap_fail_records(caplog.records) if r.levelno == logging.DEBUG]
    assert len(debugs) >= 1, "重复失败应降为 DEBUG，不得静默"



class TestHermesAcpBwrapNoise:

    def test_three_states(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="devops-bot")

        def runner(popen_cmds):
            _run_acp_backend(ha, ha.HermesACPBackend, monkeypatch, tmp_path, popen_cmds)

        def cmd_tail_check(c):
            assert c[-1] == "acp", f"hermes ACP 命令尾应为 acp: {c}"

        _assert_three_states(runner, _agent_cmds, cmd_tail_check, monkeypatch, tmp_path, caplog)



class TestHwcloudAcpBwrapNoise:

    def test_three_states(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="devops-bot")

        def runner(popen_cmds):
            _run_acp_backend(hwa, hwa.HwcloudACPBackend, monkeypatch, tmp_path, popen_cmds)

        def cmd_tail_check(c):
            assert c[-2:] == ["serve", "--acp"], f"hwcloud ACP 命令尾应为 serve --acp: {c}"

        _assert_three_states(runner, _agent_cmds, cmd_tail_check, monkeypatch, tmp_path, caplog)



def _run_executor_once(popen_cmds):
    from unittest.mock import patch

    fake_lines = [
        json.dumps({"type": "step_start", "sessionID": "s1", "part": {"step": 1}}),
        json.dumps({"type": "text", "part": {"text": "ok", "type": "text"}}),
        json.dumps({"type": "step_finish", "part": {"tokens": {"total": 1}}}),
    ]

    class FakeProc:
        returncode = 0

        def __init__(self, *a, **k):
            self._lines = list(fake_lines)
            self._i = 0
            self.stdout = self
            self.stderr = self

        def readline(self):
            if self._i < len(self._lines):
                line = self._lines[self._i]
                self._i += 1
                return line.encode() + b"\n"
            return b""

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    def fake_popen(cmd, *a, **k):
        popen_cmds.append(list(cmd))
        return FakeProc(cmd, *a, **k)

    with patch("src.domains.runtime.agents.executor.subprocess.Popen", side_effect=fake_popen), \
         patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
        events = list(stream_runtime("p", os.getcwd(), "", "issue", "opencode"))
    assert [d for et, d in events if et == "done"], "应产出 done 事件"


class TestExecutorBwrapNoise:

    def test_three_states(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="devops-bot")

        def runner(popen_cmds):
            _run_executor_once(popen_cmds)

        def cmd_tail_check(c):
            assert "run" in c, f"executor 命令应含 run: {c}"

        _assert_three_states(runner, lambda cmds: cmds, cmd_tail_check, monkeypatch, tmp_path, caplog)



class TestGateEnginePassthrough:
    @pytest.mark.parametrize("env_val,global_val,override_val,expected", [
        (None, "off", "on", True),
        (None, "on", "off", False),
        ("on", "on", "off", True),
        ("off", "off", "on", False),
    ])
    @pytest.mark.parametrize("runner_name", ["executor", "hermes", "hwcloud"])
    def test_gate_follows_env_and_engine_override_matrix(
            self, runner_name, env_val, global_val, override_val, expected,
            monkeypatch, tmp_path):
        from src.domains.runtime.agents.sandbox import config_sync as cs
        import src.domains.runtime.agents.sandbox as sbx

        if env_val is None:
            monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
        else:
            monkeypatch.setenv("GRAPE_AGENT_SANDBOX", env_val)
        stub = cs.ConfigSync()
        stub._snapshot = dict(stub._snapshot)
        stub._snapshot["agent_sandbox"] = global_val
        stub._snapshot["engine_overrides"] = {
            "opencode": override_val,
            "hermes": override_val,
            "hwcloud": override_val,
        }
        monkeypatch.setattr(cs, "get_config_sync", lambda: stub)
        gates, builds = [], []

        def spy_enabled(engine_type=""):
            gates.append(engine_type)
            return cs.sandbox_enabled_for(engine_type)

        def spy_build(cwd, backend_name="", *a, **k):
            builds.append(backend_name)
            return None

        monkeypatch.setattr(sbx, "sandbox_enabled", spy_enabled)
        monkeypatch.setattr(sbx, "build_bwrap_cmd", spy_build)
        for _mod in (ha, hwa, ex):
            monkeypatch.setattr(_mod, "_bwrap_fail_notified", False, raising=False)
        monkeypatch.setenv("GRAPE_ENGINE_NAME", "")
        cmds = []
        if runner_name == "executor":
            _run_executor_once(cmds)
            engine = "opencode"
        elif runner_name == "hermes":
            _run_acp_backend(ha, ha.HermesACPBackend, monkeypatch, tmp_path, cmds)
            engine = "hermes"
        else:
            _run_acp_backend(hwa, hwa.HwcloudACPBackend, monkeypatch, tmp_path, cmds)
            engine = "hwcloud"
        assert engine in gates, f"门禁应以引擎名 {engine} 查询判据: {gates}"
        assert (engine in builds) is expected, (
            f"门禁与 build_bwrap_cmd 判据不一致 gates={gates} builds={builds} "
            f"expected={expected}")


class TestSandboxPackage:

    def test_exports_and_package_layout(self):
        import src.domains.runtime.agents.sandbox as sbx
        from src.domains.runtime.agents.sandbox import build_bwrap_cmd, sandbox_enabled
        assert callable(build_bwrap_cmd)
        assert callable(sandbox_enabled)
        assert sbx.__file__.endswith(os.path.join("sandbox", "__init__.py")), \
            f"应为包布局 sandbox/__init__.py: {sbx.__file__}"
