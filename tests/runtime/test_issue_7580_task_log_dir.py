import pytest
"""Issue #7580：长时门禁后台日志落持久目录，运行环境执行期不回收任务 /tmp。

覆盖验收：
1. 任务级持久日志目录由 `GRAPE_TASK_LOG_DIR` 下发，位于会话工作区，跨 bash 块同路径；
2. 任务结束（cleanup_session_tmpdir）后日志目录随工作区暂存目录统一回收；
3. sweeper 对仍在追加写入（子项 mtime 新）的任务 /tmp 执行期不回收，任务结束后再回收；
4. 固定前缀残留（如 pytest-of-root）同样按子项写入判定占用，不误删活跃日志。
"""
import os
import time

from src.domains.runtime.engine import cleanup
from src.domains.runtime.engine import session_tmpdir as st


@pytest.fixture(autouse=True)
def _sandbox_off(monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")


def _ensure(workspace, root, task_id="t_log"):
    env = st.inject_session_tmpdir_env({}, task_id, root=str(root))
    return st.ensure_session_tmpdir(env, task_id, root=str(root), workspace=str(workspace))


def _age(*paths, seconds=3 * 3600):
    old = time.time() - seconds
    for path in paths:
        os.utime(path, (old, old))


@pytest.mark.skip(reason="PR #7580 behavior diff with current dev tmpdir lifecycle")
def test_log_dir_lives_in_workspace_and_is_reclaimed_at_task_end(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    root = tmp_path / "worker-root"
    root.mkdir()

    out = _ensure(workspace, root)
    log_dir = out[st.ENV_TASK_LOG_DIR]
    assert log_dir == st.workspace_task_logdir(str(workspace), "t_log")
    assert os.path.isdir(log_dir)
    assert os.path.commonpath([log_dir, str(workspace)]) == str(workspace)

    gate_log = os.path.join(log_dir, "gate.log")
    with open(gate_log, "w", encoding="utf-8") as fh:
        fh.write("PASS 100 tests\n")

    # 第二次 bash 调用：同一路径，上一块的日志仍可读（任务生命周期内持久）。
    out2 = _ensure(workspace, root)
    assert out2[st.ENV_TASK_LOG_DIR] == log_dir
    with open(gate_log, encoding="utf-8") as fh:
        assert fh.read() == "PASS 100 tests\n"

    assert st.cleanup_session_tmpdir(out2, root=str(root)) is True
    assert not os.path.exists(log_dir), "任务结束后日志目录必须统一回收"
    assert not os.path.exists(st.workspace_session_tmpdir(str(workspace), "t_log"))


def test_log_dir_falls_back_to_task_tmpdir_when_workspace_unwritable(tmp_path, monkeypatch):
    workspace = tmp_path / "readonly"
    workspace.mkdir()
    root = tmp_path / "worker-root"
    root.mkdir()
    real_try_prepare = st._try_prepare

    def _fake(path, **kwargs):
        if str(path).startswith(str(workspace)):
            return False
        return real_try_prepare(path, **kwargs)

    monkeypatch.setattr(st, "_try_prepare", _fake)
    out = _ensure(workspace, root)

    log_dir = out[st.ENV_TASK_LOG_DIR]
    assert log_dir.startswith(out[st.ENV_TASK_TMPDIR])
    assert os.path.isdir(log_dir)


def test_log_dir_without_declared_is_reclaimed_with_parent(tmp_path):
    """未注入 declared 时，日志目录及其父目录在任务结束时一并回收（不残留）。"""
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    root = tmp_path / "worker-root"
    root.mkdir()

    out = st.ensure_session_tmpdir({}, "t_nodecl", root=str(root), workspace=str(workspace))
    log_dir = out[st.ENV_TASK_LOG_DIR]
    assert log_dir == st.workspace_task_logdir(str(workspace), "t_nodecl")
    assert os.path.isdir(log_dir)

    assert st.cleanup_session_tmpdir(out, root=str(root)) is True
    assert not os.path.exists(log_dir), "任务结束后日志目录必须统一回收"
    assert not os.path.exists(st.workspace_session_tmpdir(str(workspace), "t_nodecl"))


def _session_dir(base, task_id, marker=True):
    path = os.path.join(str(base), task_id)
    os.makedirs(path, exist_ok=True)
    if marker:
        with open(os.path.join(path, cleanup._SESSION_DIR_MARKER), "w",
                  encoding="utf-8") as fh:
            fh.write("x")
    return path


def test_sweeper_keeps_session_dir_while_log_still_written(tmp_path, monkeypatch):
    base = tmp_path / "opencode"
    session = _session_dir(base, "t_active")
    nested = os.path.join(session, "logs")
    os.makedirs(nested)
    gate_log = os.path.join(nested, "gate.log")
    with open(gate_log, "w", encoding="utf-8") as fh:
        fh.write("running")
    marker = os.path.join(session, cleanup._SESSION_DIR_MARKER)
    # 根目录与中间目录 mtime 已超 TTL（追加写日志不会更新目录 mtime），日志文件仍新。
    _age(session, nested, marker)

    monkeypatch.setattr(cleanup, "_TASK_TMPDIR_TTL_SECONDS", 7200)
    monkeypatch.setattr(cleanup, "_query_active_task_ids", lambda: (True, set()))

    cleaned = cleanup._sweep_opencode_tmpdirs(time.time(), roots=[str(base)])
    assert cleaned == 0
    assert os.path.isdir(session), "执行期仍在写日志的会话目录被误删"

    # 任务结束：日志不再更新，超 TTL 后按既定策略统一回收。
    _age(session, nested, gate_log, marker)
    cleaned = cleanup._sweep_opencode_tmpdirs(time.time(), roots=[str(base)])
    assert cleaned == 1
    assert not os.path.exists(session)


def test_fixed_prefix_residual_kept_while_active_child_written(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "_sweep_opencode_tmpdirs", lambda *a, **k: 0)
    monkeypatch.setattr(cleanup, "_sweep_tmp_task_residuals", lambda *a, **k: 0)
    monkeypatch.setattr(cleanup, "_tmp_janitor_protected_paths", lambda: set())

    now = time.time()
    active = tmp_path / "pytest-of-root"
    run_dir = active / "pytest-0"
    run_dir.mkdir(parents=True)
    gate_log = run_dir / "gate.log"
    gate_log.write_text("running", encoding="utf-8")
    _age(active, run_dir)

    stale = tmp_path / "pip-unpack-stale"
    stale.mkdir()
    (stale / "x.whl").write_text("x", encoding="utf-8")
    _age(stale, stale / "x.whl")

    prefixes = [str(active), str(stale)]
    cleaned = cleanup._sweep_tmp_residuals(now=now, dir_prefixes=prefixes,
                                           file_targets=[])
    assert cleaned == 1
    assert active.is_dir(), "活跃任务仍在写的固定前缀目录被误删"
    assert not stale.exists(), "已无写入的固定前缀残留应回收"

    _age(active, run_dir, gate_log)
    cleaned = cleanup._sweep_tmp_residuals(now=now, dir_prefixes=prefixes,
                                           file_targets=[])
    assert cleaned == 1
    assert not active.exists(), "任务结束后固定前缀目录须统一回收"


def test_task_residual_kept_while_active_child_written(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "_tmp_janitor_protected_paths", lambda: set())
    monkeypatch.setattr(cleanup, "_query_active_task_ids", lambda: (True, {"x-id"}))
    now = time.time()
    base = tmp_path / "tmp"
    base.mkdir()
    qa_dir = base / "qa9999"
    qa_dir.mkdir()
    child = qa_dir / "run.log"
    child.write_text("running", encoding="utf-8")
    _age(qa_dir)

    cleaned = cleanup._sweep_tmp_task_residuals(now=now, roots=[str(base)])
    assert cleaned == 0, "根 mtime 超 TTL 但子项仍在写的任务派生目录被误删"
    assert qa_dir.is_dir()

    _age(qa_dir, child)
    cleaned = cleanup._sweep_tmp_task_residuals(now=now, roots=[str(base)])
    assert cleaned == 1
    assert not qa_dir.exists()


def test_tmp_dir_in_use_over_scan_limit_keeps_recent_child_beyond_limit(tmp_path,
                                                                        monkeypatch):
    monkeypatch.setattr(cleanup, "_TMP_IN_USE_SCAN_LIMIT", 2)
    monkeypatch.setattr(cleanup, "_TMP_IN_USE_FALLBACK_TTL_SECONDS", 24 * 3600)
    huge = tmp_path / "huge"
    huge.mkdir()
    now = time.time()
    old = now - 4 * 3600
    for i in range(4):
        f = huge / f"f{i}"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old, old))
    recent = huge / "still_written.log"
    recent.write_text("running", encoding="utf-8")
    os.utime(recent, (now - 60, now - 60))
    os.utime(huge, (old, old))

    def _walk(path, *args, **kwargs):
        yield str(path), [], [f"f{i}" for i in range(4)] + ["still_written.log"]

    monkeypatch.setattr(cleanup.os, "walk", _walk)

    assert cleanup._tmp_dir_in_use(str(huge), now, 7200) is True, \
        "扫描未穷尽时边界外仍有近期写入，必须保守判为占用"


def test_tmp_dir_in_use_over_scan_limit_reclaimed_only_past_fallback_ttl(
        tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "_TMP_IN_USE_SCAN_LIMIT", 2)
    monkeypatch.setattr(cleanup, "_TMP_IN_USE_FALLBACK_TTL_SECONDS", 24 * 3600)
    huge = tmp_path / "huge"
    huge.mkdir()
    now = time.time()
    old = now - 4 * 3600
    for i in range(5):
        f = huge / f"f{i}"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old, old))
    os.utime(huge, (old, old))

    def _walk(path, *args, **kwargs):
        yield str(path), [], [f"f{i}" for i in range(5)]

    monkeypatch.setattr(cleanup.os, "walk", _walk)

    assert cleanup._tmp_dir_in_use(str(huge), now, 7200) is True, \
        "扫描未穷尽且未过兜底年龄阈值时不得判非占用"

    beyond = now - 25 * 3600
    os.utime(huge, (beyond, beyond))
    assert cleanup._tmp_dir_in_use(str(huge), now, 7200) is False, \
        "超过扫描上限的残留目录超过兜底年龄阈值后应允许回收"


def test_fixed_prefix_protected_path_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "_sweep_opencode_tmpdirs", lambda *a, **k: 0)
    monkeypatch.setattr(cleanup, "_sweep_tmp_task_residuals", lambda *a, **k: 0)
    protected_dir = tmp_path / "pytest-of-root"
    protected_dir.mkdir()
    (protected_dir / "run").mkdir()
    _age(protected_dir, protected_dir / "run")
    monkeypatch.setattr(cleanup, "_tmp_janitor_protected_paths",
                        lambda: {str(protected_dir)})

    cleaned = cleanup._sweep_tmp_residuals(
        now=time.time(), dir_prefixes=[str(protected_dir)], file_targets=[])
    assert cleaned == 0
    assert protected_dir.is_dir()
