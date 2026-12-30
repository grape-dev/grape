import io
import sqlite3
import threading

import pytest

from src.domains.runtime import lock_store
from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.schema_ddl import (
    BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-8240"


@pytest.fixture(autouse=True)
def _reset_lock_store(monkeypatch, tmp_path):
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "guard-locks.db"))
    monkeypatch.delenv(bg.ALLOW_UNVERIFIED_ENV, raising=False)
    lock_store.reset_degraded_state()
    monkeypatch.setattr(bg, "_repair_and_recheck_guard_deps", lambda: {
        "ok": True, "problems": [], "missing_modules": [], "missing_ports": []})
    yield
    lock_store.reset_degraded_state()


def _ref_line():
    return f"refs/heads/{BRANCH} local-sha refs/heads/{BRANCH} old-sha\n"


def _capture_audit(monkeypatch):
    audits = []
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    return audits


def _tables(conn):
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    return conn


def _wire_hook(monkeypatch, tmp_path, lock_obj, store_path=None):
    from src.kernel import session_manager as sm

    store_path = store_path or (tmp_path / "sessions.db")
    file_conn = _tables(sqlite3.connect(str(store_path)))
    file_conn.close()
    monkeypatch.setenv("DEVOPS_DB_PATH", str(store_path))
    monkeypatch.setattr(sm, "db", _tables(sqlite3.connect(":memory:")), raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: lock_obj)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg, "check_pushed_head_ref", lambda *a, **k: {
        "checked": False, "ok": True, "reason": "no_marker", "head_ref": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    return store_path


class _ReadonlyLock:
    _holder = "readonly-holder"

    def acquire_lock(self, *a, **k):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


class _DegradedBusyLock:
    _holder = "degraded-busy"

    def acquire_lock(self, *a, **k):
        lock_store.mark_degraded("attempt to write a readonly database",
                                 "OperationalError")
        return False

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


class _BusyLock:
    _holder = "busy-holder"

    def acquire_lock(self, *a, **k):
        return False

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def test_readonly_lock_store_with_explicit_switch_fails_open_with_audit(
        monkeypatch, capsys, tmp_path):
    store_path = _wire_hook(monkeypatch, tmp_path, _ReadonlyLock())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0

    err = capsys.readouterr().err
    assert "STATUS=GUARD_DEGRADED reason=lock_store_readonly" in err
    assert "reason_code=lock_store_readonly" in err
    assert "fail-open" in err
    assert f"lock_store_path={store_path}" in err
    assert "lock_store_backend=sqlite" in err
    assert "readonly_reason=" in err
    assert "fallback_path=" in err
    assert "修复指引:" in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["allow_switch"] == bg.ALLOW_UNVERIFIED_ENV
    assert detail["stage"] == "lock_store_readonly"
    assert detail["lock_store_path"] == str(store_path)
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]
    assert any(d.get("fail_open") is True and d.get("allow_result") == "fail_open"
               for _e, d in audits)


def test_readonly_lock_store_switch_rejects_non_truthy_value(
        monkeypatch, capsys, tmp_path):
    _wire_hook(monkeypatch, tmp_path, _ReadonlyLock())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "0")
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "STATUS=BLOCKED reason=lock_store_readonly" in err
    assert "推送已阻断" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"


def test_degraded_store_contention_blocks_as_conflict_even_with_switch(
        monkeypatch, capsys, tmp_path):
    _wire_hook(monkeypatch, tmp_path, _DegradedBusyLock())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "guard_lease_rejected" in err
    assert "租约冲突" in err
    assert "STATUS=BLOCKED reason=branch_locked" in err
    assert "GUARD_DEGRADED" not in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "guard_lease_rejected"
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"


def test_real_lease_conflict_blocks_even_with_switch(
        monkeypatch, capsys, tmp_path):
    _wire_hook(monkeypatch, tmp_path, _BusyLock())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "guard_lease_rejected" in err
    assert "STATUS=BLOCKED reason=branch_locked" in err
    assert "GUARD_DEGRADED" not in err


def test_remote_drift_blocks_even_with_switch(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "check_pushed_head_ref", lambda *a, **k: {
        "checked": False, "ok": True, "reason": "no_marker", "head_ref": ""})
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {})
    monkeypatch.setattr(bg, "check_workflow_scope_push", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(
        bg, "check_push_allowed",
        lambda *a, **k: {"allowed": False, "reason": "remote_drift",
                         "reason_code": "guard_remote_drift",
                         "message": "远端已漂移，请先 fetch/rebase"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "远端已漂移" in err
    assert "GUARD_DEGRADED" not in err


def test_head_ref_mismatch_blocks_even_with_switch(monkeypatch, capsys):
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    monkeypatch.setattr(
        bg, "check_pushed_head_ref",
        lambda *a, **k: {"checked": True, "ok": False,
                         "reason": "head_ref_mismatch",
                         "head_ref": "feat/other",
                         "message": "本地分支与 PR 目标分支不一致"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "本地分支与 PR 目标分支不一致" in err
    assert "GUARD_DEGRADED" not in err


def test_branch_lease_readonly_with_switch_fails_open_with_audit(
        monkeypatch, tmp_path):
    store_path = _wire_hook(monkeypatch, tmp_path, _ReadonlyLock())
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _capture_audit(monkeypatch)

    with bg.branch_lease(REPO_KEY, BRANCH, task_id="t1") as lease:
        assert lease["ok"] is True
        assert lease["allowed"] is True
        assert lease["fail_open"] is True
        assert lease["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
        assert lease["lock_store_path"] == str(store_path)
        assert lease["lock_store_backend"] == "sqlite"
        assert lease["readonly_reason"]
        assert lease["repair_action"]
        assert lease["fallback_path"]

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["lock_store_path"] == str(store_path)
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]


def test_guarded_push_readonly_with_switch_fails_open_and_audits(
        monkeypatch, tmp_path):
    store_path = str(tmp_path / "sessions.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", store_path)
    lock_store.mark_degraded("attempt to write a readonly database",
                             "OperationalError")
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "remote-sha")
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})
    pushed = []

    def _push(*a, **k):
        pushed.append((a, k))
        return {"ok": True, "sha": "new-sha"}

    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit.push_branch_with_baseline", _push)

    got = bg.guarded_push(REPO_KEY, BRANCH, "/tmp", token="t")

    assert got["ok"] is True
    assert got["fail_open"] is True
    assert got["degraded"] is True
    assert got["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert got["lock_store_path"] == store_path
    assert got["lock_store_backend"] == "sqlite"
    assert got["readonly_reason"]
    assert got["repair_action"]
    assert got["fallback_path"]
    assert len(pushed) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["lock_store_path"] == store_path
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]


def test_guarded_push_readonly_blocked_propagates_diagnostics_to_audit(
        monkeypatch, tmp_path):
    store_path = str(tmp_path / "sessions.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", store_path)
    lock_store.mark_degraded("attempt to write a readonly database",
                             "OperationalError")
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "remote-sha")
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})

    got = bg.guarded_push(REPO_KEY, BRANCH, "/tmp", token="t")

    assert got["ok"] is False
    assert got["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert got["lock_store_path"] == store_path
    assert got["lock_store_backend"] == "sqlite"
    assert got["readonly_reason"]
    assert got["repair_action"]
    assert got["fallback_path"]
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["lock_store_path"] == store_path
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]


def test_repush_guarded_push_readonly_with_switch_fails_open_and_audits(
        monkeypatch, tmp_path):
    from src.domains.runtime.engine import repogit

    store_path = str(tmp_path / "sessions.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", store_path)
    lock_store.mark_degraded("attempt to write a readonly database",
                             "OperationalError")
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})
    recorded = []
    monkeypatch.setattr(bg, "record_remote_sha",
                        lambda *a, **k: recorded.append(a))
    pushed = []

    class _OK:
        returncode = 0

    def _run_git(cmd, **kw):
        pushed.append(cmd)
        return _OK()

    monkeypatch.setattr(repogit, "_run_git", _run_git)

    out, err = repogit._repush_guarded_push(
        base=".", url="https://example/repo.git", head_sha="h",
        target_branch=BRANCH, remote_tip="r", token="t",
        repo_key=REPO_KEY, dry_run=False)

    assert err is None
    assert out["ok"] is True
    assert out["pushed"] is True
    assert out["fail_open"] is True
    assert out["degraded"] is True
    assert out["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert out["lock_store_path"] == store_path
    assert out["lock_store_backend"] == "sqlite"
    assert out["readonly_reason"]
    assert out["repair_action"]
    assert out["fallback_path"]
    assert recorded == []
    assert len(pushed) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "fail_open"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["lock_store_path"] == store_path
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]


def test_repush_guarded_push_readonly_blocked_propagates_diagnostics_to_audit(
        monkeypatch, tmp_path):
    from src.domains.runtime.engine import repogit

    store_path = str(tmp_path / "sessions.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", store_path)
    lock_store.mark_degraded("attempt to write a readonly database",
                             "OperationalError")
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})

    def _no_push(*a, **k):
        raise AssertionError("repush must not push when blocked")

    monkeypatch.setattr(repogit, "_run_git", _no_push)

    out, err = repogit._repush_guarded_push(
        base=".", url="https://example/repo.git", head_sha="h",
        target_branch=BRANCH, remote_tip="r", token="t",
        repo_key=REPO_KEY, dry_run=False)

    assert out is None
    assert err[0] == "guard_blocked"
    assert err[2] == bg.REASON_CODE_LOCK_STORE_READONLY
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["lock_store_path"] == store_path
    assert detail["lock_store_backend"] == "sqlite"
    assert detail["readonly_reason"]
    assert detail["repair_action"]
    assert detail["fallback_path"]



def test_lock_store_diagnostics_exposes_structured_fields_and_writable_guidance(
        tmp_path):
    diag = lock_store.diagnostics(
        reason="attempt to write a readonly database",
        exception_type="OperationalError",
        path=str(tmp_path / "sessions.db"))
    for key in ("lock_store_path", "lock_store_backend", "readonly_reason",
                "repair_action", "fallback_path"):
        assert key in diag
    assert diag["lock_store_backend"] == "sqlite"

    fs_repair = lock_store.repair_action(
        lock_store.READONLY_CAUSE_FILESYSTEM, "/var/lib/grape/data/sessions.db")
    assert "重新挂载为可写" in fs_repair
    assert "DEVOPS_DB_PATH" in fs_repair
    assert "GRAPE_BRANCH_GUARD_LOCK_DB" in fs_repair
    perm_repair = lock_store.repair_action(
        lock_store.READONLY_CAUSE_PERMISSION, "/var/lib/grape/data/sessions.db")
    assert "chown/chmod u+rw" in perm_repair
    assert "DEVOPS_DB_PATH" in perm_repair
    assert "GRAPE_BRANCH_GUARD_LOCK_DB" in perm_repair
