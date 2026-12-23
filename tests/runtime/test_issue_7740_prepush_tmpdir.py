"""Issue #7740：Windows 工作区 pre-push 临时目录解析、初始化与失败阻断。

覆盖真实安装出的钩子脚本（不是只测函数）：
- 平台注入临时目录缺失/不可用时按序回退到 TMPDIR → TEMP/TMP → 工作树，目录自动
  初始化，stdin 完整传给守卫并执行租约/漂移校验；
- Windows 反斜杠/盘符形态路径归一化后可写入；
- 守卫返回非零（校验拦截）时钩子原样阻断，不再静默 fail-open；
- 所有候选目录不可写时输出结构化错误并 exit 1；
- mktemp 不可用时 set -C 唯一文件兜底可用，名称碰撞时递增序号而不误判目录不可写；
- 旧模板版本（2028-13）被识别并重装为当前版本。
"""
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
    for key in ("TASK_TMPDIR", "SESSION_DIR", "TMPDIR", "TEMP", "TMP"):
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


def _path_without_mktemp(tmp_path):
    bin_dir = tmp_path / "bin-no-mktemp"
    bin_dir.mkdir()
    for name in ("sh", "git", "tr", "mkdir", "rm", "cat", "dirname"):
        src = shutil.which(name)
        assert src, f"missing command {name}"
        (bin_dir / name).symlink_to(src)
    return bin_dir


def test_platform_task_tmpdir_is_initialized_and_used(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    task_tmp = tmp_path / "platform" / "nested" / "task-tmp"

    r = _run(hook, repo, _env(TASK_TMPDIR=str(task_tmp),
                              TMPDIR=_bad_file(tmp_path, "bad-tmpdir")))

    assert r.returncode == 0, r.stderr
    assert task_tmp.is_dir(), "平台任务临时目录必须自动 mkdir -p 初始化"
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert "fail-open" not in r.stderr and "guard=blocked" not in r.stderr
    assert not list(task_tmp.iterdir()), "钩子临时文件须由 trap 清理"


def test_windows_fallback_to_temp_with_backslash_path(tmp_path, monkeypatch):
    """TMPDIR 不可写时回退到 Windows TEMP（反斜杠路径形态），stdin 完整传给守卫。"""
    repo, hook, marker = _install(tmp_path, monkeypatch)
    temp_dir = tmp_path / "win-user" / "AppData" / "Local" / "Temp"
    temp_dir_win = str(tmp_path / "win-user") + "\\AppData\\Local\\Temp"

    env = _env(TMPDIR=_bad_file(tmp_path, "bad-tmpdir"),
               TASK_TMPDIR=_bad_file(tmp_path, "bad-task"),
               SESSION_DIR=_bad_file(tmp_path, "bad-session"),
               TEMP=temp_dir_win,
               TMP=_bad_file(tmp_path, "bad-tmp"))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert temp_dir.is_dir()
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert not list(temp_dir.iterdir())
    assert "fail-open" not in r.stderr


def test_guard_block_exit_code_propagates(tmp_path, monkeypatch):
    """守卫执行租约/漂移校验返回 1 时，钩子必须原样阻断 push。"""
    repo, hook, marker = _install(tmp_path, monkeypatch, rc=1)
    temp_dir = tmp_path / "temp"
    r = _run(hook, repo, _env(TMPDIR=str(temp_dir)))

    assert r.returncode == 1, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert "guard=blocked" not in r.stderr, "校验失败不得误报为临时目录错误"


def test_workspace_tmp_fallback_when_standard_vars_unavailable(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    env = _env(TASK_TMPDIR=_bad_file(tmp_path, "bad-task"),
               SESSION_DIR=_bad_file(tmp_path, "bad-session"),
               TMPDIR=_bad_file(tmp_path, "bad-tmpdir"),
               TEMP=_bad_file(tmp_path, "bad-temp"),
               TMP=_bad_file(tmp_path, "bad-tmp"))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert (repo / ".tmp").is_dir()
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert not list((repo / ".tmp").iterdir())
    assert "fail-open" not in r.stderr


def test_all_candidates_unwritable_blocks_with_structured_error(tmp_path, monkeypatch):
    _repo, hook, marker = _install(tmp_path, monkeypatch)
    keys = ("TASK_TMPDIR", "SESSION_DIR", "TMPDIR", "TEMP", "TMP")
    env = _env(**{k: _bad_file(tmp_path, f"bad-{k}") for k in keys})
    outside = tmp_path / "outside-worktree"
    outside.mkdir()

    r = _run(hook, outside, env, cwd=outside)

    assert r.returncode == 1, r.stderr
    assert "guard=blocked" in r.stderr
    assert "reason=pre_push_tmpdir_unwritable" in r.stderr
    assert "attempted_dirs=" in r.stderr
    assert "--no-verify" in r.stderr
    assert not marker.exists(), "临时目录不可用时不得执行/伪装通过校验"
    assert "fail-open" not in r.stderr


def test_set_c_fallback_when_mktemp_unavailable(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    temp_dir = tmp_path / "no-mktemp-tmp"
    temp_dir.mkdir()
    env = _env(TMPDIR=str(temp_dir), PATH=str(_path_without_mktemp(tmp_path)))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    assert not list(temp_dir.iterdir())
    assert "fail-open" not in r.stderr


def test_set_c_fallback_skips_colliding_names(tmp_path, monkeypatch):
    repo, hook, marker = _install(tmp_path, monkeypatch)
    temp_dir = tmp_path / "collide-tmp"
    temp_dir.mkdir()
    outside = tmp_path / "outside-worktree"
    outside.mkdir()
    wrapper = tmp_path / "run-hook-with-collisions.sh"
    wrapper.write_text(
        '#!/bin/sh\n'
        'tmpdir="$1"\n'
        'shift\n'
        'i=0\n'
        'while [ "$i" -le 8 ]; do\n'
        '    : > "$tmpdir/grape-pre-push-in.$$.$i"\n'
        '    i=$((i + 1))\n'
        'done\n'
        'exec sh "$@"\n',
        encoding="utf-8")
    env = _env(TMPDIR=str(temp_dir), PATH=str(_path_without_mktemp(tmp_path)))

    r = subprocess.run(
        ["sh", str(wrapper), str(temp_dir), hook, "origin", "url"],
        input=REF_LINE, text=True, capture_output=True, env=env, cwd=str(outside))

    assert r.returncode == 0, r.stderr
    assert marker.read_text(encoding="utf-8") == REF_LINE
    remaining = [p.name for p in temp_dir.iterdir()]
    assert len(remaining) == 9, remaining
    assert all(name.startswith("grape-pre-push-in.") for name in remaining)


def test_legacy_2028_13_hook_is_reinstalled_to_current_version(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    stale = hooks / "pre-push"
    stale.write_text(
        "#!/bin/sh\n" + bg.HOOK_MARKER + "\n"
        "# hook-template-version: 2028-13\n"
        'STDIN_TMP="$(mktemp "${TMPDIR:-/tmp}/grape-pre-push.XXXXXX")"\n',
        encoding="utf-8")
    monkeypatch.setattr(bg, "_hook_root", lambda: str(repo))

    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    content = stale.read_text(encoding="utf-8")
    assert bg.HOOK_VERSION_LINE in content
    assert "# hook-template-version: 2028-13" not in content
    assert "reason=pre_push_tmpdir_unwritable" in content
