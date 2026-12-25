import os
import tempfile

import pytest

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend
from src.domains.runtime.engine import task_env_file as tef
from src.domains.runtime.agents.executor import (
    _apply_runtime_env_contract,
    _build_acp_envs,
    _publish_auth_ready,
    is_acp_context_env,
)

_AUTH_KEYS = ("GRAPE_AUTH_FILE", "GRAPE_AUTH_READY", "GRAPE_SESSION_TOKEN")


@pytest.fixture(autouse=True)
def _clean_ambient_auth_env(monkeypatch):
    for key in _AUTH_KEYS:
        monkeypatch.delenv(key, raising=False)


def _make_auth_file(cwd, name=".grape-sess-a1.tok", mode=0o600, content="tk_worker"):
    path = cwd / name
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_contract_does_not_derive_ready():
    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    _apply_runtime_env_contract(env, event_type="a2a_event", account="XOcto")
    assert "GRAPE_AUTH_READY" not in env
    assert env["GRAPE_SESSION_TOKEN"] == "tk_direct"


def test_publish_ready_direct_mode_from_session_token():
    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    assert _publish_auth_ready(env, file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert env["GRAPE_SESSION_TOKEN"] == "tk_direct"


def test_publish_direct_mode_drops_ambient_auth_file(tmp_path):
    env = {"GRAPE_SESSION_TOKEN": "tk_direct", "GRAPE_AUTH_FILE": "/tmp/stale.tok"}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert "GRAPE_AUTH_FILE" not in env


def test_publish_ready_file_channel_accepts_task_credential_file(tmp_path):
    auth = _make_auth_file(tmp_path)
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(auth)) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert env["GRAPE_AUTH_FILE"] == str(auth)


def test_publish_file_channel_rejects_ambient_stale_file(tmp_path):
    stale = _make_auth_file(tmp_path, name=".grape-sess-stale.tok")
    env = {"GRAPE_AUTH_FILE": str(stale)}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=None) is False
    assert "GRAPE_AUTH_READY" not in env
    assert "GRAPE_AUTH_FILE" not in env


def test_publish_ready_file_channel_rejects_arbitrary_existing_file(tmp_path):
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file="/etc/passwd") is False
    assert "GRAPE_AUTH_READY" not in env

    wrong_name = _make_auth_file(tmp_path, name="sess.tok")
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(wrong_name)) is False


def test_publish_ready_file_channel_rejects_group_readable(tmp_path):
    auth = _make_auth_file(tmp_path, mode=0o644)
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(auth)) is False


def test_publish_ready_file_channel_rejects_unreadable_and_empty(tmp_path):
    unreadable = _make_auth_file(tmp_path, name=".grape-sess-none.tok", mode=0o000)
    assert ex._auth_file_usable(str(unreadable), str(tmp_path)) is False

    empty = _make_auth_file(tmp_path, name=".grape-sess-empty.tok", content="")
    assert ex._auth_file_usable(str(empty), str(tmp_path)) is False


def test_publish_ready_file_channel_rejects_outside_cwd_and_tmp(tmp_path):
    outside = os.path.join(os.path.expanduser("~"), ".grape-sess-outside.tok")
    with open(outside, "w", encoding="utf-8") as fh:
        fh.write("tk_outside")
    os.chmod(outside, 0o600)
    try:
        assert ex._auth_file_usable(outside, str(tmp_path)) is False
    finally:
        os.unlink(outside)


def test_publish_ready_accepts_tmp_fallback_and_legacy_name():
    fd, dotted = tempfile.mkstemp(prefix=".grape-sess-", suffix=".tok",
                                  dir=tempfile.gettempdir())
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("tk_tmp")
    os.chmod(dotted, 0o600)
    fd2, legacy = tempfile.mkstemp(prefix="grape-sess-", suffix=".tok",
                                   dir=tempfile.gettempdir())
    with os.fdopen(fd2, "w", encoding="utf-8") as fh:
        fh.write("tk_legacy")
    os.chmod(legacy, 0o600)
    try:
        assert ex._auth_file_usable(dotted, "") is True
        env = {}
        assert _publish_auth_ready(env, cwd="", file_channel=True,
                                   auth_file=dotted) is True
        assert env["GRAPE_AUTH_FILE"] == dotted
        assert ex._auth_file_usable(legacy, "/nonexistent-task-cwd") is True
    finally:
        os.unlink(dotted)
        os.unlink(legacy)


def test_publish_ready_strips_preset_value_without_credentials(tmp_path):
    env = {"GRAPE_AUTH_READY": "1"}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=False) is False
    assert "GRAPE_AUTH_READY" not in env

    env = {"GRAPE_AUTH_READY": "1", "GRAPE_SESSION_TOKEN": "tk_direct"}
    assert _publish_auth_ready(env, file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"


def test_publish_ready_no_marker_without_credentials(tmp_path):
    env = {"GRAPE_AUTH_FILE": str(tmp_path / "missing.tok")}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True) is False
    assert "GRAPE_AUTH_READY" not in env


def test_aishell_prepare_env_writes_auth_file(tmp_path):
    env = {"GRAPE_SESSION_TOKEN": "tk_worker"}
    auth = AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path))
    assert auth and env["GRAPE_AUTH_FILE"] == auth
    assert os.path.isfile(auth)
    assert os.stat(auth).st_mode & 0o077 == 0
    assert "GRAPE_AUTH_READY" not in env


def test_aishell_prepare_env_without_token_no_ready(tmp_path):
    env = {}
    assert AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path)) is None
    assert "GRAPE_AUTH_READY" not in env


class _CapturingAishell(AishellDshACPBackend):

    def __init__(self):
        self.child_env: dict = {}

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        self.child_env = dict(env or {})
        yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                        "errors": [], "stderr": ""})


class _FailingPrepare(_CapturingAishell):
    def prepare_env(self, env, cwd="", *args, **kwargs):
        raise OSError("write failed")


def _run_stream(cwd, env_extra, backend=None):
    backend = backend or _CapturingAishell()
    list(ex._stream_acp(
        prompt="hi", cwd=str(cwd), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=env_extra,
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    return backend


def test_worker_and_direct_ready_signal_consistent(tmp_path):
    direct = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    _publish_auth_ready(direct, file_channel=False)

    worker = _run_stream(tmp_path, {"GRAPE_SESSION_TOKEN": "tk_worker"}).child_env
    assert tef.is_sensitive_name("GRAPE_SESSION_TOKEN") is True
    assert tef.is_sensitive_name("GRAPE_AUTH_READY") is False
    assert tef.is_sensitive_name("GRAPE_AUTH_FILE") is False
    worker = {k: v for k, v in worker.items() if not tef.is_sensitive_name(k)}
    assert "GRAPE_SESSION_TOKEN" not in worker

    assert direct["GRAPE_AUTH_READY"] == worker["GRAPE_AUTH_READY"] == "1"
    assert worker.get("GRAPE_AUTH_FILE")


def test_stream_does_not_publish_ready_when_auth_file_write_fails(tmp_path):
    stale = _make_auth_file(tmp_path, name=".grape-sess-stale.tok")
    child_env = _run_stream(tmp_path, {
        "GRAPE_SESSION_TOKEN": "tk_worker",
        "GRAPE_AUTH_READY": "1",
        "GRAPE_AUTH_FILE": str(stale),
    }, backend=_FailingPrepare()).child_env

    assert child_env.get("GRAPE_SESSION_TOKEN") == "tk_worker"
    assert "GRAPE_AUTH_FILE" not in child_env
    assert "GRAPE_AUTH_READY" not in child_env


class _DummyCliBackend:

    name = "dummy6562"
    binary = "/bin/true"
    prompt_via_stdin = False
    auth_file_channel = True
    text_separator = "\n"

    def get_env(self, account="", user_id=0):
        return {}

    def prepare_env(self, env, cwd=""):
        path = os.path.join(cwd or ".", ".grape-sess-cli.tok")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("tk_cli")
        os.chmod(path, 0o600)
        env["GRAPE_AUTH_FILE"] = path
        return path

    def build_args(self, prompt, session_id=""):
        return ["/bin/true"]


def _record_publish(monkeypatch):
    calls = []
    orig = ex._publish_auth_ready

    def _rec(env, **kwargs):
        result = orig(env, **kwargs)
        calls.append((dict(env), kwargs, result))
        return result

    monkeypatch.setattr(ex, "_publish_auth_ready", _rec)
    return calls


def test_legacy_cli_entry_publishes_ready(tmp_path, monkeypatch):
    backend = _DummyCliBackend()
    monkeypatch.setattr(ex, "get_backend", lambda name: backend)
    calls = _record_publish(monkeypatch)

    list(ex._stream_agent_impl(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend_name=backend.name, account="u", user_id=0,
        env_extra={"GRAPE_SESSION_TOKEN": "tk_cli"},
        bot_token="", user_token="", max_exec_seconds=30, repo_key="",
    ))

    assert calls, "旧 CLI 入口未调用 _publish_auth_ready"
    env, kwargs, result = calls[-1]
    assert kwargs.get("file_channel") is True
    assert (kwargs.get("auth_file") or "").endswith(".grape-sess-cli.tok")
    assert result is True and env.get("GRAPE_AUTH_READY") == "1"


def test_legacy_cli_entry_clears_preset_ready_on_write_failure(tmp_path, monkeypatch):
    backend = _DummyCliBackend()

    def _boom(env, cwd="", *args, **kwargs):
        raise OSError("disk full")

    backend.prepare_env = _boom
    monkeypatch.setattr(ex, "get_backend", lambda name: backend)
    calls = _record_publish(monkeypatch)

    list(ex._stream_agent_impl(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend_name=backend.name, account="u", user_id=0,
        env_extra={"GRAPE_AUTH_READY": "1"},
        bot_token="", user_token="", max_exec_seconds=30, repo_key="",
    ))

    assert calls, "旧 CLI 入口未调用 _publish_auth_ready"
    env, kwargs, result = calls[-1]
    assert result is False
    assert "GRAPE_AUTH_READY" not in env


def test_auth_ready_survives_acp_whitelist():
    assert is_acp_context_env("GRAPE_AUTH_READY")
    assert "GRAPE_AUTH_READY" in ex._ACP_CONTEXT_ENV_KEYS
    envs = _build_acp_envs({}, {"GRAPE_AUTH_READY": "1"})
    assert envs.get("GRAPE_AUTH_READY") == "1"


def test_ready_and_auth_file_survive_dsh_scrub(tmp_path):
    child_env = _run_stream(tmp_path, {"GRAPE_SESSION_TOKEN": "tk_worker"}).child_env
    scrubbed = {k: v for k, v in child_env.items() if not tef.is_sensitive_name(k)}
    assert scrubbed.get("GRAPE_AUTH_READY") == "1"
    assert scrubbed.get("GRAPE_AUTH_FILE") == child_env["GRAPE_AUTH_FILE"]


def test_engines_that_scrub_declare_auth_file_channel():
    scrubbers = {name: backend for name, backend in ex._BACKENDS.items()
                 if getattr(backend, "scrubs_parent_env", False)}
    assert scrubbers, "守卫空转：注册表里没有任何声明 scrubs_parent_env 的引擎"
    offenders = sorted(
        name for name, backend in scrubbers.items()
        if not getattr(backend, "auth_file_channel", False)
    )
    assert not offenders, (
        f"这些引擎会 scrub token 却未声明 auth_file_channel：{offenders}"
        "（凭据只能经文件通道到达，漏声明会发布假就绪）"
    )


def test_auth_file_usable_accepts_windows_st_mode(tmp_path, monkeypatch):
    from src.domains.runtime.agents.executor import _auth_file_usable
    p = tmp_path / ".grape-sess-win.tok"
    p.write_text("tk_win", encoding="utf-8")
    os.chmod(p, 0o666)
    monkeypatch.setattr(ex, "_POSIX_MODE_CHECK", False)
    assert _auth_file_usable(str(p), cwd=str(tmp_path)) is True
    monkeypatch.setattr(ex, "_POSIX_MODE_CHECK", True)
    assert _auth_file_usable(str(p), cwd=str(tmp_path)) is False

def test_cloud_sandbox_paths_publish_auth_ready():
    import inspect
    src = inspect.getsource(ex._run_cloud_sandbox)
    assert "_publish_cloud_auth_ready(_acp_envs" in src, "云沙箱 ACP 路径未发布 GRAPE_AUTH_READY"
    assert "_publish_cloud_auth_ready(_safe_env" in src, "云沙箱 NDJSON 路径未发布 GRAPE_AUTH_READY"


def test_cloud_publish_uses_env_channel_for_direct_backend(tmp_path):
    import types
    fb = types.SimpleNamespace(name="opencode", auth_file_channel=False, scrubs_parent_env=False)
    env = {"GRAPE_SESSION_TOKEN": "tk_cloud"}
    assert ex._publish_cloud_auth_ready(env, backend=fb, cwd=str(tmp_path), label="[t]") is True
    assert env.get("GRAPE_AUTH_READY") == "1"


def test_cloud_publish_fails_closed_for_scrubbing_backend(tmp_path, caplog):
    import logging
    import types
    fb = types.SimpleNamespace(name="aishell-dsh", auth_file_channel=True, scrubs_parent_env=True)
    env = {"GRAPE_SESSION_TOKEN": "tk_worker"}
    with caplog.at_level(logging.WARNING):
        assert ex._publish_cloud_auth_ready(env, backend=fb, cwd=str(tmp_path), label="[t]") is False
    assert "GRAPE_AUTH_READY" not in env
    assert "GRAPE_AUTH_FILE" not in env
    assert any("prepare_env is not on this path" in r.message for r in caplog.records)


def test_publish_records_metric_reason(tmp_path, monkeypatch):
    from src.domains.insight import observability as obs
    calls = []
    monkeypatch.setattr(obs, "record_runtime_auth_ready",
                        lambda *a: calls.append(a), raising=True)

    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), label="[t]",
                                  backend_name="opencode") is True
    _at = ex._runtime_agent_type("[t]")
    assert calls[-1] == ("opencode", _at, "env", "ok")

    env = {}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), label="[t]",
                                  backend_name="opencode") is False
    assert calls[-1] == ("opencode", _at, "env", "no_token")

    bad = tmp_path / "grape-sess-bad.tok"
    bad.write_text("tk", encoding="utf-8")
    os.chmod(bad, 0o644)
    env = {}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                                  auth_file=str(bad), label="[t]",
                                  backend_name="aishell-dsh") is False
    assert calls[-1] == ("aishell-dsh", _at, "file", "file_unusable")


def test_scrub_backend_without_declaration_fails_closed(caplog):
    class _Undeclared:
        name = "dsh-like"
        scrubs_parent_env = True

    with caplog.at_level("WARNING", logger="src.domains.runtime.agents.executor"):
        assert ex._backend_auth_file_channel(_Undeclared()) is True
        env = {"GRAPE_SESSION_TOKEN": "tk_scrub"}
        assert ex._publish_cloud_auth_ready(env, backend=_Undeclared(), cwd="",
                                            label="[t]") is False

    assert "GRAPE_AUTH_READY" not in env
    assert any("does not declare auth_file_channel" in r.getMessage()
               for r in caplog.records), "漏声明必须留下告警，便于定位能力位漂移"
