import asyncio
import contextlib
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest


def _ts(hours=0.0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _add_engine(conn, rid, name, cred_id, *, device, cpu=0.0,
                load="0.5,0.5,0.5", spec="4C7G", mem_mb=2048, mem_age_h=0.0,
                status="online", healthy=1, busy=0, max_slots=0,
                worker_max=0):
    conn.execute(
        "INSERT INTO runtime_credentials (id, name, device_name, scope, status, "
        "cpu_percent, load_avg, spec, mem_available_mb, mem_reported_at, "
        "last_seen_at, max_concurrent, worker_max_concurrent) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cred_id, f"cred-{cred_id}", device, "global", "active", cpu, load,
         spec, mem_mb, _ts(hours=mem_age_h), _ts(), 0, worker_max))
    conn.execute(
        "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
        "installed, last_seen_at, org_id, busy_slots, max_concurrent, scope, "
        "owner_id, broadcast_enabled, runtime_type, runtime_info, probe_status, "
        "worker_version) VALUES (?,?,?,?,?,1,?,0,?,?, 'global', '', 1, 'local', "
        "'{}', 'ok', 'v')",
        (rid, name, cred_id, status, healthy, _ts(), busy, max_slots))
    conn.execute(
        "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) "
        "VALUES (?, 'all', 1)", (rid,))
    conn.commit()


def _add_task(conn, tid, rid, status, *, pending_since=None, started_at=None):
    conn.execute(
        "INSERT INTO agent_tasks (id, runtime_id, status, pending_since, started_at) "
        "VALUES (?,?,?,?,?)",
        (tid, rid, status, pending_since, started_at))
    conn.commit()


@pytest.fixture()
def cap_db(monkeypatch):
    from src.domains.runtime import public as rtpub
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 1, org_id INTEGER DEFAULT 0,
        credential_id INTEGER DEFAULT 0, last_seen_at TEXT, busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 0, scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '', broadcast_enabled INTEGER DEFAULT 1,
        runtime_type TEXT DEFAULT 'local', runtime_info TEXT DEFAULT '{}',
        probe_status TEXT DEFAULT 'ok', worker_version TEXT DEFAULT 'v'
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, name TEXT, device_name TEXT DEFAULT '',
        scope TEXT DEFAULT 'global', status TEXT DEFAULT 'active', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', load_avg TEXT DEFAULT '', spec TEXT DEFAULT '',
        cpu_percent REAL DEFAULT 0, mem_available_mb BIGINT,
        mem_reported_at VARCHAR(40), last_seen_at TEXT,
        max_concurrent INTEGER DEFAULT 0, worker_max_concurrent INTEGER DEFAULT 0
    );
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, runtime_id INTEGER, status TEXT DEFAULT 'queued',
        pending_since TEXT, started_at TEXT
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, enabled INTEGER DEFAULT 1
    );
    """)

    @contextlib.contextmanager
    def _fake_any_cursor(write=False):
        yield conn.cursor()

    monkeypatch.setattr(rtpub, "_any_cursor", _fake_any_cursor)
    yield conn
    conn.close()


def test_device_gate_uses_worst_metrics_and_slot_ledger(cap_db):
    from src.domains.runtime import public as rtpub
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-x", cpu=30.0,
                load="1.0,1.0,1.0", mem_mb=4096, busy=0, worker_max=2)
    _add_engine(cap_db, 10, "opencode-a2", 64, device="host-x", cpu=95.0,
                load="5.5,5.0,5.0", mem_mb=512, busy=1, worker_max=2)
    _add_task(cap_db, "pending-live", 9, "pending_self_report",
              pending_since=_ts(), started_at=_ts())
    snap = rtpub.device_capacity_snapshot()
    device = snap["host-x"]
    assert device["cpu_percent"] == 95.0
    assert device["load1"] == 5.5
    assert device["cores"] == 4
    assert device["mem_available_mb"] == 512
    assert device["pending_self_report"] == 1
    assert device["busy_slots"] == 2
    assert device["max_slots"] == 4
    assert device["capacity_ok"] is False
    assert "cpu_" in device["capacity_reason"]


def test_hot_device_is_skipped_in_favor_of_healthy_device(cap_db):
    from src.domains.runtime import public as rtpub
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-a", cpu=95.0,
                load="1.0,1.0,1.0")
    _add_engine(cap_db, 10, "opencode-b", 64, device="host-b", cpu=20.0,
                load="1.0,1.0,1.0", busy=1)
    row = rtpub.first_online_runtime()
    assert row is not None and row[0] == 10


def test_device_with_any_overloaded_engine_is_excluded(cap_db):
    from src.domains.runtime import public as rtpub
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-x", cpu=30.0,
                load="1.0,1.0,1.0")
    _add_engine(cap_db, 10, "opencode-a2", 64, device="host-x", cpu=30.0,
                load="4.5,4.0,4.0")
    _add_engine(cap_db, 11, "opencode-b", 65, device="host-y", cpu=30.0,
                load="1.0,1.0,1.0")
    row = rtpub.first_online_runtime()
    assert row is not None and row[0] == 11
    cap_db.execute("DELETE FROM agent_runtimes WHERE id=11")
    cap_db.execute("DELETE FROM runtime_credentials WHERE id=65")
    cap_db.commit()
    assert rtpub.first_online_runtime() is None


def test_stale_metrics_are_two_phase(cap_db):
    from src.domains.runtime import public as rtpub
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-hot", cpu=100.0,
                load="9.0,9.0,9.0", mem_age_h=1.0)
    ok, reason = rtpub.runtime_capacity_ok(rtpub._device_row(cap_db, "host-hot", 9))
    assert ok is False and "stale" in reason
    _add_engine(cap_db, 10, "opencode-b", 64, device="host-cool", cpu=20.0,
                load="0.5,0.5,0.5", mem_age_h=1.0)
    ok, reason = rtpub.runtime_capacity_ok(rtpub._device_row(cap_db, "host-cool", 10))
    assert ok is True and "stale" in reason


def test_all_devices_excluded_returns_none_and_pick_reports_capacity(cap_db, monkeypatch):
    from src.domains.runtime import public as rtpub
    from src.domains.runtime.engine import engine_select as es
    from src.domains.runtime.pipeline import event_pipeline as ep
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-x", cpu=95.0,
                load="1.0,1.0,1.0")
    _add_engine(cap_db, 10, "opencode-a2", 64, device="host-y", cpu=20.0,
                load="9.0,8.0,8.0")
    assert rtpub.first_online_runtime() is None
    assert ep.pick_online_runtime_with_capacity(
        cap_db.cursor(), "ar.status='online' AND ar.healthy=1", ()) is None
    monkeypatch.setattr(es, "_db", lambda: (cap_db, threading.RLock()))
    monkeypatch.setattr(es, "_filter_by_health", lambda members: members)
    monkeypatch.setattr(es, "_tmp_headroom_guard_on", lambda: False)
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    from src.domains.mgmt import pipeline_config as pc
    monkeypatch.setattr(pc, "get_scene_engine_binding",
                        lambda *a, **k: {"engine_ids": [9, 10], "engine_uids": []})
    decision = {}
    picked = es.pick_engine("owner/repo", "coding", scene_id="s1",
                            decision_out=decision)
    assert picked is None
    assert decision.get("capacity_blocked") is True


def test_pending_self_report_window_and_hung_slots(cap_db):
    from src.domains.runtime import public as rtpub
    _add_engine(cap_db, 9, "opencode-a", 63, device="host-x", cpu=20.0,
                load="1.0,1.0,1.0", worker_max=2)
    _add_task(cap_db, "pending-live", 9, "pending_self_report",
              pending_since=_ts(), started_at=_ts())
    _add_task(cap_db, "pending-old", 9, "pending_self_report",
              pending_since=_ts(hours=2), started_at=_ts(hours=2))
    _add_task(cap_db, "running-old", 9, "running", started_at=_ts(hours=2))
    snap = rtpub.device_capacity_snapshot()["host-x"]
    assert snap["pending_self_report"] == 1
    assert snap["hung_slots"] == 2
    assert snap["busy_slots"] == 3
    assert snap["max_slots"] == 2
    assert snap["capacity_ok"] is False
    assert snap["capacity_reason"].startswith("device_slots_full")


def test_worker_concurrency_derivation_and_sharding():
    from src.domains.runtime.engine.concurrency import (
        derive_max_concurrent,
        shard_max_concurrent,
    )
    assert derive_max_concurrent(7 * 1024 ** 3, 4) == 4
    assert derive_max_concurrent(15 * 1024 ** 3, 8) == 8
    assert derive_max_concurrent(32 * 1024 ** 3, 16) == 16
    assert shard_max_concurrent(4, 2) == 2
    assert shard_max_concurrent(3, 2) == 2


def test_worker_loop_does_not_reap_popen_managed_child(monkeypatch):
    import os
    import subprocess
    import sys

    from src.domains.runtime.engine import agent as ag

    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(7)"])
    real_waitpid = getattr(os, "waitpid", None)
    calls = []

    def _guarded_waitpid(pid, flags):
        calls.append((pid, flags))
        if pid == -1:
            raise AssertionError("worker loop must not wait for arbitrary children")
        if real_waitpid is None:
            raise ChildProcessError()
        return real_waitpid(pid, flags)

    class _Client:
        heartbeat_fail_streak = 0
        consecutive_failures = 0

        async def heartbeat(self, runtime_ids, **kwargs):
            return {"status": "ok"}

        def heartbeat_offline(self, threshold=3):
            return False

        async def reset_session(self):
            pass

    monkeypatch.setattr(ag.os, "waitpid", _guarded_waitpid)

    async def _run():
        try:
            await asyncio.wait_for(
                ag._run_loop(_Client(), [], poll_interval=0.001,
                             heartbeat_interval=999, max_concurrent=1),
                timeout=0.2)
        except asyncio.TimeoutError:
            pass

    try:
        asyncio.run(_run())
        assert proc.wait(timeout=5) == 7
        assert not any(pid == -1 for pid, _flags in calls)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_orphan_zombie_reaper_only_waits_unowned_direct_child_zombies(tmp_path, monkeypatch):
    import os
    import subprocess
    from types import SimpleNamespace

    from src.domains.runtime.engine import child_process_ownership as own

    proc_root = tmp_path / "proc"
    my_pid = 424242
    states = {
        101: ("Z", my_pid, 1000),
        102: ("Z", my_pid + 1, 1000),
        103: ("S", my_pid, 1000),
        104: ("Z", my_pid, 1000),
        105: ("Z", my_pid, 2000),
        106: ("Z", my_pid, 1000),
        107: ("Z", my_pid, 1000),
    }
    for pid, (state, ppid, _uid) in states.items():
        d = proc_root / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(
            f"{pid} (worker char) {state} {ppid} 1 1 1 0 -1 0 0 0 0 0 0 0 0",
            encoding="utf-8",
        )

    class _ManagedProc:
        def __init__(self, pid):
            self.pid = pid
            self.returncode = None

        def poll(self):
            return self.returncode

    class _LivePopen(subprocess.Popen):
        def __init__(self, pid):
            self.pid = pid
            self.returncode = None
            self._child_created = False

    tracked = _ManagedProc(104)
    stale = _ManagedProc(107)
    stale.returncode = 0
    live_popen = _LivePopen(106)
    own.register_popen(tracked)
    own.register_popen(stale)

    real_stat = os.stat

    def _stat(path):
        base = os.path.basename(os.fspath(path))
        real = real_stat(path)
        if base.isdigit() and int(base) in states:
            return SimpleNamespace(st_uid=states[int(base)][2], st_mode=real.st_mode)
        return real

    waits = []

    def _waitpid(pid, flags):
        waits.append((pid, flags))
        if pid == -1:
            raise AssertionError("reaper must wait for a specific pid")
        return pid, 0

    monkeypatch.setattr(own.os, "name", "posix")
    monkeypatch.setattr(own.os, "WNOHANG", 1, raising=False)
    monkeypatch.setattr(own.os, "waitpid", _waitpid)
    monkeypatch.setattr(own.os, "getpid", lambda: my_pid)
    monkeypatch.setattr(own.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(own.os, "stat", _stat)
    try:
        assert own.reap_orphan_zombies(str(proc_root)) == 2
        assert {pid for pid, _flags in waits} == {101, 107}
        assert all(flags == 1 for _pid, flags in waits)
        assert 104 in own.owned_pids()
        assert 107 not in own.owned_pids()
        assert own._live_popen_owns(106)
    finally:
        tracked.returncode = 7
        own.release_popen(tracked)
        live_popen.returncode = 0


def test_orphan_zombie_reaper_noops_without_posix_or_proc(tmp_path, monkeypatch):
    from src.domains.runtime.engine import child_process_ownership as own

    calls = []

    def _waitpid(*args):
        calls.append(args)
        return 0, 0

    monkeypatch.setattr(own.os, "name", "nt")
    monkeypatch.setattr(own.os, "waitpid", _waitpid)
    assert own.reap_orphan_zombies() == 0
    monkeypatch.setattr(own.os, "name", "posix")
    monkeypatch.setattr(own.os, "WNOHANG", 1, raising=False)
    assert own.reap_orphan_zombies(str(tmp_path / "missing")) == 0
    assert calls == []


def test_popen_ownership_release_waits_for_reaped_leader():
    from src.domains.runtime.engine import child_process_ownership as own

    class _Proc:
        def __init__(self, pid):
            self.pid = pid
            self.returncode = None

        def poll(self):
            return self.returncode

    first = _Proc(987654)
    own.register_popen(first)
    assert first.pid in own.owned_pids()
    own.release_popen(first)
    assert first.pid in own.owned_pids()
    second = _Proc(987654)
    own.register_popen(second)
    first.returncode = 1
    own.release_popen(first)
    assert second.pid in own.owned_pids()
    second.returncode = 0
    own.release_popen(second)
    assert second.pid not in own.owned_pids()


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs zombie semantics")
def test_orphan_zombie_reaper_reaps_fork_child_and_preserves_popen_status():
    import os
    import subprocess
    import time

    from src.domains.runtime.engine import agent as ag
    from src.domains.runtime.engine import child_process_ownership as own

    def _state(pid):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                return f.read().rsplit(") ", 1)[-1].split()[0]
        except OSError:
            return ""

    def _wait_zombie(pid):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _state(pid) == "Z":
                return True
            time.sleep(0.01)
        return False

    fork_pid = os.fork()
    if fork_pid == 0:
        os._exit(0)
    tracked = own.spawn_popen([sys.executable, "-c", "import sys; sys.exit(7)"])
    raw = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(9)"])
    try:
        assert _wait_zombie(fork_pid)
        assert _wait_zombie(tracked.pid)
        assert _wait_zombie(raw.pid)
        assert ag._reap_defunct_children() >= 1
        assert tracked.pid in own.owned_pids()
        assert _state(tracked.pid) == "Z"
        assert _state(raw.pid) == "Z"
        with pytest.raises(ChildProcessError):
            os.waitpid(fork_pid, os.WNOHANG)
        fork_pid = None
        assert tracked.wait(timeout=5) == 7
        assert raw.wait(timeout=5) == 9
        own.release_popen(tracked)
        assert tracked.pid not in own.owned_pids()
    finally:
        if fork_pid is not None:
            try:
                os.waitpid(fork_pid, os.WNOHANG)
            except ChildProcessError:
                pass
        if tracked.poll() is None:
            tracked.kill()
        try:
            tracked.wait(timeout=5)
        except Exception:
            pass
        own.release_popen(tracked)
        if raw.poll() is None:
            raw.kill()
        try:
            raw.wait(timeout=5)
        except Exception:
            pass


def test_heartbeat_reports_and_corrects_overprovision(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, name TEXT, device_name TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', last_ip TEXT DEFAULT '', last_seen_at TEXT,
        cpu_percent REAL DEFAULT 0, memory_percent REAL DEFAULT 0,
        disk_percent REAL DEFAULT 0, tmp_percent REAL DEFAULT 0,
        bandwidth_percent REAL DEFAULT 0, bandwidth_mbps REAL DEFAULT 0,
        load_avg TEXT DEFAULT '', spec TEXT DEFAULT '', device_state TEXT DEFAULT 'active',
        device_state_at TEXT DEFAULT '', max_concurrent INTEGER DEFAULT 0,
        worker_max_concurrent INTEGER DEFAULT 0,
        acp_state_db_bytes REAL DEFAULT 0, acp_state_db_cleanup_counts TEXT DEFAULT '',
        acp_state_db_bytes_freed_total REAL DEFAULT 0, acp_resume_skipped_total INTEGER DEFAULT 0
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, credential_id INTEGER DEFAULT 0,
        status TEXT DEFAULT 'online', last_seen_at TEXT, healthy INTEGER DEFAULT 1,
        installed INTEGER DEFAULT 1, busy_slots INTEGER DEFAULT 0,
        detached_from_scenes_at TEXT DEFAULT ''
    );
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, runtime_id INTEGER, status TEXT DEFAULT 'queued'
    );
    """)
    conn.execute("INSERT INTO runtime_credentials (id, name, device_name, spec) "
                 "VALUES (63, 'worker-a', 'host-x', '4C7G')")
    conn.execute("INSERT INTO agent_runtimes (id, name, credential_id) "
                 "VALUES (9, 'opencode-x', 63), (10, 'opencode-y', 63)")
    conn.commit()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setattr(rt, "_client_ip", lambda request: "127.0.0.1")

    class _Req:
        class client:
            host = "127.0.0.1"

    resp = rt._heartbeat_impl(
        rt.HeartbeatBody(runtime_ids=[9, 10], max_concurrent=4,
                         cpu_percent=30.0, spec="4C7G"), _Req(), 63)
    assert resp["status"] == "ok"
    assert resp.get("corrected_max_concurrent") == 2
    row = conn.execute(
        "SELECT worker_max_concurrent, max_concurrent FROM runtime_credentials "
        "WHERE id=63").fetchone()
    assert row[0] == 4 and row[1] == 0
    resp = rt._heartbeat_impl(
        rt.HeartbeatBody(runtime_ids=[9, 10], max_concurrent=2,
                         cpu_percent=30.0, spec="4C7G"), _Req(), 63)
    assert resp.get("corrected_max_concurrent") is None
    conn.close()


def test_worker_max_concurrent_migration_is_fresh_and_idempotent():
    from src.api import db_setup as ds
    from src.domains.runtime.migrations import worker_max_concurrent_column as mig
    versions = [m.version for m in ds._MIGRATIONS]
    assert versions.count(mig.MIGRATION["version"]) == 1
    assert mig.MIGRATION["version"] == "202612270002"
    assert mig.MIGRATION["version"] > max(v for v in versions
                                          if v != mig.MIGRATION["version"])
    from unittest.mock import patch

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE runtime_credentials (id INTEGER PRIMARY KEY, name TEXT)")
    conn.commit()

    class _FakeDS:
        @staticmethod
        def _table_present(c, t):
            return True

        @staticmethod
        def _is_base_table(c, t):
            return True

        @staticmethod
        def _ensure_column(c, table, col, ddl, strict=True, raise_on_guard=False):
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    with patch.object(ds, "_table_present", _FakeDS._table_present), \
            patch.object(ds, "_is_base_table", _FakeDS._is_base_table), \
            patch.object(ds, "_ensure_column", _FakeDS._ensure_column):
        mig.add_worker_max_concurrent_column(conn)
        mig.add_worker_max_concurrent_column(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runtime_credentials)")}
    assert "worker_max_concurrent" in cols
    mig.verify_worker_max_concurrent_column(conn)
    conn.close()


def test_worker_loop_respects_per_engine_shard(monkeypatch):
    from src.domains.runtime.engine import agent as agent_mod
    claimed_rids = []

    class _Client:
        heartbeat_fail_streak = 0
        consecutive_failures = 0

        async def probe_tags(self, rid):
            return [], ""

        async def claim(self, rid, **kwargs):
            claimed_rids.append(rid)

        async def heartbeat(self, runtime_ids, **kwargs):
            return {"status": "ok"}

        def heartbeat_offline(self, threshold=3):
            return False

        async def reset_session(self):
            pass

    active_objs = {
        "t1": {"id": "t1", "_runtime_id": 4},
        "t2": {"id": "t2", "_runtime_id": 4},
    }

    async def _run():
        await agent_mod._run_loop(
            _Client(), [4, 5], poll_interval=0.001, heartbeat_interval=999,
            max_concurrent=4, _test_execute=lambda *a: None,
            _test_active={"s1", "s2"}, _test_active_tasks={"t1": "s1", "t2": "s2"},
            _test_active_task_objs=active_objs)

    async def _bounded():
        try:
            await asyncio.wait_for(_run(), timeout=0.15)
        except asyncio.TimeoutError:
            pass

    asyncio.run(_bounded())
    assert 4 not in claimed_rids
    assert 5 in claimed_rids
