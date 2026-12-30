import asyncio
import logging

from src.domains.runtime.engine.acp_bootstrap import (
    preflight_acp_session_token,
    session_token_preflight_required,
)


def _token(suffix="a"):
    return "tk_" + suffix * 32


def test_preflight_session_token_checks_missing_invalid_and_verifier():
    missing = preflight_acp_session_token({})
    assert missing["ok"] is False
    assert missing["status"] == "missing"
    assert missing["error_code"] == "SESSION_TOKEN_MISSING"
    assert "GRAPE_SESSION_TOKEN" in missing["reason"]

    invalid_prefix = preflight_acp_session_token({"GRAPE_SESSION_TOKEN": "bad"})
    assert invalid_prefix["ok"] is False
    assert invalid_prefix["status"] == "invalid"
    assert invalid_prefix["error_code"] == "SESSION_TOKEN_INVALID"

    valid = preflight_acp_session_token({"GRAPE_SESSION_TOKEN": _token()})
    assert valid["ok"] is True and valid["status"] == "ok"

    rejected = preflight_acp_session_token(
        {"GRAPE_SESSION_TOKEN": _token()}, verify=lambda _t: None)
    assert rejected["ok"] is False and rejected["status"] == "invalid"

    accepted = preflight_acp_session_token(
        {"GRAPE_SESSION_TOKEN": _token()}, verify=lambda _t: {"session_key": "s"})
    assert accepted["ok"] is True

    assert session_token_preflight_required({}, 7772) is True
    assert session_token_preflight_required({"GRAPE_TASK_ID": "t1"}, 0) is True
    assert session_token_preflight_required({}, 0) is False


class _CapturingAcpBackend:
    name = "hermes"

    def __init__(self, env=None):
        self.started = False
        self.child_env = {}
        self._env = env or {}

    def acp_backend(self):
        return self

    def get_env(self, account="", user_id=0):
        return dict(self._env)

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        self.started = True
        self.child_env = dict(env or {})
        yield ("done", {"exit_code": 0, "text": "ok", "oc_session_id": "",
                        "errors": [], "stderr": ""})


class _NoAuthFileBackend(_CapturingAcpBackend):
    name = "aishell-dsh"
    scrubs_parent_env = True
    auth_file_channel = True

    def prepare_env(self, env, cwd=""):
        return None


def _run_acp(monkeypatch, tmp_path, backend, env_extra, event_seq=0):
    from src.domains.runtime.agents import executor as ex
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(ex, "_assemble_env", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_apply_runtime_env_contract", lambda env, **k: env)
    return list(ex._stream_acp(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=env_extra,
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="gitcode:o/r", event_seq=event_seq,
    ))


def _done(events):
    return [data for evt_type, data in events if evt_type == "done"][-1]


def test_stream_acp_blocks_required_task_without_token_and_alerts(tmp_path, monkeypatch):
    backend = _CapturingAcpBackend()
    events = _run_acp(monkeypatch, tmp_path, backend,
                      {"GRAPE_TASK_ID": "t_7772_missing"}, event_seq=7772)
    assert backend.started is False
    done = _done(events)
    assert done["exit_code"] == 1
    assert done["error_code"] == "SESSION_TOKEN_MISSING"
    assert any("GRAPE_SESSION_TOKEN" in str(e) for e in done["errors"])

    from src.domains.runtime.engine.client import load_env_visibility
    ev = load_env_visibility("hermes")
    assert ev["channel_ok"] is False
    assert ev["ready"] is False
    assert ev["warning"] == "session_token_missing"
    assert ev["missing"] == ["GRAPE_SESSION_TOKEN"]
    raw = (tmp_path / "env_visibility" / "hermes.json").read_text(encoding="utf-8")
    assert "tk_" not in raw


def test_stream_acp_starts_required_task_with_valid_token(tmp_path, monkeypatch):
    token = _token("v")
    backend = _CapturingAcpBackend()
    events = _run_acp(monkeypatch, tmp_path, backend,
                      {"GRAPE_TASK_ID": "t_7772_ok", "GRAPE_SESSION_TOKEN": token},
                      event_seq=7772)
    assert backend.started is True
    assert backend.child_env["GRAPE_SESSION_TOKEN"] == token
    assert _done(events)["exit_code"] == 0

    from src.domains.runtime.engine.client import load_env_visibility
    ev = load_env_visibility("hermes")
    assert ev["verdict"] == "ok"
    assert ev["channel_ok"] is True and ev["ready"] is True
    assert "warning" not in ev


def test_stream_acp_ignores_ambient_token_without_task_token(tmp_path, monkeypatch):
    backend = _CapturingAcpBackend({"GRAPE_SESSION_TOKEN": _token("b")})
    events = _run_acp(monkeypatch, tmp_path, backend,
                      {"GRAPE_TASK_ID": "t_7772_ambient"}, event_seq=7772)
    assert backend.started is False
    assert _done(events)["error_code"] == "SESSION_TOKEN_MISSING"


def test_stream_acp_blocks_invalid_token_format(tmp_path, monkeypatch):
    backend = _CapturingAcpBackend()
    events = _run_acp(monkeypatch, tmp_path, backend,
                      {"GRAPE_TASK_ID": "t_7772_invalid",
                       "GRAPE_SESSION_TOKEN": "not-a-session-token"},
                      event_seq=7772)
    assert backend.started is False
    assert _done(events)["error_code"] == "SESSION_TOKEN_INVALID"

    from src.domains.runtime.engine.client import load_env_visibility
    ev = load_env_visibility("hermes")
    assert ev["channel_ok"] is False and ev["ready"] is False
    assert ev["warning"] == "session_token_invalid"
    assert "missing" not in ev


def test_stream_acp_blocks_when_auth_file_channel_not_ready(tmp_path, monkeypatch):
    backend = _NoAuthFileBackend()
    events = _run_acp(monkeypatch, tmp_path, backend,
                      {"GRAPE_TASK_ID": "t_7772_file", "GRAPE_SESSION_TOKEN": _token("f")},
                      event_seq=7772)
    assert backend.started is False
    done = _done(events)
    assert done["exit_code"] == 1
    assert done["error_code"] == "AUTH_CHANNEL_NOT_READY"

    from src.domains.runtime.engine.client import load_env_visibility
    ev = load_env_visibility("aishell-dsh")
    assert ev["channel_ok"] is False and ev["ready"] is False
    assert ev["warning"] == "auth_file_missing"
    assert ev["missing"] == ["GRAPE_AUTH_FILE"]


def test_env_visibility_required_missing_token_alerts(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract
    from src.domains.runtime.engine.client import load_env_visibility

    with caplog.at_level(logging.WARNING):
        state = _check_auth_env_contract({}, file_channel=False, label="[t] ",
                                         backend_name="hermes", required=True)
    assert state["channel_ok"] is False and state["ready"] is False
    assert state["warning"] == "session_token_missing"
    assert state["missing"] == ["GRAPE_SESSION_TOKEN"]
    loaded = load_env_visibility("hermes")
    assert loaded["warning"] == "session_token_missing"
    assert any("auth env contract alert" in record.getMessage() for record in caplog.records)

    optional = _check_auth_env_contract({}, file_channel=False, label="[t] ",
                                        backend_name="hermes")
    assert "warning" not in optional


def test_shrink_env_visibility_keeps_warning_field():
    from src.domains.runtime.routes.runtime import _shrink_env_visibility
    out = _shrink_env_visibility({
        "verdict": "unknown", "warning": "session_token_missing",
        "missing": ["GRAPE_SESSION_TOKEN"], "channel_ok": False, "ready": False})
    assert out["warning"] == "session_token_missing"
    assert out["missing"] == ["GRAPE_SESSION_TOKEN"]


def test_prepare_task_session_token_for_env_refreshes_and_clears(monkeypatch):
    import src.domains.runtime.engine.service as svc

    seen = {}

    def _sync(task_id, renew_window=0):
        seen["task_id"] = task_id
        seen["renew_window"] = renew_window
        return _token("n")

    monkeypatch.setattr(svc, "sync_task_session_token", _sync)
    env = {"GRAPE_SESSION_TOKEN": _token("o")}
    token = svc.prepare_task_session_token_for_env("t_7772", env)
    assert token == _token("n") and env["GRAPE_SESSION_TOKEN"] == token
    assert seen["renew_window"] == svc._SESSION_TOKEN_RENEW_WINDOW

    diagnostics = []
    monkeypatch.setattr(svc, "_persist_task_diagnostic",
                        lambda tid, entry: diagnostics.append((tid, entry)))
    monkeypatch.setattr(svc, "sync_task_session_token",
                        lambda task_id, renew_window=0: "")
    failed_env = {"GRAPE_SESSION_TOKEN": _token("stale"), "OTHER": "keep"}
    assert svc.prepare_task_session_token_for_env("t_7772_fail", failed_env) == ""
    assert "GRAPE_SESSION_TOKEN" not in failed_env
    assert failed_env["OTHER"] == "keep"
    assert diagnostics and diagnostics[0][1]["error_code"] == svc.SESSION_TOKEN_PREFLIGHT_FAILED
    assert "tk_" not in str(diagnostics[0][1])


def test_runtime_task_env_syncs_token_and_clears_stale_snapshot(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import patch

    import src.domains.runtime.engine.env_extra_security as ees
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.kernel.prompt_builder as pb
    from src.domains.runtime.routes import runtime as rt

    class _Cursor:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, *_args):
            self.sql = sql

        def fetchone(self):
            if "SELECT user_id, account, repo_key" in self.sql:
                return (7, "acct", "gitcode:o/r")
            if "SELECT runtime_id, agent_type" in self.sql:
                return (0, "coding")
            if "SELECT env_extra" in self.sql:
                return ("sealed",)
            return (None,)

    class _Db:
        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(rt, "ensure_task_access", lambda *_a, **_k: None)
    monkeypatch.setattr(rt, "_assemble_llm_credentials", lambda *_a, **_k: None)
    monkeypatch.setattr(rt, "_apply_broker_token_server_side", lambda *_a, **_k: True)
    monkeypatch.setattr(svc, "_collect_server_env",
                        lambda *_a, **_k: {"GRAPE_SERVER_URL": "https://g.example.com"})
    monkeypatch.setattr(pb, "resolve_task_server_env", lambda *_a, **_k: {})
    monkeypatch.setattr(ep, "reconcile_task_scene_env", lambda *_a, **_k: None)
    monkeypatch.setattr(ees, "decrypt_env_extra_with_status",
                        lambda *_a, **_k: ({"GRAPE_SESSION_TOKEN": _token("stale"),
                                            "FOO": "bar"}, ""))
    diagnostics = []
    monkeypatch.setattr(svc, "_persist_task_diagnostic",
                        lambda tid, entry: diagnostics.append(entry))

    with patch("src.kernel.session_manager.db", _Db()), \
         patch("src.kernel.session_manager.db_lock", nullcontext()):
        monkeypatch.setattr(svc, "sync_task_session_token",
                            lambda *_a, **_k: _token("new"))
        ok = rt.runtime_task_env("t_7772_route_ok", credential_id=1)
        assert ok["env"]["GRAPE_SESSION_TOKEN"] == _token("new")
        assert ok["env_extra_plain"]["GRAPE_SESSION_TOKEN"] == _token("new")
        assert ok["env_extra_plain"]["FOO"] == "bar"

        monkeypatch.setattr(svc, "sync_task_session_token", lambda *_a, **_k: "")
        failed = rt.runtime_task_env("t_7772_route_fail", credential_id=1)
        assert "GRAPE_SESSION_TOKEN" not in failed["env"]
        assert "GRAPE_SESSION_TOKEN" not in failed["env_extra_plain"]
        assert failed["env_extra_plain"]["FOO"] == "bar"
        assert diagnostics and diagnostics[-1]["error_code"] == svc.SESSION_TOKEN_PREFLIGHT_FAILED


def test_worker_session_preflight_retries_env_refresh(monkeypatch):
    from src.domains.runtime.engine import agent as ra
    monkeypatch.setattr(ra, "SESSION_TOKEN_PREFLIGHT_RETRIES", 2)
    monkeypatch.setattr(ra, "SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS", 0)

    class _Client:
        def __init__(self):
            self.calls = 0

        async def get_task_env_with_extra(self, tid):
            self.calls += 1
            return ({"GRAPE_SESSION_TOKEN": _token("r")}, True, {})

    client = _Client()
    task = {"event_seq": 7772, "repo_key": "gitcode:o/r", "agent_type": "coding",
            "env_extra": {}}
    env = {}
    result = asyncio.run(ra._refresh_session_token_before_execution(
        client, "t_7772", task, env))
    assert result["ok"] is True
    assert client.calls == 1
    assert env["GRAPE_SESSION_TOKEN"] == _token("r")
    assert task["env_extra"]["GRAPE_SESSION_TOKEN"] == _token("r")

    class _EmptyClient:
        def __init__(self):
            self.calls = 0

        async def get_task_env_with_extra(self, tid):
            self.calls += 1
            return ({}, False, {})

    empty_client = _EmptyClient()
    empty_env = {}
    empty_task = {"event_seq": 7772, "repo_key": "gitcode:o/r", "agent_type": "coding"}
    result2 = asyncio.run(ra._refresh_session_token_before_execution(
        empty_client, "t_7772_empty", empty_task, empty_env))
    assert result2["ok"] is False
    assert empty_client.calls == ra.SESSION_TOKEN_PREFLIGHT_RETRIES
    assert "GRAPE_SESSION_TOKEN" not in empty_env

    class _StaleSnapshotClient:
        def __init__(self):
            self.calls = 0

        async def get_task_env_with_extra(self, tid):
            self.calls += 1
            if self.calls < 2:
                return ({}, False, {})
            return ({"GRAPE_SESSION_TOKEN": _token("n")}, True, {})

    stale_client = _StaleSnapshotClient()
    stale_env = {"GRAPE_SESSION_TOKEN": _token("old"), "GRAPE_TASK_ID": "t_7772_stale"}
    stale_task = {"event_seq": 7772, "repo_key": "gitcode:o/r", "agent_type": "coding",
                  "env_extra": {"GRAPE_SESSION_TOKEN": _token("old")}}
    result3 = asyncio.run(ra._refresh_session_token_before_execution(
        stale_client, "t_7772_stale", stale_task, stale_env, {}))
    assert result3["ok"] is True
    assert stale_client.calls == 2
    assert stale_env["GRAPE_SESSION_TOKEN"] == _token("n")
    assert stale_task["env_extra"]["GRAPE_SESSION_TOKEN"] == _token("n")


def test_direct_session_token_injection_retries_and_clears(monkeypatch):
    from src.domains.runtime.engine import acp_bootstrap as ab
    from src.domains.runtime.engine import direct_executor as de
    monkeypatch.setattr(ab, "SESSION_TOKEN_PREFLIGHT_RETRIES", 2)
    monkeypatch.setattr(ab, "SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(de.time, "sleep", lambda *_a: None)

    calls = {"n": 0}

    def _reuse_recover(env, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            env["GRAPE_SESSION_TOKEN"] = _token("x")
            return {"error_code": "SESSION_TOKEN_ISSUE_FAILED", "reason": "fail"}
        env["GRAPE_SESSION_TOKEN"] = _token("g")
        return None

    env = {"GRAPE_SESSION_TOKEN": _token("stale")}
    diag = de._inject_session_token_with_retries(env, _reuse_recover, {})
    assert diag is None
    assert calls["n"] == 3
    assert env["GRAPE_SESSION_TOKEN"] == _token("g")

    calls2 = {"n": 0}

    def _reuse_fail(env, **kwargs):
        calls2["n"] += 1
        env["GRAPE_SESSION_TOKEN"] = _token("bad")
        return {"error_code": "SESSION_TOKEN_ISSUE_FAILED", "reason": "fail"}

    failed_env = {"GRAPE_SESSION_TOKEN": _token("stale")}
    diag2 = de._inject_session_token_with_retries(failed_env, _reuse_fail, {})
    assert isinstance(diag2, dict) and diag2.get("error_code")
    assert calls2["n"] == 3
    assert "GRAPE_SESSION_TOKEN" not in failed_env
