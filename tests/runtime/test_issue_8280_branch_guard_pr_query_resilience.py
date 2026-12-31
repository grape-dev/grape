import io
import json
import sqlite3
import subprocess
import threading

import pytest

from src.domains.runtime import distributed_locks_schema as schema
from src.domains.runtime import lock_store
from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.schema_ddl import (
    BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-8280"


@pytest.fixture(autouse=True)
def _reset_guard(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bg, "check_pushed_head_ref", lambda *a, **k: {
        "checked": False, "ok": True, "reason": "no_marker", "head_ref": ""})
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "fb.db"))
    lock_store.reset_degraded_state()
    bg.clear_pr_query_cache()
    yield
    lock_store.reset_degraded_state()
    bg.clear_pr_query_cache()


def _audits(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    out = []
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: out.append((event_type, kw.get("detail"))))
    return out


def _ref_line(local="local-sha", remote="old-sha"):
    return f"refs/heads/{BRANCH} {local} refs/heads/{BRANCH} {remote}\n"


def _mem_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    return conn


class _MissingTableCursor:
    def __init__(self):
        self._inner = _mem_db().cursor()

    def execute(self, sql, params=()):
        if "branch_guard_state" in sql or "distributed_locks" in sql:
            raise sqlite3.OperationalError("no such table: branch_guard_state")
        return self._inner.execute(sql, params)

    def fetchone(self):
        return self._inner.fetchone()


class _MissingTableDB:
    def __init__(self):
        self._inner = _mem_db()

    def cursor(self):
        return _MissingTableCursor()

    def execute(self, sql, params=()):
        if "branch_guard_state" in sql or "distributed_locks" in sql:
            raise sqlite3.OperationalError("no such table: distributed_locks")
        return self._inner.execute(sql, params)

    def commit(self):
        self._inner.commit()


class _FreeLock:
    _holder = "free-holder"

    def acquire_lock(self, *a, **k):
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _wire_hook(monkeypatch, db_obj=None):
    from src.kernel import session_manager as sm
    if db_obj is None:
        db_obj = _mem_db()
    monkeypatch.setattr(sm, "db", db_obj, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLock())
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))


def _pulls_payload():
    return json.dumps([{
        "number": 7,
        "state": "open",
        "head": {"ref": BRANCH},
        "base": {"ref": "dev"},
    }])


class _Ran:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _capture_query_log(monkeypatch):
    records = []

    class _FakeLog:
        def info(self, message):
            records.append(message)

        def debug(self, message):
            return None

        def warning(self, message):
            return None

    monkeypatch.setattr(bg, "log", _FakeLog())
    return records


def _query_events(records):
    return [json.loads(m.split(" ", 1)[1]) for m in records
            if m.startswith("branch_guard_pr_query ")]


def _db_unavailable_verdict(*a, **k):
    return {"allowed": False, "reason": "guard_state_unavailable",
            "reason_code": bg.REASON_CODE_DB_UNAVAILABLE,
            "message": "分支守卫状态/锁库不可用",
            "exception_type": "OperationalError",
            "code": bg.ERR_CODE_VERIFICATION_FAILED}


def test_pr_query_uses_configured_timeout_and_retries(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    calls = []

    def _run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return _Ran(stdout=_pulls_payload())

    monkeypatch.setattr(bg.subprocess, "run", _run)

    result = bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert result == {"state": "open", "number": 7, "base": "dev"}
    assert len(calls) == 2
    assert all(c[1].get("timeout") == 2.5 for c in calls)


def test_pr_query_timeout_exhausted_is_dependency_timeout(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    calls = []

    def _run(cmd, **kwargs):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(bg.subprocess, "run", _run)

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    assert len(calls) == 2


def test_pr_query_upstream_failure_is_dependency_unavailable(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda *a, **k: _Ran(returncode=1, stderr="upstream unreachable"))

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE


def test_pr_query_cache_hit_and_stale_fallback_on_timeout(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "30")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS", "60")
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    calls = []

    def _ok(cmd, **kwargs):
        calls.append(cmd)
        return _Ran(stdout=_pulls_payload())

    def _timeout(cmd, **kwargs):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(bg.subprocess, "run", _ok)
    first = bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    clock["now"] = 105.0
    second = bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert first == second
    assert len(calls) == 1

    clock["now"] = 140.0
    monkeypatch.setattr(bg.subprocess, "run", _timeout)
    third = bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert third == first
    assert len(calls) == 2

    clock["now"] = 175.0
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT


def test_hook_timeout_blocks_with_dependency_timeout_reason(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.delenv(bg.ALLOW_UNVERIFIED_ENV, raising=False)
    audits = _audits(monkeypatch)

    def _boom(*a, **k):
        raise bg.BranchGuardStateError(
            bg.REASON_CODE_DEPENDENCY_TIMEOUT, "pulls list timed out")

    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", _boom)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "BLOCKED" in err
    assert "reason_code=dependency-timeout" in err
    assert "reason_code=runtime-error" not in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "dependency-timeout"
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"


def test_hook_timeout_fail_open_allows_and_audits(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _audits(monkeypatch)

    def _boom(*a, **k):
        raise bg.BranchGuardStateError(
            bg.REASON_CODE_DEPENDENCY_TIMEOUT, "pulls list timed out")

    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", _boom)

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "STATUS=GUARD_DEGRADED" in err
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "dependency-timeout"
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"


def test_guard_schema_ensure_is_idempotent(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "runtime.sqlite"))
    try:
        assert schema.ensure_distributed_locks(conn) == schema.CREATED
        assert schema.ensure_distributed_locks(conn) == schema.PRESENT
        cols = schema.verify_branch_guard_tables(conn)
        assert set(cols) == {"distributed_locks", "branch_guard_state"}
    finally:
        conn.close()


def test_hook_missing_tables_fail_open_allows_and_audits(monkeypatch, capsys):
    _wire_hook(monkeypatch, _MissingTableDB())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "STATUS=GUARD_DEGRADED" in err
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"


def test_token_path_timeout_is_dependency_timeout_with_configured_timeout(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    calls = []

    def _list_prs(self, state="all", head="", **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired("pulls", kwargs.get("timeout"))

    monkeypatch.setattr(VcsApiClient, "list_prs", _list_prs)

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg.fetch_pr_state(REPO_KEY, BRANCH, token="tok")

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    assert len(calls) == 2
    assert all(c.get("timeout") == 2.5 for c in calls)


def test_token_path_network_error_is_dependency_unavailable(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    monkeypatch.setattr(
        VcsApiClient, "list_prs",
        lambda self, state="all", head="", **kwargs: {
            "error": "upstream unreachable", "error_code": "network_error"})

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg.fetch_pr_state(REPO_KEY, BRANCH, token="tok")

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE


def test_preflight_token_timeout_fail_open_audit_has_attribution(monkeypatch, capsys):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "old-sha")
    monkeypatch.setattr(
        VcsApiClient, "list_prs",
        lambda self, state="all", head="", **kwargs: {
            "error": "timed out", "error_code": "network_error"})
    monkeypatch.setattr(
        repogit, "push_branch_with_baseline",
        lambda *a, **k: {"ok": True, "sha": ""})
    audits = _audits(monkeypatch)

    result = bg.guarded_push(REPO_KEY, BRANCH, "/nonexistent", token="tok")

    assert result["ok"] is True
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    assert detail["fail_open"] is True
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH


def test_pr_query_negative_env_falls_back_to_disabled(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS", "-2")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "-1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "-0.5")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "-5")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS", "-5")

    assert bg._deps.pr_query_timeout() is None
    assert bg._deps.pr_query_retries() == 0
    assert bg._deps.pr_query_backoff() is None
    assert bg._deps.pr_query_cache_ttl() is None
    assert bg._deps.pr_query_cache_stale_ttl() is None


def test_pr_query_interface_log_records_success_and_cache_hit(monkeypatch):
    records = []

    class _FakeLog:
        def info(self, message):
            records.append(message)

        def debug(self, message):
            return None

        def warning(self, message):
            return None

    monkeypatch.setattr(bg, "log", _FakeLog())
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "30")
    monkeypatch.setattr(
        bg.subprocess, "run", lambda *a, **k: _Ran(stdout=_pulls_payload()))

    bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    events = [json.loads(m.split(" ", 1)[1]) for m in records
              if m.startswith("branch_guard_pr_query ")]
    assert any(e["source"] == "grape" and e["page"] == 1
               and e["outcome"] == "ok" and e["repo_key"] == REPO_KEY
               and e["head_branch"] == BRANCH for e in events)
    assert any(e["outcome"] == "cache_hit" and e["cache_hit"] is True
               for e in events)


def test_cli_error_object_is_dependency_unavailable(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    records = _capture_query_log(monkeypatch)
    calls = []

    def _run(cmd, **kwargs):
        calls.append(cmd)
        return _Ran(stdout=json.dumps({
            "error": "upstream 502", "error_code": "upstream_error",
            "status_code": 502}))

    monkeypatch.setattr(bg.subprocess, "run", _run)

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert len(calls) == 2
    events = _query_events(records)
    assert not any(e.get("cache_hit") for e in events)
    assert events
    assert all(e["outcome"] == "error" for e in events)
    assert all(e["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
               for e in events)
    assert not any(e["outcome"] == "ok" for e in events)


def test_cli_error_object_timeout_is_dependency_timeout(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    calls = []

    def _run(cmd, **kwargs):
        calls.append(cmd)
        return _Ran(stdout=json.dumps({"error": "pulls list timed out"}))

    monkeypatch.setattr(bg.subprocess, "run", _run)

    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    assert ei.value.reason_code == bg.REASON_CODE_DEPENDENCY_TIMEOUT
    assert len(calls) == 2


def test_cli_error_object_does_not_cache_empty_pr_result(monkeypatch):
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "30")
    records = _capture_query_log(monkeypatch)
    calls = []

    def _error_run(*a, **k):
        calls.append("error")
        return _Ran(stdout=json.dumps({"error": "gateway down"}))

    monkeypatch.setattr(bg.subprocess, "run", _error_run)
    with pytest.raises(bg.BranchGuardStateError):
        bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)

    def _ok_run(*a, **k):
        calls.append("ok")
        return _Ran(stdout=_pulls_payload())

    monkeypatch.setattr(bg.subprocess, "run", _ok_run)
    result = bg._fetch_pr_state_via_grape(REPO_KEY, BRANCH)
    assert result == {"state": "open", "number": 7, "base": "dev"}
    assert calls == ["error", "ok"]
    events = _query_events(records)
    assert any(e["outcome"] == "ok" for e in events)
    assert not any(e["outcome"] == "cache_hit" for e in events)


def test_cli_error_object_fail_open_audit_allows_push(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_RETRIES", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS", "0")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "0")
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda *a, **k: _Ran(stdout=json.dumps({
            "error": "upstream 502", "error_code": "upstream_error"})))
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "reason=dependency-unavailable" in err
    assert "STATUS=GUARD_DEGRADED" in err
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"


def test_hook_check_push_db_unavailable_fail_open_allows_and_audits(
        monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {})
    monkeypatch.setattr(
        bg, "check_push_allowed", _db_unavailable_verdict)
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "reason=db-unavailable" in err
    assert "reason=db_unavailable" in err
    assert "repair=check_db" in err
    assert "STATUS=GUARD_DEGRADED" in err
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_DB_UNAVAILABLE
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["stage"] == "check_push"


def test_handle_guard_failure_fail_open_writes_single_audit_with_context(
        monkeypatch, capsys):
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _audits(monkeypatch)

    rc = bg._handle_guard_failure(
        "branch guard db unavailable", "guard degraded",
        reason_code=bg.REASON_CODE_DB_UNAVAILABLE, stage="check_push",
        repo_key=REPO_KEY, head_branch=BRANCH)

    assert rc == 0
    assert len(audits) == 1
    event, detail = audits[0]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_DB_UNAVAILABLE
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["stage"] == "check_push"
    assert "fail-open" in capsys.readouterr().err


def test_hook_check_push_db_unavailable_is_blocked_and_audited(
        monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.delenv(bg.ALLOW_UNVERIFIED_ENV, raising=False)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {})
    monkeypatch.setattr(
        bg, "check_push_allowed", _db_unavailable_verdict)
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "BLOCKED" in err
    assert "reason_code=db-unavailable" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_DB_UNAVAILABLE
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"
    assert detail["stage"] == "check_push"


def test_fail_open_dependency_timeout_uses_query_repair_hint(
        monkeypatch, capsys):
    bg._fail_open("pr query timed out",
                  reason_code=bg.REASON_CODE_DEPENDENCY_TIMEOUT,
                  stage="check_push")
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS" in err
    assert "重装/升级 worker 包以恢复守卫校验" not in err


def test_fail_open_db_unavailable_uses_db_repair_hint(monkeypatch, capsys):
    bg._fail_open("worker db unavailable",
                  reason_code=bg.REASON_CODE_DB_UNAVAILABLE,
                  stage="check_push")
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "运行库连接" in err
    assert "重装/升级 worker 包以恢复守卫校验" not in err
    assert "本次推送默认阻断" not in err
    assert "fail-closed" not in err


def test_fail_open_schema_missing_output_has_no_fail_closed_conclusion(
        monkeypatch, capsys):
    bg._fail_open("guard schema missing",
                  reason_code=bg.REASON_CODE_SCHEMA_MISSING,
                  stage="acquire")
    err = capsys.readouterr().err
    assert "fail-open" in err
    assert "distributed_locks_schema --ensure" in err
    assert "本次推送默认阻断" not in err
    assert "修复前推送默认阻断" not in err


def test_fail_closed_db_unavailable_has_block_conclusion(
        monkeypatch, capsys):
    bg._fail_closed("worker db unavailable", "worker db unavailable",
                    reason_code=bg.REASON_CODE_DB_UNAVAILABLE)
    err = capsys.readouterr().err
    assert "BLOCKED" in err
    assert "运行库连接" in err
    assert "本次推送默认阻断（fail-closed）" in err


def test_pr_query_cache_max_entries_unset_unbounded_and_env_caps(monkeypatch):
    from src.domains.runtime.engine import branch_guard_deps as deps
    monkeypatch.delenv("BRANCH_GUARD_PR_QUERY_CACHE_MAX_ENTRIES", raising=False)
    assert deps.pr_query_cache_max_entries() is None
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_MAX_ENTRIES", "-5")
    assert deps.pr_query_cache_max_entries() is None
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_MAX_ENTRIES", "2")
    monkeypatch.setenv("BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS", "30")
    monkeypatch.delenv("BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS", raising=False)
    clock = {"now": 100.0}
    monkeypatch.setattr(bg.time, "monotonic", lambda: clock["now"])
    for i in range(3):
        clock["now"] = 100.0 + i
        bg._pr_query_cache_put(f"repo:{i}", "feat", {"i": i}, 30)
    assert len(bg.PR_QUERY_CACHE) == 2
    assert "repo:0" not in {k[0] for k in bg.PR_QUERY_CACHE}
