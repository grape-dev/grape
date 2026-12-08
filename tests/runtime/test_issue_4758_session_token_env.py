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


def _run_start_worker(tmp_path, extra_env, runtime_env_text=None):
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    if runtime_env_text is not None:
        (home / ".grape" / "runtime.env").write_text(runtime_env_text, encoding="utf-8")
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


# ---------------------------------------------------------------------------
# QA 复审整改（PR #3256）：F1 通道优先级 / F2 空 cwd / F3 四实现同口径 / F6 启动矩阵
# ---------------------------------------------------------------------------

def test_empty_cwd_writes_shim_next_to_auth_file(tmp_path):
    """F2：cwd 为空时不得 makedirs("") 失败，shim 落到凭据文件同目录。"""
    auth = _auth_file(tmp_path)
    env = {AUTH_FILE_ENV: auth}
    shim = ensure_auth_file_shell_shim(env, "")
    assert shim is not None, "空 cwd 必须回退到凭据文件所在目录，而不是静默失败"
    assert os.path.dirname(shim) == str(tmp_path)
    assert os.path.isfile(shim)
    assert stat.S_IMODE(os.stat(shim).st_mode) == 0o600


def test_whitespace_normalization_matches_shell_shim(tmp_path):
    """F3：Python 读值与 POSIX shim 同一口径——去除全部空白字符。"""
    auth = _auth_file(tmp_path, " tk_alpha\nbe\tta \r\n")
    env = {AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_alphabeta"

    shim = ensure_auth_file_shell_shim(env, str(tmp_path))
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        AUTH_FILE_ENV: auth,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'if [ "$GRAPE_SESSION_TOKEN" = "tk_alphabeta" ]; then echo match=ok; else echo match=no; fi'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "match=ok" in proc.stdout


def test_explicit_token_refreshes_stale_auth_file_and_wins_end_to_end(tmp_path):
    """F1：显式 token 与陈旧文件并存时，文件被刷新为显式值，dsh shim 也解析到显式值。"""
    auth = _auth_file(tmp_path, "tk_stale_from_file\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit", AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env, strict=True) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit"
    with open(auth, encoding="utf-8") as fh:
        assert fh.read().strip() == "tk_explicit", "陈旧凭据文件必须被刷新为显式 token"

    # dsh 会 scrub GRAPE_SESSION_TOKEN；shim 从文件重新导出，必须仍是显式值。
    shim = ensure_auth_file_shell_shim(env, str(tmp_path))
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        AUTH_FILE_ENV: auth,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'if [ "$GRAPE_SESSION_TOKEN" = "tk_explicit" ]; then echo match=ok; else echo match=no; fi'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "match=ok" in proc.stdout


def test_cli_file_channel_resolves_explicit_token_after_sync(tmp_path):
    """F1 端到端：真实 grape CLI 通道顺序（文件优先）在刷新后返回显式 token。"""
    cli_config = pytest.importorskip("grape_cli.config", reason="deployed grape CLI not installed")
    auth = _auth_file(tmp_path, "tk_stale_from_file\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit", AUTH_FILE_ENV: auth}
    normalize_session_token_env(env)
    token, channel = cli_config.effective_token_channel("", env=dict(env), cfg={})
    assert token == "tk_explicit", f"CLI 实际取到 {channel} 通道的陈旧值"
    assert channel == "GRAPE_AUTH_FILE"


# --- F6：启动矩阵（脚本形态 × 生命周期）-------------------------------------

INSTALL_SH = os.path.join(ROOT, "scripts", "install-worker.sh")


def _generated_start_worker_block():
    """按 unquoted heredoc 语义还原 install-worker.sh 生成的凭据归一代码段。

    生成期只有 `$ENV_FILE` 是未转义展开（写死安装路径），其余变量都是 `\\$` 转义后
    原样落到生成脚本；这里只做 `\\$` → `$` 还原，不执行安装脚本本体。
    """
    text = open(INSTALL_SH, encoding="utf-8").read()
    start = text.index("# Issue #4758：只注入")
    end = text.index('\nif [ "\\$1" != "--no-daemon" ]', start)
    return text[start:end].replace("\\$", "$")


_CREDENTIAL_CHECK = (
    'printf "token=%s\\n" "${GRAPE_SESSION_TOKEN:+ok}"\n'
    'if [ "${GRAPE_SESSION_TOKEN:-}" = "$EXPECT" ]; then echo "match=ok"; else echo "match=no"; fi\n'
)


def _run_generated_block(tmp_path, lifecycle, auth):
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in (SESSION_TOKEN_ENV, AUTH_FILE_ENV, "BASH_ENV")}
    env["HOME"] = str(home)
    env["ENV_FILE"] = str(home / ".grape" / "runtime.env")
    env["EXPECT"] = "tk_explicit" if lifecycle == "config_change" else "tk_from_file"
    if lifecycle == "fresh":
        env[AUTH_FILE_ENV] = auth
    script = _generated_start_worker_block() + "\n" + _CREDENTIAL_CHECK
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                          text=True, timeout=60)


def _setup_lifecycle(tmp_path, lifecycle, auth):
    """返回 (repo 脚本的运行结果, 生成版脚本的运行结果)。"""
    if lifecycle == "fresh":
        repo = _run_start_worker(tmp_path, {AUTH_FILE_ENV: auth})
        return repo, _run_generated_block(tmp_path, lifecycle, auth)
    if lifecycle == "upgrade":
        runtime_env = f'{AUTH_FILE_ENV}="{auth}"\n'
        repo = _run_start_worker(tmp_path, {}, runtime_env_text=runtime_env)
        (tmp_path / "home" / ".grape" / "runtime.env").write_text(runtime_env, encoding="utf-8")
        return repo, _run_generated_block(tmp_path, lifecycle, auth)
    # config_change：runtime.env 里显式 token 与陈旧文件并存 → 显式优先
    runtime_env = f'{SESSION_TOKEN_ENV}=tk_explicit\n{AUTH_FILE_ENV}="{auth}"\n'
    repo = _run_start_worker(tmp_path, {}, runtime_env_text=runtime_env)
    (tmp_path / "home" / ".grape" / "runtime.env").write_text(runtime_env, encoding="utf-8")
    return repo, _run_generated_block(tmp_path, lifecycle, auth)


@pytest.mark.parametrize("lifecycle", ["fresh", "upgrade", "config_change"])
def test_worker_start_credential_matrix(tmp_path, lifecycle):
    """F6：脚本形态（生成版/root-systemd 与 repo 版/user-nohup）× 生命周期 3 格矩阵。

    凭据归一代码段位于 daemon/身份分支之前（见 test_credential_block_precedes_identity_branch），
    因此同一段逻辑对 root(systemd)/非 root(nohup) 两条路径等价；真实 sudo/systemd 安装不可在
    单测内复现，身份维度的覆盖由「生成版脚本 + 源码顺序断言」承担。
    """
    auth = _auth_file(tmp_path, "tk_from_file\n")
    (tmp_path / "home" / ".grape").mkdir(parents=True, exist_ok=True)
    repo, generated = _setup_lifecycle(tmp_path, lifecycle, auth)

    assert repo.returncode == 0, f"repo 脚本失败: {repo.stderr}"
    assert "token=ok" in repo.stdout, f"repo 脚本未导出 token: {repo.stdout!r}"
    if lifecycle == "config_change":
        assert "explicit=ok" in repo.stdout
        assert "file=ok" not in repo.stdout
    else:
        assert "file=ok" in repo.stdout
    assert "tk_from_file" not in repo.stdout + repo.stderr
    assert "tk_explicit" not in repo.stdout + repo.stderr

    assert generated.returncode == 0, f"生成版脚本失败: {generated.stderr}"
    assert "token=ok" in generated.stdout, generated.stdout
    assert "match=ok" in generated.stdout, generated.stdout


@pytest.mark.parametrize(
    "relpath", ["scripts/start-worker.sh", "start-worker.sh", "scripts/start-worker.ps1"]
)
def test_credential_block_precedes_identity_branch(relpath):
    """F6：凭据归一在所有启动脚本里都先于 daemon/身份分支执行（口径不因身份而变）。"""
    text = open(os.path.join(ROOT, relpath), encoding="utf-8").read()
    cred = text.index("Issue #4758")
    if relpath.endswith(".ps1"):
        identity = text.index("# ===== daemon 模式（默认）=====")
    else:
        identity = text.index('if [ "$1" != "--no-daemon" ]')
    assert cred < identity, f"{relpath} 凭据归一必须在 daemon/身份分支之前"
