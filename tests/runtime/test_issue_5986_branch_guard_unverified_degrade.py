
import io

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-5986"


class _LogRecorder:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *a, **k):
        self.warnings.append(msg % a if a else msg)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture
def rec_warn(monkeypatch):
    recorder = _LogRecorder()
    monkeypatch.setattr(bg, "log", recorder)
    return recorder


def _clear_guard_state():
    from src.kernel.session_manager import db

    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_guard_state():
    _clear_guard_state()
    yield
    _clear_guard_state()


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


class _UnboundPortLock:

    def __init__(self):
        self._holder = "fake-lock-holder"
        self.calls = 0

    def _raise(self):
        from src.kernel.ports._base import PortNotBound
        raise PortNotBound("pipeline")

    def acquire_lock(self, *a, **k):
        self.calls += 1
        self._raise()

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _arm_unbound_port(monkeypatch):
    fake = _UnboundPortLock()
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: fake)
    return fake


class _FreeLeaseLock:

    def __init__(self):
        self._holder = "fake-lock-holder"

    def acquire_lock(self, *a, **k):
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None



def test_unbound_port_fails_closed_after_assembly(monkeypatch, rec_warn):
    _arm_unbound_port(monkeypatch)
    bound = []
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound",
                        lambda: bound.append(True) or False)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert bound, "must attempt the in-hook port assembly first"
    assert lease["ok"] is False
    assert lease["reason"] == "guard_unverified"
    assert lease["code"] == bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED
    assert lease["port"] == "pipeline"
    assert "dependency-not-assembled" in lease["message"]
    assert "会话内自检清单" in lease["message"]


def test_unbound_port_hook_main_blocks_without_degrade(monkeypatch, capsys):
    _arm_unbound_port(monkeypatch)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "dependency-not-assembled" in err
    assert "kernel port" in err and "pipeline" in err
    assert "reason_code=dependency-unavailable" in err


def test_unbound_port_auto_bind_retry_succeeds(monkeypatch):
    fake = _arm_unbound_port(monkeypatch)
    calls = []

    def _bind():
        calls.append(True)
        return True

    state = {"failed": False}

    def _acquire(*a, **k):
        if not state["failed"]:
            state["failed"] = True
            fake._raise()
        return True

    monkeypatch.setattr(fake, "acquire_lock", _acquire)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", _bind)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert calls, "must assemble ports before retrying"
    assert lease["ok"] is True
    assert lease.get("degraded") is not True


def test_retry_real_failure_is_not_downgraded(monkeypatch, rec_warn):
    fake = _arm_unbound_port(monkeypatch)
    state = {"failed": False}

    def _acquire(*a, **k):
        if not state["failed"]:
            state["failed"] = True
            fake._raise()
        raise RuntimeError("database is locked")

    monkeypatch.setattr(fake, "acquire_lock", _acquire)
    monkeypatch.setattr(fake, "renew_lock", lambda *a, **k: False)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)

    with pytest.raises(RuntimeError, match="database is locked"):
        bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert not any("guard_unverified" in w for w in rec_warn.warnings)



def test_bound_port_no_lease_allows_push(monkeypatch, rec_warn):
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLeaseLock())

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is True
    assert lease.get("degraded") is not True
    assert lease.get("reason") != "guard_unverified_degraded"
    assert not any("guard_unverified" in w for w in rec_warn.warnings)



def test_real_lease_conflict_still_blocks(monkeypatch, capsys, rec_warn):
    monkeypatch.setattr(
        bg, "acquire_branch_lease",
        lambda *a, **k: {"ok": False, "reason": "branch_locked",
                         "message": "分支被他人占用"})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "分支被他人占用" in err
    joined = "\n".join(rec_warn.warnings)
    assert "branch_lease_rejected" in joined
    assert "guard_unverified_degraded" not in joined


def test_remote_drift_still_blocks_with_rejected_reason(monkeypatch, capsys, rec_warn):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {})
    monkeypatch.setattr(bg, "check_workflow_scope_push", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(
        bg, "check_push_allowed",
        lambda *a, **k: {"allowed": False, "reason": "remote_drift",
                         "message": "远端已漂移，请重新 fetch"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "远端已漂移" in err
    joined = "\n".join(rec_warn.warnings)
    assert "branch_lease_rejected" in joined and "remote_drift" in joined
