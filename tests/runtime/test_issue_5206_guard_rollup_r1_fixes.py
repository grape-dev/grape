import ast
import asyncio
import inspect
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


def test_pr_query_cache_evicts_entries_past_stale_window(monkeypatch):
    _wire_query_env(monkeypatch)
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        bg.subprocess, "run", lambda *a, **k: _Ran(stdout=_pulls_payload()))

    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/one")
    assert (REPO_KEY, "feat/one") in bg.PR_QUERY_CACHE

    clock["now"] = 400.0
    bg._fetch_pr_state_via_grape(REPO_KEY, "feat/two")
    assert (REPO_KEY, "feat/one") not in bg.PR_QUERY_CACHE


def test_pr_query_cache_is_bounded_on_put(monkeypatch):
    _wire_query_env(monkeypatch)
    monkeypatch.setattr(bg, "PR_QUERY_CACHE_MAX_ENTRIES", 2, raising=False)
    branches = ["feat/b0", "feat/b1", "feat/b2"]
    responses = iter([_pulls_payload(b) for b in branches])
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda *a, **k: _Ran(stdout=next(responses)))

    for branch in branches:
        bg._fetch_pr_state_via_grape(REPO_KEY, branch)

    assert len(bg.PR_QUERY_CACHE) <= 2
    assert (REPO_KEY, branches[-1]) in bg.PR_QUERY_CACHE


def test_git_proxy_head_ref_check_clears_query_cache(tmp_path, monkeypatch):
    import src.domains.runtime.engine.service as svc
    from src.api import git_proxy as gp

    monkeypatch.setattr(svc, "get_task", lambda task_id: {
        "id": task_id, "repo_key": REPO_KEY, "cwd": str(tmp_path)})

    def _check(ref_names, cwd, repo_key, token=""):
        bg._pr_query_cache_put(repo_key, "feat/x", {"state": "open"}, 30)
        return {"checked": True, "ok": True}

    monkeypatch.setattr(bg, "check_receive_pack_refs", _check)
    user = {"session_kind": "worker", "session_key": "t_5206"}
    verdict = asyncio.run(gp._receive_pack_head_ref_check(
        user, REPO_KEY, ["refs/heads/feat/x"], token="tok"))
    assert verdict["blocked"] is False
    assert (REPO_KEY, "feat/x") not in bg.PR_QUERY_CACHE


def test_pr_query_failure_paths_use_shared_helper():
    assert hasattr(bg, "_pr_query_failure")
    tree = ast.parse(inspect.getsource(bg))
    page_fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_grape_pulls_list_page")
    assert page_fn.end_lineno - page_fn.lineno + 1 <= 60
    page_src = inspect.getsource(bg._grape_pulls_list_page)
    assert "raise BranchGuardStateError" not in page_src
    assert page_src.count("_pr_query_failure(") >= 5
    api_src = inspect.getsource(bg._fetch_pr_state_via_api)
    assert "raise BranchGuardStateError" not in api_src
    assert api_src.count("_pr_query_failure(") >= 2


def test_branch_guard_uses_repogit_public_marker_api():
    from src.domains.runtime.engine import repogit as rg

    assert hasattr(rg, "workspace_marker_lock")
    assert hasattr(rg, "read_workspace_marker")
    assert hasattr(rg, "clear_workspace_pr_head_marker")
    assert rg.PR_HEAD_MARKER_KEYS == (
        "pr_head_available", "pr_head_ref", "pr_head_sha",
        "pr_head_head_check", "pr_head_hint")
    src = inspect.getsource(bg)
    assert "_PR_HEAD_MARKER_KEYS" not in src
    assert "_repogit._repo_lock" not in src
    assert "_repogit._read_workspace_marker" not in src
    assert 'getattr(_repogit, "PR_HEAD_MARKER_KEYS"' not in src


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