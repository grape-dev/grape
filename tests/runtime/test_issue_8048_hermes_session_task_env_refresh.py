import asyncio
import hashlib
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents import hermes_acp as ha
from src.domains.runtime.engine import agent as ag


def test_task_env_identity_has_no_plain_token():
    env = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_secret_value"}
    ident = ha._task_env_identity(env)
    assert ident["task_id"] == "t_new"
    assert ident["token_sha"] == hashlib.sha256(b"tk_secret_value").hexdigest()[:16]
    assert "tk_secret_value" not in json.dumps(ident)
    assert ha._task_env_identity({"GRAPE_SESSION_TOKEN": "tk_x"}) == {}


def _start_fake_gateway(hermes_home: str) -> subprocess.Popen:
    env = os.environ.copy()
    env["HERMES_HOME"] = hermes_home
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "hermes", "gateway"],
        env=env)


def _stop_fake_gateway(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def test_gateway_env_refresh_stops_stale_gateway_and_updates_marker(tmp_path):
    iso = str(tmp_path / "iso_home")
    os.makedirs(iso, exist_ok=True)
    ha._write_gateway_task_env_marker(
        iso, ha._task_env_identity({"GRAPE_TASK_ID": "t_old", "GRAPE_SESSION_TOKEN": "tk_old"}))
    proc = _start_fake_gateway(iso)
    try:
        with open(os.path.join(iso, "gateway_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"pid": proc.pid, "state": "ready"}, fh)
        with open(os.path.join(iso, "gateway.sock"), "w", encoding="utf-8") as fh:
            fh.write("sock")
        with open(os.path.join(iso, "gateway.pid"), "w", encoding="utf-8") as fh:
            json.dump({"pid": proc.pid}, fh)
        env_new = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_new_secret"}
        assert ha._refresh_gateway_env_for_task(iso, env_new, label="[t] ") is True
        assert proc.wait(timeout=5) is not None
        assert not os.path.exists(os.path.join(iso, "gateway_state.json"))
        assert not os.path.exists(os.path.join(iso, "gateway.pid"))
        marker = ha._read_gateway_task_env_marker(iso)
        assert marker == ha._task_env_identity(env_new)
        with open(os.path.join(iso, ha._GATEWAY_TASK_ENV_MARKER_NAME), encoding="utf-8") as fh:
            raw = fh.read()
        assert "tk_new_secret" not in raw
        assert ha._refresh_gateway_env_for_task(iso, dict(env_new), label="[t] ") is False
    finally:
        _stop_fake_gateway(proc)


def test_gateway_env_refresh_updates_marker_without_running_gateway(tmp_path):
    iso = str(tmp_path / "iso_home")
    os.makedirs(iso, exist_ok=True)
    env_old = {"GRAPE_TASK_ID": "t_old", "GRAPE_SESSION_TOKEN": "tk_old"}
    ha._write_gateway_task_env_marker(iso, ha._task_env_identity(env_old))
    env_new = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_new"}
    assert ha._refresh_gateway_env_for_task(iso, env_new, label="[t] ") is False
    assert ha._read_gateway_task_env_marker(iso) == ha._task_env_identity(env_new)


def test_gateway_env_refresh_ignores_self_and_parent_pid(tmp_path):
    iso = str(tmp_path / "iso_home")
    os.makedirs(iso, exist_ok=True)
    with open(os.path.join(iso, "gateway_state.json"), "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid()}, fh)
    env_new = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_new"}
    assert ha._refresh_gateway_env_for_task(iso, env_new, label="[t] ") is False
    assert ha._read_gateway_task_env_marker(iso) == ha._task_env_identity(env_new)


def test_gateway_identity_requires_matching_hermes_home(tmp_path):
    iso = str(tmp_path / "iso_home")
    other = str(tmp_path / "other_home")
    os.makedirs(iso, exist_ok=True)
    os.makedirs(other, exist_ok=True)
    proc = _start_fake_gateway(iso)
    try:
        assert ha._pid_is_hermes_gateway(proc.pid, iso) is True
        assert ha._pid_is_hermes_gateway(proc.pid, other) is False
    finally:
        _stop_fake_gateway(proc)


def test_gateway_identity_requires_gateway_cmdline(tmp_path):
    iso = str(tmp_path / "iso_home")
    os.makedirs(iso, exist_ok=True)
    env = os.environ.copy()
    env["HERMES_HOME"] = iso
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)
    try:
        assert ha._pid_is_hermes_gateway(proc.pid, iso) is False
    finally:
        _stop_fake_gateway(proc)


def test_gateway_identity_read_error_fails_closed(monkeypatch):
    import psutil

    def _denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", _denied)
    assert ha._pid_is_hermes_gateway(os.getpid(), "/tmp/hermes-home") is False


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="procfs unavailable")
def test_gateway_identity_without_psutil_uses_proc_fallback(monkeypatch, tmp_path):
    iso = str(tmp_path / "iso_home")
    other = str(tmp_path / "other_home")
    os.makedirs(iso, exist_ok=True)
    os.makedirs(other, exist_ok=True)
    proc = _start_fake_gateway(iso)
    try:
        monkeypatch.setitem(sys.modules, "psutil", None)
        assert ha._pid_is_hermes_gateway(proc.pid, iso) is True
        assert ha._pid_is_hermes_gateway(proc.pid, other) is False
    finally:
        _stop_fake_gateway(proc)


def test_gateway_identity_without_psutil_fails_closed_when_proc_env_missing(monkeypatch, tmp_path):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setitem(sys.modules, "psutil", None)
    monkeypatch.setattr(os_adapter, "proc_cmdline", lambda _pid: "hermes gateway")
    monkeypatch.setattr(os_adapter, "proc_environ", lambda _pid: {})
    assert ha._pid_is_hermes_gateway(os.getpid(), str(tmp_path)) is False


def test_stop_gateway_pid_false_when_terminate_reports_failed(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setattr(
        os_adapter, "terminate_process_tree",
        lambda pid, **kw: {"killed": [], "escaped": [], "failed": [pid], "escalated": False})
    monkeypatch.setattr(ha, "_pid_alive", lambda _pid: False)
    assert ha._stop_gateway_pid(4242, label="[t] ") is False


def test_stop_gateway_pid_false_when_process_survives(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setattr(
        os_adapter, "terminate_process_tree",
        lambda pid, **kw: {"killed": [pid], "escaped": [], "failed": [], "escalated": False})
    monkeypatch.setattr(ha, "_pid_alive", lambda _pid: True)
    assert ha._stop_gateway_pid(4243, label="[t] ") is False


def test_gateway_env_refresh_leaves_unrelated_process_alive(tmp_path):
    iso = str(tmp_path / "iso_home")
    other = str(tmp_path / "other_home")
    os.makedirs(iso, exist_ok=True)
    os.makedirs(other, exist_ok=True)
    proc = _start_fake_gateway(other)
    try:
        with open(os.path.join(iso, "gateway_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"pid": proc.pid}, fh)
        env_new = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_new"}
        assert ha._refresh_gateway_env_for_task(iso, env_new, label="[t] ") is False
        assert proc.poll() is None
        assert ha._read_gateway_task_env_marker(iso) == ha._task_env_identity(env_new)
    finally:
        _stop_fake_gateway(proc)


FAKE_HERMES_SCRIPT = r'''
import json, sys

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
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_8048"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "error": {
            "code": -32000, "message": "fake prompt failure"}})
'''


@pytest.mark.parametrize("shared_home", [False, True])
def test_stream_execute_stops_stale_gateway_before_spawning_acp(monkeypatch, tmp_path, shared_home):
    script = tmp_path / "fake_hermes_8048.py"
    script.write_text(FAKE_HERMES_SCRIPT)
    wrapper = tmp_path / "fake_hermes_bin_8048"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)
    monkeypatch.setattr(ha.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HOME", str(tmp_path))
    src_home = tmp_path / "hermes_home"
    src_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(src_home))
    for key in ("RUNTIME_TASK_TIMEOUT", "HERMES_INIT_TIMEOUT",
                "HERMES_INIT_RETRIES", "HERMES_SILENT_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    if shared_home:
        monkeypatch.setattr(ha, "_overlay_supported", lambda: False)
        iso_home = str(src_home)
    else:
        cwd = tmp_path / "work"
        cwd.mkdir()
        iso_home = str(tmp_path / ".cache" / "hermes-acp-homes"
                       / hashlib.md5(str(cwd).encode()).hexdigest()[:12])
        os.makedirs(iso_home, exist_ok=True)
    if shared_home:
        cwd = tmp_path / "work"
        cwd.mkdir()
    ha._write_gateway_task_env_marker(
        iso_home, ha._task_env_identity({"GRAPE_TASK_ID": "t_old", "GRAPE_SESSION_TOKEN": "tk_old"}))
    proc = _start_fake_gateway(iso_home)
    try:
        with open(os.path.join(iso_home, "gateway_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"pid": proc.pid, "state": "ready"}, fh)
        env_new = {"GRAPE_TASK_ID": "t_new", "GRAPE_SESSION_TOKEN": "tk_new_secret"}
        done = None
        for evt_type, data in ha.HermesACPBackend().stream_execute(
            "prompt", str(cwd), session_id="", env=env_new,
            max_exec_seconds=30, agent_label="[test8048] ",
        ):
            if evt_type == "done":
                done = data
                break
        assert done is not None
        assert proc.wait(timeout=5) is not None
        assert ha._read_gateway_task_env_marker(iso_home) == ha._task_env_identity(env_new)
    finally:
        _stop_fake_gateway(proc)


class _FakeClient:
    def __init__(self, fresh_token):
        self.fresh_token = fresh_token
        self.calls = 0

    async def get_task_env_with_extra(self, tid):
        self.calls += 1
        return {"GRAPE_SESSION_TOKEN": self.fresh_token}, True, {}


async def _no_sleep(_seconds):
    return None


def _patch_inspect(monkeypatch, expected_task):
    from src.kernel.auth_sdk import auth_token

    def _inspect(token):
        if token in ("tk_valid_current", "tk_valid_new"):
            return {"status": "valid", "info": {
                "session_key": expected_task,
                "repo_key": "gitcode:o/r",
                "agent_type": "coding",
            }}
        if token == "tk_valid_other":
            return {"status": "valid", "info": {
                "session_key": "t_other",
                "repo_key": "gitcode:o/r",
                "agent_type": "coding",
            }}
        return {"status": "expired"}

    monkeypatch.setattr(auth_token, "inspect_session_token", _inspect)


@pytest.mark.parametrize("repo_key,agent_type", [
    ("gitcode:o/other", "coding"),
    ("gitcode:o/r", "reviewer"),
])
def test_worker_refreshes_when_token_identity_mismatches_task(
        monkeypatch, repo_key, agent_type):
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_valid_new")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_current"}

    def _inspect(token):
        if token == "tk_valid_current":
            return {"status": "valid", "info": {
                "session_key": "t_new",
                "repo_key": repo_key,
                "agent_type": agent_type,
            }}
        return {"status": "valid", "info": {
            "session_key": "t_new",
            "repo_key": "gitcode:o/r",
            "agent_type": "coding",
        }}

    from src.kernel.auth_sdk import auth_token
    monkeypatch.setattr(auth_token, "inspect_session_token", _inspect)
    assert asyncio.run(ag._refresh_session_token_before_execution(
        client, "t_new", task, env)) is True
    assert client.calls >= 1
    assert env["GRAPE_SESSION_TOKEN"] == "tk_valid_new"


def test_worker_refreshes_invalid_task_token(monkeypatch):
    _patch_inspect(monkeypatch, "t_new")
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_valid_new")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_other"}
    ok = asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env))
    assert ok is True
    assert client.calls >= 1
    assert env["GRAPE_SESSION_TOKEN"] == "tk_valid_new"
    assert task["env_extra"]["GRAPE_SESSION_TOKEN"] == "tk_valid_new"


def test_worker_skip_refresh_when_token_valid_for_task(monkeypatch):
    _patch_inspect(monkeypatch, "t_new")
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_valid_new")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_current"}
    assert asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env)) is True
    assert client.calls == 0


def test_worker_keeps_token_when_inspect_status_unknown(monkeypatch):
    from src.kernel.auth_sdk import auth_token
    monkeypatch.setattr(auth_token, "inspect_session_token", lambda token: {"status": "unknown"})
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_valid_new")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_current"}
    assert asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env)) is True
    assert client.calls == 0
    assert env["GRAPE_SESSION_TOKEN"] == "tk_valid_current"


def test_worker_keeps_token_when_tokens_port_unbound(monkeypatch):
    from src.kernel.auth_sdk import auth_token
    from src.kernel.ports._base import PortNotBound

    def _unbound(_sha):
        raise PortNotBound("tokens")

    monkeypatch.setattr(auth_token._tokens, "session_token_by_sha", _unbound, raising=False)
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_valid_new")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_current"}
    assert asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env)) is True
    assert client.calls == 0
    assert env["GRAPE_SESSION_TOKEN"] == "tk_valid_current"


def test_worker_retries_refresh_when_configured(monkeypatch):
    _patch_inspect(monkeypatch, "t_new")
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    monkeypatch.setenv("GRAPE_SESSION_TOKEN_REFRESH_ATTEMPTS", "2")
    monkeypatch.setenv("GRAPE_SESSION_TOKEN_REFRESH_DELAY_SECONDS", "0.01")

    class _RetryClient:
        def __init__(self):
            self.calls = 0

        async def get_task_env_with_extra(self, tid):
            self.calls += 1
            if self.calls == 1:
                return {"GRAPE_SESSION_TOKEN": "tk_still_bad"}, True, {}
            return {"GRAPE_SESSION_TOKEN": "tk_valid_new"}, True, {}

    client = _RetryClient()
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_valid_other"}
    assert asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env)) is True
    assert client.calls == 2
    assert env["GRAPE_SESSION_TOKEN"] == "tk_valid_new"


def test_worker_clears_token_when_refresh_still_invalid(monkeypatch):
    _patch_inspect(monkeypatch, "t_new")
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    client = _FakeClient("tk_still_bad")
    task = {"repo_key": "gitcode:o/r", "agent_type": "coding", "env_extra": {}}
    env = {"GRAPE_SESSION_TOKEN": "tk_old"}
    assert asyncio.run(ag._refresh_session_token_before_execution(client, "t_new", task, env)) is False
    assert "GRAPE_SESSION_TOKEN" not in env


class _SeqEnvClient:
    def __init__(self, tokens):
        self.tokens = list(tokens)
        self.calls = 0

    async def get_task_env(self, tid):
        token = self.tokens[min(self.calls, len(self.tokens) - 1)]
        self.calls += 1
        return {"GRAPE_TASK_ID": tid, "GRAPE_SESSION_TOKEN": token}


def test_worker_execute_path_refreshes_token_before_execution(monkeypatch, tmp_path):
    _patch_inspect(monkeypatch, "t_new")
    monkeypatch.setattr(ag.asyncio, "sleep", _no_sleep)
    import src.domains.runtime.engine.dependency_check as dependency_check
    import src.domains.runtime.engine.usage_collect as usage_collect
    import src.domains.runtime.engine.repogit as repogit
    monkeypatch.setattr(usage_collect, "UsageCollector",
                        lambda *a, **k: type("UC", (), {"start": lambda s: None})())
    monkeypatch.setattr(dependency_check, "validate_task_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(ag, "_worker_server_url_reachable", lambda *a, **k: False)
    monkeypatch.setattr(ag, "worktree_block_result", lambda *a, **k: None)
    captured = {}

    def _fake_worktree(repo_key, agent_type, num, **kw):
        captured.update((kw.get("no_progress_task") or {}).get("env_extra") or {})
        raise RuntimeError("stop-after-preflight")

    monkeypatch.setattr(repogit, "ensure_issue_worktree", _fake_worktree)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    task = {
        "id": "t_new", "cwd": str(cwd), "agent_type": "coding",
        "repo_key": "gitcode:o/r", "issue_id": "#8048", "skill": "coding",
        "prompt": "p", "server_url": "http://127.0.0.1:3000",
    }
    client = _SeqEnvClient(["tk_valid_other", "tk_valid_new"])
    result = asyncio.run(ag._execute_task_impl(client, task, "hermes"))
    assert result.get("_started") is False
    assert captured.get("GRAPE_SESSION_TOKEN") == "tk_valid_new"
