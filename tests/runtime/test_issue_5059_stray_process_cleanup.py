import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

LINUX = sys.platform.startswith("linux") and os.path.isdir("/proc")
requires_linux = pytest.mark.skipif(not LINUX, reason="requires Linux /proc")

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.engine import AgentRuntime
from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import os_adapter as oa


def _marker_pids(marker):
    return [pid for pid in oa.iter_proc_pids()
            if pid != os.getpid() and marker in oa.proc_cmdline(pid)]


def _kill_quietly(pid):
    try:
        os.kill(int(pid), signal.SIGKILL)
    except Exception:
        pass


def _cleanup_marker(marker):
    for pid in _marker_pids(marker):
        _kill_quietly(pid)


def _wait_until(cond, timeout=10.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


def _pid_alive(pid):
    return oa.proc_alive(pid)


def _sessions_alive(sid):
    return [pid for pid in oa.iter_proc_pids()
            if oa.proc_alive(pid) and oa.proc_session(pid) == sid]


def _find_pid_by_cwd(path, expect_ppid=1, timeout=8.0):
    target = os.path.realpath(str(path))

    def _scan():
        for pid in oa.iter_proc_pids():
            if pid == os.getpid():
                continue
            cwd = oa.proc_cwd(pid)
            if not cwd:
                continue
            if cwd.endswith(" (deleted)"):
                cwd = cwd[:-len(" (deleted)")]
            if os.path.realpath(cwd) != target:
                continue
            if expect_ppid is not None and oa.proc_ppid(pid) != expect_ppid:
                continue
            return pid
        return None

    _wait_until(lambda: _scan() is not None, timeout=timeout)
    return _scan()


def _find_child(parent_pid, timeout=8.0):
    def _scan():
        for pid in oa.iter_proc_pids():
            if pid != parent_pid and oa.proc_alive(pid) and oa.proc_ppid(pid) == parent_pid:
                return pid
        return None

    _wait_until(lambda: _scan() is not None, timeout=timeout)
    return _scan()


def _spawn_orphan_daemon(workdir, marker, detach=True):
    code = ("import os, time; " + ("os.setsid(); " if detach else "")
            + f"os.chdir({str(workdir)!r}); time.sleep({marker})")
    launcher_code = ("import subprocess, sys\n"
                     f"subprocess.Popen([sys.executable, '-c', {code!r}], "
                     "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                     "stderr=subprocess.DEVNULL)\n")
    subprocess.run([sys.executable, "-c", launcher_code], check=True, timeout=15)
    return _find_pid_by_cwd(workdir, expect_ppid=1)


class TestProcStatParsing:
    def test_parse_proc_stat_keeps_fields_after_comm(self):
        assert oa.parse_proc_stat("123 (a ) b (c)) S 100 200 300 0") == (123, 100, 200, 300)
        assert oa.parse_proc_stat("no-paren stat") is None
        assert oa.parse_proc_stat("") is None

    @requires_linux
    def test_proc_session_reads_stat_after_wrapped_comm(self):
        with open("/proc/self/comm", encoding="utf-8") as f:
            original = f.read().strip()
        try:
            with open("/proc/self/comm", "w", encoding="utf-8") as f:
                f.write("grape ) x")
            assert oa.proc_session(os.getpid()) == os.getsid(0)
            assert oa.proc_pgrp(os.getpid()) == os.getpgid(0)
            assert oa.proc_stat_info(os.getpid())[3] == os.getsid(0)
            assert oa.proc_ppid(os.getpid()) == os.getppid()
            assert oa._proc_start_ticks(os.getpid()) is not None
        finally:
            with open("/proc/self/comm", "w", encoding="utf-8") as f:
                f.write(original)


class TestTerminateProcSessionSweep:
    @requires_linux
    def test_escaping_pgrp_grandchild_killed(self, tmp_path):
        _cleanup_marker("50593")
        code = ("import os, subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(50593)'], "
                "preexec_fn=os.setpgrp, stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "time.sleep(60)")
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=str(tmp_path), start_new_session=True)
        ex._track_proc(proc)
        sid = proc.pid
        try:
            assert _wait_until(lambda: _marker_pids("50593"), timeout=8)
            ex._terminate_proc(proc, "t-escape", grace_seconds=1)
            assert _wait_until(lambda: not _marker_pids("50593"), timeout=10)
            assert _wait_until(lambda: not _sessions_alive(sid), timeout=10)
        finally:
            _kill_quietly(proc.pid)
            proc.wait(timeout=10)
            ex._untrack_proc(proc)
            _cleanup_marker("50593")

    @requires_linux
    def test_sigterm_ignoring_grandchild_killed(self, tmp_path):
        ready = tmp_path / "child-ready"
        child_code = ("import signal, time, pathlib; "
                      "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                      f"pathlib.Path({str(ready)!r}).touch(); time.sleep(50594)")
        code = ("import os, subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)\n"
                "time.sleep(60)")
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=str(tmp_path), start_new_session=True)
        ex._track_proc(proc)
        try:
            assert _wait_until(lambda: ready.exists(), timeout=8)
            child = _find_child(proc.pid)
            assert child
            ex._terminate_proc(proc, "t-5048", grace_seconds=1)
            assert _wait_until(lambda: not _pid_alive(child), timeout=10)
        finally:
            _kill_quietly(proc.pid)
            proc.wait(timeout=10)
            ex._untrack_proc(proc)
            _cleanup_marker("50594")

    @requires_linux
    def test_already_exited_proc_still_sweeps_session(self, tmp_path):
        _cleanup_marker("50595")
        code = ("import os, subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(50595)'], "
                "preexec_fn=os.setpgrp, stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "time.sleep(0.2)")
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=str(tmp_path), start_new_session=True)
        ex._track_proc(proc)
        sid = proc.pid
        try:
            assert _wait_until(
                lambda: [p for p in _marker_pids("50595") if p != proc.pid], timeout=8)
            proc.wait(timeout=10)
            ex._terminate_proc(proc, "t-exited", grace_seconds=1)
            assert _wait_until(lambda: not _sessions_alive(sid), timeout=10)
        finally:
            _cleanup_marker("50595")
            ex._untrack_proc(proc)


class _SilentBackend(AgentRuntime):
    name = "silent5059"
    binary = sys.executable
    prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        return ["-c", "import time; time.sleep(60)"]

    def get_env(self, account="", user_id=0):
        return dict(os.environ)


class TestSpawnRecordsSid:
    @requires_linux
    def test_stream_agent_records_grape_sid(self, tmp_path):
        backend = _SilentBackend()
        ex._BACKENDS[backend.name] = backend
        seen = {}

        def _watch():
            deadline = time.time() + 10
            while time.time() < deadline:
                with ex._active_procs_lock:
                    live = [p for p in ex._active_procs if p.poll() is None]
                if live:
                    seen["sid"] = getattr(live[0], "_grape_sid", "MISSING")
                    seen["birth"] = getattr(live[0], "_grape_sid_birth", None)
                    seen["pid"] = live[0].pid
                    return True
                time.sleep(0.02)
            return False

        errors = []

        def _run():
            try:
                list(ex.stream_agent("p", str(tmp_path), "",
                                     backend_name=backend.name, max_exec_seconds=60))
            except Exception as e:
                errors.append(e)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        try:
            assert _watch(), "engine process not registered"
            assert seen["sid"] == seen["pid"], seen
            assert isinstance(seen["birth"], int), seen
        finally:
            ex.terminate_task_agents(backend.name, str(tmp_path))
            thread.join(timeout=15)
            ex._BACKENDS.pop(backend.name, None)
        assert not errors, errors


class _EscapeJobBackend(AgentRuntime):
    name = "escapejob5059"
    binary = sys.executable
    prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        return ["-c", "import os, subprocess, sys, time\n"
                       "subprocess.Popen([sys.executable, '-c', "
                       "'import time; time.sleep(50591)'], preexec_fn=os.setpgrp, "
                       "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                       "stderr=subprocess.DEVNULL)\n"
                       "time.sleep(60)"]

    def get_env(self, account="", user_id=0):
        return dict(os.environ)


class _EscapeJobExitBackend(AgentRuntime):
    name = "escapejobexit5059"
    binary = sys.executable
    prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        return ["-c", "import os, subprocess, sys, time\n"
                       "subprocess.Popen([sys.executable, '-c', "
                       "'import time; time.sleep(50592)'], preexec_fn=os.setpgrp, "
                       "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                       "stderr=subprocess.DEVNULL)\n"
                       "time.sleep(0.5)\n"
                       "print('{\"type\":\"text\",\"part\":{\"type\":\"text\","
                       "\"text\":\"ok\"}}', flush=True)"]

    def get_env(self, account="", user_id=0):
        return dict(os.environ)


class TestStreamAgentStrayCleanup:
    _ENV_KEYS = ("AGENT_SILENT_WINDOW", "AGENT_SILENT_EXTEND_CAP", "AGENT_SILENT_LIMIT")

    def _clear_silent_env(self, monkeypatch):
        for key in self._ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

    def _register(self, backend):
        ex._BACKENDS[backend.name] = backend
        return backend.name

    def _spawn_watch(self, sids, count):
        seen = set()
        deadline = time.time() + 60
        while time.time() < deadline:
            with ex._active_procs_lock:
                live = [p for p in ex._active_procs if p.poll() is None]
            for proc in live:
                sid = getattr(proc, "_grape_sid", None)
                if sid is not None and sid not in seen:
                    seen.add(sid)
                    sids.append(sid)
            if len(sids) >= count:
                return
            time.sleep(0.02)

    @requires_linux
    def test_escaping_job_killed_on_timeout(self, monkeypatch, tmp_path):
        self._clear_silent_env(monkeypatch)
        name = self._register(_EscapeJobBackend())
        _cleanup_marker("50591")
        sids = []
        watch = threading.Thread(
            target=self._spawn_watch, args=(sids, 2), daemon=True)
        watch.start()
        try:
            def _run_once():
                events = list(ex.stream_agent(
                    "p", str(tmp_path), "", backend_name=name, max_exec_seconds=1))
                done = [d for et, d in events if et == "done"][0]
                assert done["exit_code"] == -9, done

            _run_once()
            assert _wait_until(lambda: len(sids) >= 1, timeout=10)
            sid = sids[0]
            assert _wait_until(lambda: not _marker_pids("50591"), timeout=10)
            assert _wait_until(lambda: not _sessions_alive(sid), timeout=10)
            _run_once()
            assert _wait_until(lambda: len(sids) >= 2, timeout=10)
            assert sids[1] != sids[0]
            assert _wait_until(lambda: not _sessions_alive(sids[1]), timeout=10)
            assert _wait_until(lambda: not _sessions_alive(sids[0]), timeout=10)
            assert not _marker_pids("50591")
        finally:
            ex._BACKENDS.pop(name, None)
            _cleanup_marker("50591")

    @requires_linux
    def test_escaping_job_killed_on_normal_completion(self, monkeypatch, tmp_path):
        self._clear_silent_env(monkeypatch)
        name = self._register(_EscapeJobExitBackend())
        _cleanup_marker("50592")
        sids = []
        watch = threading.Thread(
            target=self._spawn_watch, args=(sids, 1), daemon=True)
        watch.start()
        try:
            events = list(ex.stream_agent(
                "p", str(tmp_path), "", backend_name=name, max_exec_seconds=30))
            done = [d for et, d in events if et == "done"][0]
            assert done["exit_code"] == 0, done
            assert _wait_until(lambda: len(sids) >= 1, timeout=10)
            assert _wait_until(lambda: not _marker_pids("50592"), timeout=10)
            assert _wait_until(lambda: not _sessions_alive(sids[0]), timeout=10)
        finally:
            ex._BACKENDS.pop(name, None)
            _cleanup_marker("50592")


class TestWorkspaceStraySweep:
    @requires_linux
    def test_daemonized_orphan_killed_by_cwd_sweep(self, tmp_path):
        base = tmp_path / "ws"
        work = base / "issue-1"
        work.mkdir(parents=True)
        pid = _spawn_orphan_daemon(work, 505951)
        assert pid
        try:
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs=set(), base_dir=str(base))
            assert killed >= 1
            assert _wait_until(lambda: not _pid_alive(pid), timeout=10)
        finally:
            _kill_quietly(pid)
            _cleanup_marker("505951")

    @requires_linux
    def test_deleted_cwd_suffix_handled(self, tmp_path):
        base = tmp_path / "ws"
        work = base / "issue-2"
        work.mkdir(parents=True)
        pid = _spawn_orphan_daemon(work, 505952)
        assert pid
        try:
            shutil.rmtree(work)
            assert _wait_until(
                lambda: (oa.proc_cwd(pid) or "").endswith(" (deleted)"), timeout=10)
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs=set(), base_dir=str(base))
            assert killed >= 1
            assert _wait_until(lambda: not _pid_alive(pid), timeout=10)
        finally:
            _kill_quietly(pid)
            _cleanup_marker("505952")

    @requires_linux
    def test_active_dirs_whitelist_protects(self, tmp_path):
        base = tmp_path / "ws"
        work = base / "issue-3"
        work.mkdir(parents=True)
        pid = _spawn_orphan_daemon(work, 505953)
        assert pid
        try:
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs={str(work)}, base_dir=str(base))
            assert killed == 0
            assert _pid_alive(pid)
        finally:
            _kill_quietly(pid)
            _cleanup_marker("505953")

    @requires_linux
    def test_alive_parent_not_treated_as_orphan(self, tmp_path):
        base = tmp_path / "ws"
        work = base / "issue-4"
        work.mkdir(parents=True)
        _cleanup_marker("505954")
        code = ("import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', "
                f"'import time; time.sleep(505954)'], cwd={str(work)!r}, "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)\n"
                "time.sleep(60)")
        parent = subprocess.Popen(
            [sys.executable, "-c", code], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(tmp_path), start_new_session=True)
        try:
            child = _find_pid_by_cwd(work, expect_ppid=parent.pid)
            assert child
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs=set(), base_dir=str(base))
            assert killed == 0
            assert parent.poll() is None
            assert _pid_alive(child)
        finally:
            parent.kill()
            parent.wait(timeout=10)
            _cleanup_marker("505954")

    @requires_linux
    def test_empty_baseline_refuses_worker_cwd(self, monkeypatch, tmp_path):
        monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", "")
        _cleanup_marker("505955")
        pid = _spawn_orphan_daemon(os.getcwd(), 505955)
        assert pid
        try:
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs=set(), base_dir="")
            assert killed == 0
            assert _pid_alive(pid)
        finally:
            _kill_quietly(pid)
            _cleanup_marker("505955")


class TestPatrolSweepOrder:
    def test_sweep_runs_before_dir_removal(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        calls = []

        def _fake_sweep(cwds):
            calls.append(("sweep", sorted(cwds)))
            return 0

        def _fake_patrol(active_dirs=None, **kwargs):
            calls.append(("patrol", sorted(active_dirs or ())))
            return {"removed": 0, "kept": 0, "orphan": 0}

        monkeypatch.setattr(agent_mod, "_kill_workspace_stray_processes", _fake_sweep)
        monkeypatch.setattr(repogit, "patrol_workspaces", _fake_patrol)
        import asyncio
        asyncio.run(agent_mod._run_workspace_patrol({"/tmp/ws-a", "/tmp/ws-b"}))
        assert [c[0] for c in calls] == ["sweep", "patrol"], calls
        assert calls[0][1] == ["/tmp/ws-a", "/tmp/ws-b"]
        assert calls[1][1] == ["/tmp/ws-a", "/tmp/ws-b"]

    def test_sweep_failure_does_not_block_patrol(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        calls = []

        def _boom(cwds):
            calls.append("sweep")
            raise RuntimeError("sweep boom")

        def _fake_patrol(active_dirs=None, **kwargs):
            calls.append("patrol")
            return {"removed": 0, "kept": 0, "orphan": 0}

        monkeypatch.setattr(agent_mod, "_kill_workspace_stray_processes", _boom)
        monkeypatch.setattr(repogit, "patrol_workspaces", _fake_patrol)
        import asyncio
        asyncio.run(agent_mod._run_workspace_patrol(set()))
        assert calls == ["sweep", "patrol"], calls


class TestWorkerSessionGuard:
    @requires_linux
    def test_session_sweep_refuses_worker_own_session(self, tmp_path):
        _cleanup_marker("505961")
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(505961)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=str(tmp_path))
        try:
            assert _wait_until(lambda: _pid_alive(proc.pid), timeout=8)
            killed = ex._kill_session_leftovers(os.getsid(0), "t-own-session")
            assert killed == 0
            assert _pid_alive(proc.pid)
        finally:
            proc.kill()
            proc.wait(timeout=10)
            _cleanup_marker("505961")

    @requires_linux
    def test_cwd_sweep_refuses_worker_own_session(self, tmp_path):
        base = tmp_path / "ws"
        work = base / "issue-5"
        work.mkdir(parents=True)
        pid = _spawn_orphan_daemon(work, 505962, detach=False)
        assert pid
        try:
            killed = agent_mod._kill_workspace_stray_processes(
                active_dirs=set(), base_dir=str(base))
            assert killed == 0
            assert _pid_alive(pid)
        finally:
            _kill_quietly(pid)
            _cleanup_marker("505962")


class TestSessionSweepReuseGuard:
    @requires_linux
    def test_session_sweep_skips_processes_older_than_session(self, tmp_path):
        _cleanup_marker("505963")
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(505963)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)\n"
                "time.sleep(60)")
        old = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=str(tmp_path), start_new_session=True)
        ex._track_proc(old)
        old_birth = getattr(old, "_grape_sid_birth", None)
        newer = None
        try:
            child = _find_child(old.pid)
            assert child
            assert isinstance(old_birth, int)
            time.sleep(0.05)
            newer = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            newer_birth = oa._proc_start_ticks(newer.pid)
            assert isinstance(newer_birth, int) and newer_birth > old_birth
            killed = ex._kill_session_leftovers(
                old.pid, "t-reuse", exclude_pids=(old.pid,), sid_birth=newer_birth)
            assert killed == 0
            assert _pid_alive(old.pid)
            assert _pid_alive(child)
            killed = ex._kill_session_leftovers(
                old.pid, "t-real", exclude_pids=(old.pid,), sid_birth=old_birth)
            assert killed >= 1
            assert _wait_until(lambda: not _pid_alive(child), timeout=10)
        finally:
            if newer is not None:
                newer.kill()
                newer.wait(timeout=10)
            _kill_quietly(old.pid)
            old.wait(timeout=10)
            ex._untrack_proc(old)
            _cleanup_marker("505963")


class TestSubreaperOrphan:
    @requires_linux
    def test_subreaper_reparented_orphan_killed(self, tmp_path):
        helper = (
            "import os, subprocess, sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from src.domains.runtime.agents.executor import _enable_child_subreaper\n"
            "from src.domains.runtime.engine.agent import _kill_workspace_stray_processes\n"
            "assert _enable_child_subreaper()\n"
            "base = os.path.realpath(os.path.join(sys.argv[2], 'ws'))\n"
            "work = os.path.join(base, 'issue-sub')\n"
            "os.makedirs(work)\n"
            "child_code = ('import os, time; os.setsid(); os.chdir(%r); '\n"
            "              'time.sleep(505964)') % work\n"
            "launcher = ('import subprocess, sys\\n'\n"
            "            'subprocess.Popen([sys.executable, \"-c\", %r], '\n"
            "            'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, '\n"
            "            'stderr=subprocess.DEVNULL)\\n') % child_code\n"
            "subprocess.run([sys.executable, '-c', launcher], check=True, timeout=15)\n"
            "pid = None\n"
            "deadline = time.time() + 8\n"
            "while time.time() < deadline and pid is None:\n"
            "    for name in os.listdir('/proc'):\n"
            "        if not name.isdigit():\n"
            "            continue\n"
            "        p = int(name)\n"
            "        if p == os.getpid():\n"
            "            continue\n"
            "        try:\n"
            "            raw = open('/proc/%d/stat' % p, 'rb').read()\n"
            "            ppid = int(raw[raw.rindex(b')') + 2:].split()[1])\n"
            "            cwd = os.readlink('/proc/%d/cwd' % p)\n"
            "        except Exception:\n"
            "            continue\n"
            "        if ppid == os.getpid() and cwd == work:\n"
            "            pid = p\n"
            "            break\n"
            "    time.sleep(0.05)\n"
            "assert pid is not None, 'orphan was not reparented to the subreaper'\n"
            "killed = _kill_workspace_stray_processes(active_dirs=set(), base_dir=base)\n"
            "assert killed >= 1, 'killed=%r' % (killed,)\n"
            "deadline = time.time() + 5\n"
            "while time.time() < deadline:\n"
            "    try:\n"
            "        raw = open('/proc/%d/stat' % pid, 'rb').read()\n"
            "        state = raw[raw.rindex(b')') + 2:].split()[0]\n"
            "    except Exception:\n"
            "        break\n"
            "    if state in (b'Z', b'X'):\n"
            "        break\n"
            "    time.sleep(0.05)\n"
            "else:\n"
            "    raise AssertionError('orphan survived the cwd sweep')\n"
        )
        _cleanup_marker("505964")
        env = dict(os.environ)
        env["GRAPE_AGENT_CHILD_SUBREAPER"] = "1"
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run(
            [sys.executable, "-c", helper, ROOT, str(tmp_path)],
            capture_output=True, text=True, env=env, timeout=40)
        try:
            assert result.returncode == 0, result.stdout + result.stderr
        finally:
            _cleanup_marker("505964")
