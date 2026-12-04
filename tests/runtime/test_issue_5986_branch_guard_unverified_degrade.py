"""Issue #5986：pre-push 分支守卫在 kernel port 未绑定（cannot-verify）时降级放行。

背景：pre-push 钩子是独立进程，未走进程启动装配，抢锁经 ``pipeline`` 端口时抛
``PortNotBound``。Issue #4218 曾把这种「守卫自身依赖不可用」默认 fail-closed 阻断，
导致未绑定仓库的普通 ``feat/*`` 分支 push 被系统性拒绝，只能靠
``BRANCH_GUARD_ALLOW_UNVERIFIED=1`` 绕过。

Issue #5986 固化：
1. port 未绑定 → 先 ``_ensure_guard_ports_bound`` 自动装配重试；仍不可用则降级放行
   （``ok=True, degraded=True, reason=guard_unverified_degraded``），并输出可区分告警；
2. port 已绑定但无租约 → 正常按无租约获取，放行且不标降级；
3. 真实租约冲突/漂移 → 仍 fail-closed，日志带 ``reason=branch_lease_rejected``。
"""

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
    """抢锁恒抛 PortNotBound（模拟钩子进程未装配 kernel port）。"""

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
    """端口已绑定、分支无租约：抢锁直接成功。"""

    def __init__(self):
        self._holder = "fake-lock-holder"

    def acquire_lock(self, *a, **k):
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


# ===================== 1. port 未绑定 → 自动装配后降级放行 =====================

def test_unbound_port_degrades_and_allows_push(monkeypatch, rec_warn):
    """自动装配仍失败时不再 fail-closed：ok+degraded，reason 可检索。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    _arm_unbound_port(monkeypatch)
    bound = []
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound",
                        lambda: bound.append(True) or False)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert bound, "must attempt the in-hook port assembly first"
    assert lease["ok"] is True and lease.get("degraded") is True
    assert lease["reason"] == "guard_unverified_degraded"
    assert lease["port"] == "pipeline"
    assert "guard_unverified_degraded" in lease["message"]
    assert f"repo_key={REPO_KEY}" in lease["message"]
    assert f"branch={BRANCH}" in lease["message"]
    joined = "\n".join(rec_warn.warnings)
    assert "guard_unverified_degraded" in joined
    assert REPO_KEY in joined and BRANCH in joined
    assert "port=pipeline" in joined


def test_unbound_port_hook_main_returns_zero(monkeypatch, capsys):
    """钩子层 port 未绑定 → 退出码 0（放行）并输出可区分告警。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    _arm_unbound_port(monkeypatch)
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "guard_unverified_degraded" in err
    assert "kernel port" in err and "pipeline" in err


def test_unbound_port_auto_bind_retry_succeeds(monkeypatch):
    """自动装配成功后重试即恢复正常租约，不标降级。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    fake = _arm_unbound_port(monkeypatch)
    calls = []

    def _bind():
        calls.append(True)
        return True

    # 首次抛 PortNotBound，装配后第二次成功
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
    """装配成功后重试抛出非 PortNotBound 真实故障 → 必须上抛，不得降级放行。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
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


# ===================== 2. port 已绑定但无租约 → 正常放行 =====================

def test_bound_port_no_lease_allows_push(monkeypatch, rec_warn):
    """端口可用且分支无历史租约：正常获取成功，不标降级、不出现 unverified。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLeaseLock())

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is True
    assert lease.get("degraded") is not True
    assert lease.get("reason") != "guard_unverified_degraded"
    assert not any("guard_unverified" in w for w in rec_warn.warnings)


# ===================== 3. 真实租约冲突/漂移 → 仍 fail-closed =====================

def test_real_lease_conflict_still_blocks(monkeypatch, capsys, rec_warn):
    """真实租约冲突仍拦截，日志带 reason=branch_lease_rejected，与降级路径区分。"""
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
    """远端漂移属真实拦截，日志带 branch_lease_rejected，不放行。"""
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