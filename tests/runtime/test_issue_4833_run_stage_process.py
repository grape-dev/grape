"""Issue #4833：stage 子进程随 API 重启被杀且无落盘、静默丢产物。

本文件锁「独立进程组启动 / run.json pid 判活复用与重发 / 异常收敛终态 /
可轮询 meta 路径 / 旧格式兼容」。共享组件实现见
``src/domains/runtime/engine/run_stage_process.py``；vod 侧接入清单见
``docs/issue-4833/integration.md``。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from src.domains.runtime.engine import run_stage_process as rsp

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


# ── 真实子进程夹具 ────────────────────────────────────────────────────────

def _spawn_sleeper(seconds: int = 30):
    return rsp.spawn_detached(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"])


def _stop(sp) -> None:
    try:
        os.killpg(os.getpgid(sp.pid), signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass
    try:
        sp.process.wait(timeout=5)
    except Exception:  # noqa: BLE001 - 清理不应让用例失败
        pass


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _wait_cmdline(pid, timeout: float = 5.0) -> bool:
    return _wait_until(lambda: bool(rsp.read_proc_cmdline(pid)), timeout=timeout)


def _proc_stat_state(pid) -> str:
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8") as f:
            raw = f.read()
    except (OSError, ValueError, TypeError):
        return ""
    return raw.rsplit(")", 1)[-1].strip()[:1]


def _write_state(path, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _read_state(path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ── T1 独立进程组：父进程退出后子进程继续 ─────────────────────────────────

def test_spawn_detached_survives_parent_exit(tmp_path):
    """由一次性父进程启动的子进程在父进程退出后仍完成工作。"""
    marker = tmp_path / "artifact.txt"
    spawner = tmp_path / "spawner.py"
    spawner.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {ROOT!r})\n"
        "from src.domains.runtime.engine.run_stage_process import spawn_detached\n"
        "child = [sys.executable, '-c',\n"
        "         \"import sys,time; time.sleep(0.8); \"\n"
        "         \"open(sys.argv[1],'w',encoding='utf-8').write('ok')\",\n"
        "         sys.argv[1]]\n"
        "sp = spawn_detached(child, cwd=sys.argv[2])\n"
        "print(json.dumps({'pid': sp.pid, 'pgid': sp.pgid}), flush=True)\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(spawner), str(marker), str(tmp_path)],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    info = json.loads(proc.stdout.strip())
    pid, pgid = int(info["pid"]), int(info["pgid"])
    try:
        assert _wait_until(marker.exists, timeout=15), "子进程未在父进程退出后落盘产物"
        assert marker.read_text(encoding="utf-8") == "ok"
    finally:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass


# ── T2/T3 判活与身份校验 ──────────────────────────────────────────────────

def test_is_pid_alive_live_and_dead():
    sp = _spawn_sleeper()
    try:
        assert rsp.is_pid_alive(sp.pid) is True
    finally:
        _stop(sp)
    assert _wait_until(lambda: not rsp.is_pid_alive(sp.pid))
    assert rsp.is_pid_alive(0) is False
    assert rsp.is_pid_alive("not-a-pid") is False


def test_is_pid_alive_treats_zombie_as_dead():
    """已退出但未被回收的僵尸（Z）不得被判为存活。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert _wait_until(lambda: _proc_stat_state(proc.pid) == "Z", timeout=10), \
            "子进程未进入僵尸态，无法验证判活口径"
        assert rsp.is_pid_alive(proc.pid) is False
        inspect = rsp.inspect_stage_process({
            "status": rsp.STATUS_RUNNING, "pid": proc.pid})
        assert inspect["phase"] == "dead"
        assert inspect["alive"] is False
    finally:
        proc.wait(timeout=10)


def test_spawn_detached_reaps_exited_child():
    """短命 detached 子进程退出后由后台回收，不残留僵尸。"""
    sp = rsp.spawn_detached([sys.executable, "-c", "pass"])
    assert _wait_until(lambda: sp.process.returncode is not None, timeout=10), \
        "子进程退出后未被回收（returncode 未设置）"
    assert _wait_until(lambda: not os.path.exists(f"/proc/{sp.pid}"), timeout=5), \
        "子进程仍残留 /proc 表项"
    assert rsp.is_pid_alive(sp.pid) is False


def test_verify_process_identity_uses_pgid_and_cmdline():
    sp = _spawn_sleeper()
    try:
        assert _wait_cmdline(sp.pid)
        ok = rsp.verify_process_identity(
            sp.pid, pgid=sp.pgid, cmdline_marker=sp.cmdline_marker)
        assert ok["alive"] is True
        assert ok["identity_ok"] is True

        wrong_marker = rsp.verify_process_identity(
            sp.pid, pgid=sp.pgid, cmdline_marker="no-such-marker-xyz")
        assert wrong_marker["identity_ok"] is False

        wrong_pgid = rsp.verify_process_identity(
            sp.pid, pgid=sp.pgid + 1, cmdline_marker=sp.cmdline_marker)
        assert wrong_pgid["identity_ok"] is False
    finally:
        _stop(sp)


def test_verify_tolerates_empty_cmdline_in_fork_exec_window(monkeypatch):
    """刚拉起时 /proc/<pid>/cmdline 可能暂空，不得据此判 stale 并重复拉起。"""
    sp = _spawn_sleeper()
    try:
        monkeypatch.setattr(rsp, "read_proc_cmdline", lambda pid: [])
        info = rsp.verify_process_identity(
            sp.pid, pgid=sp.pgid, cmdline_marker=sp.cmdline_marker)
        assert info["alive"] is True
        assert info["identity_ok"] is True
    finally:
        _stop(sp)


def test_inspect_phases_alive_stale_dead_terminal_legacy():
    sp = _spawn_sleeper()
    try:
        assert _wait_cmdline(sp.pid)
        alive = rsp.inspect_stage_process({
            "status": "running", "pid": sp.pid, "pgid": sp.pgid,
            "cmdline": sp.cmdline_marker})
        assert alive["phase"] == "alive"

        stale = rsp.inspect_stage_process({
            "status": "running", "pid": sp.pid, "pgid": sp.pgid,
            "cmdline": "different-process"})
        assert stale["phase"] == "stale"
        assert stale["alive"] is True
    finally:
        _stop(sp)

    dead = rsp.inspect_stage_process({
        "status": "running", "pid": _dead_pid(), "pgid": 0, "cmdline": "x"})
    assert dead["phase"] == "dead"

    terminal = rsp.inspect_stage_process({"status": "success", "pid": sp.pid})
    assert terminal["terminal"] is True
    assert terminal["phase"] == "terminal"

    legacy = rsp.inspect_stage_process({"status": "running"})
    assert legacy["legacy"] is True
    assert legacy["phase"] == "legacy"


# ── T3 复用 / 重发判定 ────────────────────────────────────────────────────

def test_plan_terminal_returns_meta_without_dispatch():
    plan = rsp.plan_stage_dispatch({"status": "success", "pid": 123})
    assert plan["action"] == rsp.ACTION_TERMINAL
    assert plan["redispatch"] is False


def test_plan_alive_reuses_running_process():
    sp = _spawn_sleeper()
    try:
        plan = rsp.plan_stage_dispatch({
            "status": "running", "pid": sp.pid, "pgid": sp.pgid,
            "cmdline": sp.cmdline_marker})
        assert plan["action"] == rsp.ACTION_REUSE
    finally:
        _stop(sp)


def test_plan_dead_process_dispatches_once():
    plan = rsp.plan_stage_dispatch({
        "status": "running", "pid": _dead_pid(), "redispatch_count": 0})
    assert plan["action"] == rsp.ACTION_DISPATCH
    assert plan["redispatch"] is True


def test_plan_dead_process_at_limit_converges_fail():
    plan = rsp.plan_stage_dispatch({
        "status": "running", "pid": _dead_pid(), "redispatch_count": 1})
    assert plan["action"] == rsp.ACTION_FAIL
    assert plan["redispatch"] is False


def test_plan_legacy_running_without_pid_dispatches_once():
    plan = rsp.plan_stage_dispatch({"status": "running"})
    assert plan["action"] == rsp.ACTION_DISPATCH
    assert plan["redispatch"] is True


def test_plan_fresh_state_dispatches_without_redispatch():
    plan = rsp.plan_stage_dispatch({})
    assert plan["action"] == rsp.ACTION_DISPATCH
    assert plan["redispatch"] is False


def test_plan_respects_custom_redispatch_limit():
    plan = rsp.plan_stage_dispatch(
        {"status": "running", "pid": _dead_pid(), "redispatch_count": 1},
        max_redispatch=2)
    assert plan["action"] == rsp.ACTION_DISPATCH
    assert plan["redispatch"] is True


# ── T2 run.json 状态写回 ──────────────────────────────────────────────────

def test_record_start_writes_pid_and_preserves_legacy_fields(tmp_path):
    path = str(tmp_path / "A_classify" / "run.json")
    _write_state(path, {"status": "failed", "legacy_note": "keep-me",
                        "exit_code": 1, "finished_at": "t0"})

    state = rsp.record_process_start(
        path, pid=321, pgid=654, cmdline_marker="run_analysis", redispatch=True)

    assert state["status"] == rsp.STATUS_RUNNING
    assert state["state"] == rsp.STATUS_RUNNING
    assert state["pid"] == 321
    assert state["pgid"] == 654
    assert state["cmdline"] == "run_analysis"
    assert state["started_at"]
    assert state["redispatch_count"] == 1
    assert state["legacy_note"] == "keep-me"
    assert "exit_code" not in state
    assert "finished_at" not in state
    assert _read_state(path) == state


def test_record_start_resets_redispatch_count_on_fresh_dispatch(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": 1, "redispatch_count": 3})
    state = rsp.record_process_start(
        path, pid=os.getpid(), pgid=os.getpgrp(), redispatch=False)
    assert state["redispatch_count"] == 0


def test_record_start_rejects_missing_pid(tmp_path):
    with pytest.raises(ValueError):
        rsp.record_process_start(str(tmp_path / "run.json"), pid=0)


def test_record_start_leaves_no_tmp_files(tmp_path):
    path = str(tmp_path / "run.json")
    rsp.record_process_start(path, pid=os.getpid(), pgid=os.getpgrp())
    leftovers = [n for n in os.listdir(os.path.dirname(path)) if ".tmp." in n]
    assert leftovers == []


# ── T4 异常收敛：先落盘再写终态，失败仍是终态 ─────────────────────────────

def test_finish_flushes_artifacts_before_terminal_state(tmp_path):
    path = str(tmp_path / "run.json")
    rsp.record_process_start(path, pid=os.getpid())

    seen = {}

    def flush():
        seen["status"] = _read_state(path)["status"]
        (tmp_path / "artifact.txt").write_text("payload", encoding="utf-8")

    final = rsp.finish_stage_process(path, exit_code=0, flush=flush)

    assert seen["status"] == rsp.STATUS_RUNNING
    assert final["status"] == rsp.STATUS_SUCCESS
    assert final["exit_code"] == 0
    assert final["finished_at"]
    assert final["pid"] == os.getpid()
    assert (tmp_path / "artifact.txt").read_text(encoding="utf-8") == "payload"


def test_finish_flush_error_still_converges_failed_terminal(tmp_path):
    path = str(tmp_path / "run.json")
    rsp.record_process_start(path, pid=os.getpid())

    def broken_flush():
        raise RuntimeError("disk full")

    final = rsp.finish_stage_process(path, exit_code=0, flush=broken_flush)

    assert final["status"] == rsp.STATUS_FAILED
    assert "disk full" in final["error"]
    assert rsp.is_terminal_status(_read_state(path)["status"])


def test_finish_rejects_non_terminal_status(tmp_path):
    path = str(tmp_path / "run.json")
    rsp.record_process_start(path, pid=os.getpid())
    with pytest.raises(ValueError):
        rsp.finish_stage_process(path, status="running")


def test_finish_derives_failed_from_nonzero_exit(tmp_path):
    path = str(tmp_path / "run.json")
    rsp.record_process_start(path, pid=os.getpid())
    final = rsp.finish_stage_process(path, exit_code=137)
    assert final["status"] == rsp.STATUS_FAILED


# ── T4 重启/清理路径：死进程收敛，活进程与终态不动 ─────────────────────

def test_converge_dead_running_process_writes_failed_terminal(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": _dead_pid(),
                        "redispatch_count": 1})
    result = rsp.converge_dead_process(path)
    assert result["converged"] is True
    assert result["state"]["status"] == rsp.STATUS_FAILED
    assert "not alive" in result["state"]["error"]
    assert rsp.is_terminal_status(_read_state(path)["status"])


def test_converge_keeps_alive_process_running(tmp_path):
    path = str(tmp_path / "run.json")
    sp = _spawn_sleeper()
    try:
        rsp.record_process_start(
            path, pid=sp.pid, pgid=sp.pgid, cmdline_marker=sp.cmdline_marker)
        result = rsp.converge_dead_process(path)
        assert result["converged"] is False
        assert result["reason"] == "alive"
        assert result["state"]["status"] == rsp.STATUS_RUNNING
    finally:
        _stop(sp)


def test_converge_terminal_is_noop(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "success", "output_hash": "h"})
    result = rsp.converge_dead_process(path)
    assert result["converged"] is False
    assert result["reason"] == "terminal"
    assert result["state"]["output_hash"] == "h"


def test_converge_legacy_running_without_pid_writes_terminal(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "old": "v"})
    result = rsp.converge_dead_process(path)
    assert result["converged"] is True
    assert result["state"]["status"] == rsp.STATUS_FAILED
    assert result["state"]["old"] == "v"


def test_converge_empty_state_is_not_started(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"old": "v"})
    result = rsp.converge_dead_process(path)
    assert result["converged"] is False
    assert result["reason"] == "not_started"


def test_converge_flush_error_still_writes_terminal(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": _dead_pid()})

    def broken_flush():
        raise RuntimeError("disk full")

    result = rsp.converge_dead_process(path, flush=broken_flush)
    assert result["converged"] is True
    assert result["state"]["status"] == rsp.STATUS_FAILED
    assert "disk full" in result["state"]["error"]


# ── T3/T4 派发编排：一次重发、终态不重发、并发不重复拉起 ─────────────────

def test_dispatch_reuses_alive_and_never_calls_spawn(tmp_path):
    path = str(tmp_path / "run.json")
    sp = _spawn_sleeper()
    try:
        rsp.record_process_start(
            path, pid=sp.pid, pgid=sp.pgid, cmdline_marker=sp.cmdline_marker)

        def spawn():
            raise AssertionError("存活进程不得重复拉起")

        result = rsp.dispatch_stage_process(path, spawn)
        assert result["action"] == rsp.ACTION_REUSE
        assert result["spawned"] is False
    finally:
        _stop(sp)


def test_dispatch_terminal_never_calls_spawn(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "success", "pid": _dead_pid()})

    def spawn():
        raise AssertionError("终态 run 不得重新派发")

    result = rsp.dispatch_stage_process(path, spawn)
    assert result["action"] == rsp.ACTION_TERMINAL
    assert result["spawned"] is False


def test_dispatch_dead_at_limit_converges_failed_without_spawn(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": _dead_pid(),
                        "redispatch_count": 1})

    def spawn():
        raise AssertionError("重发额度用尽不得再次拉起")

    result = rsp.dispatch_stage_process(path, spawn)
    assert result["action"] == rsp.ACTION_FAIL
    assert result["state"]["status"] == rsp.STATUS_FAILED
    assert "not alive" in result["state"]["error"]


def test_dispatch_dead_process_redispatches_and_records(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": _dead_pid(),
                        "redispatch_count": 0})
    sp = _spawn_sleeper()
    try:
        result = rsp.dispatch_stage_process(path, lambda: sp)
        assert result["action"] == rsp.ACTION_DISPATCH
        assert result["spawned"] is True
        state = _read_state(path)
        assert state["pid"] == sp.pid
        assert state["redispatch_count"] == 1
        assert state["status"] == rsp.STATUS_RUNNING
    finally:
        _stop(sp)


def test_dispatch_is_serialized_single_spawn(tmp_path):
    path = str(tmp_path / "run.json")
    _write_state(path, {"status": "running", "pid": _dead_pid(),
                        "pgid": 0, "cmdline": "x", "redispatch_count": 0})
    spawned = []

    def spawn():
        time.sleep(0.05)
        sp = _spawn_sleeper()
        spawned.append(sp)
        return sp

    results = []

    def worker():
        results.append(rsp.dispatch_stage_process(path, spawn))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    try:
        assert sum(1 for r in results if r["spawned"]) == 1
        assert len(spawned) == 1
        assert all(r["action"] in (rsp.ACTION_DISPATCH, rsp.ACTION_REUSE)
                   for r in results)
    finally:
        for sp in spawned:
            _stop(sp)


# ── T5 可轮询 meta 路径 ──────────────────────────────────────────────────

def test_stage_paths_and_payload_expose_meta_path(tmp_path):
    paths = rsp.stage_paths(str(tmp_path), "A_classify")
    assert paths["state_path"].endswith(os.path.join("A_classify", "run.json"))
    assert paths["meta_path"].endswith(os.path.join("A_classify", "meta.json"))

    rsp.record_process_start(paths["state_path"], pid=os.getpid())
    payload = rsp.poll_payload(paths["state_path"])
    assert payload["status"] == rsp.STATUS_RUNNING
    assert payload["terminal"] is False
    assert os.path.isabs(payload["meta_path"])
    assert payload["meta_path"] == paths["meta_path"]

    rsp.finish_stage_process(paths["state_path"], exit_code=0)
    done = rsp.poll_payload(paths["state_path"])
    assert done["status"] == rsp.STATUS_SUCCESS
    assert done["terminal"] is True


def test_stage_paths_reject_traversal():
    with pytest.raises(rsp.StagePathNotAllowed):
        rsp.stage_paths("/tmp/run", "../etc")
    with pytest.raises(rsp.StagePathNotAllowed):
        rsp.stage_paths("/tmp/run", "")
    with pytest.raises(rsp.StagePathNotAllowed):
        rsp.stage_paths("", "A_classify")


# ── T6 旧格式兼容 ────────────────────────────────────────────────────────

def test_legacy_run_state_with_string_pid_is_readable_and_dispatches_once(tmp_path):
    path = str(tmp_path / "run.json")
    dead = _dead_pid()
    _write_state(path, {"status": "running", "old_field": "v",
                        "pid": str(dead)})
    state = rsp.read_stage_state(path)
    assert state["old_field"] == "v"

    plan = rsp.plan_stage_dispatch(state)
    assert plan["action"] == rsp.ACTION_DISPATCH
    assert plan["redispatch"] is True
    assert plan["pid"] == dead


def test_poll_payload_legacy_terminal_meta_is_terminal(tmp_path):
    path = str(tmp_path / "A_classify" / "run.json")
    _write_state(path, {"status": "success", "output_hash": "h"})
    payload = rsp.poll_payload(path)
    assert payload["terminal"] is True
    assert payload["status"] == rsp.STATUS_SUCCESS
    assert payload["pid"] == 0


def test_stage_process_file_wraps_state_machine(tmp_path):
    store = rsp.StageProcessFile(str(tmp_path / "A_classify" / "run.json"))
    sp = _spawn_sleeper()
    try:
        state = store.record_start(
            pid=sp.pid, pgid=sp.pgid, cmdline_marker=sp.cmdline_marker)
        assert store.inspect()["phase"] == "alive"
        assert store.plan()["action"] == rsp.ACTION_REUSE
        assert store.payload()["meta_path"].endswith("meta.json")
        final = store.finish(exit_code=0)
        assert final["status"] == rsp.STATUS_SUCCESS
    finally:
        _stop(sp)

def test_spawn_detached_strips_keyring_local_admin_env(tmp_path):
    """CS5-16：派生子进程不得继承密钥环本地运维权限标记。"""
    from src.kernel.security_audit import KEYRING_LOCAL_ADMIN_ENV
    out = tmp_path / "child_env.txt"
    old = os.environ.get(KEYRING_LOCAL_ADMIN_ENV)
    os.environ[KEYRING_LOCAL_ADMIN_ENV] = "1"
    try:
        sp = rsp.spawn_detached(
            [sys.executable, "-c",
             "import os,sys; open(sys.argv[1],'w',encoding='utf-8').write("
             "os.environ.get('GRAPE_KEYRING_LOCAL_ADMIN',''))", str(out)],
            cwd=str(tmp_path))
        assert sp.process.wait(timeout=15) == 0
        assert out.read_text(encoding="utf-8") == ""
    finally:
        if old is None:
            os.environ.pop(KEYRING_LOCAL_ADMIN_ENV, None)
        else:
            os.environ[KEYRING_LOCAL_ADMIN_ENV] = old

