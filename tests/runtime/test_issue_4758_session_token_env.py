"""Issue #4758：GRAPE_AUTH_FILE → GRAPE_SESSION_TOKEN 归一与 worker 启动导出。

覆盖四态：仅文件 / 仅显式 / 两者并存 / 文件异常；并验证 shell shim 与启动脚本行为。
"""
import os
import stat
import subprocess

import pytest

from src.domains.runtime.engine.session_token_env import (
    AUTH_FILE_ENV,
    AUTH_SHIM_GLOB,
    SESSION_TOKEN_ENV,
    SessionTokenFileError,
    ensure_auth_file_shell_shim,
    normalize_session_token_env,
)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _auth_file(tmp_path, value="tk_from_file\n"):
    p = tmp_path / ".grape-sess-abcd.tok"
    p.write_text(value, encoding="utf-8")
    os.chmod(p, 0o600)
    return str(p)


def test_file_only_populates_session_token(tmp_path):
    auth = _auth_file(tmp_path)
    env = {AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_from_file"


def test_explicit_token_wins_and_file_is_not_needed(tmp_path):
    env = {SESSION_TOKEN_ENV: "tk_explicit", AUTH_FILE_ENV: str(tmp_path / "missing.tok")}
    assert normalize_session_token_env(env, strict=True) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit"


def test_both_channels_explicit_wins(tmp_path):
    auth = _auth_file(tmp_path, "tk_file\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit", AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit"


def test_missing_file_strict_raises():
    env = {AUTH_FILE_ENV: "/no/such/grape/auth-file"}
    with pytest.raises(SessionTokenFileError, match="not a readable file"):
        normalize_session_token_env(env, strict=True)
    assert SESSION_TOKEN_ENV not in env


def test_empty_file_strict_raises(tmp_path):
    auth = _auth_file(tmp_path, "  \n")
    env = {AUTH_FILE_ENV: auth}
    with pytest.raises(SessionTokenFileError, match="empty"):
        normalize_session_token_env(env, strict=True)


def test_non_strict_missing_file_does_not_block_task():
    env = {AUTH_FILE_ENV: "/no/such/grape/auth-file"}
    assert normalize_session_token_env(env, source="unit") is False
    assert SESSION_TOKEN_ENV not in env


def test_no_channel_is_noop():
    env = {}
    assert normalize_session_token_env(env, strict=True) is False
    assert env == {}


def test_shell_shim_exports_token_without_embedding_it(tmp_path):
    auth = _auth_file(tmp_path, "tk_shell_shim\n")
    env = {AUTH_FILE_ENV: auth}
    shim = ensure_auth_file_shell_shim(env, str(tmp_path))
    assert shim and os.path.basename(shim).endswith(".sh")
    assert SESSION_TOKEN_ENV not in env, "shim 只负责 shell 启动时导出，不改父 env"
    assert "tk_shell_shim" not in open(shim, encoding="utf-8").read()
    assert AUTH_SHIM_GLOB.endswith(".sh")

    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        AUTH_FILE_ENV: auth,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", 'printf "%s" "${GRAPE_SESSION_TOKEN:+ok}"'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "ok"


def _fake_python(dirpath):
    p = dirpath / "fake-python.sh"
    p.write_text(
        "#!/bin/sh\n"
        'echo "token=${GRAPE_SESSION_TOKEN:+ok}"\n'
        'if [ "${GRAPE_SESSION_TOKEN:-}" = "tk_explicit" ]; then echo "explicit=ok"; fi\n'
        'if [ "${GRAPE_SESSION_TOKEN:-}" = "tk_from_file" ]; then echo "file=ok"; fi\n',
        encoding="utf-8")
    os.chmod(p, stat.S_IRWXU)
    return str(p)


def _run_start_worker(tmp_path, extra_env):
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for key in (SESSION_TOKEN_ENV, AUTH_FILE_ENV, "BASH_ENV"):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["GRAPE_PYTHON"] = _fake_python(tmp_path)
    env.update(extra_env)
    return subprocess.run(
        ["bash", os.path.join(ROOT, "scripts", "start-worker.sh"), "--no-daemon"],
        env=env, capture_output=True, text=True, timeout=60)


def test_start_worker_exports_file_only_token(tmp_path):
    auth = _auth_file(tmp_path)
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    (home / ".grape" / "runtime.env").write_text(
        f'{AUTH_FILE_ENV}="{auth}"\n', encoding="utf-8")
    proc = _run_start_worker(tmp_path, {})
    assert proc.returncode == 0, proc.stderr
    assert "token=ok" in proc.stdout
    assert "file=ok" in proc.stdout
    assert "tk_from_file" not in proc.stdout + proc.stderr


def test_start_worker_explicit_token_wins(tmp_path):
    auth = _auth_file(tmp_path)
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    (home / ".grape" / "runtime.env").write_text(
        f'{SESSION_TOKEN_ENV}=tk_explicit\n{AUTH_FILE_ENV}="{auth}"\n', encoding="utf-8")
    proc = _run_start_worker(tmp_path, {})
    assert proc.returncode == 0, proc.stderr
    assert "explicit=ok" in proc.stdout
    assert "file=ok" not in proc.stdout


def test_start_worker_missing_auth_file_fails_loud(tmp_path):
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    (home / ".grape" / "runtime.env").write_text(
        f'{AUTH_FILE_ENV}="{tmp_path / "gone.tok"}"\n', encoding="utf-8")
    proc = _run_start_worker(tmp_path, {})
    assert proc.returncode != 0
    assert "GRAPE_AUTH_FILE is not readable" in proc.stderr


def test_start_worker_empty_auth_file_fails_loud(tmp_path):
    auth = _auth_file(tmp_path, " \n")
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    (home / ".grape" / "runtime.env").write_text(
        f'{AUTH_FILE_ENV}="{auth}"\n', encoding="utf-8")
    proc = _run_start_worker(tmp_path, {})
    assert proc.returncode != 0
    assert "GRAPE_AUTH_FILE is empty" in proc.stderr


def test_windows_start_script_has_credential_normalization():
    text = open(os.path.join(ROOT, "scripts", "start-worker.ps1"), encoding="utf-8").read()
    assert "GRAPE_AUTH_FILE" in text
    assert "GRAPE_SESSION_TOKEN = $authToken" in text
    assert "[Console]::Error.WriteLine" in text


def test_install_worker_generated_script_has_credential_normalization():
    text = open(os.path.join(ROOT, "scripts", "install-worker.sh"), encoding="utf-8").read()
    assert "GRAPE_AUTH_FILE is not readable" in text
    assert "GRAPE_AUTH_FILE is empty" in text
    assert 'export GRAPE_SESSION_TOKEN=' in text
