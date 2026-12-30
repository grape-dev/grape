"""Issue #4758：GRAPE_AUTH_FILE → GRAPE_SESSION_TOKEN 归一与 worker 启动导出。

覆盖四态：仅文件 / 仅显式 / 两者并存 / 文件异常；并验证 shell shim 与启动脚本行为。
"""
import asyncio
import os
import time
import stat
import subprocess

import pytest

from src.domains.runtime.engine.session_token_env import (
    AUTH_FILE_ENV,
    AUTH_SHIM_GLOB,
    SESSION_TOKEN_ENV,
    SessionTokenFileError,
    boot_normalize_session_token_env,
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


def test_install_worker_generated_script_sources_env_file_once():
    """D3 回归：生成版 start-worker.sh 只 source runtime.env 一次（先于凭据归一）。

    二次 source 会让 ``runtime.env`` 里的空 ``GRAPE_SESSION_TOKEN=`` 行覆盖
    归一导出的 token（repo 版 start-worker.sh 已为单次 source）。
    """
    text = open(INSTALL_SH, encoding="utf-8").read()
    start = text.index('cat > "$START_SCRIPT" <<EOF')
    end = text.index("\nEOF\n", start) + len("\nEOF\n")
    heredoc = text[start:end]
    assert heredoc.count('set -a; . "$ENV_FILE"') == 1, "生成版存在二次 source runtime.env"
    assert heredoc.count('. "$ENV_FILE"') == 1
    cred = heredoc.index('if [ -z "\\$_grape_explicit_tok" ] && [ -n "\\${GRAPE_AUTH_FILE:-}" ]')
    src = heredoc.index('set -a; . "$ENV_FILE"')
    assert src < cred, "唯一一次 source 必须在凭据归一之前"
    repo = open(os.path.join(ROOT, "scripts", "start-worker.sh"), encoding="utf-8").read()
    assert repo.count('. "$ENV_FILE"') == 1, "repo 版应保持单次 source"


def test_boot_normalize_exports_file_only_token(tmp_path):
    """D1：agent.main 启动级归一——仅 GRAPE_AUTH_FILE 时导出 GRAPE_SESSION_TOKEN。"""
    auth = _auth_file(tmp_path, "tk_boot_file\n")
    env = {AUTH_FILE_ENV: auth}
    assert boot_normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_boot_file"


def test_boot_normalize_explicit_token_wins(tmp_path):
    """D1：显式 token 优先，不依赖凭据文件内容。"""
    auth = _auth_file(tmp_path, "tk_stale_file\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit_boot", AUTH_FILE_ENV: auth}
    assert boot_normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit_boot"


def test_boot_normalize_missing_file_exits_78(capsys, caplog):
    """D1：文件缺失 → 启动严检明确报错并非零退出（78=CONFIG），不回显 token。"""
    import logging

    env = {AUTH_FILE_ENV: "/no/such/grape/auth-file"}
    with caplog.at_level(logging.ERROR, logger="src.domains.runtime.engine.session_token_env"):
        with pytest.raises(SystemExit) as excinfo:
            boot_normalize_session_token_env(env)
    assert excinfo.value.code == 78
    assert SESSION_TOKEN_ENV not in env
    err = capsys.readouterr().err
    assert "GRAPE_AUTH_FILE is not a readable file" in err
    assert "agent boot:" in caplog.text


def test_boot_normalize_empty_file_exits_78(tmp_path, capsys):
    """D1：文件为空 → 启动严检明确报错并 exit 78。"""
    auth = _auth_file(tmp_path, "  \n")
    env = {AUTH_FILE_ENV: auth}
    with pytest.raises(SystemExit) as excinfo:
        boot_normalize_session_token_env(env)
    assert excinfo.value.code == 78
    assert "GRAPE_AUTH_FILE is empty" in capsys.readouterr().err


def test_agent_main_invokes_boot_normalization_before_network():
    """D1：agent.main() 在 RUNTIME_TOKEN 检查之后、联网之前调用 boot 严检。"""
    text = open(os.path.join(ROOT, "src", "domains", "runtime", "engine", "agent.py"),
                encoding="utf-8").read()
    main_start = text.index("def main():")
    main_src = text[main_start:]
    rt_check = main_src.index('print("RUNTIME_TOKEN not set"')
    boot = main_src.index("_boot_norm_session_token(os.environ)")
    guard = main_src.index("_startup_credential_guard(token)")
    assert rt_check < boot < guard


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
    "relpath", ["scripts/start-worker.sh", "scripts/start-worker.ps1"]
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


# ---------------------------------------------------------------------------
# QA 架构守护 3.0 整改（PR #3256 第三轮）：F1 凭据隔离 / F3 审计 / CS4-21 临时文件
# ---------------------------------------------------------------------------

def test_explicit_token_leaves_inherited_worker_auth_file_untouched(tmp_path, caplog):
    """F1/A9：worker 注入的共享凭据文件不得被任务 token 覆写，且任务 env 不再指向它。"""
    import json
    import logging

    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    shared = worker_dir / "worker.tok"
    shared.write_text("tk_worker_shared\n", encoding="utf-8")
    os.chmod(shared, 0o600)
    task_cwd = tmp_path / "task"
    task_cwd.mkdir()
    env = {SESSION_TOKEN_ENV: "tk_explicit_task", AUTH_FILE_ENV: str(shared)}

    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        assert normalize_session_token_env(
            env, source="task 4758 env", cwd=str(task_cwd), task_id="4758") is True

    assert shared.read_text(encoding="utf-8") == "tk_worker_shared\n"
    assert env[SESSION_TOKEN_ENV] == "tk_explicit_task"
    assert AUTH_FILE_ENV not in env, "非任务归属凭据文件不得继续压过显式 token"
    audit_lines = [r.message for r in caplog.records if "credential_file_audit" in r.message]
    assert audit_lines, "必须产生结构化审计条目"
    rec = json.loads(audit_lines[0].split("credential_file_audit ", 1)[1])
    assert rec["source"] == "task 4758 env"
    assert rec["task_id"] == "4758"
    assert rec["path"] == str(shared)
    assert rec["action"] == "auth_file_refresh"
    assert rec["result"] == "skipped_non_task_owned"
    assert "tk_worker_shared" not in caplog.text
    assert "tk_explicit_task" not in caplog.text


def test_task_named_auth_file_outside_task_cwd_is_not_overwritten(tmp_path):
    """F1：即使文件名匹配 .grape-sess-*.tok，只要不在任务 cwd 也不得覆写。"""
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    auth = other_dir / ".grape-sess-stolen.tok"
    auth.write_text("tk_other_task\n", encoding="utf-8")
    task_cwd = tmp_path / "task"
    task_cwd.mkdir()
    env = {SESSION_TOKEN_ENV: "tk_explicit_task", AUTH_FILE_ENV: str(auth)}
    assert normalize_session_token_env(env, cwd=str(task_cwd)) is True
    assert auth.read_text(encoding="utf-8") == "tk_other_task\n"
    assert AUTH_FILE_ENV not in env


def test_task_owned_auth_file_in_cwd_is_refreshed_with_audit(tmp_path, caplog):
    """F1/F3：任务自建凭据文件位于任务 cwd 时照常刷新并写成功审计。"""
    import json
    import logging

    auth = _auth_file(tmp_path, "tk_stale\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit", AUTH_FILE_ENV: auth,
           "GRAPE_TASK_ID": "4758"}
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        assert normalize_session_token_env(env, source="task 4758 env", cwd=str(tmp_path)) is True

    assert open(auth, encoding="utf-8").read().strip() == "tk_explicit"
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    ok = [r for r in recs if r["action"] == "auth_file_refresh" and r["result"] == "ok"]
    assert ok and ok[0]["path"] == auth and ok[0]["task_id"] == "4758"
    assert "tk_explicit" not in caplog.text and "tk_stale" not in caplog.text


def test_concurrent_tasks_never_overwrite_shared_worker_auth_file(tmp_path):
    """F1 并发展景：多任务显式 token 真并发归一，共享 worker 凭据文件保持不变。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    shared = tmp_path / "worker-auth.tok"
    shared.write_text("tk_worker_shared\n", encoding="utf-8")
    for i in range(8):
        (tmp_path / f"task-{i}").mkdir()
    barrier = threading.Barrier(8)

    def _run(i):
        env = {SESSION_TOKEN_ENV: f"tk_task_{i}", AUTH_FILE_ENV: str(shared)}
        barrier.wait(timeout=10)
        ok = normalize_session_token_env(
            env, source=f"task {i} env", cwd=str(tmp_path / f"task-{i}"), task_id=str(i))
        return ok, env.get(SESSION_TOKEN_ENV), AUTH_FILE_ENV in env

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_run, range(8)))
    assert all(ok and tok == f"tk_task_{i}" and not has_auth
               for i, (ok, tok, has_auth) in enumerate(results))
    assert shared.read_text(encoding="utf-8") == "tk_worker_shared\n"


def test_sync_tmp_file_ignores_planted_predictable_symlink(tmp_path):
    """CS3-08 回归：预置旧的可预测 `<auth>.<pid>.sync` symlink 不得被跟随写穿。

    旧实现用可预测路径 + O_CREAT|O_TRUNC, 任务工作区预置同名 symlink 会把 token
    写入 symlink 指向的受害者文件; 现改为 mkstemp 随机名 + O_EXCL。
    """
    auth = _auth_file(tmp_path, "tk_stale\n")
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched\n", encoding="utf-8")
    planted = tmp_path / f".grape-sess-abcd.tok.{os.getpid()}.sync"
    os.symlink(victim, planted)
    env = {SESSION_TOKEN_ENV: "tk_new", AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env, source="task 77 env", cwd=str(tmp_path)) is True
    assert open(auth, encoding="utf-8").read().strip() == "tk_new"
    assert victim.read_text(encoding="utf-8") == "untouched\n"
    assert planted.is_symlink()  # only symlink kept, never treated as tmp


def test_sync_failure_cleans_up_tmp_credential_copy(tmp_path, monkeypatch, caplog):
    """CS4-21：os.replace 失败时不得残留 .sync 凭据副本，且记录失败审计。"""
    import json
    import logging

    from src.domains.runtime.engine import session_token_env as ste

    auth = _auth_file(tmp_path, "tk_stale\n")
    env = {SESSION_TOKEN_ENV: "tk_new", AUTH_FILE_ENV: auth}

    def _boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(ste.os, "replace", _boom)
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        assert normalize_session_token_env(env, source="task 9 env", cwd=str(tmp_path)) is True
    leftovers = list(tmp_path.glob("*.sync"))
    assert leftovers == [], f"临时凭据副本泄漏: {leftovers}"
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    assert any(r["action"] == "auth_file_refresh" and r["result"] == "failed" for r in recs)


def test_refresh_failure_drops_auth_file_and_does_not_resurrect_stale_token(
        tmp_path, monkeypatch, caplog):
    """D2 回归：刷新失败移除 AUTH_FILE_ENV，显式 token 保留且二次 normalize 不复活旧值。"""
    import logging

    from src.domains.runtime.engine import session_token_env as ste

    auth = _auth_file(tmp_path, "tk_stale_other\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit_task", AUTH_FILE_ENV: auth,
           "GRAPE_TASK_ID": "4758"}

    def _boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(ste.os, "replace", _boom)
    with caplog.at_level(logging.WARNING,
                         logger="src.domains.runtime.engine.session_token_env"):
        assert normalize_session_token_env(
            env, source="task 4758 env", cwd=str(tmp_path)) is True
    assert AUTH_FILE_ENV not in env, "刷新失败必须移除任务 env 的陈旧文件通道"
    assert env[SESSION_TOKEN_ENV] == "tk_explicit_task"
    assert "refresh failed for task-owned" in caplog.text
    assert "tk_stale_other" not in caplog.text and "tk_explicit_task" not in caplog.text

    # 二次 normalize 不得从残留 AUTH_FILE_ENV 复活旧 token。
    assert normalize_session_token_env(
        env, source="task 4758 env resync", cwd=str(tmp_path)) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit_task"
    assert AUTH_FILE_ENV not in env


def test_shim_create_writes_structured_audit(tmp_path, caplog):
    """F3：shim 创建成功路径写结构化审计（含 source/task_id/path/result，不含 token）。"""
    import json
    import logging

    auth = _auth_file(tmp_path, "tk_shim_secret\n")
    env = {AUTH_FILE_ENV: auth, "GRAPE_TASK_ID": "4758"}
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        shim = ensure_auth_file_shell_shim(env, str(tmp_path), source="acp task env")
    assert shim
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    hit = [r for r in recs if r["action"] == "shim_create"]
    assert hit and hit[0]["path"] == shim and hit[0]["result"] == "ok"
    assert hit[0]["task_id"] == "4758" and hit[0]["source"] == "acp task env"
    assert "tk_shim_secret" not in caplog.text


def test_cleanup_removal_writes_structured_audit(tmp_path, caplog):
    """F3：凭据文件/shim/任务 env 文件删除成功路径写结构化审计。"""
    import json
    import logging

    from src.domains.runtime.agents.executor import _cleanup_session_auth_file

    auth = _auth_file(tmp_path, "tk_cleanup_secret\n")
    shim = auth[:-4] + ".sh"
    with open(shim, "w", encoding="utf-8") as fh:
        fh.write("# shim\n")
    env_file = tmp_path / ".grape-task-1234.env"
    env_file.write_text("export FOO='bar'\n", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        _cleanup_session_auth_file(str(tmp_path), auth, time.time(), str(env_file),
                                   task_id="4758")
    assert not os.path.exists(auth) and not os.path.exists(shim)
    assert not env_file.exists()
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    removed = {r["path"] for r in recs if r["action"] == "cleanup_remove" and r["result"] == "ok"}
    shims = {r["path"] for r in recs if r["action"] == "shim_remove" and r["result"] == "ok"}
    assert auth in removed and str(env_file) in removed and shim in shims
    assert any(r["task_id"] == "4758" for r in recs)
    assert "tk_cleanup_secret" not in caplog.text


def test_task_env_file_write_writes_structured_audit(tmp_path, caplog):
    """F3：任务 env 文件落盘成功路径写结构化审计（不含敏感值）。"""
    import json
    import logging

    from src.domains.runtime.engine.task_env_file import write_task_env_file

    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        path = write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "tk_task_env_secret"})
    assert path and os.path.isfile(path)
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    hit = [r for r in recs if r["action"] == "task_env_file_write"]
    assert hit and hit[0]["path"] == path and hit[0]["result"] == "ok"
    assert "tk_task_env_secret" not in caplog.text


def test_hook_bash_env_uses_task_env_file_prefix(tmp_path):
    """CS2-01：BASH_ENV 挂接判定复用 task_env_file.ENV_FILE_PREFIX，前缀不漂移。"""
    from src.domains.runtime.engine.session_token_env import _hook_bash_env
    from src.domains.runtime.engine.task_env_file import ENV_FILE_PREFIX

    auth = _auth_file(tmp_path, "tk_prefix\n")
    shim = ensure_auth_file_shell_shim({AUTH_FILE_ENV: auth}, str(tmp_path))
    assert shim
    env_file = tmp_path / (ENV_FILE_PREFIX + "beef.env")
    env_file.write_text("export X=1\n", encoding="utf-8")
    env = {"BASH_ENV": str(env_file)}
    _hook_bash_env(env, shim)
    assert shim in env_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 真机 E2E 整改 R2（PR #3256 tb-20261229-0200）：D2-R1 刷新失败 / D1-R1 boot 边界
# ---------------------------------------------------------------------------


class _EmptyEnvClient:
    async def get_task_env_with_extra(self, tid):
        return {}, True, {}

    async def get_task_env(self, tid):
        return {}


@pytest.mark.parametrize("path", ["file_only", "explicit_same_task_file"])
def test_preflight_refresh_failure_clears_file_channel_and_does_not_resurrect(
        tmp_path, monkeypatch, path):
    """D2-R1/#7772：预检失败返回 ok=False 并清掉双通道，二次 normalize 不得复活陈旧 token。"""
    auth = _auth_file(tmp_path, "tk_stale_refresh\n")
    if path == "file_only":
        env = {AUTH_FILE_ENV: auth}
    else:
        env = {SESSION_TOKEN_ENV: "tk_stale_refresh", AUTH_FILE_ENV: auth,
               "GRAPE_TASK_ID": "4758"}
    assert normalize_session_token_env(
        env, source="task 4758 env", cwd=str(tmp_path)) is True
    assert env[SESSION_TOKEN_ENV] == "tk_stale_refresh"
    assert env[AUTH_FILE_ENV] == auth

    # #7772 worker 侧预检不做本地查表，本地可判失败面为格式无效；置无效值覆盖刷新失败清理路径。
    env[SESSION_TOKEN_ENV] = "not-a-session-token"
    from src.domains.runtime.engine import agent as ag
    task = {"id": "t_4758", "repo_key": "gitcode:o/r", "agent_type": "coding",
            "event_seq": 4758, "env_extra": {}}
    result = asyncio.run(ag._refresh_session_token_before_execution(
        _EmptyEnvClient(), "t_4758", task, env))
    assert result["ok"] is False
    assert result["error_code"] == "SESSION_TOKEN_INVALID"
    assert SESSION_TOKEN_ENV not in env
    assert AUTH_FILE_ENV not in env

    assert normalize_session_token_env(
        env, source="task 4758 env resync", cwd=str(tmp_path)) is False
    assert SESSION_TOKEN_ENV not in env


def test_boot_normalize_keeps_explicit_token_and_shared_auth_file(tmp_path):
    """D1-R1：boot 与启动脚本同口径——显式 token 存在时不动共享文件、不摘 AUTH_FILE。"""
    auth = _auth_file(tmp_path, "tk_shared_stale\n")
    env = {SESSION_TOKEN_ENV: "tk_explicit_boot", AUTH_FILE_ENV: auth}
    assert boot_normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == "tk_explicit_boot"
    assert env[AUTH_FILE_ENV] == auth
    assert open(auth, encoding="utf-8").read().strip() == "tk_shared_stale"


# ---------------------------------------------------------------------------
# QA D14 gate：空白显式 token 边界的跨实现一致性（Python / POSIX / PowerShell / 生成版 / shim）
# ---------------------------------------------------------------------------

def _run_generated_block_with_env(tmp_path, auth, extra_env, expect):
    home = tmp_path / "home"
    (home / ".grape").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in (SESSION_TOKEN_ENV, AUTH_FILE_ENV, "BASH_ENV")}
    env["HOME"] = str(home)
    env["ENV_FILE"] = str(home / ".grape" / "runtime.env")
    env["EXPECT"] = expect
    env[AUTH_FILE_ENV] = auth
    env.update(extra_env)
    script = _generated_start_worker_block() + "\n" + _CREDENTIAL_CHECK
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                          text=True, timeout=60)


def test_whitespace_only_explicit_token_falls_back_to_file_across_implementations(tmp_path):
    """D14 F1：显式 token 纯空白视为未设——四实现+shim 均回退有效凭据文件导出其 token。"""
    auth = _auth_file(tmp_path, "  tk_from_file \n")
    whitespace_token = "  \t "

    # 1) Python
    env = {SESSION_TOKEN_ENV: whitespace_token, AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env, strict=True) is True
    assert env[SESSION_TOKEN_ENV] == "tk_from_file"

    # 2) repo POSIX start-worker.sh
    repo = _run_start_worker(tmp_path, {SESSION_TOKEN_ENV: whitespace_token,
                                        AUTH_FILE_ENV: auth})
    assert repo.returncode == 0, repo.stderr
    assert "token=ok" in repo.stdout, repo.stdout
    assert "file=ok" in repo.stdout, repo.stdout
    assert "explicit=ok" not in repo.stdout, repo.stdout

    # 3) install-worker.sh 生成版
    generated = _run_generated_block_with_env(
        tmp_path, auth, {SESSION_TOKEN_ENV: whitespace_token}, expect="tk_from_file")
    assert generated.returncode == 0, generated.stderr
    assert "match=ok" in generated.stdout, generated.stdout

    # 4) PowerShell（源码断言 ASCII 空白字符类，与 Python/POSIX/生成版同口径）
    ps1 = open(os.path.join(ROOT, "scripts", "start-worker.ps1"), encoding="utf-8").read()
    assert "$env:GRAPE_SESSION_TOKEN -replace '[ \\t\\r\\n\\v\\f]', ''" in ps1
    assert "-replace '\\s', ''" not in ps1
    assert "if (-not $explicitToken -and $env:GRAPE_AUTH_FILE)" in ps1

    # 5) shell shim
    shim = ensure_auth_file_shell_shim({AUTH_FILE_ENV: auth}, str(tmp_path))
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        SESSION_TOKEN_ENV: whitespace_token,
        AUTH_FILE_ENV: auth,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'if [ "$GRAPE_SESSION_TOKEN" = "tk_from_file" ]; then echo match=ok; else echo match=no; fi'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "match=ok" in proc.stdout, proc.stdout


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_whitespace_only_explicit_token_missing_or_empty_file_fails_across_implementations(
        tmp_path, kind):
    """D14 F1：空白显式 token + 缺失/空文件——各实现统一按文件通道错误失败。"""
    auth = (str(tmp_path / "gone.tok") if kind == "missing"
            else _auth_file(tmp_path, " \n"))
    expect_msg = ("GRAPE_AUTH_FILE is not readable" if kind == "missing"
                  else "GRAPE_AUTH_FILE is empty")
    whitespace_token = " \t "

    # 1) Python strict
    env = {SESSION_TOKEN_ENV: whitespace_token, AUTH_FILE_ENV: auth}
    with pytest.raises(SessionTokenFileError,
                       match=("not a readable file" if kind == "missing" else "empty")):
        normalize_session_token_env(env, strict=True)

    # 2) repo POSIX start-worker.sh
    repo = _run_start_worker(tmp_path, {SESSION_TOKEN_ENV: whitespace_token,
                                        AUTH_FILE_ENV: auth})
    assert repo.returncode != 0
    assert expect_msg in repo.stderr, repo.stderr

    # 3) install-worker.sh 生成版
    generated = _run_generated_block_with_env(
        tmp_path, auth, {SESSION_TOKEN_ENV: whitespace_token}, expect="tk_from_file")
    assert generated.returncode != 0
    assert expect_msg in generated.stderr, generated.stderr


# ---------------------------------------------------------------------------
# D14 gate F1 remediation (PR #3256 QA device track 12-29): ASCII-only whitespace
# boundary across five implementations + non-strict blank token cleanup.
# ---------------------------------------------------------------------------

_ASCII_WS_TOKENS = [" ", "\t", "\n", "\r", "\f", "\v", " \t\r\n\v\f "]
_NBSP_TOKEN = " \u00a0\t "


def _fake_python_expect(dirpath):
    p = dirpath / "fake-python-expect.sh"
    p.write_text(
        "#!/bin/sh\n"
        'echo "token=${GRAPE_SESSION_TOKEN:+ok}"\n'
        'if [ "${GRAPE_SESSION_TOKEN:-}" = "${EXPECT_TOKEN:-}" ]; then echo "match=ok"; '
        'else echo "match=no"; fi\n',
        encoding="utf-8")
    os.chmod(p, stat.S_IRWXU)
    return str(p)


def _run_shim_token_check(tmp_path, auth, token_value, expect):
    shim = ensure_auth_file_shell_shim({AUTH_FILE_ENV: auth}, str(tmp_path))
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        AUTH_FILE_ENV: auth,
        "EXPECT_TOKEN": expect,
    }
    if token_value is not None:
        child_env[SESSION_TOKEN_ENV] = token_value
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'printf "token=%s\\n" "${GRAPE_SESSION_TOKEN:+ok}"; '
         'if [ "${GRAPE_SESSION_TOKEN:-}" = "${EXPECT_TOKEN:-}" ]; then echo match=ok; '
         'else echo match=no; fi'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return proc


@pytest.mark.parametrize("ws_token", _ASCII_WS_TOKENS)
def test_ascii_whitespace_only_explicit_token_falls_back_across_implementations(
        tmp_path, ws_token):
    """D14 F1：ASCII 空白（space/tab/CR/LF/VT/FF）显式 token 判空回退文件（五实现一致）。"""
    auth = _auth_file(tmp_path, "  tk_from_file \n")

    # 1) Python
    env = {SESSION_TOKEN_ENV: ws_token, AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env, strict=True) is True
    assert env[SESSION_TOKEN_ENV] == "tk_from_file"

    # 2) repo POSIX start-worker.sh
    repo = _run_start_worker(tmp_path, {SESSION_TOKEN_ENV: ws_token,
                                        AUTH_FILE_ENV: auth})
    assert repo.returncode == 0, repo.stderr
    assert "token=ok" in repo.stdout, repo.stdout
    assert "file=ok" in repo.stdout, repo.stdout
    assert "explicit=ok" not in repo.stdout, repo.stdout

    # 3) install-worker.sh generated block
    generated = _run_generated_block_with_env(
        tmp_path, auth, {SESSION_TOKEN_ENV: ws_token}, expect="tk_from_file")
    assert generated.returncode == 0, generated.stderr
    assert "match=ok" in generated.stdout, generated.stdout

    # 4) shell shim
    proc = _run_shim_token_check(tmp_path, auth, ws_token, "tk_from_file")
    assert "match=ok" in proc.stdout, proc.stdout


@pytest.mark.parametrize("ws_token", ["\f", "\v", "\r\n"])
@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_ascii_whitespace_only_explicit_token_missing_or_empty_file_fails(
        tmp_path, ws_token, kind):
    """D14 F1：ASCII 空白显式 token + 缺失/空文件——strict/启动脚本统一报错非零退出。"""
    auth = (str(tmp_path / "gone.tok") if kind == "missing"
            else _auth_file(tmp_path, " \n"))
    expect_msg = ("GRAPE_AUTH_FILE is not readable" if kind == "missing"
                  else "GRAPE_AUTH_FILE is empty")

    env = {SESSION_TOKEN_ENV: ws_token, AUTH_FILE_ENV: auth}
    with pytest.raises(SessionTokenFileError,
                       match=("not a readable file" if kind == "missing" else "empty")):
        normalize_session_token_env(env, strict=True)
    assert SESSION_TOKEN_ENV not in env

    repo = _run_start_worker(tmp_path, {SESSION_TOKEN_ENV: ws_token,
                                        AUTH_FILE_ENV: auth})
    assert repo.returncode != 0
    assert expect_msg in repo.stderr, repo.stderr

    generated = _run_generated_block_with_env(
        tmp_path, auth, {SESSION_TOKEN_ENV: ws_token}, expect="tk_from_file")
    assert generated.returncode != 0
    assert expect_msg in generated.stderr, generated.stderr


def test_nbsp_explicit_token_not_treated_as_whitespace_across_implementations(tmp_path):
    """D14 F1：NBSP（U+00A0）等 Unicode 空白不算空白，五实现一致保留为显式 token。"""
    nbsp_token = _NBSP_TOKEN
    auth = tmp_path / "auth.tok"  # non-task-owned name: Python must not rewrite it
    auth.write_text("tk_from_file\n", encoding="utf-8")
    os.chmod(auth, 0o600)
    auth = str(auth)

    # 1) Python
    env = {SESSION_TOKEN_ENV: nbsp_token, AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env, strict=True) is True
    assert env[SESSION_TOKEN_ENV] == nbsp_token
    assert open(auth, encoding="utf-8").read() == "tk_from_file\n"

    # 2) repo POSIX start-worker.sh
    repo = _run_start_worker(tmp_path, {
        SESSION_TOKEN_ENV: nbsp_token, AUTH_FILE_ENV: auth,
        "GRAPE_PYTHON": _fake_python_expect(tmp_path),
        "EXPECT_TOKEN": nbsp_token})
    assert repo.returncode == 0, repo.stderr
    assert "token=ok" in repo.stdout and "match=ok" in repo.stdout, repo.stdout

    # 3) install-worker.sh generated block
    generated = _run_generated_block_with_env(
        tmp_path, auth, {SESSION_TOKEN_ENV: nbsp_token}, expect=nbsp_token)
    assert generated.returncode == 0, generated.stderr
    assert "match=ok" in generated.stdout, generated.stdout

    # 4) shell shim
    proc = _run_shim_token_check(tmp_path, auth, nbsp_token, nbsp_token)
    assert "match=ok" in proc.stdout, proc.stdout

    # 5) PowerShell source assertion (ASCII char class, never \s)
    ps1 = open(os.path.join(ROOT, "scripts", "start-worker.ps1"), encoding="utf-8").read()
    assert "-replace '[ \\t\\r\\n\\v\\f]', ''" in ps1
    assert "-replace '\\s', ''" not in ps1


def test_nbsp_in_auth_file_preserved_across_implementations(tmp_path):
    """D14 F1：凭据文件内 NBSP 不是空白，读值五实现一致保留（只去 ASCII 空白）。"""
    auth = str(tmp_path / "auth.tok")
    with open(auth, "w", encoding="utf-8") as fh:
        fh.write(" tk\u00a0x \n")
    os.chmod(auth, 0o600)
    expected = "tk\u00a0x"

    env = {AUTH_FILE_ENV: auth}
    assert normalize_session_token_env(env) is True
    assert env[SESSION_TOKEN_ENV] == expected

    repo = _run_start_worker(tmp_path, {
        AUTH_FILE_ENV: auth, "GRAPE_PYTHON": _fake_python_expect(tmp_path),
        "EXPECT_TOKEN": expected})
    assert repo.returncode == 0, repo.stderr
    assert "match=ok" in repo.stdout, repo.stdout

    generated = _run_generated_block_with_env(tmp_path, auth, {}, expect=expected)
    assert generated.returncode == 0, generated.stderr
    assert "match=ok" in generated.stdout, generated.stdout

    proc = _run_shim_token_check(tmp_path, auth, None, expected)
    assert "match=ok" in proc.stdout, proc.stdout


@pytest.mark.parametrize("kind", ["missing", "empty", "no_auth_file"])
def test_non_strict_whitespace_only_explicit_token_cleared_without_valid_file(
        tmp_path, kind, caplog):
    """D14 F1：non-strict 空白显式 token + 文件不可用时移除空白值，并保留审计/告警。"""
    import json
    import logging

    ws_token = " \t\r\n\v\f "
    if kind == "missing":
        auth = str(tmp_path / "gone.tok")
        env = {SESSION_TOKEN_ENV: ws_token, AUTH_FILE_ENV: auth}
        expect_msg = "not a readable file"
    elif kind == "empty":
        auth = _auth_file(tmp_path, "  \n")
        env = {SESSION_TOKEN_ENV: ws_token, AUTH_FILE_ENV: auth}
        expect_msg = "is empty"
    else:
        env = {SESSION_TOKEN_ENV: ws_token}
        expect_msg = None

    with caplog.at_level(logging.INFO,
                         logger="src.domains.runtime.engine.session_token_env"):
        assert normalize_session_token_env(
            env, source="unit d14", task_id="4758") is False
    assert SESSION_TOKEN_ENV not in env, "blank explicit token must not stay set"
    assert not env.get(SESSION_TOKEN_ENV)
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    assert any(r["action"] == "explicit_token_clear" and r["task_id"] == "4758"
               for r in recs), "must record structured audit for cleared blank token"
    assert "was ASCII whitespace only; cleared" in caplog.text
    if expect_msg:
        assert expect_msg in caplog.text
    assert "tk_" not in caplog.text


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_shim_whitespace_only_explicit_token_does_not_leave_blank_value(tmp_path, kind):
    """D14 F1：shim 在空白显式 token + 不可读/空文件时不留下已设空白值。"""
    ws_token = " \t\r\n\v\f "
    auth = (str(tmp_path / "gone.tok") if kind == "missing"
            else _auth_file(tmp_path, " \n"))
    shim = ensure_auth_file_shell_shim({AUTH_FILE_ENV: auth}, str(tmp_path))
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "BASH_ENV": shim,
        SESSION_TOKEN_ENV: ws_token,
        AUTH_FILE_ENV: auth,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'printf "%s" "${GRAPE_SESSION_TOKEN:+ok}"'],
        env=child_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", f"blank token stayed set: {proc.stdout!r}"


# ---------------------------------------------------------------------------
# 设备域复审 F4（PR #3256 @d6615665）：陈旧文件清扫审计必须与磁盘事实一致
# ---------------------------------------------------------------------------


def _audit_records(caplog, action):
    import json
    recs = [json.loads(r.message.split("credential_file_audit ", 1)[1])
            for r in caplog.records if "credential_file_audit" in r.message]
    return [r for r in recs if r["action"] == action]


def test_stale_cleanup_retained_file_writes_no_audit(tmp_path, caplog):
    """F4：mtime 未过 cutoff 的保留文件不得写 stale_remove 审计。"""
    import logging

    from src.domains.runtime.agents.executor import _cleanup_session_auth_file

    keep = tmp_path / ".grape-sess-keep1234.tok"
    keep.write_text("tk_keep_secret\n", encoding="utf-8")
    started = time.time()
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        _cleanup_session_auth_file(str(tmp_path), None, started, None, task_id="4758")
    assert keep.exists()
    assert _audit_records(caplog, "stale_remove") == []
    assert "tk_keep_secret" not in caplog.text


def test_stale_cleanup_removes_old_file_with_audit(tmp_path, caplog):
    """F4：过期陈旧文件删除成功才写 stale_remove ok。"""
    import logging

    from src.domains.runtime.agents.executor import _cleanup_session_auth_file

    old = tmp_path / ".grape-sess-old12345.tok"
    old.write_text("tk_old_secret\n", encoding="utf-8")
    started = time.time()
    os.utime(old, (started - 7 * 3600, started - 7 * 3600))
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        _cleanup_session_auth_file(str(tmp_path), None, started, None, task_id="4758")
    assert not old.exists()
    hit = _audit_records(caplog, "stale_remove")
    assert hit and hit[0]["path"] == str(old) and hit[0]["result"] == "ok"


def test_stale_cleanup_unlink_failure_writes_failed_audit(tmp_path, caplog, monkeypatch):
    """F4：陈旧文件删除失败必须留 failed 审计（含异常类型），不得静默。"""
    import logging

    from src.domains.runtime.agents import executor

    old = tmp_path / ".grape-sess-fail123.tok"
    old.write_text("tk_fail_secret\n", encoding="utf-8")
    started = time.time()
    os.utime(old, (started - 7 * 3600, started - 7 * 3600))
    real_unlink = os.unlink

    def _boom(path):
        if str(path) == str(old):
            raise OSError("busy")
        return real_unlink(path)

    monkeypatch.setattr(executor.os, "unlink", _boom)
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        executor._cleanup_session_auth_file(str(tmp_path), None, started, None, task_id="4758")
    assert old.exists()
    hit = _audit_records(caplog, "stale_remove")
    assert hit and hit[0]["path"] == str(old)
    assert hit[0]["result"] == "failed" and hit[0]["detail"] == "OSError"


def test_stale_cleanup_stat_failure_writes_failed_audit_and_continues(tmp_path, caplog, monkeypatch):
    """CS8-02：stat 失败必须落 failed 审计（含异常类型+warning）并继续清理同批其它过期文件。"""
    import logging

    from src.domains.runtime.agents import executor

    bad = tmp_path / ".grape-sess-bad12345.tok"
    good = tmp_path / ".grape-sess-good1234.tok"
    for p in (bad, good):
        p.write_text("tk_stat_secret\n", encoding="utf-8")
    started = time.time()
    for p in (bad, good):
        os.utime(p, (started - 7 * 3600, started - 7 * 3600))
    real_getmtime = os.path.getmtime

    def _boom(path):
        if str(path) == str(bad):
            raise PermissionError(13, "denied")
        return real_getmtime(path)

    monkeypatch.setattr(executor.os.path, "getmtime", _boom)
    with caplog.at_level(logging.INFO, logger="src.domains.runtime.engine.session_token_env"):
        executor._cleanup_session_auth_file(str(tmp_path), None, started, None, task_id="4758")
    assert bad.exists()
    assert not good.exists()
    by_path = {r["path"]: r for r in _audit_records(caplog, "stale_remove")}
    assert by_path[str(bad)]["result"] == "failed"
    assert by_path[str(bad)]["detail"] == "PermissionError"
    assert by_path[str(good)]["result"] == "ok"
    assert any("failed to stat stale candidate" in r.getMessage() and str(bad) in r.getMessage()
               for r in caplog.records)
    assert "tk_stat_secret" not in caplog.text
