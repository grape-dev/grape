import importlib
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine import dependency_check as dep

REPO_KEY = "gitcode:owner/repo"
REF_LINE = "refs/heads/feat/x abc123 refs/heads/feat/x 000\n"
CLOSED_PG_PORT = 1


def _fake_guard(root, marker, rc=0):
    real_root = bg._hook_root()
    real_path = bg._hook_module_path()
    module = Path(root) / "src" / "domains" / "runtime" / "engine" / "branch_guard.py"
    module.parent.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (Path(root) / "src" / rel / "__init__.py").write_text("", encoding="utf-8")
    module.write_text(
        "import importlib.util, sys\n"
        f"sys.path.insert(0, {real_root!r})\n"
        f"_spec = importlib.util.spec_from_file_location('real_branch_guard', {real_path!r})\n"
        "_real = importlib.util.module_from_spec(_spec)\n"
        "_spec.loader.exec_module(_real)\n"
        "\n"
        "def pre_push_env_probe_main():\n"
        "    return _real.pre_push_env_probe_main()\n"
        "\n"
        "def pre_push_env_degrade_main(argv=None):\n"
        "    return _real.pre_push_env_degrade_main(argv)\n"
        "\n"
        "def hook_main(argv=None):\n"
        f"    print('guard-ran={marker}', file=sys.stderr)\n"
        f"    return {rc}\n",
        encoding="utf-8")
    return Path(root)


def _bin_dir(tmp_path, pnpm=True):
    bindir = Path(tmp_path) / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for name in ("cat", "mktemp", "dirname", "rm", "git", "mkdir", "tr"):
        target = shutil.which(name)
        assert target, name
        (bindir / name).symlink_to(target)
    if pnpm:
        pnpm_bin = bindir / "pnpm"
        pnpm_bin.write_text("#!/bin/sh\necho 10.4.0\n", encoding="utf-8")
        pnpm_bin.chmod(0o755)
    return bindir


def _hook_env(bindir, pg_port=CLOSED_PG_PORT, creds=False, strict=False):
    env = {
        "PATH": str(bindir),
        "HOME": os.environ.get("HOME", "/root"),
        "GRAPE_PYTHON": sys.executable,
        "GRAPE_PG_HOST": "127.0.0.1",
        "GRAPE_PG_PORT": str(pg_port),
    }
    if creds:
        env["DATABASE_URL"] = f"postgres://grape:secret@127.0.0.1:{pg_port}/grape"
    if strict:
        env[dep.PRE_PUSH_ENV_STRICT_ENV] = "1"
    return env


def _install(tmp_path, monkeypatch, local_body, marker_name):
    deployed = _fake_guard(Path(tmp_path) / "deployed", "deployed")
    repo = Path(tmp_path) / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
    monkeypatch.setattr(bg, "_hook_root", lambda: str(deployed))
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hooks = Path(bg._hooks_dir(str(repo)))
    local = hooks / "pre-push.grape-local"
    local.write_text(local_body.replace("{MARKER}", str(Path(tmp_path) / marker_name)),
                     encoding="utf-8")
    local.chmod(0o755)
    return repo, str(hooks / "pre-push")


_PNPM_MISSING_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'sh: 1: pnpm: not found' >&2\n"
    "exit 3\n")
_PG_DOWN_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    'echo \'psql: error: connection to server at "127.0.0.1", port 1 failed: '
    "Connection refused' >&2\n"
    "exit 3\n")
_DB_AUTH_FAILED_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    'echo \'psql: error: connection to server at "127.0.0.1", port 5432 failed: '
    'FATAL:  password authentication failed for user "grape"\' >&2\n'
    "exit 3\n")
_PASSING_LOCAL_HOOK = "#!/bin/sh\n" 'echo ran > "{MARKER}"\n' "exit 0\n"
_UNRELATED_FAILING_LOCAL_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'ruff check: 3 errors' >&2\n"
    "exit 3\n")
_DB_WORD_FAILING_LOCAL_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'FAILED tests/test_store.py::test_snapshot - AssertionError: expected "
    "database connection refused' >&2\n"
    "exit 3\n")
_CREDENTIAL_WORD_FAILING_LOCAL_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'FAILED tests/test_auth.py::test_password_reset - AssertionError: "
    "password credential mismatch' >&2\n"
    "exit 3\n")
_RC127_LOCAL_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'sh: 1: some-command: not found' >&2\n"
    "exit 127\n")


def _run(hook, repo, env):
    return subprocess.run(["/bin/sh", hook, "origin", "url"], check=False,
                          input=REF_LINE, text=True, capture_output=True,
                          env=env, cwd=str(repo))


def _task_db(path, task_id="t-7112"):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, errors TEXT)")
    conn.execute("INSERT INTO agent_tasks VALUES (?, ?)", (task_id, None))
    conn.commit()
    conn.close()


@pytest.fixture
def pg_listener():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()



def test_missing_pnpm_degrades_and_records_env_degrade(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "pnpm-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert (Path(tmp_path) / "pnpm-ran.txt").read_text().strip() == "ran"
    assert "skipped_env_missing" in r.stderr
    assert "缺什么" in r.stderr and "怎么补" in r.stderr and "降级后失去什么" in r.stderr
    assert "pnpm_missing" in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" in r.stderr
    assert "guard-ran=deployed" in r.stderr
    assert "pnpm: not found" in r.stderr


def test_missing_postgres_degrades_without_credential_noise(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PG_DOWN_HOOK, "pg-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=CLOSED_PG_PORT)

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "postgres_missing" in r.stderr
    assert "db_credential_missing" not in r.stderr
    assert "guard-ran=deployed" in r.stderr


def test_missing_db_credential_degrades_when_server_reachable(tmp_path, monkeypatch,
                                                             pg_listener):
    repo, hook = _install(tmp_path, monkeypatch, _DB_AUTH_FAILED_HOOK, "cred-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=pg_listener)

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "db_credential_missing" in r.stderr
    assert "DATABASE_URL" in r.stderr
    assert "guard-ran=deployed" in r.stderr



def test_strict_mode_restores_hard_failure(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "strict-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False), strict=True)

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert "严格模式" in r.stderr and "skipped_env_missing" in r.stderr
    assert "guard-ran=deployed" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr


def test_unrelated_failure_with_missing_pnpm_hard_fails(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _UNRELATED_FAILING_LOCAL_HOOK,
                          "unrelated-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert (Path(tmp_path) / "unrelated-ran.txt").read_text().strip() == "ran"
    assert "skipped_env_missing" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr
    assert "无法确认该失败由环境缺失引起" in r.stderr
    assert dep.PRE_PUSH_ENV_DEGRADE_ENV in r.stderr
    assert "guard-ran=deployed" not in r.stderr


def test_database_words_in_failure_output_hard_fail(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _DB_WORD_FAILING_LOCAL_HOOK,
                          "db-word-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=CLOSED_PG_PORT)

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert "PostgreSQL" in r.stderr
    assert "无法确认该失败由环境缺失引起" in r.stderr
    assert "skipped_env_missing" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr
    assert "guard-ran=deployed" not in r.stderr


def test_credential_words_in_failure_output_hard_fail(tmp_path, monkeypatch, pg_listener):
    repo, hook = _install(tmp_path, monkeypatch, _CREDENTIAL_WORD_FAILING_LOCAL_HOOK,
                          "cred-word-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=pg_listener)

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert "数据库凭据" in r.stderr
    assert "skipped_env_missing" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr
    assert "guard-ran=deployed" not in r.stderr


def test_force_degrade_channel_degrades_unrelated_failure(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _UNRELATED_FAILING_LOCAL_HOOK,
                          "forced-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))
    env[dep.PRE_PUSH_ENV_DEGRADE_ENV] = "1"

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "skipped_env_missing" in r.stderr
    assert "人工确认强制降级" in r.stderr
    assert "guard-ran=deployed" in r.stderr


def test_local_rc_127_degrades_even_without_matching_output(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _RC127_LOCAL_HOOK, "rc127-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "skipped_env_missing" in r.stderr
    assert "hook_exit=127" in r.stderr
    assert "guard-ran=deployed" in r.stderr


def test_env_degrade_persists_inside_real_hook_process(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "persist-ran.txt")
    db_path = Path(tmp_path) / "tasks.db"
    _task_db(db_path)
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))
    env.update({
        "GRAPE_TASK_ID": "t-7112",
        "DEVOPS_DB_PATH": str(db_path),
        "DEVOPS_DB_BACKEND": "sqlite",
    })

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "已写入任务诊断槽" in r.stderr
    errors = sqlite3.connect(db_path).execute(
        "SELECT errors FROM agent_tasks WHERE id='t-7112'").fetchone()[0]
    entries = importlib.import_module("json").loads(errors)
    degraded = [e for e in entries if e["error_code"] == dep.ENV_DEGRADE_ERROR_CODE]
    assert len(degraded) == 1
    assert degraded[0]["hook_exit_code"] == 3
    assert "pnpm: not found" in degraded[0]["hook_output_tail"]
    assert dep.PRE_PUSH_REASON_PNPM_MISSING in degraded[0]["reasons"]
    assert dep.PRE_PUSH_REASON_POSTGRES_MISSING in degraded[0]["reasons"]


def test_no_task_id_reports_not_persisted(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "no-task-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "skipped_env_missing" in r.stderr
    assert "未写入任务诊断槽" in r.stderr
    assert "已写入任务诊断槽" not in r.stderr
    assert dep.ENV_DEGRADE_WRITE_FAILED_MARKER not in r.stderr


def test_env_degrade_write_failure_emits_aggregate_marker(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "missing-row-ran.txt")
    db_path = Path(tmp_path) / "tasks.db"
    _task_db(db_path, task_id="someone-else")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))
    env.update({
        "GRAPE_TASK_ID": "t-7112",
        "DEVOPS_DB_PATH": str(db_path),
        "DEVOPS_DB_BACKEND": "sqlite",
    })

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert dep.ENV_DEGRADE_WRITE_FAILED_MARKER in r.stderr
    assert "task=t-7112" in r.stderr and "task_row_missing" in r.stderr
    assert "skipped_env_missing" in r.stderr


def test_code_failure_still_hard_fails_when_dependencies_present(tmp_path, monkeypatch,
                                                               pg_listener):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "full-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=pg_listener, creds=True)

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert "pre-push-env" not in r.stderr
    assert "guard-ran=deployed" not in r.stderr


def test_dependencies_present_and_hook_passes_keeps_previous_behavior(tmp_path, monkeypatch,
                                                                     pg_listener):
    repo, hook = _install(tmp_path, monkeypatch, _PASSING_LOCAL_HOOK, "pass-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=pg_listener, creds=True)

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert (Path(tmp_path) / "pass-ran.txt").read_text().strip() == "ran"
    assert "pre-push-env" not in r.stderr
    assert "guard-ran=deployed" in r.stderr


def test_env_missing_with_passing_hook_records_no_degrade(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PASSING_LOCAL_HOOK, "quiet-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert (Path(tmp_path) / "quiet-ran.txt").read_text().strip() == "ran"
    assert "skipped_env_missing" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr



def test_probe_reports_broken_pnpm_as_missing():
    ok, missing, hint = dep.probe_pre_push_dependencies(
        env={"DATABASE_URL": "postgres://u:p@127.0.0.1:5432/grape"},
        which=lambda name: "/usr/bin/pnpm" if name == "pnpm" else "",
        run=lambda argv, timeout: (False, "'node': command not found"),
        tcp=lambda host, port, timeout: True)

    assert ok is False
    assert [m["code"] for m in missing] == [dep.PRE_PUSH_REASON_PNPM_MISSING]
    assert "node" in missing[0]["detail"]
    assert "pnpm" in hint


def test_record_env_degrade_writes_task_diagnostic_slot(monkeypatch):
    from src.domains.runtime.engine import env_extra_security as ees

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, errors TEXT)")
    conn.execute("INSERT INTO agent_tasks VALUES (?, ?)",
                 ("t-7112", '[{"error_code": "other", "message": "keep me"}]'))
    conn.commit()

    class _Ctx:
        def __enter__(self):
            return conn

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda: _Ctx())
    monkeypatch.setattr(ees, "_nested_under_process_db_lock", lambda: False)
    missing = [{"code": dep.PRE_PUSH_REASON_PNPM_MISSING, "detail": "no pnpm"}]

    entry = dep.record_env_degrade(missing, repo_key=REPO_KEY, task_id="t-7112",
                                   hook_exit_code=3)

    rows = importlib.import_module("json").loads(
        conn.execute("SELECT errors FROM agent_tasks WHERE id='t-7112'").fetchone()[0])
    assert entry["error_code"] == dep.ENV_DEGRADE_ERROR_CODE
    assert entry["reasons"] == [dep.PRE_PUSH_REASON_PNPM_MISSING]
    assert entry["sub_item"] == dep.PRE_PUSH_SUB_ITEM
    assert entry["hook_exit_code"] == 3
    assert [r["error_code"] for r in rows] == ["other", dep.ENV_DEGRADE_ERROR_CODE]
    dep.record_env_degrade(missing, repo_key=REPO_KEY, task_id="t-7112", hook_exit_code=4)
    rows2 = importlib.import_module("json").loads(
        conn.execute("SELECT errors FROM agent_tasks WHERE id='t-7112'").fetchone()[0])
    assert [r["error_code"] for r in rows2] == ["other", dep.ENV_DEGRADE_ERROR_CODE]
    assert rows2[-1]["hook_exit_code"] == 4
