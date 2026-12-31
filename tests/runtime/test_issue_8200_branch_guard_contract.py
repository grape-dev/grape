import io
import os

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-8200"


def _ref_line(local="a" * 40, remote="b" * 40):
    return f"refs/heads/{BRANCH} {local} refs/heads/{BRANCH} {remote}\n"


def _audits(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    out = []
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: out.append((event_type, kw.get("detail"))))
    return out


def _wire_runtime_type_error(monkeypatch):
    monkeypatch.setattr(bg, "_repair_and_recheck_guard_deps",
                        lambda: {"ok": True})
    monkeypatch.setattr(bg, "check_pushed_head_ref",
                        lambda *a, **k: {"checked": False})
    monkeypatch.setattr(bg, "acquire_branch_lease",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "check_workflow_scope_push",
                        lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(
        bg, "load_lease_state",
        lambda *a, **k: {"expected_remote_sha": "c" * 40})
    monkeypatch.setattr(
        bg, "_ancestor_relation",
        lambda ancestor, descendant, repo_dir="": None)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))


def test_ancestor_relation_contract_covers_signature_and_callers(monkeypatch):
    assert bg.ancestor_relation_contract_violations() == []

    scanned = bg._contract_scan_files()
    assert any(p.endswith("issue_closed_autoclose.py") for p in scanned)
    assert any(p.endswith("qa_review_dispatch_guard.py") for p in scanned)

    old_sig = lambda ancestor, descendant, repo_dir="": None
    monkeypatch.setattr(bg, "_ancestor_relation", old_sig)
    violations = bg.ancestor_relation_contract_violations()
    assert any("definition" in v for v in violations)
    assert any("repo_key" in v for v in violations)


def test_ancestor_relation_contract_binds_cross_module_callers(tmp_path, monkeypatch):
    consumer = tmp_path / "consumer.py"
    consumer.write_text("def f():\n    _ancestor_relation('a')\n",
                        encoding="utf-8")
    monkeypatch.setattr(bg, "_contract_scan_files", lambda: [str(consumer)])
    violations = bg.ancestor_relation_contract_violations()
    assert any(str(consumer) in v for v in violations)


def test_hook_template_version_validation_checks_rendered_hook():
    content = bg.render_pre_push_hook_content("/tmp", "gitcode:owner/repo")
    bg.assert_hook_template_version(content)
    lines = [ln for ln in content.splitlines()
             if ln.startswith("# hook-template-version:")]
    assert len(lines) == 1
    tampered = content.replace(lines[0], "# hook-template-version: 1999-01")
    with pytest.raises(RuntimeError):
        bg.assert_hook_template_version(tampered)


def test_worker_package_and_install_check_hook_contract():
    import inspect
    from src.kernel import worker_package as wp
    with open("scripts/install-worker.sh", encoding="utf-8") as fh:
        install_script = fh.read()
    # B3: kernel (worker_package verify subprocess) must not depend on
    # src.domains; contract verification is initiated by the install script.
    assert "assert_ancestor_relation_contract" not in inspect.getsource(
        wp._verify_hook_dep_closure)
    assert "assert_hook_template_version" not in inspect.getsource(
        wp._verify_hook_dep_closure)
    assert "src.domains.runtime.engine.branch_guard" not in inspect.getsource(
        wp._verify_hook_dep_closure)
    assert "assert_ancestor_relation_contract" in install_script
    assert "assert_hook_template_version" in install_script
    # CS1-17: the install smoke check must not self-compare the constant
    # against its own concatenation; the real artifact is verified instead.
    assert 'HOOK_VERSION_LINE != "# hook-template-version: "' not in install_script


def test_generated_pre_push_hook_version_line_matches_template_constant(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = os.path.join(bg._hooks_dir(str(repo)), "pre-push")
    with open(hook, encoding="utf-8") as fh:
        content = fh.read()
    expected_line = f"# hook-template-version: {bg.HOOK_TEMPLATE_VERSION}"
    assert bg.HOOK_VERSION_LINE == expected_line
    version_lines = [ln for ln in content.splitlines()
                     if ln.startswith("# hook-template-version:")]
    assert version_lines == [expected_line]


def test_hook_main_runtime_type_error_is_blocked_with_structured_alert(
        monkeypatch, capsys):
    _wire_runtime_type_error(monkeypatch)
    monkeypatch.delenv(bg.ALLOW_UNVERIFIED_ENV, raising=False)
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "reason_code=runtime-error" in err
    assert "exception_type=TypeError" in err
    assert "stage=hook_fallback" in err
    assert "重装/升级 worker" in err
    event, detail = audits[-1]
    assert event == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    assert detail["reason_code"] == bg.REASON_CODE_RUNTIME_ERROR
    assert detail["exception_type"] == "TypeError"
    assert detail["stage"] == "hook_fallback"
    assert detail["fail_open"] is False


def test_hook_main_runtime_type_error_fail_open_when_configured(
        monkeypatch, capsys):
    _wire_runtime_type_error(monkeypatch)
    monkeypatch.setenv(bg.ALLOW_UNVERIFIED_ENV, "1")
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert "guard=fail-open" in err
    assert "reason_code=runtime-error" in err
    assert "exception_type=TypeError" in err
    assert "stage=hook_fallback" in err
    assert "STATUS=GUARD_DEGRADED" in err
    event, detail = audits[-1]
    assert event == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    assert detail["reason_code"] == bg.REASON_CODE_RUNTIME_ERROR
    assert detail["exception_type"] == "TypeError"
    assert detail["stage"] == "hook_fallback"
    assert detail["fail_open"] is True
