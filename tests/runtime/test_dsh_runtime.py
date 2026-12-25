import json
import logging
import os
import re
import stat
import subprocess
import time

import pytest

from src.domains.runtime.engine.dsh import DshRuntime


@pytest.fixture()
def rt():
    return DshRuntime()



def test_identity(rt):
    assert rt.name == "dsh"
    assert rt.binary == "dsh"
    assert rt.prompt_via_stdin is True



def test_build_args_basic(rt):
    args = rt.build_args("读一下文件")
    assert args[0] == "headless"
    assert "--json" in args
    assert args[-1] == "-"


def test_build_args_with_session(rt):
    args = rt.build_args("继续", session_id="session-abc123")
    assert "--session-id" in args
    assert args[args.index("--session-id") + 1] == "session-abc123"
    assert args[-1] == "-"


def test_build_args_without_session_has_no_flag(rt):
    assert "--session-id" not in rt.build_args("新任务")


def test_build_args_empty_prompt_omits_stdin_marker(rt):
    assert "-" not in rt.build_args("")



def test_parse_session_event(rt):
    line = json.dumps({"type": "session", "sessionId": "session-c5818a2e", "cwd": "/tmp"})
    ev = rt.parse_output(line)
    assert ev["type"] == "step_start"
    assert ev["sessionID"] == "session-c5818a2e"


def test_parse_thinking(rt):
    line = json.dumps({"type": "thinking", "text": "先看文件"})
    ev = rt.parse_output(line)
    assert ev["type"] == "reasoning"
    assert ev["text"] == "先看文件"


def test_parse_text(rt):
    line = json.dumps({"type": "text", "text": "9.9.9"})
    ev = rt.parse_output(line)
    assert ev["type"] == "text"
    assert ev["text"] == "9.9.9"


def test_parse_tool_call(rt):
    line = json.dumps({"type": "tool_call", "callId": "call_d6287e",
                       "tool": "read", "input": {"file_path": "/tmp/probe-ver.json"}})
    ev = rt.parse_output(line)
    assert ev["type"] == "tool_use"
    assert ev["tool"] == "read"
    assert ev["input"] == {"file_path": "/tmp/probe-ver.json"}


def test_parse_tool_result_completed(rt):
    line = json.dumps({"type": "tool_result", "callId": "call_d6287e",
                       "status": "completed", "result": "<path>/tmp/probe-ver.json</path>"})
    ev = rt.parse_output(line)
    assert ev["type"] == "tool_result"
    assert "/tmp/probe-ver.json" in ev["text"]


def test_parse_tool_result_error_is_marked(rt):
    line = json.dumps({"type": "tool_result", "callId": "c1",
                       "status": "error", "result": "permission denied"})
    ev = rt.parse_output(line)
    assert ev["type"] == "tool_result"
    assert "error" in ev["text"].lower() or "permission denied" in ev["text"]


def test_parse_step_end_usage(rt):
    line = json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 1,
                       "usage": {"inputTokens": 5341, "outputTokens": 94,
                                 "totalTokens": 5947, "cacheReadTokens": 512}})
    ev = rt.parse_output(line)
    assert ev["type"] == "step_finish"
    assert ev["tokens"] == 5947
    assert ev["usage"]["input"] == 5341
    assert ev["usage"]["output"] == 94
    assert ev["usage"]["cache_read"] == 512


def test_parse_step_end_without_usage(rt):
    line = json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 2})
    ev = rt.parse_output(line)
    assert ev["type"] == "step_finish"
    assert ev["tokens"] == 0


def test_parse_turn_end_completed_is_not_error(rt):
    line = json.dumps({"type": "status", "phase": "turn_end", "turn": 1,
                       "reason": {"kind": "completed"}})
    ev = rt.parse_output(line)
    assert ev is None or ev.get("type") != "error"


def test_parse_turn_end_error(rt):
    line = json.dumps({"type": "status", "phase": "turn_end", "turn": 1,
                       "reason": {"kind": "error",
                                  "error": {"message": "no API key", "code": "MISSING_CREDENTIAL"}}})
    ev = rt.parse_output(line)
    assert ev["type"] == "error"
    assert "no API key" in ev["message"]
    assert ev.get("code") == "MISSING_CREDENTIAL"


def test_parse_final_is_not_duplicated_as_text(rt):
    line = json.dumps({"type": "final", "text": "9.9.9"})
    ev = rt.parse_output(line)
    assert ev is not None
    assert ev["type"] != "text"



def test_parse_truncated_line_does_not_crash(rt):
    line = json.dumps({"type": "tool_result", "truncated": True})
    ev = rt.parse_output(line)
    assert ev is not None
    assert ev["type"] in ("other", "tool_result")


def test_parse_non_json_returns_none(rt):
    assert rt.parse_output("not json at all") is None


def test_parse_json_non_dict_returns_none(rt):
    assert rt.parse_output("[1,2,3]") is None
    assert rt.parse_output('"a string"') is None


def test_parse_unknown_type_is_other(rt):
    line = json.dumps({"type": "some_future_event", "x": 1})
    ev = rt.parse_output(line)
    assert ev["type"] == "other"
    assert ev["raw"] == "some_future_event"


def test_parse_missing_fields_does_not_crash(rt):
    for probe in ({"type": "text"}, {"type": "tool_call"}, {"type": "tool_result"},
                  {"type": "status"}, {"type": "status", "phase": "step_end"}):
        ev = rt.parse_output(json.dumps(probe))
        assert ev is None or isinstance(ev, dict)


def test_parse_blank_line_returns_none(rt):
    assert rt.parse_output("") is None
    assert rt.parse_output("   ") is None



def test_parse_full_real_stream(rt):
    lines = [
        {"type": "session", "sessionId": "session-x", "cwd": "/tmp"},
        {"type": "status", "phase": "turn_start", "turn": 1},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "thinking", "text": "读文件"},
        {"type": "text", "text": "\n"},
        {"type": "tool_call", "callId": "c1", "tool": "read", "input": {"file_path": "/tmp/x"}},
        {"type": "tool_result", "callId": "c1", "status": "completed", "result": "9.9.9"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
         "usage": {"inputTokens": 5341, "outputTokens": 94, "totalTokens": 5947, "cacheReadTokens": 512}},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 2},
        {"type": "text", "text": "9.9.9"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 2,
         "usage": {"inputTokens": 5496, "outputTokens": 7, "totalTokens": 6015, "cacheReadTokens": 512}},
        {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
        {"type": "final", "text": "9.9.9"},
    ]
    kinds, texts, tokens = [], [], 0
    for ln in lines:
        ev = rt.parse_output(json.dumps(ln))
        assert ev is not None, ln
        kinds.append(ev["type"])
        if ev["type"] == "text":
            texts.append(ev["text"])
        if ev["type"] == "step_finish":
            tokens += int(ev.get("tokens", 0))
    assert kinds[0] == "step_start"
    assert kinds.count("step_finish") == 2
    assert tokens == 5947 + 6015
    assert "9.9.9" in "".join(texts)
    assert kinds[-1] != "text"


def test_get_env_does_not_create_auth_file(rt, monkeypatch):
    monkeypatch.delenv("GRAPE_SESSION_TOKEN", raising=False)
    env = rt.get_env()
    assert "GRAPE_AUTH_FILE" not in env


def test_prepare_env_writes_token_file_after_merge(rt, tmp_path):
    repo = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    env = rt.get_env()
    env.update({"GRAPE_SESSION_TOKEN": "tk_regression_token"})
    auth_file = rt.prepare_env(env, cwd=str(repo))

    assert auth_file, "prepare_env 应设置 GRAPE_AUTH_FILE"
    assert env.get("GRAPE_AUTH_FILE") == auth_file
    assert os.path.dirname(auth_file) == str(repo)
    assert re.fullmatch(r"\.grape-sess-[0-9a-f]{8}\.tok", os.path.basename(auth_file))
    assert os.path.exists(auth_file)
    assert stat.S_IMODE(os.stat(auth_file).st_mode) == 0o600
    with open(auth_file, encoding="utf-8") as f:
        assert f.read() == "tk_regression_token"
    exclude_path = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--git-path", "info/exclude"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if not os.path.isabs(exclude_path):
        exclude_path = os.path.join(repo, exclude_path)
    with open(exclude_path, encoding="utf-8") as f:
        assert ".grape-sess-*.tok" in f.read().splitlines()
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
        check=True, capture_output=True, text=True,
    )
    assert status.stdout == ""


def test_prepare_env_makes_missing_cwd(rt, tmp_path):
    repo = tmp_path / "nested" / "worktree"
    env = {"GRAPE_SESSION_TOKEN": "tk_nested"}
    auth_file = rt.prepare_env(env, cwd=str(repo))
    assert auth_file and os.path.dirname(auth_file) == str(repo)
    assert os.path.isfile(auth_file)


def test_prepare_env_registers_exclude_before_token_file(rt, tmp_path, monkeypatch):
    repo = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    exclude_path = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--git-path", "info/exclude"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if not os.path.isabs(exclude_path):
        exclude_path = os.path.join(str(repo), exclude_path)

    original_open = os.open
    observed = []

    def checking_open(path, flags, *args, **kwargs):
        if str(path).endswith(".tok"):
            with open(exclude_path, encoding="utf-8") as f:
                observed.append(".grape-sess-*.tok" in f.read().splitlines())
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", checking_open)
    auth_file = rt.prepare_env({"GRAPE_SESSION_TOKEN": "tk_order"}, cwd=str(repo))

    assert auth_file and os.path.isfile(auth_file)
    assert observed == [True], "token 文件创建前 exclude 必须已包含匹配规则"


def test_prepare_env_noop_without_token(rt, tmp_path):
    env = {}
    auth_file = rt.prepare_env(env, cwd=str(tmp_path))
    assert auth_file is None
    assert "GRAPE_AUTH_FILE" not in env
    assert not list(tmp_path.glob(".grape-sess-*.tok"))


def test_prepare_env_without_cwd_falls_back_to_temp_and_warns(rt, caplog):
    env = {"GRAPE_SESSION_TOKEN": "tk_temp_fallback"}
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env)
    assert auth_file and env["GRAPE_AUTH_FILE"] == auth_file
    assert re.fullmatch(r"\.?grape-sess-[a-z0-9_]+\.tok", os.path.basename(auth_file))
    assert "cwd" in caplog.text.lower()


def test_prepare_env_warns_when_git_path_empty(rt, tmp_path, caplog):
    env = {"GRAPE_SESSION_TOKEN": "tk_no_git"}
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env, cwd=str(tmp_path))
    assert auth_file and os.path.isfile(auth_file)
    assert "info/exclude" in caplog.text


def test_prepare_env_warns_when_git_path_registration_raises(rt, tmp_path, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(subprocess, "run", boom)
    env = {"GRAPE_SESSION_TOKEN": "tk_git_error"}
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env, cwd=str(tmp_path))
    assert auth_file and os.path.isfile(auth_file)
    assert "info/exclude" in caplog.text


def test_prepare_env_survives_unwritable_temp(rt, monkeypatch, caplog):
    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("tempfile.mkstemp", boom)
    env = rt.get_env()
    env.update({"GRAPE_SESSION_TOKEN": "tk_x"})
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env)
    assert auth_file is None
    assert "GRAPE_AUTH_FILE" not in env
    assert "prepare_env" in caplog.text


def test_prepare_env_removes_partial_file_when_write_fails(rt, tmp_path, monkeypatch, caplog):
    real_write = os.write

    def partial_write(fd, data):
        real_write(fd, b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(os, "write", partial_write)
    env = {"GRAPE_SESSION_TOKEN": "tk_partial"}
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env, cwd=str(tmp_path))

    assert auth_file is None
    assert "GRAPE_AUTH_FILE" not in env
    assert not list(tmp_path.glob(".grape-sess-*.tok"))
    assert "prepare_env" in caplog.text


def test_prepare_env_removes_partial_temp_file_when_write_fails(rt, monkeypatch, caplog):
    import tempfile
    real_write = os.write
    real_mkstemp = tempfile.mkstemp
    created = {}

    def tracked_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created["path"] = path
        return fd, path

    def partial_write(fd, data):
        real_write(fd, b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "mkstemp", tracked_mkstemp)
    monkeypatch.setattr(os, "write", partial_write)
    env = {"GRAPE_SESSION_TOKEN": "tk_temp_partial"}
    with caplog.at_level(logging.WARNING):
        auth_file = rt.prepare_env(env)

    assert auth_file is None
    assert "GRAPE_AUTH_FILE" not in env
    assert created.get("path") and not os.path.exists(created["path"])
    assert "prepare_env" in caplog.text



class _PrepareEnvRecorderBackend:

    name = "fake"
    binary = "true"
    prompt_via_stdin = False

    def __init__(self):
        self.prepare_saw_token = None
        self.prepare_saw_cwd = None

    def get_env(self, account="", user_id=0):
        return {}

    def build_args(self, prompt, session_id):
        return []

    def parse_output(self, line):
        return None

    def prepare_env(self, env, cwd=""):
        self.prepare_saw_token = env.get("GRAPE_SESSION_TOKEN", "")
        self.prepare_saw_cwd = cwd
        env["PREPARE_ENV_MARK"] = "1"


def _run_stream_capture_env(cwd, backend, env_extra):
    from unittest import mock
    import tests.runtime.test_executor_token_env as _tenv

    fake_popen = _tenv._FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=backend), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]):
        from src.domains.runtime.engine.executor import stream_agent
        list(stream_agent(
            prompt="hi", cwd=cwd, session_id="", event_type="issue_opened",
            backend_name="fake", account="u", user_id=0, env_extra=env_extra,
            max_exec_seconds=60, repo_key="gitcode:owner/repo"))
    return fake_popen.captured


def test_executor_calls_prepare_env_after_env_extra_merge(tmp_path):
    backend = _PrepareEnvRecorderBackend()
    cwd = str(tmp_path)
    final_env = _run_stream_capture_env(cwd, backend, {"GRAPE_SESSION_TOKEN": "tk_task_scoped"})
    assert backend.prepare_saw_token == "tk_task_scoped", \
        "prepare_env 必须在 env_extra（含任务级 GRAPE_SESSION_TOKEN）合并之后调用"
    assert backend.prepare_saw_cwd == cwd, "prepare_env 必须收到 cwd 以在沙箱可见目录落盘"
    assert final_env.get("PREPARE_ENV_MARK") == "1", \
        "prepare_env 的就地修改必须落入 Popen 最终 env（非 ACP 后端 pre_exec 默认透传）"


def test_executor_supports_legacy_prepare_env_signature(tmp_path):
    class _LegacyPrepareEnvBackend(_PrepareEnvRecorderBackend):
        def prepare_env(self, env):
            env["PREPARE_ENV_MARK"] = "legacy"

    final_env = _run_stream_capture_env(
        str(tmp_path), _LegacyPrepareEnvBackend(), {"GRAPE_SESSION_TOKEN": "tk_legacy"})

    assert final_env.get("PREPARE_ENV_MARK") == "legacy"


class _PrepareAuthFileBackend:

    name = "fake"
    binary = "true"
    prompt_via_stdin = False
    auth_file_channel = True

    def __init__(self):
        self.auth_file = ""

    def get_env(self, account="", user_id=0):
        return {}

    def build_args(self, prompt, session_id):
        return []

    def parse_output(self, line):
        return None

    def prepare_env(self, env, cwd=""):
        self.auth_file = os.path.join(cwd, ".grape-sess-deadbeef.tok")
        with open(self.auth_file, "w", encoding="utf-8") as f:
            f.write("tk_fake")
        os.chmod(self.auth_file, 0o600)
        env["GRAPE_AUTH_FILE"] = self.auth_file
        return self.auth_file


def test_executor_cleans_prepared_auth_file_after_task(tmp_path):
    backend = _PrepareAuthFileBackend()
    keep = tmp_path / "keep.tok"
    keep.write_text("not a session token", encoding="utf-8")
    final_env = _run_stream_capture_env(str(tmp_path), backend, {"GRAPE_SESSION_TOKEN": "tk_task"})
    assert final_env.get("GRAPE_AUTH_FILE") == backend.auth_file
    assert not os.path.exists(backend.auth_file)
    assert keep.exists(), "清理只应命中 .grape-sess-*.tok"


def test_executor_keeps_fresh_auth_file_from_other_task(tmp_path):
    backend = _PrepareAuthFileBackend()
    other = tmp_path / ".grape-sess-othertask.tok"
    other.write_text("tk_other", encoding="utf-8")

    _run_stream_capture_env(str(tmp_path), backend, {"GRAPE_SESSION_TOKEN": "tk_task"})

    assert backend.auth_file and not os.path.exists(backend.auth_file)
    assert other.exists(), "只有本任务记录的 auth_file 应被直接清理"


def test_executor_without_token_keeps_fresh_auth_file_from_other_task(tmp_path):
    backend = _PrepareEnvRecorderBackend()
    other = tmp_path / ".grape-sess-othertask.tok"
    other.write_text("tk_other", encoding="utf-8")

    _run_stream_capture_env(str(tmp_path), backend, {})

    assert other.exists(), "无 token 的 prepare_env 不应触发全量 glob 删除"


def test_executor_sweeps_stale_auth_file_from_crashed_task(tmp_path):
    backend = _PrepareAuthFileBackend()
    stale = tmp_path / ".grape-sess-crashed.tok"
    stale.write_text("tk_stale", encoding="utf-8")
    old = time.time() - 24 * 60 * 60
    os.utime(stale, (old, old))
    other = tmp_path / ".grape-sess-othertask.tok"
    other.write_text("tk_other", encoding="utf-8")

    _run_stream_capture_env(str(tmp_path), backend, {"GRAPE_SESSION_TOKEN": "tk_task"})

    assert backend.auth_file and not os.path.exists(backend.auth_file)
    assert not stale.exists(), "超过陈旧阈值的 token 应被清扫"
    assert other.exists(), "新 token 不应被陈旧清扫误删"


def test_executor_cleans_auth_file_when_stream_raises(tmp_path):
    class _ExplodingBackend(_PrepareAuthFileBackend):
        def build_args(self, prompt, session_id):
            raise RuntimeError("boom after prepare_env")

    backend = _ExplodingBackend()
    from src.domains.runtime.engine.executor import stream_agent
    import tests.runtime.test_executor_token_env as _tenv
    from unittest import mock

    fake_popen = _tenv._FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=backend), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None):
        with pytest.raises(RuntimeError, match="boom after prepare_env"):
            list(stream_agent(
                prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
                backend_name="fake", account="u", user_id=0,
                env_extra={"GRAPE_SESSION_TOKEN": "tk_task"},
                max_exec_seconds=60, repo_key="gitcode:owner/repo"))
    assert backend.auth_file and not os.path.exists(backend.auth_file)


def test_executor_tolerates_backend_without_prepare_env(tmp_path):
    from unittest import mock
    import tests.runtime.test_executor_token_env as _tenv

    class _PlainBackend(_tenv._FakeBackend):
        pass

    stale = tmp_path / ".grape-sess-stale.tok"
    stale.write_text("unmanaged", encoding="utf-8")
    fake_popen = _tenv._FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=_PlainBackend()), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]):
        from src.domains.runtime.engine.executor import stream_agent
        list(stream_agent(
            prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
            backend_name="fake", account="u", user_id=0, env_extra={},
            max_exec_seconds=60, repo_key="gitcode:owner/repo"))
    assert "PREPARE_ENV_MARK" not in fake_popen.captured
    assert "GRAPE_AUTH_FILE" not in fake_popen.captured
    assert stale.exists(), "未调用 prepare_env 的后端不应触发 token 清理"


def test_executor_swallows_prepare_env_failure(tmp_path):
    from unittest import mock
    import tests.runtime.test_executor_token_env as _tenv

    class _BoomBackend(_tenv._FakeBackend):
        def __init__(self):
            self.auth_file = ""

        def prepare_env(self, env, cwd=""):
            self.auth_file = os.path.join(cwd, ".grape-sess-badc0de.tok")
            with open(self.auth_file, "w", encoding="utf-8") as f:
                f.write("tk_fake")
            raise RuntimeError("boom")

    backend = _BoomBackend()
    fake_popen = _tenv._FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=backend), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]):
        from src.domains.runtime.engine.executor import stream_agent
        events = list(stream_agent(
            prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
            backend_name="fake", account="u", user_id=0, env_extra={},
            max_exec_seconds=60, repo_key="gitcode:owner/repo"))
    assert any(et == "done" for et, _ in events), "prepare_env 失败不应阻断执行流"
    assert backend.auth_file and os.path.exists(backend.auth_file), \
        "executor 不得按 glob 删除未记录到 _auth_state 的文件"
