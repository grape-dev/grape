"""Issue #7595：Windows/MSYS 环境兼容（临时目录/解释器/jq-free JSON 配方）。"""
import json
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _extract_function(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}\(\) \{{", text, re.M)
    assert m, f"missing shell function {name}"
    start = m.start()
    i = m.end() - 1
    depth = 0
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    raise AssertionError(f"unclosed shell function {name}")


GUARD_ENV = SCRIPTS / "_guard_env.sh"


def test_guard_scripts_source_shared_env_and_have_no_hardcoded_home():
    """AC「脚本无写死 home 路径」：发现链只在共享库，两份脚本都 source 它。"""
    lib = GUARD_ENV.read_text(encoding="utf-8")
    assert "GRAPE_GUARD_PY" in lib
    assert "VIRTUAL_ENV/Scripts/python.exe" in lib
    assert "py -3" in lib and "sys.executable" in lib
    assert "cygpath -u" in lib and "cygpath -w" in lib
    assert "_shell_path" in lib and "_py_path" in lib
    assert "_json_string" in lib and "_json_body" in lib

    for name in ("pre_push_review.sh", "pre_commit_guard.sh"):
        text = (SCRIPTS / name).read_text(encoding="utf-8")
        assert '_guard_env.sh' in text, f"{name} 未复用共享环境库"
        assert "_pick_py()" not in text and "_native_tmp()" not in text
        assert "$HOME/tmp" not in text and "testenv1" not in text
    assert "$HOME/tmp" not in lib


def test_pre_commit_guard_sources_shared_env_from_relative_subdir(tmp_path):
    """从子目录以相对路径调用时，共享库仍按脚本自身目录解析（Issue #7595）。"""
    import shutil
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    sub = repo / "sub"
    sub.mkdir()
    for name in ("pre_commit_guard.sh", "_guard_env.sh"):
        shutil.copy(SCRIPTS / name, repo / "scripts" / name)
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True, env=env)

    r = subprocess.run(["/bin/bash", "../scripts/pre_commit_guard.sh"],
                       cwd=sub, text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert "_guard_env.sh: No such file" not in r.stderr
    assert "[guard] 无触达 py 文件，跳过" in r.stdout


def test_jq_free_json_recipe_works_without_jq(monkeypatch):
    text = GUARD_ENV.read_text(encoding="utf-8")
    fn_string = _extract_function(text, "_json_string")
    fn_body = _extract_function(text, "_json_body")
    env = dict(os.environ, PY=sys.executable)
    r = subprocess.run(
        ["/bin/bash", "-c", f"{fn_string}\n{fn_body}\nprintf '%s' '{{\"a\":\"中文\"}}' | _json_string"],
        text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == '{"a":"中文"}'
    r2 = subprocess.run(
        ["bash", "-c", f"{fn_string}\n{fn_body}\nprintf '%s' '{{\"a\":\"中文\"}}' | _json_body"],
        text=True, capture_output=True, env=env)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout) == {"a": "中文"}


def test_pick_py_chain_grape_py_virtualenv_and_windows_py(tmp_path):
    text = GUARD_ENV.read_text(encoding="utf-8")
    fn = _extract_function(text, "_pick_py")

    r = subprocess.run(
        ["bash", "-c", f"{fn}\n_pick_py"],
        text=True, capture_output=True,
        env=dict(os.environ, GRAPE_GUARD_PY=sys.executable,
                 GRAPE_PYTHON="", VIRTUAL_ENV=""))
    assert r.returncode == 0 and r.stdout.strip() == sys.executable

    venv = tmp_path / "venv"
    (venv / "Scripts").mkdir(parents=True)
    fake_py = venv / "Scripts" / "python.exe"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    r = subprocess.run(
        ["bash", "-c", f"{fn}\n_pick_py"],
        text=True, capture_output=True,
        env=dict(os.environ, GRAPE_GUARD_PY="", GRAPE_PYTHON="",
                 VIRTUAL_ENV=str(venv)))
    assert r.returncode == 0 and r.stdout.strip() == str(fake_py)

    bindir = tmp_path / "only_py"
    bindir.mkdir()
    spaced_dir = tmp_path / "dir with space"
    spaced_dir.mkdir()
    real_py = spaced_dir / "python3"
    real_py.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n', encoding="utf-8")
    real_py.chmod(0o755)
    fake_launcher = bindir / "py"
    fake_launcher.write_text(
        f'#!/bin/sh\nif [ "$1" = "-3" ] && [ "$2" = "-c" ]; then printf \'%s\\n\' \'{real_py}\'; fi\n',
        encoding="utf-8")
    fake_launcher.chmod(0o755)
    env = {"PATH": str(bindir), "HOME": str(tmp_path),
           "GRAPE_GUARD_PY": "", "GRAPE_PYTHON": ""}
    r = subprocess.run(
        ["/bin/bash", "-c", f"{fn}\n_pick_py"],
        text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(real_py)
    r = subprocess.run(
        ["/bin/bash", "-c", f"{fn}\nPY=\"$(_pick_py)\"\n\"$PY\" -c 'print(\"spaced-ok\")'"],
        text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "spaced-ok"

    fake_launcher.write_text(
        f'#!/bin/sh\nif [ "$1" = "-3" ] && [ "$2" = "-c" ]; then printf \'%s\r\n\' \'{real_py}\'; fi\n',
        encoding="utf-8")
    fake_launcher.chmod(0o755)
    r = subprocess.run(
        ["/bin/bash", "-c", f"{fn}\n_pick_py"], text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(real_py)
    assert "\r" not in r.stdout
    r = subprocess.run(
        ["/bin/bash", "-c", f"{fn}\nPY=\"$(_pick_py)\"\n\"$PY\" -c 'print(\"crlf-ok\")'"],
        text=True, capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "crlf-ok"


def test_guard_temp_dir_stays_posix_under_msys(tmp_path):
    """MSYS 下临时目录只交给 shell：必须转回 POSIX，原生 ``C:\\`` 只用于解释器参数。"""
    text = GUARD_ENV.read_text(encoding="utf-8")
    fns = (_extract_function(text, "_shell_path") + "\n"
           + _extract_function(text, "_py_path"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "uname").write_text("#!/bin/sh\necho MINGW64_NT-10.0\n", encoding="utf-8")
    (bindir / "cygpath").write_text(
        '#!/bin/sh\ncase "$1" in\n  -u) printf "/c/tmp\\n" ;;\n  -w) printf "C:\\\\tmp\\n" ;;\nesac\n',
        encoding="utf-8")
    for name in ("uname", "cygpath"):
        (bindir / name).chmod(0o755)

    script = fns + """
printf '%s|%s' "$(_shell_path C:/tmp)" "$(_py_path /c/tmp)"
"""
    r = subprocess.run(
        ["/bin/bash", "-c", script], text=True, capture_output=True,
        env={"PATH": str(bindir), "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "/c/tmp|C:\tmp"


def test_install_worker_temp_dir_stays_posix_under_msys(tmp_path):
    """install-worker.sh 的临时目录只交给 shell：MSYS 下必须 cygpath -u 转回 POSIX。"""
    text = (SCRIPTS / "install-worker.sh").read_text(encoding="utf-8")
    fn = _extract_function(text, "_shell_path")
    block = text.split("# Issue #7595")[-1].split("TMP_BASE=")[0]
    assert "cygpath -u" in block and "cygpath -w" not in block
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "uname").write_text("#!/bin/sh\necho MINGW64_NT-10.0\n", encoding="utf-8")
    (bindir / "cygpath").write_text(
        '#!/bin/sh\ncase "$1" in\n  -u) printf "/c/tmp\\n" ;;\n  -w) printf "C:\\\\\\\\tmp\\n" ;;\nesac\n',
        encoding="utf-8")
    for name in ("uname", "cygpath"):
        (bindir / name).chmod(0o755)

    script = fn + '\nprintf "%s" "$(_shell_path C:/tmp)"\n'
    r = subprocess.run(["/bin/bash", "-c", script], text=True, capture_output=True,
                       env={"PATH": str(bindir), "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "/c/tmp"


def test_hook_template_temp_dir_cygpath_and_interpreter_chain(tmp_path):
    from src.domains.runtime.engine import branch_guard as bg

    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True, env=env)
    assert bg.install_pre_push_hook(str(repo), "gitcode:owner/repo") is True
    hook = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    assert "_grape_select_tmpdir" in hook
    assert '_grape_try_tmpdir "$TMPDIR"' in hook
    assert '_grape_try_tmpdir "$TEMP"' in hook
    assert '_grape_try_tmpdir "$TMP"' in hook
    assert "command -v python3" in hook
    assert "command -v python" in hook
    assert "command -v py" in hook and '_probe_py "$_P" "-3" "py -3"' in hook
    assert 'PYARG=""' in hook
    assert "_is_shim" in hook and "WindowsApps-shim" in hook
    assert "reason_code=dependency-unavailable" in hook
    no_candidate = hook.split('if [ -n "$HAD_CANDIDATE" ]; then', 1)[1].split(
        "\n    fi\n", 1)[1]
    blocked_branch = no_candidate.split(
        'echo "[branch-guard] BLOCKED', 1)[1].split("\nfi\n", 1)[0]
    assert "exit 1" in blocked_branch
    assert "exit 0" not in blocked_branch


def test_hook_without_python_blocks_nonzero_with_reason_code(tmp_path):
    from src.domains.runtime.engine import branch_guard as bg

    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True, env=env)
    assert bg.install_pre_push_hook(str(repo), "gitcode:owner/repo") is True
    hook = repo / ".git" / "hooks" / "pre-push"

    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("git", "mktemp", "dirname", "rm", "cat", "uname", "mkdir", "tr"):
        src = subprocess.run(["which", name], capture_output=True, text=True).stdout.strip()
        if src:
            os.symlink(src, bindir / name)
    env = {"PATH": str(bindir), "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "GRAPE_PYTHON": "", "VIRTUAL_ENV": ""}
    r = subprocess.run(["/bin/sh", str(hook), "origin", "url"],
                       input="refs/heads/feat/x abc refs/heads/feat/x 000\n",
                       text=True, capture_output=True, env=env, cwd=str(repo))
    assert r.returncode == 1, r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    assert "BLOCKED" in r.stderr
    assert "fail-open" not in r.stderr


def test_os_adapter_windows_temp_converts_msys_path(monkeypatch):
    from src.domains.runtime.engine import os_adapter
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    monkeypatch.setattr(os_adapter, "_win32_temp_path", lambda: "")
    monkeypatch.setenv("TEMP", "/c/msys/tmp")
    monkeypatch.setenv("TMP", "/c/msys/tmp")

    assert os_adapter.temp_dir() == "C:\\msys\\tmp"