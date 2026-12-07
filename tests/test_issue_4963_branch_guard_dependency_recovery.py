"""Issue #4963：branch-guard 依赖故障可判定 + 安全前提受控降级 + 审计。

覆盖：
- kernel port `pipeline` 未绑定 → 原因码/故障类别可判定，错误含恢复指引与安全前提；
- 真实 lease 校验失败（branch_locked）仍按 validation_failure 阻断，不被误分类；
- 显式降级开关仅在「被推分支名与守卫锚点一致」时生效，否则继续 fail-closed；
- 受控降级放行写审计；钩子顶层兜底的 cannot-verify 同口径。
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
    """AC1/AC2：端口未绑定 → 原因码 + infra 分类 + 可执行恢复/安全前提说明。"""
    monkeypatch.delenv(bg.UNVERIFIED_ALLOW_ENV, raising=False)
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_INFRA_PORT_UNBOUND
    assert lease["fault_class"] == bg.FAULT_CLASS_INFRA
    assert lease["port"] == "pipeline"
    msg = lease["message"]
    assert bg.REASON_CODE_INFRA_PORT_UNBOUND in msg
    assert "fail-closed" in msg
    assert bg.UNVERIFIED_ALLOW_ENV in msg
    assert "安全前提" in msg
    assert "install-worker" in msg or "重装" in msg
    assert "审计" in msg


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
    assert lease["reason_code"] == bg.REASON_CODE_INFRA_PORT_UNBOUND
    assert "anchor_missing" in lease["message"]


def test_degraded_allow_blocked_when_anchor_sha_empty(monkeypatch):
    """AC3：锚点存在但 anchor sha 为空（该分支从未真正校验）→ 继续阻断。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(
        bg, "load_lease_state",
        lambda *a, **k: _anchor_state(sha=""))
    _arm_unbound(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert "anchor_sha_missing" in lease["message"]


def test_degraded_allow_when_anchor_matches_and_audited(monkeypatch, capsys):
    """AC3：分支名与锚点一致 → 受控降级放行 + 审计记录 + 原因码。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_unbound(monkeypatch)
    audited = []
    monkeypatch.setattr(bg, "_audit_degraded_allow",
                        lambda *a, **k: audited.append(a))

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is True and lease.get("degraded") is True
    assert lease["reason_code"] == bg.REASON_CODE_DEGRADED_ALLOWED
    assert lease["safety_precondition"] == "anchor_match"
    assert audited and audited[0][0] == REPO_KEY and audited[0][1] == BRANCH
    err = capsys.readouterr().err
    assert "审计" in err and "受控降级" in err


def test_degraded_allow_writes_real_mgmt_audit_event(monkeypatch, capsys):
    """AC3：受控降级走真实 mgmt_public.log_audit 写入路径（不桩 _audit_degraded_allow）。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: _anchor_state())
    _arm_unbound(monkeypatch)
    from src.domains.mgmt import public as mgmt_public
    calls = []
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda *a, **k: calls.append((a, k)))

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is True and lease.get("degraded") is True
    assert calls, "expected real mgmt_public.log_audit write"
    args, kwargs = calls[0]
    assert args[0] == bg.BRANCH_GUARD_DEGRADED_AUDIT_EVENT
    detail = kwargs["detail"]
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH
    assert detail["port"] == "pipeline"
    assert detail["fault_class"] == bg.FAULT_CLASS_INFRA
    assert detail["stage"] == "acquire"


def test_degraded_audit_failure_falls_back_to_structured_log(monkeypatch, capsys):
    """AC3：审计写入异常不阻断 push，降级为结构化 WARNING 日志留痕。"""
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

    assert lease["ok"] is True and lease.get("degraded") is True
    assert any("audit write failed" in m for m in logged)
    assert any("degraded push allowed (audit)" in m for m in logged)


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
    assert bg.REASON_CODE_INFRA_PORT_UNBOUND in err


def test_degraded_audit_event_is_registered():
    """AC3：受控降级审计事件必须登记在白名单，否则 log_audit 会静默丢弃。"""
    from src.domains.mgmt.auth import audit
    assert bg.BRANCH_GUARD_DEGRADED_AUDIT_EVENT in audit.EVENT_TYPES


def test_hook_top_level_cannot_verify_allowed_with_anchor_and_audited(monkeypatch, capsys):
    """AC3：钩子顶层兜底在安全前提下受控降级放行并写审计。"""
    monkeypatch.setenv(bg.UNVERIFIED_ALLOW_ENV, "1")
    monkeypatch.setattr(bg, "load_lease_state",
                        lambda *a, **k: _anchor_state(sha="old-sha"))
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", _raise_port_not_bound)
    audited = []
    monkeypatch.setattr(bg, "_audit_degraded_allow",
                        lambda *a, **k: audited.append(a))
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert bg.REASON_CODE_DEGRADED_ALLOWED in err
    assert audited and audited[0][1] == BRANCH
