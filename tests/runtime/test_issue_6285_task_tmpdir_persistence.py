"""Issue #6285：`TASK_TMPDIR` 指向的 `/tmp` 在 bash 块之间不持久。

缺陷：声明路径「存在且可写」不等于「跨 bash 块持久」。沙箱把 `/tmp` 挂成私有
tmpfs，两次 bash 块之间被清空后，runbook 锚点文件丢失，误判只读并把可写会话降级。

本用例覆盖：
- 首次准备写持久性探针，声明路径可持久时保持既有优先级（无回退、无 WARN）；
- 探针仍在 → 下次准备继续信任声明路径；
- 探针被清空（存在且可写但跨准备清空）→ 回退工作区 `<workspace>/.tmp/<task-key>`；
- 跨进程单次 prepare 识别清空：期望令牌持久到工作区，新进程清空 `/tmp` 后首个 prepare
  即判非持久（不依赖同进程第二次 prepare / 进程内 `_PROBE_SEEN`）；
- 工作区回退标记跨进程重启仍生效，锚点文件跨块可读；
- 探针写失败 fail-open 回旧行为 + WARN；
- 沙箱 tmpfs 场景直接判非持久；未开沙箱的 `/tmp` 可持久环境行为不变。
"""
import logging
import os
import shutil

from src.domains.runtime.engine import session_tmpdir as st


def _dirs(tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    return root, workspace


def _expected_workspace_tmp(workspace, task_id):
    return os.path.join(str(workspace), ".tmp", st._safe_name(task_id))


def _write_anchor(path, text):
    os.makedirs(path, exist_ok=True)
    anchor = os.path.join(path, "coding-6285", "anchor.md")
    os.makedirs(os.path.dirname(anchor), exist_ok=True)
    with open(anchor, "w", encoding="utf-8") as fh:
        fh.write(text)
    return anchor


def _read_anchor(path):
    anchor = os.path.join(path, "coding-6285", "anchor.md")
    with open(anchor, encoding="utf-8") as fh:
        return fh.read()


def test_first_prepare_marks_probe_and_keeps_declared(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6285_mark", root=str(root))

    out = st.ensure_session_tmpdir(env, "t_6285_mark", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] == env[st.ENV_TASK_TMPDIR]
    assert out[st.ENV_FALLBACK] == "0"
    assert os.path.isfile(os.path.join(out[st.ENV_TASK_TMPDIR], st._PERSIST_PROBE_NAME))
    expect_dir = _expected_workspace_tmp(workspace, "t_6285_mark")
    assert os.path.isfile(st._expect_path(expect_dir))
    assert not os.path.exists(os.path.join(expect_dir, st._NONPERSIST_FLAG_NAME))


def test_probe_intact_second_prepare_keeps_declared(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env1 = st.inject_session_tmpdir_env({}, "t_6285_intact", root=str(root))
    out1 = st.ensure_session_tmpdir(env1, "t_6285_intact", workspace=str(workspace))

    env2 = st.inject_session_tmpdir_env({}, "t_6285_intact", root=str(root))
    out2 = st.ensure_session_tmpdir(env2, "t_6285_intact", workspace=str(workspace))

    assert out2[st.ENV_TASK_TMPDIR] == out1[st.ENV_TASK_TMPDIR]
    assert out2[st.ENV_FALLBACK] == "0"
    assert not os.path.exists(os.path.join(str(workspace), ".tmp", st._NONPERSIST_FLAG_NAME))
    expect_dir = _expected_workspace_tmp(workspace, "t_6285_intact")
    assert os.path.isfile(st._expect_path(expect_dir))


def test_cleared_between_processes_single_prepare_falls_back(tmp_path, monkeypatch):
    """真正单次 prepare：前进程遗留探针+期望令牌，本进程唯一一次 ensure 即识别清空。

    此前用例在清空 /tmp 前先调用了一次 ensure（实为第二次 prepare），未覆盖 fresh task
    首个 prepare：这里直接构造前进程遗留的声明目录探针 + 工作区期望令牌（不调用 ensure），
    使被测 ensure 成为本进程唯一的 prepare，验证「执行前校验」在单次 prepare 下生效。
    """
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6285_xproc", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]

    # 前进程：直接写声明目录探针 + 工作区期望令牌（不经过 ensure，避免掩盖单次 prepare）。
    token = "prev-proc-token"
    os.makedirs(declared, exist_ok=True)
    assert st._try_write_persist_probe(declared, token)
    expect_dir = _expected_workspace_tmp(workspace, "t_6285_xproc")
    os.makedirs(expect_dir, exist_ok=True)
    assert st._write_expect(expect_dir, token)

    # 两次 bash 块之间 /tmp 被清空，且执行落到全新进程（进程内探针缓存为空）。
    shutil.rmtree(declared)
    st._PROBE_SEEN.clear()
    st._WORKSPACE_CREATED.clear()

    out = st.ensure_session_tmpdir(env, "t_6285_xproc", workspace=str(workspace))

    expected = _expected_workspace_tmp(workspace, "t_6285_xproc")
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SCOPE] == "workspace"
    assert out[st.ENV_FALLBACK] == "1"
    assert out[st.ENV_ORIGINAL] == declared
    assert not st._read_persist_probe(declared)


def test_cleanup_removes_workspace_expect_dir(tmp_path, monkeypatch):
    """Standards：声明路径可持久时，会话结束必须回收工作区期望目录，避免遗留未跟踪目录。"""
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6285_cleanup", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6285_cleanup", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]
    expect_dir = _expected_workspace_tmp(workspace, "t_6285_cleanup")
    assert os.path.isfile(st._expect_path(expect_dir))
    assert os.path.isdir(expect_dir)

    assert st.cleanup_session_tmpdir(out, root=str(root)) is True
    assert not os.path.exists(expect_dir)
    assert not os.path.exists(declared)


def test_verify_session_tmpdir_switches_after_midtask_clear(tmp_path, monkeypatch):
    """执行前校验：任务执行中 /tmp 被清空，verify 立即切到工作区回退（不写首个令牌）。"""
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6285_verify", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6285_verify", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]

    # 任务进行中 /tmp 被清空（模拟块间清空）。
    shutil.rmtree(declared)
    out2 = st.verify_session_tmpdir(out, workspace=str(workspace))

    expected = _expected_workspace_tmp(workspace, "t_6285_verify")
    assert out2[st.ENV_TASK_TMPDIR] == expected
    assert out2[st.ENV_SCOPE] == "workspace"
    assert out2[st.ENV_FALLBACK] == "1"
    assert out2[st.ENV_ORIGINAL] == declared


def test_probe_intact_across_process_restart_keeps_declared(tmp_path, monkeypatch):
    """跨进程且未清空：新进程读到工作区期望令牌与声明探针一致 → 继续信任声明路径。"""
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env1 = st.inject_session_tmpdir_env({}, "t_6285_xproc_keep", root=str(root))
    out1 = st.ensure_session_tmpdir(env1, "t_6285_xproc_keep", workspace=str(workspace))

    st._PROBE_SEEN.clear()
    st._WORKSPACE_CREATED.clear()

    env2 = st.inject_session_tmpdir_env({}, "t_6285_xproc_keep", root=str(root))
    out2 = st.ensure_session_tmpdir(env2, "t_6285_xproc_keep", workspace=str(workspace))

    assert out2[st.ENV_TASK_TMPDIR] == out1[st.ENV_TASK_TMPDIR]
    assert out2[st.ENV_FALLBACK] == "0"
    assert out2[st.ENV_SCOPE] == "declared"


def test_cleared_between_prepares_falls_back_to_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env1 = st.inject_session_tmpdir_env({}, "t_6285_clear", root=str(root))
    declared = env1[st.ENV_TASK_TMPDIR]
    out1 = st.ensure_session_tmpdir(env1, "t_6285_clear", workspace=str(workspace))
    _write_anchor(out1[st.ENV_TASK_TMPDIR], "declared")

    # 模拟两次 bash 块之间 /tmp 被清空（存在且可写，但内容丢失）。
    shutil.rmtree(out1[st.ENV_TASK_TMPDIR])

    env2 = st.inject_session_tmpdir_env({}, "t_6285_clear", root=str(root))
    out2 = st.ensure_session_tmpdir(env2, "t_6285_clear", workspace=str(workspace))

    expected = _expected_workspace_tmp(workspace, "t_6285_clear")
    assert out2[st.ENV_TASK_TMPDIR] == expected
    assert out2[st.ENV_SESSION_DIR] == expected
    assert out2[st.ENV_FALLBACK] == "1"
    assert out2[st.ENV_SCOPE] == "workspace"
    assert out2[st.ENV_ORIGINAL] == declared
    assert st._workspace_marked_nonpersist(expected)
    assert os.path.isdir(expected)


def test_workspace_fallback_anchor_survives_repeated_clearing(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env1 = st.inject_session_tmpdir_env({}, "t_6285_anchor", root=str(root))
    out1 = st.ensure_session_tmpdir(env1, "t_6285_anchor", workspace=str(workspace))
    declared = out1[st.ENV_TASK_TMPDIR]
    shutil.rmtree(declared)

    env2 = st.inject_session_tmpdir_env({}, "t_6285_anchor", root=str(root))
    out2 = st.ensure_session_tmpdir(env2, "t_6285_anchor", workspace=str(workspace))
    _write_anchor(out2[st.ENV_TASK_TMPDIR], "persisted-in-workspace")

    # 再次清空 /tmp（工作区回退标记不依赖 /tmp），锚点仍应在下一块可读。
    if os.path.exists(declared):
        shutil.rmtree(declared)
    env3 = st.inject_session_tmpdir_env({}, "t_6285_anchor", root=str(root))
    out3 = st.ensure_session_tmpdir(env3, "t_6285_anchor", workspace=str(workspace))

    assert out3[st.ENV_TASK_TMPDIR] == out2[st.ENV_TASK_TMPDIR]
    assert _read_anchor(out3[st.ENV_TASK_TMPDIR]) == "persisted-in-workspace"


def test_nonpersist_mark_survives_process_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env1 = st.inject_session_tmpdir_env({}, "t_6285_restart", root=str(root))
    out1 = st.ensure_session_tmpdir(env1, "t_6285_restart", workspace=str(workspace))
    shutil.rmtree(out1[st.ENV_TASK_TMPDIR])
    env2 = st.inject_session_tmpdir_env({}, "t_6285_restart", root=str(root))
    out2 = st.ensure_session_tmpdir(env2, "t_6285_restart", workspace=str(workspace))

    # 模拟新进程：进程内探针与登记表清空，但工作区标记应让回退决定继续生效。
    st._PROBE_SEEN.clear()
    st._WORKSPACE_CREATED.clear()
    env3 = st.inject_session_tmpdir_env({}, "t_6285_restart", root=str(root))
    out3 = st.ensure_session_tmpdir(env3, "t_6285_restart", workspace=str(workspace))

    assert out3[st.ENV_TASK_TMPDIR] == out2[st.ENV_TASK_TMPDIR]
    assert out3[st.ENV_SCOPE] == "workspace"
    assert out3[st.ENV_FALLBACK] == "1"


def test_probe_write_failure_fails_open(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    monkeypatch.setattr(st, "_try_write_persist_probe", lambda path, token: False)
    caplog.set_level(logging.WARNING)

    env = st.inject_session_tmpdir_env({}, "t_6285_failopen", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6285_failopen", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] == env[st.ENV_TASK_TMPDIR]
    assert out[st.ENV_FALLBACK] == "0"
    assert any("persist probe failed" in r.message for r in caplog.records)


def test_sandbox_tmpfs_treated_nonpersistent(tmp_path, monkeypatch):
    root, workspace = _dirs(tmp_path)
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    env = st.inject_session_tmpdir_env({}, "t_6285_sandbox", root=str(root))
    declared = env[st.ENV_TASK_TMPDIR]

    out = st.ensure_session_tmpdir(env, "t_6285_sandbox", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] == _expected_workspace_tmp(workspace, "t_6285_sandbox")
    assert out[st.ENV_SCOPE] == "workspace"
    assert out[st.ENV_FALLBACK] == "1"
    assert out[st.ENV_ORIGINAL] == declared


def test_sandbox_off_tmp_behavior_unchanged(tmp_path, monkeypatch, caplog):
    root, workspace = _dirs(tmp_path)
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    caplog.set_level(logging.WARNING)
    env = st.inject_session_tmpdir_env({}, "t_6285_off", root=str(root))

    out = st.ensure_session_tmpdir(env, "t_6285_off", workspace=str(workspace))

    assert out[st.ENV_TASK_TMPDIR] == env[st.ENV_TASK_TMPDIR]
    assert out[st.ENV_FALLBACK] == "0"
    assert not any("non-persistent" in r.message for r in caplog.records)