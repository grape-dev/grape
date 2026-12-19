"""Issue #4963：branch-guard 依赖故障可判定 + 审计（Issue #7595 起无放行通道）。

覆盖：
- kernel port `pipeline` 未绑定 → 原因码/故障类别可判定，错误含恢复指引与自检清单；
- 真实 lease 校验失败（branch_locked）仍按 validation_failure 阻断，不被误分类；
- 依赖不可用（含存在守卫锚点时）一律非成功态，不受任何环境变量放行；
- 阻断写审计（fail_open=false）；钩子顶层兜底的 cannot-verify 同口径。
"""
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
    """租约 lock 桩：抢锁抛 PortNotBound（模拟钩子进程未装配 kernel port）。"""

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
    """租约 lock 桩：锁被其它任务占用（真实 lease 校验失败，非依赖故障）。"""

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
    """AC1/AC2：端口未绑定 → 原因码 + infra 分类 + 可执行恢复指引。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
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
    """AC1：真实 lease 校验失败不得被归类为依赖故障。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_busy(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason"] == "branch_locked"
    assert lease["reason_code"] == bg.REASON_CODE_LEASE_REJECTED
    assert lease["fault_class"] == bg.FAULT_CLASS_VALIDATION


def test_degraded_allow_blocked_without_anchor(monkeypatch):
    """AC3：即便设置放行开关，无守卫锚点也继续 fail-closed。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {})
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert "dependency-not-assembled" in lease["message"]


def test_degraded_allow_blocked_when_anchor_sha_empty(monkeypatch):
    """AC3：锚点存在但 anchor sha 为空（该分支从未真正校验）→ 继续阻断。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(
        bg, "load_lease_state",
        lambda *a, **k: _anchor_state(sha=""))
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE


def test_unverified_lease_blocked_even_with_anchor(monkeypatch, capsys):
    """锚点存在也不放行：依赖不可用一律非成功态，且不写降级放行审计。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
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
    """AC3：阻断走真实 mgmt_public.log_audit 写入路径（不桩审计函数）。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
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
    """AC3：审计写入异常不影响判定，降级为结构化 WARNING 日志留痕。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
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
    """AC3：钩子顶层兜底的 cannot-verify 无锚点时设置开关也阻断。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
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
    """AC3：钩子顶层兜底即便分支有守卫锚点也阻断，并写非成功审计。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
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
