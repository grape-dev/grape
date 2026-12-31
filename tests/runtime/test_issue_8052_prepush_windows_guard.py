import os
import shutil
import subprocess
import sys
from pathlib import Path

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
REF_LINE = "refs/heads/feat/x abc123 refs/heads/feat/x 000\n"


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _fake_guard(root, marker, rc=0):
    module = Path(root) / "src" / "domains" / "runtime" / "engine" / "branch_guard.py"
    module.parent.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (Path(root) / "src" / rel / "__init__.py").write_text("", encoding="utf-8")
    module.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "def hook_main():\n"
        "    data = sys.stdin.read()\n"
        f"    Path({str(marker)!r}).write_text(data, encoding='utf-8')\n"
        f"    return {rc}\n",
        encoding="utf-8")
    return Path(root)


def _install(tmp_path, monkeypatch, *, rc=0):
    marker = tmp_path / "guard-stdin.txt"
    deployed = _fake_guard(tmp_path / "deployed", marker, rc)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = os.path.join(bg._hooks_dir(str(repo)), "pre-push")
    return repo, hook, marker


def _env(**extra):
    env = os.environ.copy()
    for key in ("TASK_TMPDIR", "SESSION_DIR", "TMPDIR", "TEMP", "TMP",
                "GRAPE_TASK_TMPDIR_MSYS", "GRAPE_SESSION_DIR_MSYS", "VIRTUAL_ENV",
                "BRANCH_GUARD_ALLOW_UNVERIFIED"):
        env.pop(key, None)
    env["GRAPE_PYTHON"] = sys.executable
    env.update(extra)
    return env


def _run(hook, repo, env, cwd=None):
    return subprocess.run(["sh", hook, "origin", "url"], input=REF_LINE,
                          text=True, capture_output=True, env=env,
                          cwd=str(cwd or repo))


def _bad_file(tmp_path, name):
    p = tmp_path / name
    p.write_text("not-a-dir", encoding="utf-8")
    return str(p)


def _bin_dir(tmp_path, name, commands):
    bin_dir = tmp_path / name
    bin_dir.mkdir(parents=True)
    for command in commands:
        src = shutil.which(command)
        assert src, f"missing command {command}"
        (bin_dir / command).symlink_to(src)
    return bin_dir


def _python_shim(target):
    return (
        "#!/bin/sh\n"
        f"exec {target} \"$@\"\n"
    )


def test_windows_venv_scripts_interpreter_is_resolved(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    bin_dir = _bin_dir(tmp_path, "bin-min", (
        "sh", "git", "tr", "mkdir", "rm", "cat", "dirname", "mktemp"))
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text(_python_shim(sys.executable), encoding="utf-8")
    venv_py.chmod(0o755)
    temp_dir = tmp_path / "win-temp"
    temp_dir.mkdir()

    env = _env(GRAPE_PYTHON="", OS="Windows_NT", PATH=str(bin_dir),
               TEMP=str(temp_dir))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert "BLOCKED" not in r.stderr


def test_windowsapps_shim_only_blocks_by_default_and_degrades_with_env(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    bin_dir = _bin_dir(tmp_path, "bin-shim", (
        "sh", "git", "tr", "mkdir", "rm", "cat", "dirname", "mktemp"))
    shim_dir = tmp_path / "Microsoft" / "WindowsApps"
    shim_dir.mkdir(parents=True)
    (shim_dir / "python3").write_text(_python_shim(sys.executable), encoding="utf-8")
    (shim_dir / "python3").chmod(0o755)
    temp_dir = tmp_path / "win-temp"
    temp_dir.mkdir()
    path = f"{shim_dir}:{bin_dir}"

    env = _env(GRAPE_PYTHON="", OS="Windows_NT", PATH=path, TEMP=str(temp_dir))
    r = _run(hook, repo, env)
    assert r.returncode == 1, r.stderr
    assert "WindowsApps-shim" in r.stderr
    assert "BLOCKED" in r.stderr
    assert not marker.exists()

    env_ok = _env(GRAPE_PYTHON="", OS="Windows_NT", PATH=path, TEMP=str(temp_dir),
                  BRANCH_GUARD_ALLOW_UNVERIFIED="1")
    r2 = _run(hook, repo, env_ok)
    assert r2.returncode == 0, r2.stderr
    assert "WARNING" in r2.stderr
    assert "WindowsApps-shim" in r2.stderr
    assert "reason=dependency-unavailable" in r2.stderr
    assert "fail-open" in r2.stderr
    assert not marker.exists()


def test_guard_interpreter_nonstandard_exit_blocks_by_default_and_degrades_with_env(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    crashing = tmp_path / "crashing-python"
    crashing.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "Python 3.12.0"; exit 0; fi\n'
        "exit 2\n",
        encoding="utf-8")
    crashing.chmod(0o755)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()

    env = _env(GRAPE_PYTHON=str(crashing), TMPDIR=str(temp_dir))
    r = _run(hook, repo, env)
    assert r.returncode == 1, r.stderr
    assert "BLOCKED" in r.stderr
    assert not marker.exists()

    env_ok = _env(GRAPE_PYTHON=str(crashing), TMPDIR=str(temp_dir),
                  BRANCH_GUARD_ALLOW_UNVERIFIED="1")
    r2 = _run(hook, repo, env_ok)
    assert r2.returncode == 0, r2.stderr
    assert "WARNING" in r2.stderr
    assert "reason=dependency-unavailable" in r2.stderr
    assert "fail-open" in r2.stderr
    assert not marker.exists()


def test_msys_task_tmpdir_candidate_is_used_on_windows(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    msys_tmp = tmp_path / "msys-tmp"
    msys_tmp.mkdir()

    env = _env(TASK_TMPDIR=_bad_file(tmp_path, "bad-task"),
               SESSION_DIR=_bad_file(tmp_path, "bad-session"),
               TMPDIR=_bad_file(tmp_path, "bad-tmpdir"),
               TEMP=_bad_file(tmp_path, "bad-temp"),
               TMP=_bad_file(tmp_path, "bad-tmp"),
               GRAPE_TASK_TMPDIR_MSYS=str(msys_tmp))
    outside = tmp_path / "outside-worktree"
    outside.mkdir()

    r = _run(hook, repo, env, cwd=outside)

    assert r.returncode == 0, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert not list(msys_tmp.iterdir())
    assert "BLOCKED" not in r.stderr


def test_installed_2028_16_hook_is_upgraded_to_current_template(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    stale = hooks / "pre-push"
    stale.write_text(
        "#!/bin/sh\n" + bg.HOOK_MARKER + "\n"
        "# hook-template-version: 2028-16\n"
        "# hook-module-rel: src/domains/runtime/engine/branch_guard.py\n"
        f"# hook-module-root: {repo}\n"
        f"# hook-repo-key: {REPO_KEY}\n",
        encoding="utf-8")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(repo))

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = stale.read_text(encoding="utf-8")
    assert bg.HOOK_VERSION_LINE in content
    assert "# hook-template-version: 2028-16" not in content
    assert "Scripts/python.exe" in content
    assert "fail-open" in content
    assert "守卫已阻断本次 push" not in content


def test_dir_containing_windowsapps_substring_is_not_treated_as_shim(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    sandbox_dir = tmp_path / "WindowsAppsSandbox" / "venv"
    sandbox_dir.mkdir(parents=True)
    sandbox_py = sandbox_dir / "python3"
    sandbox_py.write_text(_python_shim(sys.executable), encoding="utf-8")
    sandbox_py.chmod(0o755)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()

    env = _env(GRAPE_PYTHON=str(sandbox_py), TMPDIR=str(temp_dir))
    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert "WindowsApps-shim" not in r.stderr


def test_windowsapps_shim_predicate_matches_only_path_segment():
    assert bg._is_windowsapps_shim(
        r"C:\Users\dev\AppData\Local\Microsoft\WindowsApps\python3.exe") is True
    assert bg._is_windowsapps_shim(
        "/c/Users/dev/AppData/Local/Microsoft/WindowsApps/python3.exe") is True
    assert bg._is_windowsapps_shim(
        r"C:\Users\dev\WindowsAppsSandbox\.venv\Scripts\python.exe") is False
    assert bg._is_windowsapps_shim(
        "/opt/windowsapps-tools/.venv/bin/python3") is False
    assert bg._is_windowsapps_shim("") is False
