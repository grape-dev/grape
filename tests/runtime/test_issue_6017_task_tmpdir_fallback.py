"""Issue #6017：TASK_TMPDIR 不可写时回退到工作区 `<workspace>/.tmp`。

反馈环境里平台注入的 `$TASK_TMPDIR`（`/tmp/opencode/<task>`）所在卷只读、
`HOME/.cache` 只读、`/tmp` 跨 bash 调用不持久，原实现三档回退全落系统临时目录，
最终 env 仍指向不可写路径，临时产物被迫写进仓库工作区。本用例覆盖：

- 平台声明路径不可写 → 回退工作区 `.tmp/<task-key>`，env 指向它；
- 回退目录随任务生命周期持久、跨命令可读（同一路径多次校验）；
- 回退目录仅本人可访问（0o700），清理只删本会话子目录；
- `.tmp` 不并入平台保全资产，避免短路 #5044 的 `.skills` 恢复；
- worker 侧 ensure 在建树与 cwd rebind 之后执行（否则回退目录会被建树隔离）。
"""
import inspect
import os
import stat

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine.delivery_verify import _filter_platform_artifacts


def _declared_readonly(monkeypatch, readonly_root):
    """模拟只读卷：readonly_root 下的 _try_prepare 一律失败，其余正常。"""
    real = st._try_prepare

    def _fake(path, **kwargs):
        if str(path).startswith(str(readonly_root)):
            return False
        return real(path, **kwargs)

    monkeypatch.setattr(st, "_try_prepare", _fake)


def _expected_workspace_tmp(workspace, task_id):
    return os.path.join(str(workspace), ".tmp", st._safe_name(task_id))


def test_declared_readonly_falls_back_to_workspace_tmp(tmp_path, monkeypatch):
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    env = st.inject_session_tmpdir_env({}, "t_6017", root=str(readonly))
    assert env[st.ENV_TASK_TMPDIR].startswith(str(readonly))

    _declared_readonly(monkeypatch, readonly)
    out = st.ensure_session_tmpdir(env, "t_6017", workspace=str(workspace))

    expected = _expected_workspace_tmp(workspace, "t_6017")
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SESSION_DIR] == expected
    assert out[st.ENV_FALLBACK] == "1"
    assert out[st.ENV_SCOPE] == "workspace"
    assert os.path.isdir(expected)
    assert os.path.commonpath([expected, str(workspace)]) == str(workspace)


def test_workspace_fallback_persists_across_calls(tmp_path, monkeypatch):
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    _declared_readonly(monkeypatch, readonly)

    env1 = st.inject_session_tmpdir_env({}, "t_6017", root=str(readonly))
    out1 = st.ensure_session_tmpdir(env1, "t_6017", workspace=str(workspace))
    path1 = out1[st.ENV_TASK_TMPDIR]
    anchor = os.path.join(path1, "coding-6017", "anchor.md")
    os.makedirs(os.path.dirname(anchor), exist_ok=True)
    with open(anchor, "w", encoding="utf-8") as fh:
        fh.write("persisted")

    # 第二次 bash 调用：再次 ensure 不得换路径，且能读到上次写入的文件。
    env2 = st.inject_session_tmpdir_env({}, "t_6017", root=str(readonly))
    out2 = st.ensure_session_tmpdir(env2, "t_6017", workspace=str(workspace))
    assert out2[st.ENV_TASK_TMPDIR] == path1
    with open(os.path.join(out2[st.ENV_TASK_TMPDIR], "coding-6017", "anchor.md"),
              encoding="utf-8") as fh:
        assert fh.read() == "persisted"


def test_writable_declared_path_keeps_priority(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    env = st.inject_session_tmpdir_env({}, "t_ok", root=str(tmp_path))
    out = st.ensure_session_tmpdir(env, "t_ok", workspace=str(workspace))
    assert out[st.ENV_TASK_TMPDIR] == env[st.ENV_TASK_TMPDIR]
    assert out[st.ENV_FALLBACK] == "0"
    # Issue #6285：声明路径可持久时仍以它为准；工作区 `.tmp` 仅落跨进程期望令牌，
    # 不是回退目录（无 nonpersist 标记）。
    expect_dir = os.path.join(str(workspace), ".tmp", st._safe_name("t_ok"))
    assert not os.path.exists(os.path.join(expect_dir, st._NONPERSIST_FLAG_NAME))
    # Standards：期望目录可持久时必须由会话结束清理回收，不得留下未跟踪目录。
    assert st.cleanup_session_tmpdir(out, root=str(tmp_path)) is True
    assert not os.path.exists(expect_dir)


def test_workspace_fallback_is_private(tmp_path, monkeypatch):
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    _declared_readonly(monkeypatch, readonly)
    env = st.inject_session_tmpdir_env({}, "t_perm_6017", root=str(readonly))
    out = st.ensure_session_tmpdir(env, "t_perm_6017", workspace=str(workspace))
    mode = stat.S_IMODE(os.stat(out[st.ENV_TASK_TMPDIR]).st_mode)
    assert mode == 0o700, f"工作区回退目录必须仅本人可访问，实际 {oct(mode)}"


def test_workspace_tmp_excluded_from_delivery_evidence():
    kept = _filter_platform_artifacts([
        "?? .tmp/coding-6017/patch.diff",
        " M src/real.py",
    ])
    assert kept == [" M src/real.py"]


def test_tmp_is_not_platform_materialized_asset(tmp_path):
    """`.tmp` 只能是交付/脏检测忽略项，#5044 的平台物权真源不得包含它。"""
    from src.domains.runtime.engine import repogit, worktree_guard as wg

    assert ".tmp" not in wg.PLATFORM_MATERIALIZED_DIRS, \
        ".tmp 并入保全资产会让 _platform_assets_present 短路 .skills 恢复"
    assert ".tmp/" in wg._ARTIFACT_DIR_PREFIXES
    assert ".tmp/" in wg._RESET_IGNORE_PREFIXES
    assert ".tmp/" in repogit._DIRT_IGNORE_PREFIXES

    ws = tmp_path / "wt"
    ws.mkdir()
    (ws / ".tmp").mkdir()
    assert repogit._platform_assets_present(str(ws)) == [], \
        "只有 .tmp 时不得判为平台资产已存在"
    (ws / ".skills").mkdir()
    assert repogit._platform_assets_present(str(ws)) == [".skills"], \
        ".tmp 不得遮蔽真实平台物化目录"


def test_worker_tmpdir_ensure_runs_after_worktree_rebind():
    """worker 建树/rebind 先于会话目录创建：修复回退 `.tmp` 被建树隔离的根因。"""
    from src.domains.runtime.engine import agent

    src = inspect.getsource(agent._execute_task_impl)
    i_wt = src.index("ensure_issue_worktree(")
    i_rebind = src.index("cwd = _wt")
    i_tmp = src.index("ensure_session_tmpdir(")
    assert i_wt < i_rebind < i_tmp, (
        "Issue #6017：ensure_session_tmpdir 必须在 ensure_issue_worktree + cwd rebind "
        "之后执行，否则只读 /tmp 场景下 workspace .tmp 会把目标目录占成残留并被隔离")


def test_workspace_fallback_cleanable(tmp_path, monkeypatch):
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    _declared_readonly(monkeypatch, readonly)
    env = st.inject_session_tmpdir_env({}, "t_clean_6017", root=str(readonly))
    out = st.ensure_session_tmpdir(env, "t_clean_6017", workspace=str(workspace))
    path = out[st.ENV_TASK_TMPDIR]
    assert st.is_staging_path(path)
    assert st.cleanup_session_tmpdir(out) is True
    assert not os.path.exists(path)


def test_cleanup_does_not_remove_shared_tmp_root(tmp_path, monkeypatch):
    """清理只删本会话子目录，共享工作区 `.tmp` 下其他任务 scratch 不受影响。"""
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    other = workspace / ".tmp" / "other-task"
    other.mkdir(parents=True)
    (other / "keep.txt").write_text("keep", encoding="utf-8")
    _declared_readonly(monkeypatch, readonly)
    env = st.inject_session_tmpdir_env({}, "t_mine_6017", root=str(readonly))
    out = st.ensure_session_tmpdir(env, "t_mine_6017", workspace=str(workspace))
    assert st.cleanup_session_tmpdir(out) is True
    assert (other / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert os.path.isdir(str(workspace / ".tmp"))


def test_workspace_fallback_recognized_after_process_restart(tmp_path, monkeypatch):
    """`_WORKSPACE_CREATED` 进程内登记丢失后，带 marker 的会话子目录仍可识别清理。"""
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    _declared_readonly(monkeypatch, readonly)
    env = st.inject_session_tmpdir_env({}, "t_restart_6017", root=str(readonly))
    out = st.ensure_session_tmpdir(env, "t_restart_6017", workspace=str(workspace))
    path = out[st.ENV_TASK_TMPDIR]
    st._WORKSPACE_CREATED.clear()
    assert st.is_staging_path(path)
    assert st.cleanup_session_tmpdir(out) is True
    assert not os.path.exists(path)