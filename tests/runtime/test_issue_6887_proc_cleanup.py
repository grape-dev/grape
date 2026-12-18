"""Issue #6887：进程组 + cwd 反查两级清理。

覆盖三条路径：
1. 孙进程自行 setsid 脱离任务进程组后，killpg 收不到，收尾仍按 cwd 归属把它回收；
2. 忽略 SIGTERM 的进程在宽限到点后被 SIGKILL 收敛，事实里 escalated 置位；
3. orphan 巡检回收工作区内被遗弃的执行器/测试进程，父进程仍在或命令行不匹配的保留，
   单轮输出 removed/kept。
"""
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import cleanup, os_adapter  # noqa: E402

pytestmark = pytest.mark.skipif(
    not os.path.isdir("/proc/self") or os_adapter.is_windows(),
    reason="process ownership probe requires /proc")

_SLEEPER = "import time; time.sleep(120)"


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not os_adapter.proc_alive(pid):
            return True
        time.sleep(0.05)
    return not os_adapter.proc_alive(pid)


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except Exception:
        pass


def _read_pid(path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return int(path.read_text().strip())
        except Exception:
            time.sleep(0.05)
    raise AssertionError(f"child pid file never appeared: {path}")


def test_setsid_grandchild_reclaimed_on_terminate(tmp_path):
    """孙进程 setsid 脱离进程组：killpg 的盲区，只能靠 cwd 归属反查回收。"""
    pidfile = tmp_path / "grandchild.pid"
    code = (
        "import os, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {_SLEEPER!r}],\n"
        "                     cwd=os.getcwd(), start_new_session=True)\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(120)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", code], cwd=str(tmp_path),
                              start_new_session=True)
    grandchild = None
    try:
        grandchild = _read_pid(pidfile)
        assert grandchild != parent.pid
        assert os_adapter.proc_pgid(grandchild) != os_adapter.proc_pgid(parent.pid), (
            "grandchild must have left the task process group for this path to be covered")

        facts = os_adapter.terminate_process_tree(
            parent.pid, grace_seconds=2.0, workspace=str(tmp_path))
        parent.wait(timeout=10)

        assert grandchild in facts["escaped"]
        assert _wait_gone(grandchild), "setsid escapee survived the two-level cleanup"
    finally:
        _kill_quietly(parent.pid)
        if grandchild:
            _kill_quietly(grandchild)


def test_sigterm_timeout_escalates_to_sigkill(tmp_path):
    """SIGTERM 被忽略：宽限用满后 SIGKILL 收敛，事实 escalated=true。"""
    ready = tmp_path / "sigterm_ignored.ready"
    code = ("import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready)!r}, 'w').write('ok')\n"
            "time.sleep(120)\n")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=str(tmp_path),
                            start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.02)
        assert ready.exists(), "child never reported SIGTERM readiness"

        started = time.monotonic()
        facts = os_adapter.terminate_process_tree(
            proc.pid, grace_seconds=0.6, workspace=str(tmp_path))
        proc.wait(timeout=10)

        assert facts["escalated"] is True
        assert proc.pid in facts["killed"]
        assert time.monotonic() - started >= 0.5, "SIGKILL fired before the grace window"
        assert proc.poll() is not None
    finally:
        _kill_quietly(proc.pid)


def test_orphan_sweep_reports_removed_and_kept(tmp_path, monkeypatch):
    """巡检回收 ppid 已失联的执行器进程，保留父进程仍在的进程，并输出计数。"""
    monkeypatch.setattr(cleanup, "_PROC_ORPHAN_MODE", "on")
    monkeypatch.setattr(cleanup, "_PROC_ORPHAN_MIN_AGE_SECONDS", 0)
    monkeypatch.setattr(cleanup, "_query_active_task_cwds", lambda: (True, set()))
    pidfile = tmp_path / "orphan.pid"
    launcher = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, '-c', {_SLEEPER!r}],\n"
        "                     cwd=None, stdin=subprocess.DEVNULL,\n"
        "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
    )
    subprocess.run([sys.executable, "-c", launcher], cwd=str(tmp_path), check=True, timeout=30)
    orphan = _read_pid(pidfile)
    kept_proc = subprocess.Popen([sys.executable, "-c", _SLEEPER], cwd=str(tmp_path),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
    try:
        assert _wait_gone(orphan, timeout=5.0) is False, "orphan should outlive its launcher"
        result = cleanup._sweep_orphan_processes_once(workspace=str(tmp_path))

        assert result["removed"] >= 1
        assert result["kept"] >= 1
        assert result["kept_by_reason"].get("parent_alive") == 1
        assert _wait_gone(orphan), "abandoned executor process was not reclaimed"
        assert kept_proc.poll() is None, "process with a live parent must be kept"
        # 巡检计数随心跳上报（架构守护 A13）：最近一轮值可读，且只算真正送达信号的进程。
        snap = cleanup.proc_orphan_metrics_snapshot()
        assert snap["proc_orphan_removed_total"] == result["removed"]
        assert snap["proc_orphan_kept_total"] == result["kept"]
    finally:
        _kill_quietly(orphan)
        _kill_quietly(kept_proc.pid)


def test_orphan_sweep_scope_is_candidate_workspace(tmp_path, monkeypatch):
    """回收逃逸反查只限候选自身工作区：不得波及同节点其它任务工作区的进程。"""
    monkeypatch.setattr(cleanup, "_PROC_ORPHAN_MODE", "on")
    monkeypatch.setattr(cleanup, "_PROC_ORPHAN_MIN_AGE_SECONDS", 0)
    ws_a = tmp_path / "task-a"
    ws_b = tmp_path / "task-b"
    ws_a.mkdir()
    ws_b.mkdir()
    # ws_b 里有活跃任务：它的进程会被候选闸门保留，但旧口径把逃逸反查
    # 的 root 取成整个工作区根，会在回收 ws_a 候选时把它一并打掉。
    monkeypatch.setattr(
        cleanup, "_query_active_task_cwds",
        lambda: (True, {os.path.realpath(str(ws_b)).rstrip(os.sep)}))

    def _spawn_orphan(cwd):
        pidfile = cwd / "orphan.pid"
        launcher = (
            "import subprocess, sys\n"
            f"p = subprocess.Popen([sys.executable, '-c', {_SLEEPER!r}],\n"
            "                     cwd=None, stdin=subprocess.DEVNULL,\n"
            "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        )
        subprocess.run([sys.executable, "-c", launcher], cwd=str(cwd), check=True, timeout=30)
        return _read_pid(pidfile)

    orphan_a = _spawn_orphan(ws_a)
    orphan_b = _spawn_orphan(ws_b)
    try:
        result = cleanup._sweep_orphan_processes_once(workspace=str(tmp_path))

        assert result["removed"] >= 1
        assert _wait_gone(orphan_a), "candidate in its own workspace was not reclaimed"
        assert not _wait_gone(orphan_b, timeout=0.5), (
            "orphan sweep killed a process in another task's workspace")
        assert orphan_b in os_adapter.task_workspace_processes(str(ws_b))
    finally:
        _kill_quietly(orphan_a)
        _kill_quietly(orphan_b)


def test_deleted_workspace_dir_still_owns_process(tmp_path):
    """目录已清、进程仍在：cwd 读回带 ``(deleted)`` 后缀，归属判据仍要认这个进程。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", _SLEEPER], cwd=str(ws),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (os_adapter.proc_cwd(proc.pid) or "").startswith(str(ws)):
                break
            time.sleep(0.02)
        os.rmdir(ws)

        stats = os_adapter.task_workspace_processes(str(ws))
        assert proc.pid in stats, "process whose cwd was deleted lost its workspace ownership"
        assert stats[proc.pid]["cwd"].endswith(" (deleted)")
    finally:
        _kill_quietly(proc.pid)
        proc.wait(timeout=10)


def test_exited_pid_is_not_counted_as_reclaimed():
    """回收计数以信号送达为准：已退出的 pid 只进 failed，不进 killed。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()

    facts = os_adapter.terminate_process_tree(proc.pid, grace_seconds=0.2)

    assert facts["killed"] == []
    assert proc.pid in facts["failed"]


def test_task_marker_matches_token_boundaries():
    """命令行标记按 token 边界匹配：短词不再命中同前缀的无关进程。"""
    assert os_adapter.cmdline_has_task_marker("/usr/bin/node server.js")
    assert os_adapter.cmdline_has_task_marker("/usr/bin/python3 -m pytest -q")
    assert os_adapter.cmdline_has_task_marker("npm run build")

    assert not os_adapter.cmdline_has_task_marker("/usr/lib/node_modules/.bin/prettier")
    assert not os_adapter.cmdline_has_task_marker("/home/dev/anode-daemon")
    assert not os_adapter.cmdline_has_task_marker("/bin/sh -c 'echo mypythonesque'")


def test_invalid_numeric_env_falls_back_instead_of_breaking_import(monkeypatch):
    """非法数值 env 回落默认值：模块导入期解析不得抛异常（os_adapter 被引擎广泛导入）。"""
    import importlib

    monkeypatch.setenv("PROCESS_TERM_GRACE_SECONDS", "5s")
    monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", "5m")
    mod = importlib.reload(os_adapter)
    try:
        assert mod.TERM_GRACE_SECONDS == 5.0
        assert cleanup._env_int("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", 300) == 300
    finally:
        monkeypatch.delenv("PROCESS_TERM_GRACE_SECONDS")
        monkeypatch.delenv("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS")
        importlib.reload(mod)


def test_terminate_proc_uses_shared_grace(tmp_path, monkeypatch):
    """收尾宽限期取自 PROCESS_TERM_GRACE_SECONDS：配置项对收尾生效，不只影响巡检。"""
    from src.domains.runtime.agents import executor

    monkeypatch.setattr(os_adapter, "TERM_GRACE_SECONDS", 0.5)
    ready = tmp_path / "sigterm_ignored.ready"
    code = ("import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready)!r}, 'w').write('ok')\n"
            "time.sleep(120)\n")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=str(tmp_path),
                            start_new_session=True)
    setattr(proc, "_grape_cwd", str(tmp_path))
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.02)
        assert ready.exists(), "child never reported SIGTERM readiness"

        started = time.monotonic()
        facts = executor._terminate_proc(proc, "shared-grace")
        elapsed = time.monotonic() - started

        assert facts["escalated"] is True
        assert 0.4 <= elapsed < 3.0, f"grace window ignored the shared value ({elapsed:.2f}s)"
    finally:
        _kill_quietly(proc.pid)
        proc.wait(timeout=10)


def test_active_task_status_set_is_derived_from_kernel_vocabulary():
    """活跃态集合派生自 kernel 词表：手抄字面量会漏掉 pending_self_report。"""
    from src.kernel.task_states import ACTIVE_TASK_STATUSES

    placeholders, statuses = cleanup._active_task_status_sql()

    assert statuses == tuple(ACTIVE_TASK_STATUSES)
    assert placeholders.count("?") == len(ACTIVE_TASK_STATUSES)
    assert "pending_self_report" in statuses

def test_dry_mode_counts_tree_and_writes_nothing(monkeypatch, tmp_path):
    """dry 巡检: 只计数不杀——removed 按递归树成员数量纲累加(含后代),
    且不发生任何真实信号发送/进程回收。"""
    import importlib
    from src.domains.runtime.engine import cleanup as _cleanup_mod
    from src.domains.runtime.engine import os_adapter
    monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MODE", "dry")
    monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", "0")
    importlib.reload(_cleanup_mod)
    sent: list = []
    signalled: list = []
    monkeypatch.setattr(os_adapter, "task_workspace_processes",
                        lambda root, exclude=None: {
                            999999998: {"cwd": str(tmp_path),
                                       "cmdline": "python3 -m pytest -q sleep 600",
                                       "ppid": 999999999, "pgid": 999999998, "age": 3600},
                            999999999: {"cwd": str(tmp_path),
                                       "cmdline": "python3 -m pytest -q sleep 600",
                                       "ppid": 1, "pgid": 999999998, "age": 3600}})
    monkeypatch.setattr(os_adapter, "_proc_snapshot",
                        lambda: [{"pid": 999999998, "ppid": 999999999, "pgid": 999999998},
                                 {"pid": 999999999, "ppid": 1, "pgid": 999999998}])
    monkeypatch.setattr(os_adapter, "terminate_process_tree",
                        lambda pid, **_kw: sent.append(pid) or {"killed": [pid]})
    monkeypatch.setattr(os_adapter, "_signal_targets",
                        lambda targets, **_kw: (signalled.extend(list(targets)),
                                               (set(targets), set()))[-1])
    try:
        result = _cleanup_mod._sweep_orphan_processes_once(str(tmp_path))
        assert result["removed"] == 2, "dry must count the recursive tree (parent+child)"
        assert result["deferred"] == 0
        assert not sent, "dry mode must never reclaim"
        assert not signalled, "dry mode must never signal"
    finally:
        monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MODE", "on")
        importlib.reload(_cleanup_mod)


def test_on_mode_shares_one_proc_snapshot_across_candidates(monkeypatch, tmp_path):
    """CS4-13（2026-12-16）：on 巡检单轮多候选只取一次 /proc 快照，
    terminate_process_tree 逐候选收到共享 snapshot（不再逐候选全机扫描）。"""
    import importlib
    from src.domains.runtime.engine import cleanup as _cleanup_mod
    from src.domains.runtime.engine import os_adapter
    monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MODE", "on")
    monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", "0")
    importlib.reload(_cleanup_mod)
    snap_calls: list = []
    seen_kwargs: list = []

    def _snap():
        snap_calls.append(1)
        return [{"pid": 999999998, "ppid": 1, "pgid": 999999998},
                {"pid": 999999999, "ppid": 1, "pgid": 999999999}]

    def _terminate(pid, **kw):
        seen_kwargs.append((pid, kw))
        return {"killed": [pid]}

    monkeypatch.setattr(os_adapter, "_proc_snapshot", _snap)
    monkeypatch.setattr(os_adapter, "terminate_process_tree", _terminate)
    monkeypatch.setattr(os_adapter, "task_workspace_processes",
                        lambda root, exclude=None: {
                            999999998: {"cwd": str(tmp_path),
                                        "cmdline": "python3 -m pytest -q sleep 600",
                                        "ppid": 1, "pgid": 999999998, "age": 3600},
                            999999999: {"cwd": str(tmp_path),
                                        "cmdline": "python3 -m pytest -q sleep 600",
                                        "ppid": 1, "pgid": 999999999, "age": 3600}})
    try:
        result = _cleanup_mod._sweep_orphan_processes_once(str(tmp_path))
        assert result["removed"] == 2
        assert len(snap_calls) == 1, f"on 巡检单轮多候选只允许一次 /proc 快照，实际 {len(snap_calls)} 次 (CS4-13)"
        assert seen_kwargs and all(kw.get("snapshot") for _p, kw in seen_kwargs), \
            "terminate_process_tree 必须收到共享快照而不是自取"
        assert len({id(kw["snapshot"]) for _p, kw in seen_kwargs}) == 1, "候选间应复用同一快照对象"
    finally:
        monkeypatch.setenv("SWEEPER_PROC_ORPHAN_MODE", "on")
        importlib.reload(_cleanup_mod)
