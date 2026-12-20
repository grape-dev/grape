"""Issue #7056：分支守卫输出区分 fail-open 跳过与真实校验通过。

fail-open 跳过与正常通过都 exit 0，独立标记用于区分是否执行了校验。
"""
import io

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "topic/issue-7056"
_PUSH_INPUT = f"refs/heads/{BRANCH} {'a' * 40} refs/heads/{BRANCH} {'b' * 40}\n"


def test_fail_open_path_prints_skipped_not_passed(monkeypatch, capsys):
    def _boom(argv):
        raise RuntimeError("guard exploded")

    monkeypatch.setattr(bg, "_hook_main", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(""))
    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "guard=fail-open (skipped)" in err
    assert "guard=passed" not in err


def test_no_passed_marker_when_no_branch_checked(monkeypatch, capsys):
    monkeypatch.setattr(bg, "_hook_main", lambda argv: 0)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(""))
    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "guard=passed" not in err
    assert "guard=fail-open (skipped)" not in err


def _run_real_hook(monkeypatch, capsys, *, workflow, lease=None, degraded=None):
    monkeypatch.setattr(bg, "_missing_hook_deps", lambda: [])
    monkeypatch.setattr(bg, "_initial_expected", lambda *a, **k: None)
    monkeypatch.setattr(bg, "acquire_branch_lease",
                        lambda *a, **k: lease or {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_hook_repo_dir", lambda: "")
    if degraded is not None:
        monkeypatch.setattr(bg, "_degraded_verify_allowed", lambda *a, **k: degraded)
    monkeypatch.setattr(bg, "check_workflow_scope_push", lambda *a, **k: workflow)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg, "check_push_allowed", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(bg, "record_pending_push", lambda *a, **k: {})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_PUSH_INPUT))
    assert bg.hook_main([REPO_KEY]) == 0
    return capsys.readouterr().err


def test_workflow_scope_unknown_still_emits_passed(monkeypatch, capsys):
    err = _run_real_hook(monkeypatch, capsys, workflow={
        "allowed": True, "reason": "workflow_scope_unknown", "message": "scope unknown"})
    assert "guard=passed" in err
    assert "guard=fail-open (skipped)" not in err


def test_degraded_verify_still_emits_fail_open(monkeypatch, capsys):
    err = _run_real_hook(
        monkeypatch, capsys,
        workflow={"allowed": True, "reason": "workflow_scope_unknown", "message": "scope unknown"},
        lease={"ok": False, "reason": "guard_unverified"},
        degraded=(True, ""))
    assert "guard=fail-open (skipped)" in err
    assert "guard=passed" not in err