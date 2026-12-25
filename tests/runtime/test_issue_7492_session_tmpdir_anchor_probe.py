"""Issue #7492：锚点缺失时先在工作区持久目录写探针，写成功即按可写继续。

缺陷是锚点（持久探针令牌）缺失被消费侧直接当成只读：会话实际可写却走错
A2A/收尾分支。本套件证明：探针缺失时守卫先在工作区 `.tmp/<task-key>` 写探针，
成功即切到持久目录继续可写；只有探针写入失败才输出可检索的只读原因；任务终态
清理不留临时目录与探针文件。
"""
import json
import os
import subprocess

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine import task_env_file as tef


def _prepare(tmp_path, task_id, engine="opencode"):
    root = tmp_path / "root"
    root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env = st.inject_session_tmpdir_env(
        {"PATH": os.environ.get("PATH", "")}, task_id, root=str(root))
    env[st.ENV_ENGINE] = engine
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    guard = tef.apply_task_env_channel(env, str(workspace), {})
    assert guard and os.path.isfile(guard)
    st.install_shell_guards(env, workspace=str(workspace))
    return env, workspace, guard


def _run_bash(env, script):
    return subprocess.run(["bash", "-c", script], check=False, capture_output=True,
                          text=True, timeout=30, env=env)


def _event_from_stderr(stderr):
    for line in (stderr or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if str(payload.get("event", "")).startswith("session tmpdir"):
            return payload
    return {}


def test_missing_anchor_writes_workspace_probe_and_stays_writable(tmp_path):
    task_id = "t_7492_anchor"
    env, workspace, _guard = _prepare(tmp_path, task_id)
    declared = env[st.ENV_TASK_TMPDIR]
    persistent = st.workspace_session_tmpdir(str(workspace), task_id)

    # 锚点（声明目录探针）缺失：不能据此判只读。
    os.remove(os.path.join(declared, st._PERSIST_PROBE_NAME))

    proc = _run_bash(env, 'printf "%s" "$TASK_TMPDIR"')
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == persistent

    # 探针与期望令牌已写进工作区持久目录，下一次准备可继续比对。
    assert os.path.isfile(os.path.join(persistent, st._PERSIST_PROBE_NAME))
    assert os.path.isfile(os.path.join(persistent, st._PERSIST_EXPECT_NAME))
    event = _event_from_stderr(proc.stderr)
    assert event.get("event") == "session tmpdir switched"
    assert event.get("task_id") == task_id

    # 会话可写：在持久目录写锚点，下一块可回读。
    wrote = _run_bash(
        env, 'mkdir -p "$TASK_TMPDIR/anchor" && printf A > "$TASK_TMPDIR/anchor/a.txt"')
    assert wrote.returncode == 0, wrote.stderr
    read = _run_bash(env, 'cat "$TASK_TMPDIR/anchor/a.txt"')
    assert read.returncode == 0, read.stderr
    assert read.stdout == "A"


def test_anchor_probe_write_failure_reports_readonly_reason(tmp_path):
    task_id = "t_7492_anchor_fail"
    env, workspace, _guard = _prepare(tmp_path, task_id)
    declared = env[st.ENV_TASK_TMPDIR]
    persistent = st.workspace_session_tmpdir(str(workspace), task_id)

    os.remove(os.path.join(declared, st._PERSIST_PROBE_NAME))
    # 让持久目录的探针文件写入失败：同名路径是目录，printf 重定向必然失败。
    os.makedirs(os.path.join(persistent, st._PERSIST_PROBE_NAME))

    proc = _run_bash(env, 'printf "%s" "$TASK_TMPDIR"')
    assert proc.returncode == 0, proc.stderr
    # 探针写不进去才回落只读：本次不改路径。
    assert proc.stdout.strip() == declared

    event = _event_from_stderr(proc.stderr)
    assert event.get("event") == "session tmpdir anchor missing"
    assert event.get("class") == st.FAILURE_FALLBACK_FAILED
    assert event.get("reason") == st._REASON_ANCHOR_PROBE_FAILED
    assert event.get("readonly") is True
    assert event.get("task_id") == task_id
    assert event.get("original") == declared


def test_verify_recovers_missing_expect_token(tmp_path):
    task_id = "t_7492_verify"
    env, workspace, _guard = _prepare(tmp_path, task_id)
    persistent = st.workspace_session_tmpdir(str(workspace), task_id)
    # 期望令牌缺失（锚点缺失）不是只读：verify 重新在工作区写探针并保持可写。
    os.remove(os.path.join(persistent, st._PERSIST_EXPECT_NAME))

    st.verify_session_tmpdir(env, workspace=str(workspace))
    assert os.path.isfile(os.path.join(persistent, st._PERSIST_PROBE_NAME))
    assert os.path.isfile(os.path.join(persistent, st._PERSIST_EXPECT_NAME))
    assert env[st.ENV_TASK_TMPDIR] == env[st.ENV_SESSION_DIR]


def test_terminal_cleanup_leaves_no_tmpdir_or_probe(tmp_path):
    task_id = "t_7492_cleanup"
    env, workspace, _guard = _prepare(tmp_path, task_id)
    declared = env[st.ENV_TASK_TMPDIR]
    persistent = st.workspace_session_tmpdir(str(workspace), task_id)
    assert os.path.isdir(declared)
    assert os.path.isdir(persistent)

    assert st.cleanup_session_tmpdir(env, root=str(tmp_path / "root"))
    assert not os.path.exists(declared)
    assert not os.path.exists(persistent)
    for name in (st._PERSIST_PROBE_NAME, st._PERSIST_EXPECT_NAME,
                 st._STATE_NAME, st._MARKER_NAME):
        assert not os.path.exists(os.path.join(persistent, name))
    assert st.ENV_TASK_TMPDIR not in env