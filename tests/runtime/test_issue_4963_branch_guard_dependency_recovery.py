import io

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-4963"


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


def _anchor_state(branch=BRANCH, sha="anchor-sha"):
    return {"repo_key": REPO_KEY, "head_branch": branch,
            "expected_remote_sha": sha}


class _UnboundPortLock:

    def __init__(self):
        self._holder = "fake-lock-holder"

    def _raise(self):
        from src.kernel.ports._base import PortNotBound
        raise PortNotBound("pipeline")

    def acquire_lock(self, *a, **k):
        self._raise()

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


class _BusyLock:

    _holder = "fake-lock-holder"

    def acquire_lock(self, *a, **k):
        return False

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _arm_unbound(monkeypatch):
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _UnboundPortLock())


def _arm_busy(monkeypatch):
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _BusyLock())
    monkeypatch.setattr(bg, "_peek_holder", lambda *a, **k: ("other-task:123", 0))


def _raise_port_not_bound(*a, **k):
    from src.kernel.ports._base import PortNotBound
    raise PortNotBound("pipeline")


def test_port_unbound_returns_infra_reason_code_and_recovery(monkeypatch, capsys):
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert lease["fault_class"] == bg.FAULT_CLASS_INFRA
    assert lease["port"] == "pipeline"
    msg = lease["message"]
    assert bg.REASON_CODE_DEPENDENCY_UNAVAILABLE in msg
    assert "fail-closed" in msg
    assert "install-worker" in msg or "重装" in msg
    assert "审计" in msg
    assert "自检清单" in msg


def test_real_lease_conflict_is_validation_failure_not_infra(monkeypatch):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_busy(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason"] == "branch_locked"
    assert lease["reason_code"] == bg.REASON_CODE_LEASE_REJECTED
    assert lease["fault_class"] == bg.FAULT_CLASS_VALIDATION


def test_dependency_unavailable_blocked_without_anchor(monkeypatch):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {})
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert "dependency-not-assembled" in lease["message"]


def test_dependency_unavailable_blocked_when_anchor_sha_empty(monkeypatch):
    monkeypatch.setattr(
        bg, "load_lease_state",
        lambda *a, **k: _anchor_state(sha=""))
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE


def test_unverified_lease_blocked_even_with_anchor(monkeypatch, capsys):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_unbound(monkeypatch)
    written = []
    monkeypatch.setattr(bg, "_audit_fail_open",
                        lambda alert: written.append(alert))

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False and lease.get("degraded") is True
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert written and written[0]["fail_open"] is False
    assert written[0]["allow_result"] == bg.ALLOW_RESULT_BLOCKED


def test_unverified_block_writes_real_mgmt_audit_event(monkeypatch, capsys):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_unbound(monkeypatch)
    from src.domains.mgmt import public as mgmt_public
    calls = []
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda *a, **k: calls.append((a, k)))

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False and lease.get("degraded") is True
    assert calls, "expected real mgmt_public.log_audit write"
    args, kwargs = calls[0]
    assert args[0] == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    detail = kwargs["detail"]
    assert detail["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert detail["fail_open"] is False
    assert detail["stage"] == "acquire"


def test_block_audit_failure_falls_back_to_structured_log(monkeypatch, capsys):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_unbound(monkeypatch)
    from src.domains.mgmt import public as mgmt_public

    def _boom(*a, **k):
        raise RuntimeError("audit db down")

    monkeypatch.setattr(mgmt_public, "log_audit", _boom)
    logged = []
    monkeypatch.setattr(bg.log, "warning", lambda message: logged.append(message))

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False and lease.get("degraded") is True
    assert any("branch guard blocked" in m for m in logged)


def test_hook_top_level_cannot_verify_blocked_without_anchor(monkeypatch, capsys):
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {})
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", _raise_port_not_bound)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "pipeline" in err
    assert bg.REASON_CODE_DEPENDENCY_UNAVAILABLE in err


def test_hook_top_level_cannot_verify_blocked_with_anchor(monkeypatch, capsys):
    monkeypatch.setattr(bg, "load_lease_state",
                        lambda *a, **k: _anchor_state(sha="old-sha"))
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", _raise_port_not_bound)
    written = []
    monkeypatch.setattr(bg, "_audit_fail_open",
                        lambda alert: written.append(alert))
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert bg.REASON_CODE_DEPENDENCY_UNAVAILABLE in err
    assert "推送已阻断" in err
    assert written and all(a["fail_open"] is False for a in written)
