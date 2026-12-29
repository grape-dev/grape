import os
import subprocess
import sys
import textwrap

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_PUSH_INPUT = "refs/heads/feat/x abc123 refs/heads/feat/x 000\n"


def _clean_env(**extra):
    env = os.environ.copy()
    for key in ("GRAPE_LOG_QUIET", "GRAPE_LOG_STDERR_LEVEL",
                "LOG_LEVEL", "PYTHONPATH", "BRANCH_GUARD_ALLOW_UNVERIFIED"):
        env.pop(key, None)
    env.update(extra)
    return env


def _run_py(code, *, env=None, input_text=None):
    return subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env or _clean_env(),
        input=input_text, text=True, capture_output=True, timeout=120)


def test_config_quiet_suppresses_platform_stderr_but_keeps_guard_lines():
    code = (
        "import sys, logging\n"
        "from src.kernel.config import log\n"
        "log.info('schema self-check: probe-info')\n"
        "log.warning('grape_accounts table not yet created, skipping backfill')\n"
        "logging.getLogger('src.api.contracts_wiring').warning(\n"
        "    'port candidate probe failed to load')\n"
        "log.error('probe-error-visible')\n"
        "sys.stderr.write('[branch-guard] guard=passed\\n')\n"
    )
    r = _run_py(code, env=_clean_env(GRAPE_LOG_QUIET="1"))
    assert r.returncode == 0, r.stderr
    assert "[branch-guard] guard=passed" in r.stderr
    assert "probe-error-visible" in r.stderr
    assert "schema self-check: probe-info" not in r.stderr
    assert "grape_accounts table not yet created" not in r.stderr
    assert "port candidate probe failed to load" not in r.stderr


def test_config_stderr_level_explicitly_overrides_quiet():
    code = (
        "from src.kernel.config import log\n"
        "log.info('probe-info-hidden')\n"
        "log.warning('probe-warning-visible')\n"
        "log.error('probe-error-visible')\n"
    )
    r = _run_py(code, env=_clean_env(
        GRAPE_LOG_QUIET="1", GRAPE_LOG_STDERR_LEVEL="WARNING"))
    assert r.returncode == 0, r.stderr
    assert "probe-info-hidden" not in r.stderr
    assert "probe-warning-visible" in r.stderr
    assert "probe-error-visible" in r.stderr


def test_import_chain_noise_is_silenced_under_quiet(tmp_path):
    code = (
        "from src.api import contracts_wiring as cw\n"
        "cw.ensure_bound()\n"
        "import src.kernel.session_manager\n"
        "print('IMPORT_OK')\n"
    )
    noisy = _run_py(code, env=_clean_env(
        DEVOPS_DB_PATH=str(tmp_path / "noisy.db")))
    assert noisy.returncode == 0, noisy.stderr
    assert "IMPORT_OK" in noisy.stdout
    assert "schema self-check:" in noisy.stderr or "port candidate" in noisy.stderr

    quiet = _run_py(code, env=_clean_env(
        GRAPE_LOG_QUIET="1", DEVOPS_DB_PATH=str(tmp_path / "quiet.db")))
    assert quiet.returncode == 0, quiet.stderr
    assert "IMPORT_OK" in quiet.stdout
    assert "schema self-check:" not in quiet.stderr
    assert "grape_accounts table not yet created" not in quiet.stderr
    assert "port candidate" not in quiet.stderr


def test_hook_entry_code_quiet_hides_internal_logs(tmp_path):
    module = tmp_path / "fake_guard.py"
    module.write_text(textwrap.dedent(
        "import sys, logging\n"
        "from src.kernel.config import log\n"
        "def hook_main():\n"
        "    log.info('schema self-check: hook-probe-info')\n"
        "    log.warning('grape_accounts table not yet created')\n"
        "    logging.getLogger('src.api.contracts_wiring').warning(\n"
        "        'port candidate hook-probe failed to load')\n"
        "    sys.stderr.write('[branch-guard] guard=passed\\n')\n"
        "    return 0\n"), encoding="utf-8")
    code = bg._hook_entry_code(str(tmp_path), str(module))
    r = _run_py(code, input_text=_PUSH_INPUT)
    assert r.returncode == 0, r.stderr
    assert "[branch-guard] guard=passed" in r.stderr
    assert "schema self-check: hook-probe-info" not in r.stderr
    assert "grape_accounts table not yet created" not in r.stderr
    assert "port candidate hook-probe failed to load" not in r.stderr


def test_runtime_entry_quiet_keeps_fail_open_alert_visible(tmp_path):
    module = tmp_path / "src/domains/runtime/engine/branch_guard.py"
    module.parent.mkdir(parents=True)
    module.write_text(textwrap.dedent(
        "from src.kernel.config import log\n"
        "def hook_main():\n"
        "    log.info('schema self-check: runtime-probe-info')\n"
        "    log.warning('grape_accounts table not yet created')\n"
        "    raise RuntimeError('guard exploded')\n"), encoding="utf-8")
    code = bg._hook_runtime_entry_code()
    r = subprocess.run(
        [sys.executable, "-c", code, REPO_KEY, str(tmp_path), ""],
        cwd=ROOT, env=_clean_env(BRANCH_GUARD_ALLOW_UNVERIFIED="1"),
        input=_PUSH_INPUT, text=True, capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "BRANCH_GUARD_ALLOW_UNVERIFIED=1" in r.stderr
    assert "fail-open" in r.stderr
    assert "STATUS=GUARD_DEGRADED" in r.stderr
    assert "schema self-check: runtime-probe-info" not in r.stderr
    assert "grape_accounts table not yet created" not in r.stderr


def test_legacy_2028_18_hook_reinstalled_with_quiet_logs(tmp_path, monkeypatch):
    deployed = tmp_path / "deployed"
    module = deployed / "src/domains/runtime/engine/branch_guard.py"
    module.parent.mkdir(parents=True)
    module.write_text("def hook_main():\n    return 0\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    stale = hooks / "pre-push"
    stale.write_text(
        "#!/bin/sh\n"
        + bg.HOOK_MARKER + "\n"
        + "# hook-template-version: 2028-18\n"
        + f"# hook-module-rel: {bg._hook_module_relpath()}\n"
        + f"# hook-module-root: {deployed}\n"
        + f"# hook-repo-key: {REPO_KEY}\n"
        + "exit 0\n", encoding="utf-8")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    assert bg._existing_hook_usable(stale.read_text(encoding="utf-8"), REPO_KEY) is True

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = stale.read_text(encoding="utf-8")
    assert bg.HOOK_VERSION_LINE in content
    assert "# hook-template-version: 2028-18" not in content
    assert "GRAPE_LOG_QUIET" in content
