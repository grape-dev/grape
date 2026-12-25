"""Issue #7112：编码工作区 pre-push 环境依赖探测与可降级门禁。

背景（后台反馈 42954/42991/42999 聚合）：coding worktree 的 pre-push 会执行目标仓库
自带的钩子（安装时保留为 ``pre-push.grape-local``，如 ``pnpm verify:fast``），它依赖
本机 pnpm / PostgreSQL / 数据库凭据。工作区缺依赖时钩子必然失败，改动前门禁原样硬失败
→ Agent 无法推送交付。

覆盖（走真实安装出来的钩子脚本，不是只测函数）：
- 三类缺失（缺 pnpm / 缺 PostgreSQL / 缺数据库凭据）不再硬拦，诊断给「缺什么 + 怎么补 +
  降级后失去什么」，降级事实回写 env_degrade，分支守卫仍照常执行；
- 依赖齐全时行为与改动前一致：钩子失败仍硬失败（真实代码/测试失败不放过）；
- 失败输出只带 database / password / connection refused 这类泛词时，证据不成立、保持硬失败；
- 未取得任务 id 时不落库，诊断如实说「未写入任务诊断槽」；
- 严格模式 ``GRAPE_PRE_PUSH_ENV_STRICT=1`` 恢复硬失败语义；
- 依赖齐全、或依赖缺失但钩子自己通过时，都不产生降级记录（避免无差别丢掉本地检查）。
"""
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
# 确定不可达的本地端口（127.0.0.1:1 无监听；不依赖「先 bind 再关」的竞态）。
CLOSED_PG_PORT = 1


def _fake_guard(root, marker, rc=0):
    """部署态假守卫：门禁子模式委托真实实现，hook_main 只留可观测 marker。

    真守卫会做租约/漂移/PR 查询（依赖 DB 与远端），与本 Issue 关注的门禁分流无关；
    probe/degrade 两个子模式必须走真实实现，否则测的还是测试自己的逻辑。
    """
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
    """只含钩子 shell 层必需工具（+可选假 pnpm）的 PATH，保证探测结果确定。"""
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
    """钩子执行环境：从零构造（不继承 runner 的 DATABASE_URL/PGHOST 等，避免串味）。"""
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


# 本地钩子（如 `pnpm verify:fast`）缺依赖时的真实失败形态：命令/客户端自己的报错。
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
# 与 pnpm/PostgreSQL/凭据都无关的真实失败：探测到缺失也不得据此降级（QA F1）。
_UNRELATED_FAILING_LOCAL_HOOK = (
    "#!/bin/sh\n"
    'echo ran > "{MARKER}"\n'
    "echo 'ruff check: 3 errors' >&2\n"
    "exit 3\n")
# 真实用例失败输出里出现 database / connection refused / password 这类词：它们不指向
# 本机缺哪一项，同样不得据此降级（QA F1 边界）。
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
    """真实钩子进程写诊断槽用的 sqlite 任务库（DEVOPS_DB_PATH + sqlite 后端）。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, errors TEXT)")
    conn.execute("INSERT INTO agent_tasks VALUES (?, ?)", (task_id, None))
    conn.commit()
    conn.close()


@pytest.fixture
def pg_listener():
    """可连接的本地端口（冒充已就绪的 PostgreSQL 实例）。"""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()


# ===================== 三类缺失：降级 + 诊断 + env_degrade =====================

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
    # 子项降级只针对环境依赖的本地钩子：分支守卫照常执行。
    assert "guard-ran=deployed" in r.stderr
    # 本地钩子自己的失败输出必须留在用户可见通道里，不因降级被吞。
    assert "pnpm: not found" in r.stderr


def test_missing_postgres_degrades_without_credential_noise(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PG_DOWN_HOOK, "pg-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=True), pg_port=CLOSED_PG_PORT)

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "postgres_missing" in r.stderr
    # 服务都不可达时无法区分「没凭据」与「没库」，不得把后者误报成凭据缺失。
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


# ===================== 严格模式 / 真实失败 / 齐全回归 =====================

def test_strict_mode_restores_hard_failure(tmp_path, monkeypatch):
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "strict-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False), strict=True)

    r = _run(hook, repo, env)

    assert r.returncode == 3, r.stderr
    assert "严格模式" in r.stderr and "skipped_env_missing" in r.stderr
    # 严格模式阻断发生在本地钩子之后：守卫不再执行，也不写降级记录。
    assert "guard-ran=deployed" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr


def test_unrelated_failure_with_missing_pnpm_hard_fails(tmp_path, monkeypatch):
    """失败侧证据不足：缺 pnpm 但钩子输出是 lint 错误，不得降级放行（QA F1）。"""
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
    """失败输出含 database / connection refused 但未点名客户端：不得当成缺 PostgreSQL（QA F1）。"""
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
    """pg 可达但失败输出只是提到 password/credential 的用例失败：不得判成缺凭据（QA F1）。"""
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
    """显式确认通道：人工确认环境缺失后，证据不足的失败也可强制降级。"""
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
    """退出码 126/127 自身即失败侧一手证据，输出无需命中缺失项。"""
    repo, hook = _install(tmp_path, monkeypatch, _RC127_LOCAL_HOOK, "rc127-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "skipped_env_missing" in r.stderr
    assert "hook_exit=127" in r.stderr
    assert "guard-ran=deployed" in r.stderr


def test_env_degrade_persists_inside_real_hook_process(tmp_path, monkeypatch):
    """真实钩子独立进程里落库：SELECT errors 能看到 env_degrade + 输出尾部（QA F2）。"""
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
    """未取得 GRAPE_TASK_ID 时不落库，诊断不得声称「已写入任务诊断槽」（QA F2）。"""
    repo, hook = _install(tmp_path, monkeypatch, _PNPM_MISSING_HOOK, "no-task-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert "skipped_env_missing" in r.stderr
    assert "未写入任务诊断槽" in r.stderr
    assert "已写入任务诊断槽" not in r.stderr
    # 没取得任务 id 不算写失败：不得冒充可聚合 marker。
    assert dep.ENV_DEGRADE_WRITE_FAILED_MARKER not in r.stderr


def test_env_degrade_write_failure_emits_aggregate_marker(tmp_path, monkeypatch):
    """诊断槽写不进去（任务行缺失）时升级为固定 marker，不再 debug 静默。"""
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
    """探测只给失败归因，不做执行前跳过：钩子自己通过时不得记降级。"""
    repo, hook = _install(tmp_path, monkeypatch, _PASSING_LOCAL_HOOK, "quiet-ran.txt")
    env = _hook_env(_bin_dir(tmp_path, pnpm=False))

    r = _run(hook, repo, env)

    assert r.returncode == 0, r.stderr
    assert (Path(tmp_path) / "quiet-ran.txt").read_text().strip() == "ran"
    assert "skipped_env_missing" not in r.stderr
    assert f"{dep.ENV_DEGRADE_ERROR_CODE}：reasons=" not in r.stderr


# ===================== 探测自身分支 / env_degrade 落库 =====================

def test_probe_reports_broken_pnpm_as_missing():
    """pnpm 在 PATH 里但 `pnpm --version` 失败（Node 版本/安装损坏）同样算缺失。"""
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
    """降级事实写进 agent_tasks.errors 诊断槽（同 error_code 幂等覆盖）。"""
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
    # 第二次同 error_code 覆盖，不累积成两条 env_degrade。
    dep.record_env_degrade(missing, repo_key=REPO_KEY, task_id="t-7112", hook_exit_code=4)
    rows2 = importlib.import_module("json").loads(
        conn.execute("SELECT errors FROM agent_tasks WHERE id='t-7112'").fetchone()[0])
    assert [r["error_code"] for r in rows2] == ["other", dep.ENV_DEGRADE_ERROR_CODE]
    assert rows2[-1]["hook_exit_code"] == 4