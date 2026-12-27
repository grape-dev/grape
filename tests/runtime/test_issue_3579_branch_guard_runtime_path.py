import os
import shutil
import subprocess
import sys

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
REF_LINE = "refs/heads/feat/x abc123 refs/heads/feat/x 000\n"


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _init_repo(path):
    path.mkdir()
    _git("init", cwd=path)
    return path


def _install(path):
    assert bg.install_pre_push_hook(str(path), REPO_KEY) is True
    return os.path.join(bg._hooks_dir(str(path)), "pre-push")


def _hook_env(**extra):
    env = os.environ.copy()
    env.pop("GRAPE_PYTHON", None)
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONPATH", None)
    env.update(extra)
    return env


def test_template_uses_runtime_resolution_not_absolute_worktree_paths(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)
    content = open(hook, encoding="utf-8").read()

    assert "# hook-interpreter:" not in content
    assert "# hook-module-path:" not in content
    assert sys.executable not in content
    assert bg._hook_module_path() not in content
    assert f"# hook-module-rel: {bg._hook_module_relpath()}" in content
    assert "# hook-module-root: " in content
    assert '"$GRAPE_PYTHON"' in content
    assert '"$VIRTUAL_ENV/bin/python3"' in content
    assert '"$ROOT/.venv/bin/python3"' in content
    assert "command -v python3" in content
    assert "git rev-parse --show-toplevel" in content



def test_stable_module_root_not_recorded_for_issue_worktree(tmp_path, monkeypatch):
    issue_wt = tmp_path / "issues" / "123" / "coding"
    issue_wt.mkdir(parents=True)
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(issue_wt))
    assert bg._stable_module_root(str(repo)) == ""


def test_stable_module_root_not_recorded_when_root_is_push_worktree(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(repo))
    assert bg._stable_module_root(str(repo)) == ""


def test_stable_module_root_recorded_for_deployed_install_root(tmp_path, monkeypatch):
    deployed = tmp_path / "worker-install"
    deployed.mkdir()
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    assert bg._stable_module_root(str(repo)) == os.path.realpath(str(deployed))



def _fake_guard(root, marker, rc=0):
    module = root / "src" / "domains" / "runtime" / "engine" / "branch_guard.py"
    module.parent.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (root / "src" / rel / "__init__.py").write_text("", encoding="utf-8")
    module.write_text(
        "import sys\n"
        "def hook_main():\n"
        f"    print('loaded-from={marker}', file=sys.stderr)\n"
        f"    return {rc}\n",
        encoding="utf-8",
    )
    return root


def _run_hook(hook, cwd, env=None):
    return subprocess.run(["/bin/sh", hook, "origin", "url"], input=REF_LINE,
                          text=True, capture_output=True, env=env or _hook_env(),
                          cwd=str(cwd))


def test_runtime_prefers_deployed_guard_over_worktree_module(tmp_path, monkeypatch):
    deployed = _fake_guard(tmp_path / "deployed", "deployed", rc=0)
    worktree = _init_repo(tmp_path / "repo")
    _fake_guard(worktree, "worktree", rc=1)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    hook = _install(worktree)
    assert f"# hook-module-root: {os.path.realpath(str(deployed))}" in \
        open(hook, encoding="utf-8").read()

    r = _run_hook(hook, cwd=worktree)

    assert r.returncode == 0, r.stderr
    assert "loaded-from=deployed" in r.stderr
    assert "loaded-from=worktree" not in r.stderr
    assert "fail-open" not in r.stderr


def test_runtime_falls_back_to_deployed_root_when_worktree_lacks_module(tmp_path, monkeypatch):
    deployed = _fake_guard(tmp_path / "deployed", "deployed", rc=0)
    worktree = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    hook = _install(worktree)

    r = _run_hook(hook, cwd=worktree)

    assert r.returncode == 0, r.stderr
    assert "loaded-from=deployed" in r.stderr
    assert "fail-open" not in r.stderr


def test_deployed_import_not_shadowed_by_worktree_src_package(tmp_path):
    deployed = _fake_guard(tmp_path / "deploy-pkg", "deployed-import", rc=0)
    worktree = tmp_path / "old-worktree"
    engine = worktree / "src" / "domains" / "runtime" / "engine"
    engine.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (worktree / "src" / rel / "__init__.py").write_text("", encoding="utf-8")

    code = bg._hook_runtime_entry_code()
    env = _hook_env(PYTHONPATH=str(deployed))
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY, str(worktree), ""],
                       input=REF_LINE, text=True, capture_output=True, env=env,
                       cwd=str(worktree))

    assert r.returncode == 0, r.stderr
    assert "loaded-from=deployed-import" in r.stderr
    assert "fail-open" not in r.stderr


def test_worktree_guard_used_when_no_stable_root_recorded(tmp_path, monkeypatch):
    issue_wt = tmp_path / "issues" / "123" / "coding"
    issue_wt.mkdir(parents=True)
    worktree = _init_repo(tmp_path / "repo")
    _fake_guard(worktree, "worktree", rc=0)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(issue_wt))
    hook = _install(worktree)
    assert "# hook-module-root: \n" in open(hook, encoding="utf-8").read()

    r = _run_hook(hook, cwd=worktree)

    assert r.returncode == 0, r.stderr
    assert "loaded-from=worktree" in r.stderr



def _hook_path_without_python(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("git", "mktemp", "dirname", "rm", "cat", "mkdir", "tr"):
        target = shutil.which(name)
        assert target, name
        os.symlink(target, bindir / name)
    return bindir


def test_missing_interpreter_fails_closed_not_127(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)
    bindir = _hook_path_without_python(tmp_path)
    env = _hook_env(PATH=str(bindir))

    r = subprocess.run(["/bin/sh", hook, "origin", "url"], input=REF_LINE,
                       text=True, capture_output=True, env=env, cwd=str(repo))

    assert r.returncode == 1, r.stderr
    assert "python" in r.stderr and "[branch-guard] BLOCKED" in r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    block_lines = [ln for ln in r.stderr.splitlines() if "[branch-guard] BLOCKED" in ln]
    assert len(block_lines) == 1, r.stderr


def test_hook_prefers_grape_python_interpreter(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)
    seen = tmp_path / "guard-seen.txt"
    fake_py = tmp_path / "grape-python"
    fake_py.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Python 3.12.0"; exit 0; fi\n'
        'cat > "$GUARD_SEEN"\n', encoding="utf-8")
    fake_py.chmod(0o755)
    env = _hook_env(GRAPE_PYTHON=str(fake_py), GUARD_SEEN=str(seen))

    r = subprocess.run(["/bin/sh", hook, "origin", "url"], input=REF_LINE,
                       text=True, capture_output=True, env=env, cwd=str(repo))

    assert r.returncode == 0, r.stderr
    assert seen.read_text() == REF_LINE


def test_hook_uses_push_worktree_venv_python(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)
    seen = tmp_path / "guard-seen.txt"
    fake_bin = repo / ".venv" / "bin"
    fake_bin.mkdir(parents=True)
    fake_py = fake_bin / "python3"
    fake_py.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Python 3.12.0"; exit 0; fi\n'
        'cat > "$GUARD_SEEN"\n', encoding="utf-8")
    fake_py.chmod(0o755)
    env = _hook_env(GUARD_SEEN=str(seen))

    r = subprocess.run(["/bin/sh", hook, "origin", "url"], input=REF_LINE,
                       text=True, capture_output=True, env=env, cwd=str(repo))

    assert r.returncode == 0, r.stderr
    assert seen.read_text() == REF_LINE


def test_resolve_hook_interpreter_order(tmp_path, monkeypatch):
    script = '#!/bin/sh\necho "Python 3.12.0"\n'
    root = tmp_path / "worker-install"
    root.mkdir()
    venv_py = root / ".venv" / "bin" / "python3"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text(script, encoding="utf-8")
    venv_py.chmod(0o755)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(root))

    grape_py = tmp_path / "grape-python"
    grape_py.write_text(script, encoding="utf-8")
    grape_py.chmod(0o755)
    monkeypatch.setenv("GRAPE_PYTHON", str(grape_py))
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert bg._resolve_hook_interpreter() == str(grape_py)

    monkeypatch.delenv("GRAPE_PYTHON", raising=False)
    venv_dir = tmp_path / "venv"
    (venv_dir / "bin").mkdir(parents=True)
    active_py = venv_dir / "bin" / "python3"
    active_py.write_text(script, encoding="utf-8")
    active_py.chmod(0o755)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_dir))
    assert bg._resolve_hook_interpreter() == str(active_py)

    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert bg._resolve_hook_interpreter() == str(venv_py)

    monkeypatch.setattr(bg, "_hook_root", lambda: str(tmp_path / "no-venv"))
    assert bg._resolve_hook_interpreter() == (shutil.which("python3") or "")



def test_missing_guard_module_fails_closed(tmp_path, monkeypatch):
    issue_wt = tmp_path / "issues" / "123" / "coding"
    issue_wt.mkdir(parents=True)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(issue_wt))
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)

    blocker = tmp_path / "no-guard-pkg"
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (blocker / "src" / rel).mkdir(parents=True, exist_ok=True)
        (blocker / "src" / rel / "__init__.py").write_text("", encoding="utf-8")

    r = _run_hook(hook, cwd=repo, env=_hook_env(PYTHONPATH=str(blocker)))

    assert r.returncode == 1, r.stderr
    assert "BLOCKED" in r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    assert "branch_guard" not in r.stderr
    assert "ModuleNotFoundError" not in r.stderr
    assert "--no-verify" in r.stderr



def _run_runtime_code(tmp_path, rc):
    root = _fake_guard(tmp_path / f"root-{rc}", "runtime", rc=rc)
    code = bg._hook_runtime_entry_code()
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY, str(root)],
                       input=REF_LINE, text=True, capture_output=True, cwd=str(root))
    return r


def test_normal_path_guard_still_fail_closed(tmp_path):
    r = _run_runtime_code(tmp_path, 1)
    assert r.returncode == 1, r.stderr
    assert "loaded-from=runtime" in r.stderr
    assert "fail-open" not in r.stderr


def test_normal_path_guard_allow(tmp_path):
    r = _run_runtime_code(tmp_path, 0)
    assert r.returncode == 0, r.stderr
    assert "loaded-from=runtime" in r.stderr
    assert "fail-open" not in r.stderr



def test_existing_hook_unusable_when_interpreter_missing(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    content = open(_install(repo), encoding="utf-8").read()
    assert bg._existing_hook_usable(content, REPO_KEY) is True

    monkeypatch.setattr(bg, "_resolve_hook_interpreter", lambda: "")
    assert bg._existing_hook_usable(content, REPO_KEY) is False


def test_existing_hook_unusable_when_module_relpath_mismatch(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    content = open(_install(repo), encoding="utf-8").read()
    stale = content.replace(f"# hook-module-rel: {bg._hook_module_relpath()}",
                            "# hook-module-rel: src/runtime/branch_guard.py")
    assert bg._existing_hook_usable(stale, REPO_KEY) is False


def test_existing_hook_usable_validates_recorded_root(tmp_path, monkeypatch):
    deployed = _fake_guard(tmp_path / "deployed", "deployed", rc=0)
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    content = open(_install(repo), encoding="utf-8").read()
    recorded = os.path.realpath(str(deployed))
    assert f"# hook-module-root: {recorded}" in content
    assert bg._existing_hook_usable(content, REPO_KEY) is True

    stale_root = content.replace(f"# hook-module-root: {recorded}",
                                  "# hook-module-root: /nonexistent/worker-install")
    assert bg._existing_hook_usable(stale_root, REPO_KEY) is False

    no_root = "\n".join(ln for ln in content.splitlines()
                        if not ln.startswith("# hook-module-root: "))
    assert bg._existing_hook_usable(no_root, REPO_KEY) is False


def test_install_upgrades_legacy_absolute_path_template(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    hook = _install(repo)
    legacy = open(hook, encoding="utf-8").read()
    legacy = legacy.replace(
        f"# hook-module-rel: {bg._hook_module_relpath()}",
        "# hook-module-path: /stale/issues/1/coding/src/domains/runtime/engine/branch_guard.py")
    legacy = legacy.replace(
        "command -v python3", "# hook-interpreter: /stale/issues/1/coding/.venv/bin/python")
    with open(hook, "w", encoding="utf-8") as f:
        f.write(legacy)

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    upgraded = open(hook, encoding="utf-8").read()
    assert "# hook-module-rel:" in upgraded
    assert "# hook-module-root: " in upgraded
    assert "/stale/issues/1/coding" not in upgraded
    assert "command -v python3" in upgraded
