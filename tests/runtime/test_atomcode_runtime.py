import json
import os
import sys
import subprocess
from pathlib import Path

import pytest

from src.domains.runtime.engine.atomcode import AtomCodeRuntime


@pytest.fixture
def runtime():
    return AtomCodeRuntime()


def test_prompt_file_lifetime_and_concurrency(runtime, tmp_path):
    prompt = '中文\n"quoted" $HOME `literal`\n' * 1000
    with runtime.prepare_prompt(prompt, str(tmp_path)) as first:
        with runtime.prepare_prompt("second", str(tmp_path)) as second:
            assert first != second
            assert Path(first).parent != tmp_path
            assert Path(first).read_text() == prompt
            assert Path(second).read_text() == "second"
            args = runtime.build_args(first, "session-123")
            assert args[:2] == ["--prompt-file", first]
            assert args[-2:] == ["--resume", "session-123"]
            assert prompt not in args
        assert not Path(second).exists()
    assert not Path(first).exists()
    with pytest.raises(RuntimeError):
        with runtime.prepare_prompt("failed", str(tmp_path)) as failed:
            raise RuntimeError("startup failed")
    assert not Path(failed).exists()


@pytest.mark.parametrize("line", ["bad json", "[]", "null", "42", ""])
def test_noise(runtime, line):
    assert runtime.parse_output(line) is None


@pytest.mark.parametrize("cached", [0, 60, 100, 150])
def test_usage_dashboard_total_counts_cache_once(runtime, cached):
    from src.domains.insight.observability.llm_usage import normalize_tokens
    from src.domains.insight.observability.tokens import tokens_of
    from src.domains.runtime.engine.usage_collect import UsageCollector
    parsed = runtime.parse_output(json.dumps({
        "type": "usage", "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": cached,
    }))
    collector = UsageCollector("atomcode")
    collector.feed("usage", parsed["usage"])
    usage = collector.finish()[0]
    assert usage["input"] == 100 - min(100, cached)
    assert usage["cache_read"] == min(100, cached)
    assert tokens_of(normalize_tokens(usage))["total"] == parsed["tokens"] == 120


def test_protocol(runtime):
    def parse(kind, **fields):
        return runtime.parse_output(json.dumps({"type": kind, **fields}))
    assert parse("run.started", schema_version=1, session_id="s1")["sessionID"] == "s1"
    assert parse("run.started", schema_version=1)["sessionID"] == ""
    assert parse("run.started", schema_version=99)["type"] == "error"
    assert parse("message.delta", text="片段")["text"] == "片段"
    assert parse("reasoning.delta", text="思考")["type"] == "reasoning"
    assert parse("tool.started", name="read", arguments='{"path":"a"}')["input"] == {"path": "a"}
    assert parse("tool.started", arguments="incomplete")["input"] == {"raw": "incomplete"}
    assert parse("tool.completed", content="denied", is_error=True)["text"] == "Error: denied"
    usage = parse("usage", prompt_tokens=10, completion_tokens=3, cached_tokens=4)
    assert usage["tokens"] == 13
    assert usage["usage"] == {"input": 6, "output": 3, "cache_read": 4}
    assert parse("turn.completed", exit_code=0, total_tokens=13)["type"] == "other"
    assert parse("turn.completed", exit_code=1, stop_reason="error")["type"] == "error"
    assert parse("turn.completed", exit_code=1, stop_reason="error")["terminal"] is True
    assert parse("turn.completed", exit_code=0, snapshot_error="disk full")["type"] == "error"
    assert parse("run.failed", message="failed")["terminal"]


@pytest.mark.parametrize("stop_reason", ["ToolLoopDetected", "NoProgress"])
def test_recoverable_stop_reason_is_not_terminal(runtime, stop_reason):
    """Issue #6236：可恢复 stop_reason 不再产出 terminal error，带可重试标记。"""
    parsed = runtime.parse_output(json.dumps({
        "type": "turn.completed", "exit_code": 1, "stop_reason": stop_reason,
    }))
    assert parsed["type"] == "error"
    assert parsed["terminal"] is False
    assert parsed["recoverable"] is True
    assert parsed["stop_reason"] == stop_reason


def test_real_error_stop_reason_stays_terminal(runtime):
    parsed = runtime.parse_output(json.dumps({
        "type": "turn.completed", "exit_code": 1, "stop_reason": "error",
    }))
    assert parsed["terminal"] is True
    assert parsed["recoverable"] is False


@pytest.fixture
def fake_cli(runtime, tmp_path, monkeypatch):
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import os_adapter
    script = tmp_path / "fake_atomcode.py"
    script.write_text('''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
prompt = Path(args[args.index('--prompt-file') + 1]).read_text(encoding='utf-8')
assert prompt == '中文\\nlong prompt\\n'
mode = os.environ.get('ATOMCODE_TEST_MODE', 'ok')
sid = args[args.index('--resume') + 1] if '--resume' in args else 'native-session'
def emit(kind, **fields):
    print(json.dumps({'type': kind, **fields}), flush=True)
emit('run.started', schema_version=1, session_id=sid)
if mode in ('empty', 'empty_with_tool'):
    if mode == 'empty_with_tool': emit('tool.started', name='read', arguments='{}')
    emit('turn.completed', exit_code=0, stop_reason='end_turn')
    sys.exit(0)
if mode == 'hang':
    import time
    time.sleep(30)
if mode == 'provider_empty':
    emit('tool.started', name='read', arguments='{}')
    emit('tool.started', name='read', arguments='{}')
    emit('turn.completed', exit_code=1, stop_reason='ProviderError',
         snapshot_error='the provider returned no content and no tool calls '
                        '(attempts 6/6, reserved wait ~65-69s/300000ms)')
    sys.exit(1)
if mode == 'resume_error':
    emit('run.failed', message='session not found')
    sys.exit(1)
if mode == 'tmpdir':
    emit('message.delta', text=os.environ.get('TASK_TMPDIR', ''))
    emit('message.delta', text='|' + os.environ.get('SESSION_DIR', ''))
    emit('turn.completed', exit_code=0, stop_reason='end_turn')
    sys.exit(0)
if mode == 'no_usage':
    # 进程被提前终止：没有每轮 usage 事件，只有 turn.completed 的整轮汇总
    emit('message.delta', text='你')
    emit('message.delta', text='好\\n世界')
    emit('turn.completed', exit_code=0, stop_reason='end_turn',
         prompt_tokens=100, completion_tokens=20, cached_tokens=40)
    sys.exit(0)
emit('message.delta', text='你')
emit('message.delta', text='好\\n世界')
emit('usage', prompt_tokens=10, completion_tokens=3, cached_tokens=4)
if mode in ('ToolLoopDetected', 'NoProgress'):
    emit('turn.completed', exit_code=1, stop_reason=mode)
    sys.exit(1)
if mode != 'truncated':
    emit('turn.completed', exit_code=1 if mode == 'failed' else 0, stop_reason=mode)
''', encoding="utf-8")
    build_args = runtime.build_args
    paths = []
    def invocation(prompt, session_id=""):
        paths.append(Path(prompt))
        return [str(script)] + build_args(prompt, session_id)
    monkeypatch.setattr(runtime, "build_args", invocation)
    monkeypatch.setattr(executor, "_atomcode_test_paths", paths, raising=False)
    monkeypatch.setitem(executor._BACKENDS, "atomcode", runtime)
    monkeypatch.setattr(os_adapter, "find_cli", lambda name: sys.executable)
    monkeypatch.setattr(executor, "_assemble_env", lambda *a, **k: None)
    import src.kernel.config
    monkeypatch.setattr(src.kernel.config, "GRAPE_AGENT_SANDBOX", False)
    return executor


@pytest.mark.parametrize("mode", ["ok", "failed", "truncated", "resume_error"])
def test_executor(fake_cli, tmp_path, mode):
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), session_id="resume-this",
        backend_name="atomcode", env_extra={"ATOMCODE_TEST_MODE": mode},
    ))
    done = [data for kind, data in events if kind == "done"]
    assert len(done) == 1
    assert done[0]["oc_session_id"] == "resume-this"
    assert done[0]["exit_code"] == (0 if mode == "ok" else 1)
    assert len([kind for kind, _ in events if kind == "step_start"]) == 1
    if mode != "resume_error":
        assert done[0]["text"] == "你好\n世界"
        assert [data for kind, data in events if kind == "usage"] == [
            {"input": 6, "output": 3, "cache_read": 4}]
    assert fake_cli._atomcode_test_paths
    assert all(not path.exists() for path in fake_cli._atomcode_test_paths)


@pytest.mark.parametrize("stop_reason", ["ToolLoopDetected", "NoProgress"])
def test_executor_recoverable_stop_reason_no_missing_terminal(fake_cli, tmp_path, stop_reason):
    """Issue #6236：可恢复 stop_reason 是合法终态事件，不得再被判为缺失终止事件。"""
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), session_id="resume-this",
        backend_name="atomcode", env_extra={"ATOMCODE_TEST_MODE": stop_reason},
    ))
    done = next(data for kind, data in events if kind == "done")
    assert done["exit_code"] == 1
    assert any(stop_reason in str(e) for e in done["errors"])
    assert not any("ended without a terminal event" in str(e) for e in done["errors"])


def test_spawn_failure_cleans_prompt(fake_cli, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("cannot spawn")
    monkeypatch.setattr(fake_cli.subprocess, "Popen", fail)
    with pytest.raises(OSError):
        list(fake_cli.stream_agent("prompt", str(tmp_path), backend_name="atomcode"))
    assert all(not path.exists() for path in fake_cli._atomcode_test_paths)


@pytest.mark.parametrize("session_id", ["", "original-session"])
@pytest.mark.parametrize("mode", ["empty", "empty_with_tool"])
def test_empty_completion_fails_without_new_session(fake_cli, tmp_path, session_id, mode):
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), session_id=session_id,
        backend_name="atomcode", env_extra={"ATOMCODE_TEST_MODE": mode},
    ))
    done = [data for kind, data in events if kind == "done"]
    assert len(done) == 1 and done[0]["exit_code"] == 1
    assert done[0]["oc_session_id"] == (session_id or "native-session")
    assert "session preserved" in done[0]["errors"][-1]
    # Issue #7621: an empty completion (exit=0, no text, no tool side effects)
    # is auto-retried once with the session preserved; a tool-side-effect empty
    # turn is not retried.
    assert len(fake_cli._atomcode_test_paths) == (2 if mode == "empty" else 1)
    assert all(not path.exists() for path in fake_cli._atomcode_test_paths)


def test_provider_empty_turn_preserves_tool_progress(fake_cli, tmp_path):
    from src.domains.runtime.engine.provider_check import is_empty_provider_response

    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), session_id="resume-this",
        backend_name="atomcode", env_extra={"ATOMCODE_TEST_MODE": "provider_empty"},
    ))
    done = next(data for kind, data in events if kind == "done")
    assert done["exit_code"] != 0
    assert done["tool_count"] == 2
    assert done["progress_snapshot"]["tool_count"] == 2
    assert is_empty_provider_response(" ".join(done.get("errors") or []))
    frames = [f for f in done.get("error_frames") or [] if isinstance(f, dict)]
    assert frames and frames[-1].get("error_kind") == "provider_empty_response"
    assert frames[-1].get("retriable") is True


def test_cancel_terminates_owned_cli_and_cleans_prompt(fake_cli, tmp_path):
    from src.domains.runtime.engine.agent import _kill_stale_engine
    stream = fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), backend_name="atomcode",
        env_extra={"ATOMCODE_TEST_MODE": "hang"},
    )
    try:
        assert next(stream)[0] == "step_start"
        procs = fake_cli.active_task_processes("atomcode", str(tmp_path))
        assert len(procs) == 1
        _kill_stale_engine({"cwd": str(tmp_path)}, "atomcode")
        assert procs[0].poll() is not None
        done = next(data for kind, data in stream if kind == "done")
        assert done["exit_code"] != 0
    finally:
        stream.close()
    assert not fake_cli.active_task_processes("atomcode", str(tmp_path))
    assert all(not path.exists() for path in fake_cli._atomcode_test_paths)


@pytest.mark.parametrize("returncode", [0, 1])
def test_windows_cancel_uses_owned_pid_and_checks_taskkill(monkeypatch, tmp_path, returncode):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import os_adapter
    from src.domains.runtime.engine.agent import _kill_stale_engine
    monkeypatch.setattr(executor, "_active_procs", set())
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=returncode)
    monkeypatch.setattr(subprocess, "run", run)
    target = Mock(pid=123, returncode=None)
    target.poll.side_effect = lambda: target.returncode
    target.wait.side_effect = lambda **kwargs: setattr(target, "returncode", -1)
    others = [Mock(pid=124), Mock(pid=125)]
    for other in others:
        other.poll.return_value = None
    executor._track_proc(target, "atomcode", str(tmp_path))
    executor._track_proc(others[0], "atomcode", str(tmp_path / "other"))
    executor._track_proc(others[1], "opencode", str(tmp_path))
    assert os_adapter.find_process_by_cwd("atomcode", str(tmp_path)) == [123]
    if returncode:
        with pytest.raises(RuntimeError, match="failed to terminate process tree"):
            _kill_stale_engine({"cwd": str(tmp_path)}, "atomcode")
        assert target in executor._active_procs
    else:
        _kill_stale_engine({"cwd": str(tmp_path)}, "atomcode")
        target.wait.assert_called_once()
        assert target not in executor._active_procs
    assert commands == [["taskkill", "/T", "/F", "/PID", "123"]]
    assert all(other in executor._active_procs for other in others)


def test_timeout_cleans_prompt(fake_cli, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0.05")
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), backend_name="atomcode", max_exec_seconds=0.05,
        env_extra={"ATOMCODE_TEST_MODE": "hang", "AGENT_SILENT_WINDOW": "0.05"},
    ))
    done = next(data for kind, data in events if kind == "done")
    assert done["exit_code"] != 0
    assert done["errors"]
    assert all(not path.exists() for path in fake_cli._atomcode_test_paths)


def test_sandbox_mounts_only_prompt_readonly(fake_cli, tmp_path, monkeypatch):
    import src.kernel.config
    from src.domains.runtime.agents import sandbox
    monkeypatch.setattr(src.kernel.config, "GRAPE_AGENT_SANDBOX", True)
    monkeypatch.setattr(sandbox, "build_bwrap_cmd", lambda *a, **k: ["fake-bwrap", "--"])
    popen = fake_cli.subprocess.Popen
    seen = []
    def spawn(command, **kwargs):
        assert command[:2] == ["fake-bwrap", "--ro-bind"]
        assert command[2] == command[3]
        assert Path(command[2]).read_text() == "中文\nlong prompt\n"
        assert command[4] == "--"
        seen.append(command[2])
        return popen(command[5:], **kwargs)
    monkeypatch.setattr(fake_cli.subprocess, "Popen", spawn)
    events = list(fake_cli.stream_agent("中文\nlong prompt\n", str(tmp_path), backend_name="atomcode"))
    assert next(data for kind, data in events if kind == "done")["exit_code"] == 0
    assert len(seen) == 1 and not Path(seen[0]).exists()


def test_registration_skills_and_usage(monkeypatch, tmp_path):
    from src.domains.runtime.agents.executor import discover_backends, get_backend
    from src.domains.runtime.engine.agent import _backend_for_engine
    from src.domains.runtime.engine.descriptor import get_registry
    from src.domains.runtime.engine.os_adapter import engine_skill_dirs
    from src.domains.runtime.engine.engine_select import engine_role_tags
    from src.domains.runtime.engine.usage_collect import UsageCollector
    from src.domains.runtime.engine import os_adapter
    monkeypatch.setattr(os_adapter, "find_cli", lambda name: "/bin/atomcode" if name == "atomcode" else "")
    discovered = next(e for e in discover_backends() if e["name"] == "atomcode")
    assert discovered["installed"]
    assert discovered["pip_package"] == "@atomgit.com/atomcode"
    assert isinstance(get_backend("atomcode"), AtomCodeRuntime)
    assert _backend_for_engine("atomcode-worker-1") == "atomcode"
    probe_cmds = get_registry().probe_commands()
    from src.domains.runtime.engine.descriptor import get_registry as _rg
    _ap = _rg().get("atomcode").get("probe", {})
    assert _ap["args_hook"] == "atomcode_help_flags"
    assert "--ephemeral" in _ap["optional_flags"] and "--no-tools" in _ap["optional_flags"]
    from src.domains.runtime.engine.probe_dispatch import _append_optional_flags_by_help
    _cmd = _append_optional_flags_by_help(["atomcode", "-p", "Reply OK"], _ap["optional_flags"])
    assert _cmd == ["atomcode", "-p", "Reply OK", "--ephemeral", "--no-tools"]
    assert engine_role_tags("atomcode") is None
    assert engine_role_tags("atomcode", '["coding"]') == ["coding"]
    monkeypatch.setenv("ATOMCODE_HOME", str(tmp_path))
    assert engine_skill_dirs("atomcode") == [str(tmp_path / "skills")]
    collector = UsageCollector("atomcode")
    collector.feed("usage", {"input": 6, "output": 3, "cache_read": 4})
    assert collector.finish()[0]["output"] == 3




def test_server_side_registration_is_complete():
    from src.domains.mgmt.routes.settings import _device_engine_types, _engine_type_of
    from src.domains.runtime.engine.descriptor import get_registry
    from src.domains.insight.observability.engine_probe import _probe_engine

    assert _engine_type_of({"name": "atomcode-worker-1"}) == "atomcode"
    assert _engine_type_of({"name": "atomcode"}) == "atomcode"
    assert _device_engine_types({"runtimes": [{"name": "atomcode-w1"}]}) == ["atomcode"]

    probe_cmds = get_registry().probe_commands()
    assert "atomcode" in probe_cmds
    probe = probe_cmds["atomcode"]
    _ap = get_registry().get("atomcode").get("probe", {})
    assert probe == ["atomcode", "-p", "Reply OK"]
    assert _ap["args_hook"] == "atomcode_help_flags"
    assert {"--ephemeral", "--no-tools"} <= set(_ap["optional_flags"])
    assert _probe_engine("atomcode", "")["status"] != "skip"


def test_kill_stale_engine_safe_swallows_failure(monkeypatch):
    from src.domains.runtime.engine import agent as ra

    def boom(task, backend="opencode"):
        raise RuntimeError("failed to terminate process tree pid=1")

    monkeypatch.setattr(ra, "_kill_stale_engine", boom)
    ra._kill_stale_engine_safe({"cwd": "/tmp/x"}, "atomcode")


def test_safe_terminate_swallows_failure(monkeypatch):
    from src.domains.runtime.agents import executor

    monkeypatch.setattr(executor, "_terminate_proc",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("taskkill failed")))
    assert executor._safe_terminate(object(), "label") is False

    monkeypatch.setattr(executor, "_terminate_proc", lambda *a, **k: None)
    assert executor._safe_terminate(object(), "label") is True


def test_credential_revoked_path_uses_safe_kill_wrapper():
    import ast
    from pathlib import Path

    src = Path(__file__).parents[2] / "src" / "domains" / "runtime" / "engine" / "agent.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))

    def called_names(node):
        out = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                fn = sub.func
                if isinstance(fn, ast.Name):
                    out.add(fn.id)
                elif isinstance(fn, ast.Attribute):
                    out.add(fn.attr)
        return out

    handlers = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            t = node.type
            name = t.id if isinstance(t, ast.Name) else getattr(t, "attr", "")
            if name == "CredentialRevokedError":
                handlers.append(node)
    assert handlers, "未找到 CredentialRevokedError 处理块"
    for h in handlers:
        names = called_names(h)
        if "_kill_stale_engine" in names:
            assert "_kill_stale_engine_safe" in names, \
                "凭据吊销路径未使用 _kill_stale_engine_safe，杀进程异常会顶掉原异常"

    aborts = [n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_abort_task_terminal"]
    assert aborts, "未找到 _abort_task_terminal"
    abort_names = called_names(aborts[0])
    assert "_kill_stale_engine" not in abort_names, \
        "_abort_task_terminal 不应裸调 _kill_stale_engine，异常会跳过 res.dispose/_cleanup_task_workdir"
    assert "_kill_stale_engine_safe" in abort_names, \
        "_abort_task_terminal 必须使用 _kill_stale_engine_safe，杀进程异常不能顶掉 _error 契约"


def test_acp_backends_use_safe_terminate():
    import ast
    from pathlib import Path

    root = Path(__file__).parents[2] / "src" / "domains" / "runtime" / "agents"
    acp_files = sorted(root.glob("*_acp.py"))
    assert acp_files, "no *_acp.py files found under src/domains/runtime/agents"
    for path in acp_files:
        name = path.name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                fname = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
                if fname == "_terminate_proc":
                    calls.append(node.lineno)
        assert not calls, f"{name} 仍在裸调 _terminate_proc（行号 {calls}），应改用 _safe_terminate"


def test_shared_backend_inference_covers_atomcode():
    from src.domains.runtime.engine.agent import _backend_for_engine

    assert _backend_for_engine("atomcode-worker-1") == "atomcode"
    assert _backend_for_engine("atomcode") == "atomcode"
    assert _backend_for_engine("hermes-w1") == "hermes"
    assert _backend_for_engine("codearts-w1") == "codearts"
    assert _backend_for_engine("unknown-w1") == "opencode"


def test_usage_fallback_uses_turn_totals_when_usage_event_missing():
    from src.domains.runtime.engine.atomcode import AtomCodeRuntime
    from src.domains.runtime.engine.usage_collect import UsageCollector

    rt = AtomCodeRuntime()
    parsed = rt.parse_output(json.dumps({
        "type": "turn.completed", "exit_code": 0, "stop_reason": "end_turn",
        "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 40,
    }))
    assert parsed["usage_total"] == {"input": 60, "output": 20, "cache_read": 40}

    collector = UsageCollector("atomcode")
    collector.feed("usage", parsed["usage_total"])
    usage = collector.finish()[0]
    assert usage["input"] == 60 and usage["output"] == 20 and usage["cache_read"] == 40


def test_executor_emits_usage_fallback_only_without_usage_events(fake_cli, tmp_path):
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), backend_name="atomcode",
        env_extra={"ATOMCODE_TEST_MODE": "ok"},
    ))
    usages = [data for kind, data in events if kind == "usage"]
    assert usages == [{"input": 6, "output": 3, "cache_read": 4}]


def test_executor_emits_usage_fallback_when_usage_event_absent(fake_cli, tmp_path):
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(tmp_path), backend_name="atomcode",
        env_extra={"ATOMCODE_TEST_MODE": "no_usage"},
    ))
    usages = [data for kind, data in events if kind == "usage"]
    assert len(usages) == 1
    assert usages[0] == {"input": 60, "output": 20, "cache_read": 40}


def test_abort_task_terminal_survives_kill_failure(monkeypatch):
    from src.domains.runtime.engine import agent as ra

    seen = {"kill": 0, "dispose": 0, "cleanup": 0}

    class _Res:
        def dispose(self):
            seen["dispose"] += 1

    def _boom(task, backend="opencode"):
        seen["kill"] += 1
        raise RuntimeError("failed to terminate process tree pid=1")

    monkeypatch.setattr(ra, "_kill_stale_engine", _boom)
    monkeypatch.setattr(ra, "_cleanup_task_workdir",
                        lambda task, env=None: seen.__setitem__("cleanup", seen["cleanup"] + 1))

    ret = ra._abort_task_terminal({"id": "t_probe"}, "atomcode", {}, _Res(), True, "probe")

    assert seen == {"kill": 1, "dispose": 1, "cleanup": 1}
    assert ret == {"_error": "task terminated by server (aborted probe)", "_started": True}



def test_prepare_env_maps_outside_tmpdir_into_workspace(runtime, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside-tmp" / "t_task1"
    outside.mkdir(parents=True)
    env = {"TASK_TMPDIR": str(outside), "SESSION_DIR": str(outside),
           "HOME": str(tmp_path / "home"), "KEEP": "1"}

    mapped = runtime.prepare_env(env, cwd=str(ws))

    expected = str(ws / ".tmp")
    assert mapped and os.path.realpath(mapped) == os.path.realpath(expected)
    assert env["TASK_TMPDIR"] == expected
    assert env["SESSION_DIR"] == expected
    assert env["GRAPE_ATOMCODE_TMPDIR_MAPPED"] == "1"
    assert env["GRAPE_ATOMCODE_TMPDIR_ORIGINAL"] == str(outside)
    probe = ws / ".tmp" / "body.md"
    probe.write_text("ok", encoding="utf-8")
    assert probe.read_text(encoding="utf-8") == "ok"
    assert env["HOME"] == str(tmp_path / "home") and env["KEEP"] == "1"


def test_prepare_env_keeps_tmpdir_inside_workspace(runtime, tmp_path):
    ws = tmp_path / "ws"
    inside = ws / "scratch" / "t_task2"
    inside.mkdir(parents=True)
    env = {"TASK_TMPDIR": str(inside), "SESSION_DIR": str(inside)}

    mapped = runtime.prepare_env(env, cwd=str(ws))

    assert os.path.realpath(mapped) == os.path.realpath(inside)
    assert env["TASK_TMPDIR"] == str(inside)
    assert "GRAPE_ATOMCODE_TMPDIR_MAPPED" not in env
    assert not (ws / ".tmp").exists()


def test_prepare_env_defaults_missing_tmpdir_into_workspace(runtime, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    env = {"KEEP": "1"}

    assert runtime.prepare_env(env, cwd=str(ws)) == str(ws / ".tmp")
    assert env["TASK_TMPDIR"] == env["SESSION_DIR"] == str(ws / ".tmp")


def test_prepare_env_does_not_widen_write_scope(runtime, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    arbitrary = {
        "TASK_TMPDIR": str(outside),
        "SESSION_DIR": str(outside),
        "ATOMCODE_ALSO_WRITABLE": str(outside),
        "GRAPE_WORKDIR_OUTSIDE": str(outside),
    }

    runtime.prepare_env(arbitrary, cwd=str(ws))

    assert arbitrary["ATOMCODE_ALSO_WRITABLE"] == str(outside)
    assert arbitrary["GRAPE_WORKDIR_OUTSIDE"] == str(outside)
    for key, value in arbitrary.items():
        if key in ("GRAPE_ATOMCODE_TMPDIR_ORIGINAL",):
            continue
        assert not str(value).startswith(str(outside) + os.sep), key
    assert os.listdir(outside) == []


def test_prepare_env_noop_on_non_directory_cwd(runtime, tmp_path):
    env = {"TASK_TMPDIR": "/tmp/opencode/t_x"}
    assert runtime.prepare_env(env, cwd=str(tmp_path / "missing")) is None
    assert env == {"TASK_TMPDIR": "/tmp/opencode/t_x"}


def test_executor_calls_prepare_env_after_env_extra(fake_cli, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside-tmp" / "t_task3"
    outside.mkdir(parents=True)
    events = list(fake_cli.stream_agent(
        "中文\nlong prompt\n", str(ws), backend_name="atomcode",
        env_extra={"ATOMCODE_TEST_MODE": "tmpdir",
                   "TASK_TMPDIR": str(outside), "SESSION_DIR": str(outside)},
    ))
    done = next(data for kind, data in events if kind == "done")
    expected = str(ws / ".tmp")
    assert done["exit_code"] == 0
    assert done["text"] == f"{expected}|{expected}"


def test_cleanup_session_auth_file_skips_directory_without_warning(tmp_path, caplog):
    from src.domains.runtime.agents import executor as ex
    ws = tmp_path / "ws"
    tmpdir = ws / ".tmp"
    tmpdir.mkdir(parents=True)
    with caplog.at_level("WARNING"):
        ex._cleanup_session_auth_file(str(ws), str(tmpdir))
    assert tmpdir.is_dir(), "目录不得被当作凭据文件删除"
    assert not [r for r in caplog.records if "credential file" in r.getMessage()]


def test_gitignore_ignores_workspace_tmp(tmp_path):
    import subprocess
    root = Path(__file__).resolve().parents[2]
    probe = root / ".tmp" / "qa-probe.txt"
    done = subprocess.run(["git", "-C", str(root), "check-ignore", "-v", ".tmp/qa-probe.txt"],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    assert ".gitignore" in done.stdout
