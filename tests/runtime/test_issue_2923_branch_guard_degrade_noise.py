import io
import logging
import sys

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-2923"
_VCS_PREFIX = "src.domains.runtime.vcs"


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


class _BlockVcsFinder:

    def find_spec(self, fullname, path=None, target=None):
        if fullname == _VCS_PREFIX or fullname.startswith(_VCS_PREFIX + "."):
            raise ModuleNotFoundError("No module named 'src.vcs'")


def _evict_vcs_modules(monkeypatch):
    for name in [n for n in list(sys.modules)
                 if n == _VCS_PREFIX or n.startswith(_VCS_PREFIX + ".")]:
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_missing_vcs_module_blocks_push_without_raw_importerror(
        monkeypatch, capsys):
    _evict_vcs_modules(monkeypatch)
    finder = _BlockVcsFinder()
    sys.meta_path.insert(0, finder)
    try:
        monkeypatch.setattr(bg, "acquire_branch_lease",
                            lambda *a, **k: {"ok": True})
        monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
        monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
        monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

        assert bg.hook_main([REPO_KEY]) == 1, "PR 查询失败必须 fail-closed"
    finally:
        sys.meta_path.remove(finder)

    err = capsys.readouterr().err
    block_lines = [line for line in err.splitlines() if "[branch-guard] BLOCKED" in line]
    assert len(block_lines) == 1, err
    assert "推送已阻断" in block_lines[0]
    assert "reason_code=dependency-unavailable" in block_lines[0]
    assert "No module named" not in err
    assert "src.vcs" not in err


def test_emit_alert_never_leaks_stored_exception_text(capsys):
    bg._emit_stage_degrade_alert(
        REPO_KEY,
        [{"stage": "workflow_scope", "error": "No module named 'src.vcs'"}])

    err = capsys.readouterr().err
    assert "No module named" not in err
    assert "src.vcs" not in err
    assert "分支守卫环节降级（workflow_scope）" in err
    assert "推送已放行" not in err


def test_server_side_stage_failure_keeps_warning(caplog):
    caplog.set_level(logging.DEBUG)
    bg._guard_stage_failed(
        "pr_query", "branch guard PR query failed: No module named src.vcs")

    warning_messages = [record.getMessage() for record in caplog.records
                        if record.levelno >= logging.WARNING]
    assert any("No module named src.vcs" in message for message in warning_messages)


def test_fail_closed_stderr_hides_raw_reason(capsys):
    bg._fail_closed(
        "branch guard dependency missing: src.lock (ModuleNotFoundError: "
        "No module named 'src.lock')",
        "分支守卫依赖缺失，推送已阻断",
        reason_code=bg.REASON_CODE_DEPENDENCY_UNAVAILABLE)

    err = capsys.readouterr().err
    assert "分支守卫依赖缺失" in err and "推送已阻断" in err
    assert "reason_code=dependency-unavailable" in err
    assert "No module named" not in err
    assert "ModuleNotFoundError" not in err
    assert "src.lock" not in err


def test_missing_hook_deps_returns_names_only(monkeypatch):
    real_import = bg.importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "src.kernel.lock":
            raise ModuleNotFoundError("No module named 'src.kernel.lock'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(bg.importlib, "import_module", fake_import)
    missing = bg._missing_hook_deps()
    assert missing == ["src.kernel.lock"]
    assert all("No module named" not in item for item in missing)


def test_hook_entry_code_hides_raw_exception(tmp_path):
    import subprocess

    code = bg._hook_entry_code(
        str(tmp_path), str(tmp_path / "does_not_exist.py"))
    assert "%r" not in code
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=False, input="", capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1, "守卫自身异常必须 fail-closed"
    assert "守卫自身异常" in proc.stderr
    assert "BLOCKED" in proc.stderr
    assert "reason_code=dependency-unavailable" in proc.stderr
    assert "FileNotFoundError" not in proc.stderr
    assert "No such file" not in proc.stderr
    assert "Traceback" not in proc.stderr
