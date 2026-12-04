"""Issue #6017：TASK_TMPDIR 不可写时回退到工作区 `<workspace>/.tmp`。

反馈环境里平台注入的 `$TASK_TMPDIR`（`/tmp/opencode/<task>`）所在卷只读、
`HOME/.cache` 只读、`/tmp` 跨 bash 调用不持久，原实现三档回退全落系统临时目录，
最终 env 仍指向不可写路径，临时产物被迫写进仓库工作区。本用例覆盖：

- 平台声明路径不可写 → 回退 `<workspace>/.tmp`，env 指向它；
- 回退目录在任务生命周期内持久、跨命令可读（同一路径多次校验）；
- 交付判定把 `.tmp/` 当平台物化产物排除，不误判为交付改动；
- 回退目录可由会话清理回收。
"""
import os

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine.delivery_verify import _filter_platform_artifacts


def _declared_readonly(monkeypatch, readonly_root):
    """模拟只读卷：readonly_root 下的 _try_prepare 一律失败，其余正常。"""
    real = st._try_prepare

    def _fake(path):
        if str(path).startswith(str(readonly_root)):
            return False
        return real(path)

    monkeypatch.setattr(st, "_try_prepare", _fake)


def test_declared_readonly_falls_back_to_workspace_tmp(tmp_path, monkeypatch, caplog):
    readonly = tmp_path / "ro"
    readonly.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    env = st.inject_session_tmpdir_env({}, "t_6017", root=str(readonly))
    assert env[st.ENV_TASK_TMPDIR].startswith(str(readonly))

    _declared_readonly(monkeypatch, readonly)
    out = st.ensure_session_tmpdir(env, "t_6017", workspace=str(workspace))

    expected = os.path.join(str(workspace), ".tmp")
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SESSION_DIR] == expected
    assert out[st.ENV_FALLBACK] == "1"
    assert out[st.ENV_SCOPE] == "workspace"
    assert os.path.isdir(expected)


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
    assert not os.path.exists(os.path.join(str(workspace), ".tmp"))


def test_workspace_tmp_excluded_from_delivery_evidence():
    kept = _filter_platform_artifacts([
        "?? .tmp/coding-6017/patch.diff",
        " M src/real.py",
    ])
    assert kept == [" M src/real.py"]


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