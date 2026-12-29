import asyncio
import json
import subprocess
import types

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-8280"


class _Ran:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _LogCapture:
    def __init__(self):
        self.debugs = []
        self.infos = []
        self.warnings = []

    def debug(self, message):
        self.debugs.append(str(message))

    def info(self, message):
        self.infos.append(str(message))

    def warning(self, message):
        self.warnings.append(str(message))


def _pulls_payload(branch=BRANCH):
    return json.dumps([{
        "number": 7,
        "state": "open",
        "head": {"ref": branch},
        "base": {"ref": "dev"},
    }])


@pytest.fixture(autouse=True)
def _reset_query_cache():
    bg.clear_pr_query_cache()
    yield
    bg.clear_pr_query_cache()


def _wire_query_env(monkeypatch, ttl="30"):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", ttl)


def test_pr_query_cache_stops_serving_entry_past_ttl(monkeypatch):
    _wire_query_env(monkeypatch)
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    calls = []
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda *a, **k: calls.append(1) or _Ran(stdout=_pulls_payload("feat/one")))

    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/one")
    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/one")
    assert len(calls) == 1

    clock["now"] = 400.0
    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/one")
    assert len(calls) == 2


def test_pr_query_cache_is_bounded_on_put(monkeypatch):
    _wire_query_env(monkeypatch)
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_MAX_ENTRIES", "512")
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    branches = [f"feat/b{i}" for i in range(600)]
    current = {"branch": branches[0]}
    calls = []

    def _run(cmd, **kwargs):
        calls.append(current["branch"])
        return _Ran(stdout=_pulls_payload(current["branch"]))

    monkeypatch.setattr(bg.subprocess, "run", _run)
    for branch in branches:
        current["branch"] = branch
        bg._fetch_pr_state_via_grape(REPO_KEY, branch)
    assert len(calls) == len(branches)

    current["branch"] = branches[-1]
    bg._fetch_pr_state_via_grape(REPO_KEY, branches[-1])
    assert len(calls) == len(branches)

    current["branch"] = branches[0]
    bg._fetch_pr_state_via_grape(REPO_KEY, branches[0])
    assert len(calls) == len(branches) + 1


def test_git_proxy_head_ref_check_clears_query_cache(tmp_path, monkeypatch):
    import src.domains.runtime.engine.service as svc
    from src.api import git_proxy as gp

    _wire_query_env(monkeypatch)
    monkeypatch.setattr(svc, "get_task", lambda task_id: {
        "id": task_id, "repo_key": REPO_KEY, "cwd": str(tmp_path)})
    calls = []

    def _ok(cmd, **kwargs):
        calls.append("ok")
        return _Ran(stdout=_pulls_payload("feat/x"))

    monkeypatch.setattr(bg.subprocess, "run", _ok)
    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/x")
    assert len(calls) == 1

    def _check(ref_names, cwd, repo_key, token=""):
        return {"checked": True, "ok": True}

    monkeypatch.setattr(bg, "check_receive_pack_refs", _check)
    user = {"session_kind": "worker", "session_key": "t_5206"}
    verdict = asyncio.run(gp._receive_pack_head_ref_check(
        user, REPO_KEY, ["refs/heads/feat/x"], token="tok"))
    assert verdict["blocked"] is False

    def _timeout(cmd, **kwargs):
        calls.append("timeout")
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(bg.subprocess, "run", _timeout)
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, "feat/x")
    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    assert calls == ["ok", "timeout"]


def test_pr_query_failure_paths_classify_and_log_errors(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient

    _wire_query_env(monkeypatch, ttl="0")
    capture = _LogCapture()
    monkeypatch.setattr(bg, "log", capture)

    def _cli_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(bg.subprocess, "run", _cli_timeout)
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    cli_events = [json.loads(m.split(" ", 1)[1]) for m in capture.infos
                  if m.startswith("branch_guard_pr_query ")]
    assert cli_events and cli_events[-1]["source"] == "grape"
    assert cli_events[-1]["outcome"] == "error"
    assert cli_events[-1]["reason_code"] == bg.REASON_CODE_DEPENDENCY_TIMEOUT

    capture.infos.clear()

    def _api_timeout(self, state="all", head="", **kwargs):
        raise subprocess.TimeoutExpired("pulls", kwargs.get("timeout"))

    monkeypatch.setattr(VcsApiClient, "list_prs", _api_timeout)
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg.fetch_pr_state(REPO_KEY, BRANCH, token="tok")
    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    api_events = [json.loads(m.split(" ", 1)[1]) for m in capture.infos
                  if m.startswith("branch_guard_pr_query ")]
    assert api_events and api_events[-1]["source"] == "api"
    assert api_events[-1]["outcome"] == "error"
    assert api_events[-1]["reason_code"] == bg.REASON_CODE_DEPENDENCY_TIMEOUT


def test_branch_guard_uses_repogit_public_marker_api(tmp_path):
    from src.domains.runtime.engine import repogit as rg

    marker = {
        "pr_head_available": True,
        "pr_head_ref": "feat/x",
        "pr_head_sha": "abc123",
        "pr_head_head_check": "ok",
        "pr_head_hint": "",
        "issue": 8280,
    }
    (tmp_path / ".grape-workspace.json").write_text(
        json.dumps(marker), encoding="utf-8")
    assert bg.apply_marker_pr_head_cleanup(
        {"marker_pr_head_cleanup": "feat/x"}, str(tmp_path)) is True
    remaining = rg.read_workspace_marker(str(tmp_path))
    for key in rg.PR_HEAD_MARKER_KEYS:
        assert key not in remaining
    assert remaining.get("issue") == 8280

def test_receive_pack_pr_query_token_warns_on_unexpected_probe_error(monkeypatch):
    from src.api import git_proxy as gp
    import src.domains.mgmt.public as mgmt_public
    import src.domains.mgmt.user.db as user_db

    capture = _LogCapture()
    monkeypatch.setattr(gp, "log", capture)
    monkeypatch.setattr(
        mgmt_public, "workflow_probe_token",
        lambda rk: (_ for _ in ()).throw(ValueError("probe boom")))
    monkeypatch.setattr(user_db, "get_gitcode_token", lambda rk: "fallback-token")

    assert gp._receive_pack_pr_query_token(REPO_KEY) == "fallback-token"
    assert any("ValueError" in w for w in capture.warnings)


def test_receive_pack_pr_query_token_debug_on_expected_probe_error(monkeypatch):
    from src.api import git_proxy as gp
    import src.domains.mgmt.public as mgmt_public
    import src.domains.mgmt.user.db as user_db

    capture = _LogCapture()
    monkeypatch.setattr(gp, "log", capture)
    monkeypatch.setattr(
        mgmt_public, "workflow_probe_token",
        lambda rk: (_ for _ in ()).throw(ImportError("missing probe")))
    monkeypatch.setattr(user_db, "get_gitcode_token", lambda rk: "fallback-token")

    assert gp._receive_pack_pr_query_token(REPO_KEY) == "fallback-token"
    assert not capture.warnings


def test_fail_task_engine_anomaly_warns_on_unexpected_error(monkeypatch):
    import src.domains.runtime.engine.service as svc
    from src.domains.runtime.agents import failure_info as fi

    capture = _LogCapture()
    monkeypatch.setattr(svc, "log", capture)
    monkeypatch.setattr(
        fi, "engine_anomaly_task_entry",
        lambda *a, **k: (_ for _ in ()).throw(KeyError("anomaly boom")))
    monkeypatch.setattr(svc, "_format_failure_error", lambda e: (str(e), None))
    monkeypatch.setattr(svc, "_task_errors_json", lambda tid: [])
    monkeypatch.setattr(svc, "_note_capacity_failure", lambda *a, **k: None)
    monkeypatch.setattr(svc, "update_task_status", lambda *a, **k: None)
    state = types.SimpleNamespace(
        error="boom", err_struct=None, archived_hint=None, upstream_hint=None,
        error_code=None, task_errors=None, term_rd=None, task_id="t_5206",
        task={"repo_key": REPO_KEY}, result_show=None, err_log="",
        terminal_status="failed", exit_code=1)

    svc._fail_task_errors_and_status_update(state)

    assert any("KeyError" in w for w in capture.warnings)

# --- A13 observability wiring + #8280/#8330 F2 unset-means-disabled ---

from contextlib import contextmanager


def _obs_capture():
    class _Cap:
        def __init__(self):
            self.spans = []
            self.profiles = []

        def span(self, name, attrs=None, **kwargs):
            cap = self

            @contextmanager
            def _cm():
                cap.spans.append((name, dict(attrs or {})))
                yield None

            return _cm()

        def profile(self, labels=None):
            self.profiles.append(dict(labels or {}))
            from contextlib import nullcontext
            return nullcontext()

    return _Cap()


_OBS_GLOBALS = (
    "_INSTALL_REGISTRY", "_UPSTREAM_PROBE", "_UPSTREAM_UNAVAILABLE",
    "_INTAKE_MERGE", "_INTAKE_AUTOCLOSE", "_PR_BASE_REJECTED",
    "_NPM_REGISTRY_PROBE", "_BRANCH_GUARD_PR_QUERY",
    "_BROWSER_DEPENDENCY_PROBE", "_BROWSER_CACHE_RESOLVE",
    "_ENGINE_FAILURE_CLASSIFIED", "_ENGINE_ANOMALY", "_ENGINE_FAILOVER",
)


@contextmanager
def _obs_registry():
    from prometheus_client import CollectorRegistry
    from src.kernel import runtime_obs_metrics as rom

    saved = {name: getattr(rom, name, None) for name in _OBS_GLOBALS}
    registry = CollectorRegistry()
    rom.install(registry)
    try:
        yield registry
    finally:
        for name, value in saved.items():
            setattr(rom, name, value)


def _patch_span_and_profile(monkeypatch, cap, *, module=None):
    import src.kernel.otel as otel
    import src.kernel.profiling as profiling

    if module is None:
        monkeypatch.setattr(otel, "feature_span", cap.span)
        monkeypatch.setattr(profiling, "feature_profile", cap.profile)
    else:
        monkeypatch.setattr(module, "feature_span", cap.span)
        monkeypatch.setattr(module, "feature_profile", cap.profile)


def test_branch_guard_pr_query_observability_wiring(monkeypatch):
    _wire_query_env(monkeypatch, ttl="30")
    monkeypatch.setattr(
        bg.subprocess, "run", lambda *a, **k: _Ran(stdout=_pulls_payload()))
    cap = _obs_capture()
    _patch_span_and_profile(monkeypatch, cap)
    with _obs_registry() as reg:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
        names = [name for name, _attrs in cap.spans]
        assert "branch_guard.pr_query" in names
        assert any(p.get("feature") == "branch_guard"
                   and p.get("operation") == "pr_query" for p in cap.profiles)
        for _name, attrs in cap.spans:
            assert set(attrs) <= {"feature", "operation", "source"}
            assert REPO_KEY not in json.dumps(attrs)
        assert reg.get_sample_value(
            "grape_branch_guard_pr_query_total",
            {"outcome": "ok", "reason_code": "none",
             "cache_hit": "false"}) == 1.0
        assert reg.get_sample_value(
            "grape_branch_guard_pr_query_total",
            {"outcome": "cache_hit", "reason_code": "none",
             "cache_hit": "true"}) == 1.0


def test_engine_anomaly_metric_records_bounded_labels(monkeypatch):
    import src.domains.runtime.agents.executor as ex
    cap = _obs_capture()
    _patch_span_and_profile(monkeypatch, cap)
    ctx = types.SimpleNamespace(
        _termination_attr=None, _exit_code=1, _log_tail=[],
        _tokens=[], _final_errors=[], stderr_output="", _parsed_count=0,
        _text_count=0, backend=types.SimpleNamespace(name="opencode"),
        _recent_tool_call=None)
    with _obs_registry() as reg:
        diag = ex._collect_engine_exit_diagnostics(ctx)
        assert diag["engine_failure_category"] == ex.ENGINE_FAILURE_CATEGORY_ENGINE_CRASH
        assert any(name == "executor.engine_failure_diagnostics"
                   for name, _attrs in cap.spans)
        assert any(p.get("feature") == "executor" for p in cap.profiles)
        assert reg.get_sample_value(
            "grape_engine_failure_classified_total",
            {"category": "engine_crash",
             "action": "redispatch_other_runtime",
             "reason": "no_output_crash"}) == 1.0


def test_engine_failover_observability_wiring(monkeypatch):
    from src.domains.runtime.engine import backend_failover as bf
    cap = _obs_capture()
    _patch_span_and_profile(monkeypatch, cap)
    with _obs_registry() as reg:
        assert bf.handle_task_failure("t_obs", None, "boom") == "not_backend"
        assert any(name == "engine_failover.handle_failure"
                   for name, _attrs in cap.spans)
        assert any(p.get("feature") == "engine_failover" for p in cap.profiles)
        assert reg.get_sample_value(
            "grape_engine_failover_total",
            {"outcome": "not_backend", "engine_crash": "false"}) == 1.0


def test_workspace_cache_browser_resolve_observability_wiring(monkeypatch):
    from src.domains.runtime.engine import workspace_cache_env as wce
    cap = _obs_capture()
    _patch_span_and_profile(monkeypatch, cap, module=wce)
    with _obs_registry() as reg:
        assert wce.resolve_native_framework_dir({}, "playwright") == ("", "default")
        assert any(name == "workspace_cache.browser_cache_resolve"
                   for name, _attrs in cap.spans)
        assert any(p.get("feature") == "workspace_cache"
                   for p in cap.profiles)
        assert reg.get_sample_value(
            "grape_browser_cache_resolve_total",
            {"framework": "playwright", "source": "default"}) == 1.0


def test_browser_dependency_probe_observability_wiring(tmp_path, monkeypatch):
    from src.domains.runtime.engine import dependency_check as dc
    cap = _obs_capture()
    _patch_span_and_profile(monkeypatch, cap, module=dc)
    with _obs_registry() as reg:
        out = dc.probe_browser_dependencies(str(tmp_path), {})
        assert out["ok"] is False
        assert any(name == "dependency_check.browser_probe"
                   for name, _attrs in cap.spans)
        assert any(p.get("feature") == "dependency_check"
                   and p.get("operation") == "browser_probe"
                   for p in cap.profiles)
        assert reg.get_sample_value(
            "grape_browser_dependency_probe_total",
            {"node_modules": "missing", "playwright": "missing",
             "browser_source": "default"}) == 1.0


def test_pr_query_unset_env_disables_timeout_retry_and_cache(monkeypatch):
    for name in ("BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS",
                 "BRANCH_GUARD_PR_QUERY_RETRIES",
                 "BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS",
                 "BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS",
                 "BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    deps = bg._deps
    assert deps.pr_query_timeout() is None
    assert deps.pr_query_retries() == 0
    assert deps.pr_query_backoff() is None
    assert deps.pr_query_cache_ttl() is None
    assert deps.pr_query_cache_stale_ttl() is None
    calls = []

    def _run(cmd, **kwargs):
        calls.append(kwargs)
        return _Ran(stdout=_pulls_payload())

    monkeypatch.setattr(bg.subprocess, "run", _run)
    bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    assert len(calls) == 2
    assert all(c.get("timeout") is None for c in calls)


def test_pr_query_stale_fallback_disabled_without_stale_env(monkeypatch):
    monkeypatch.delenv("BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS", raising=False)
    _wire_query_env(monkeypatch, ttl="30")
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        bg.subprocess, "run", lambda *a, **k: _Ran(stdout=_pulls_payload()))
    bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    clock["now"] = 140.0
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda cmd, **kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd, kw["timeout"])))
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT


def test_engine_diag_unset_uses_structural_bound_and_env_override(monkeypatch):
    from src.domains.runtime.agents import executor as ex
    from src.domains.runtime.agents.failure_info import MAX_ENGINES, MAX_MESSAGE
    for name in ("GRAPE_ENGINE_DIAG_TAIL_CHARS",
                 "GRAPE_ENGINE_DIAG_STDOUT_TAIL_CHARS",
                 "GRAPE_ENGINE_DIAG_TOOL_INPUT_CHARS",
                 "GRAPE_ENGINE_DIAG_TOOL_NAME_CHARS",
                 "GRAPE_ENGINE_DIAG_ERROR_CHARS"):
        monkeypatch.delenv(name, raising=False)
    assert ex._env_int_optional("GRAPE_ENGINE_DIAG_TAIL_CHARS") is None
    for attr in ("ENGINE_DIAG_TAIL_CHARS",
                 "ENGINE_DIAG_STDOUT_TAIL_CHARS",
                 "ENGINE_DIAG_TOOL_INPUT_CHARS",
                 "ENGINE_DIAG_TOOL_NAME_CHARS",
                 "ENGINE_DIAG_ERROR_CHARS"):
        monkeypatch.setattr(ex, attr, None)
    rec = ex.engine_anomaly_record(
        message="m" * 2000, backend_name="opencode", exit_code=1,
        diagnostics={
            "stderr_tail": "y" * 2000,
            "stdout_tail": "z" * 2000,
            "recent_tool_call": {"tool": "t" * 2000, "input": "i" * 2000},
            "state_db_probe": {"probe_error": "e" * 2000},
        })
    assert len(rec["stderr_tail"]) == MAX_MESSAGE
    assert len(rec["stdout_tail"]) == MAX_MESSAGE
    assert len(rec["message"]) == MAX_MESSAGE
    assert len(rec["recent_tool_call"]["tool"]) == MAX_MESSAGE
    assert len(rec["recent_tool_call"]["input"]) == MAX_MESSAGE
    assert len(rec["state_db_probe"]["probe_error"]) == MAX_MESSAGE

    bounded = ex._bound_diagnostics(
        [{"message": "x" * 2000} for _ in range(MAX_ENGINES + 5)])
    assert len(bounded) == MAX_ENGINES
    assert all(len(item["message"]) <= MAX_MESSAGE for item in bounded)

    monkeypatch.setattr(ex, "ENGINE_DIAG_TAIL_CHARS", 4)
    monkeypatch.setattr(ex, "ENGINE_DIAG_STDOUT_TAIL_CHARS", 4)
    rec2 = ex.engine_anomaly_record(
        message="m", backend_name="opencode", exit_code=1,
        diagnostics={"stderr_tail": "y" * 2000, "stdout_tail": "z" * 2000})
    assert rec2["stderr_tail"] == "yyyy"
    assert rec2["stdout_tail"] == "zzzz"


def test_opencode_state_probe_skipped_when_unconfigured(tmp_path, monkeypatch):
    import sqlite3
    from src.domains.runtime.agents import executor as ex
    from src.domains.runtime.engine import opencode_state_maintenance as oc
    monkeypatch.delenv("GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES", raising=False)
    monkeypatch.delenv("GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS",
                       raising=False)
    db_path = tmp_path / "opencode.db"
    db_path.write_bytes(b"placeholder")
    monkeypatch.setattr(oc, "opencode_db_path", lambda: str(db_path))
    monkeypatch.setattr(oc, "backup_dir_default", lambda: str(tmp_path / "bk"))
    calls = []
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: calls.append(k) or (_ for _ in ()).throw(
                            AssertionError("must not connect")))
    assert ex._opencode_state_probe_max_bytes() is None
    assert ex._opencode_state_probe_timeout() is None
    probe = ex._probe_opencode_state_db()
    assert probe == {"skipped": "unconfigured"}
    assert not calls
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES", "1024")
    monkeypatch.setenv("GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: calls.append(k) or (_ for _ in ()).throw(
                            sqlite3.DatabaseError("bad db")))
    probe2 = ex._probe_opencode_state_db()
    assert probe2["db_exists"] is True
    assert probe2["integrity"].startswith("error:")
    assert calls and calls[0].get("timeout") == 0.5
