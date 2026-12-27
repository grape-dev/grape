import asyncio
import errno
import functools
import gc
import importlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import weakref

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

agent_mod = importlib.import_module("src.domains.runtime.engine.agent")
uc = importlib.import_module("src.domains.runtime.engine.usage_collect")
CredentialRevokedError = importlib.import_module(
    "src.domains.runtime.engine.client").CredentialRevokedError


def _record_collectors(monkeypatch):
    created = []
    real = uc.UsageCollector

    class Recording(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.snapshot_dirs = []
            created.append(self)

        def _workdir(self):
            path = super()._workdir()
            if path not in self.snapshot_dirs:
                self.snapshot_dirs.append(path)
            return path

    monkeypatch.setattr(uc, "UsageCollector", Recording)
    return created


class _FakeClient:
    def __init__(self, report_result=None):
        self.report_result = report_result
        self.reported = []
        self.failed = []
        self.completed = []

    async def get_task_env_with_extra(self, tid):
        env = {
            "GRAPE_SERVER_URL": "http://127.0.0.1:8000",
            "GRAPE_VCS_BASE_URL": "http://127.0.0.1:8000",
            "GRAPE_ISSUE_BASE_URL": "http://127.0.0.1:8000",
            "GRAPE_A2A_BASE_URL": "http://127.0.0.1:8000",
            "BOT_USERNAME": "bot",
            "BOT_EMAIL": "bot@example.com",
            "GRAPE_WORK_BRANCH": "main",
        }
        return env, True, env

    async def task_start(self, tid, *args, **kwargs):
        return {"status": "running"}

    async def report_messages(self, tid, batch):
        self.reported.append(list(batch))
        return self.report_result

    async def report_usage(self, tid, payload):
        return {"status": "ok"}

    async def fail(self, task_id, reason, **kwargs):
        self.failed.append((task_id, reason))
        return {"status": "ok"}

    async def complete(self, task_id, text, exit_code=0, **kwargs):
        self.completed.append((task_id, text, exit_code))
        return {"status": "ok"}


class _LoopClient(_FakeClient):
    def __init__(self, tasks):
        super().__init__()
        self.queue = list(tasks)

    async def claim(self, rid, **kwargs):
        if self.queue:
            return {"task": self.queue.pop(0), "scan_request": False}
        return None

    async def get_tags(self, rid):
        return []

    async def claim_by_tag(self, rid, tag, **kwargs):
        return None

    async def heartbeat(self, runtime_ids, **kwargs):
        return {"status": "ok"}

    def heartbeat_offline(self, threshold=0):
        return False

    async def reset_session(self):
        pass

    async def requeue(self, task_id):
        pass

    async def get_task_state(self, task_id):
        return ""


def _task(tmp_path, **overrides):
    task = {
        "id": "t-5433",
        "agent_type": "vod",
        "cwd": str(tmp_path),
        "prompt": "p",
        "env_extra": {},
    }
    task.update(overrides)
    return task


def _stub_execute(monkeypatch, stream, gate_result=None):
    from src.domains.runtime.agents import executor as agents_executor
    from src.domains.runtime.engine import dependency_check, repogit, session_tmpdir

    monkeypatch.setattr(agent_mod, "_backfill_task_event_type", lambda task: False)
    monkeypatch.setattr(agent_mod, "_sweep_orphans_bg", lambda *a, **k: None)
    monkeypatch.setattr(agents_executor, "note_task_active", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_get_task_token", lambda task: "tok")
    monkeypatch.setattr(agent_mod, "_materialize_worker_skill",
                        lambda task, env, prompt, skill_dir: prompt)
    monkeypatch.setattr(agent_mod, "_normalize_prompt_skill_path",
                        lambda task, env, prompt, skill_dir: prompt)

    async def _gate(*args, **kwargs):
        return gate_result

    async def _no_materialize(*args, **kwargs):
        return None

    monkeypatch.setattr(agent_mod, "_skill_consistency_gate", _gate)
    monkeypatch.setattr(agent_mod, "_materialize_files", _no_materialize)
    monkeypatch.setattr(agent_mod, "_stream_runtime_async", stream)
    monkeypatch.setattr(agent_mod, "_cleanup_task_workdir", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)
    monkeypatch.setattr(dependency_check, "validate_task_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(dependency_check, "validate_workspace_execution_env",
                        lambda *a, **k: None)
    monkeypatch.setattr(session_tmpdir, "ensure_session_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr(session_tmpdir, "verify_session_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr(repogit, "target_linked_repos_from_env", lambda env: [])
    monkeypatch.setattr(repogit, "repo_session_mismatch_block", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.domains.runtime.agents.materializer.skill_dir_guard.resolve_skill_dir",
        lambda skill_dir, repo_dir=None, log_tag="": skill_dir)


def test_collector_cleanup_abort_and_finish_are_idempotent():
    col = uc.UsageCollector("codex")
    first = col._workdir()
    assert os.path.dirname(first) == tempfile.gettempdir()
    assert os.path.basename(first).startswith(f"grape-usage-{os.getpid()}-")
    assert os.path.isdir(first)
    col._cleanup()
    assert col._tmpdir is None
    assert not os.path.exists(first)
    col._cleanup()
    col.abort()
    assert col._tmpdir is None
    second = col._workdir()
    assert os.path.isdir(second)
    col.abort()
    assert col._tmpdir is None
    assert not os.path.exists(second)
    col.abort()
    third = col._workdir()
    assert col.finish() == []
    assert col._tmpdir is None
    assert not os.path.exists(third)
    assert col.finish() == []
    assert col._tmpdir is None


def test_atexit_hooks_removed_and_rebuilt_without_stale_callbacks(monkeypatch):
    class _FakeAtexit:
        def __init__(self):
            self.hooks = []

        def register(self, func, *args, **kwargs):
            hook = functools.partial(func, *args, **kwargs) if args or kwargs else func
            self.hooks.append(hook)

        def unregister(self, func):
            self.hooks = [hook for hook in self.hooks if hook is not func]

    fake = _FakeAtexit()
    monkeypatch.setattr(uc, "atexit", fake)
    col = uc.UsageCollector("codex")
    first = col._workdir()
    assert len(fake.hooks) == 1
    first_hook = fake.hooks[0]
    first_hook()
    assert not os.path.exists(first)
    assert col._tmpdir is None
    assert getattr(col, "_atexit_hook", None) is None
    assert fake.hooks == []
    col._cleanup()
    col.abort()
    assert fake.hooks == []
    second = col._workdir()
    assert len(fake.hooks) == 1
    second_hook = fake.hooks[0]
    assert second_hook is not first_hook
    col._cleanup()
    col._cleanup()
    col.abort()
    assert fake.hooks == []
    assert not os.path.exists(second)
    third = col._workdir()
    assert len(fake.hooks) == 1
    third_hook = fake.hooks[-1]
    col.abort()
    assert fake.hooks == []
    assert getattr(col, "_atexit_hook", None) is None
    assert not os.path.exists(third)
    ref = weakref.ref(col)
    del col
    gc.collect()
    assert ref() is None
    assert third_hook() is None
    assert fake.hooks == []


def test_dropped_collector_cleans_snapshot_without_finish():
    col = uc.UsageCollector("codex")
    snapshot = col._workdir()
    ref = weakref.ref(col)
    del col
    gc.collect()
    assert ref() is None
    assert not os.path.exists(snapshot)


def test_process_exit_cleans_unfinished_snapshot(tmp_path):
    env = os.environ.copy()
    env.update({"TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)})
    code = (
        "import os;"
        "from src.domains.runtime.engine.usage_collect import UsageCollector;"
        "c = UsageCollector('codex');"
        "p = c._workdir();"
        "assert os.path.basename(p).startswith(f'grape-usage-{os.getpid()}-');"
        "print(p)"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    snapshot = result.stdout.strip().splitlines()[-1]
    assert not os.path.exists(snapshot)
    assert list(tmp_path.glob("grape-usage-*")) == []


def test_sweep_dead_snapshots_keeps_live_own_referenced_and_legacy(tmp_path, monkeypatch):
    own = os.getpid()
    dead = tmp_path / "grape-usage-111-dead"
    live = tmp_path / "grape-usage-222-live"
    owned = tmp_path / f"grape-usage-{own}-own"
    referenced = tmp_path / "grape-usage-333-referenced"
    legacy = tmp_path / "grape-usage-legacy"
    plain = tmp_path / "grape-usage-444-plain"
    for path in (dead, live, owned, referenced, legacy):
        path.mkdir()
    plain.write_text("not a directory", encoding="utf-8")
    dead_pids = {111, 333, own, 444}
    monkeypatch.setattr(uc, "_snapshot_owner_dead", lambda pid: pid in dead_pids)
    monkeypatch.setattr(uc, "_proc_available", lambda: True)
    monkeypatch.setattr(uc, "_proc_references_snapshot",
                        lambda pid, path: pid == 333)
    removed = uc.sweep_dead_snapshots(str(tmp_path))
    assert removed == 1
    assert not dead.exists()
    assert live.is_dir()
    assert owned.is_dir()
    assert referenced.is_dir()
    assert legacy.is_dir()
    assert plain.is_file()


def test_sweep_rmtree_failure_not_counted_or_logged_as_swept(tmp_path, monkeypatch, caplog):
    snapshot = tmp_path / "grape-usage-111-failed"
    snapshot.mkdir()
    monkeypatch.setattr(uc, "_snapshot_owner_dead", lambda pid: True)
    monkeypatch.setattr(uc, "_proc_available", lambda: True)
    monkeypatch.setattr(uc, "_proc_references_snapshot", lambda pid, path: False)
    monkeypatch.setattr(uc.shutil, "rmtree", lambda *a, **k: None)
    with caplog.at_level(logging.INFO, logger=uc.log.name):
        removed = uc.sweep_dead_snapshots(str(tmp_path))
    assert removed == 0
    assert snapshot.is_dir()
    assert not any("swept dead snapshot" in r.message for r in caplog.records)


@pytest.mark.parametrize(("error", "expected"), [
    (ProcessLookupError(), True),
    (PermissionError(), False),
    (OSError(errno.ESRCH, "no such process"), True),
    (OSError(errno.EPERM, "not permitted"), False),
    (OSError(errno.EIO, "unknown"), False),
])
def test_snapshot_owner_liveness_is_fail_closed(error, expected, monkeypatch):
    monkeypatch.setattr(uc, "_POSIX", True)

    def _kill(pid, sig):
        raise error

    monkeypatch.setattr(uc.os, "kill", _kill)
    assert uc._snapshot_owner_dead(4242) is expected


def test_snapshot_owner_dead_never_calls_kill_off_posix(monkeypatch):
    monkeypatch.setattr(uc, "_POSIX", False)
    monkeypatch.setattr(uc.os, "kill", lambda *a: pytest.fail("os.kill must not run"))
    assert uc._snapshot_owner_dead(4242) is False


def test_proc_reference_check_matches_only_snapshot_paths_and_fails_closed(tmp_path, monkeypatch):
    snapshot = tmp_path / "grape-usage-111-dead"
    snapshot.mkdir()
    sibling = tmp_path / "grape-usage-111-dead2"
    sibling.mkdir()
    assert uc._path_is_snapshot_ref(str(snapshot), str(snapshot))
    assert uc._path_is_snapshot_ref(str(snapshot), str(snapshot / "state.db"))
    assert uc._path_is_snapshot_ref(str(snapshot), f"{snapshot} (deleted)")
    assert not uc._path_is_snapshot_ref(str(snapshot), str(sibling))
    assert not uc._path_is_snapshot_ref(str(snapshot), str(tmp_path))
    assert not uc._path_is_snapshot_ref(str(snapshot), "pipe:[123]")
    proc = tmp_path / "proc"
    (proc / "111" / "fd").mkdir(parents=True)
    monkeypatch.setattr(uc, "_PROC_ROOT", str(proc))

    def _deny(path):
        raise PermissionError(path)

    monkeypatch.setattr(uc.os, "readlink", _deny)
    assert uc._proc_references_snapshot(111, str(snapshot)) is True


def test_timeout_cancellation_aborts_snapshot(tmp_path, monkeypatch):
    created = _record_collectors(monkeypatch)
    client = _FakeClient()

    async def _hang(prompt, cwd, **kwargs):
        yield ("step_start", "start")
        await asyncio.sleep(10)

    _stub_execute(monkeypatch, _hang)
    task = _task(tmp_path)
    policy = {"total_budget": 0.5, "silent_window": 0.05,
              "progress_poll_interval": 0.01}

    async def _run():
        with pytest.raises(asyncio.TimeoutError):
            await agent_mod._await_exec_with_progress(
                agent_mod._execute_task(client, task, "opencode"),
                task_id="t-5433", task_timeout=0.05, policy=policy,
                progress_age_provider=lambda: None,
                effective_progress_age_provider=lambda: None)

    asyncio.run(_run())
    assert created and created[0].snapshot_dirs
    assert all(not os.path.exists(p) for p in created[0].snapshot_dirs)
    assert created[0]._tmpdir is None
    assert "__usage_col__" not in task


def test_early_exit_after_collector_start_aborts_snapshot(tmp_path, monkeypatch):
    created = _record_collectors(monkeypatch)
    client = _FakeClient()

    async def _unused(prompt, cwd, **kwargs):
        yield ("done", {"exit_code": 0, "text": "unused"})

    _stub_execute(monkeypatch, _unused,
                  gate_result={"_error": "skill mismatch", "_started": False})
    task = _task(tmp_path)
    result = asyncio.run(agent_mod._execute_task(client, task, "opencode"))
    assert result == {"_error": "skill mismatch", "_started": False}
    assert created and created[0].snapshot_dirs
    assert all(not os.path.exists(p) for p in created[0].snapshot_dirs)
    assert created[0]._tmpdir is None
    assert "__usage_col__" not in task


def test_credential_revoked_aborts_snapshot(tmp_path, monkeypatch):
    created = _record_collectors(monkeypatch)
    client = _FakeClient()

    async def _revoked(prompt, cwd, **kwargs):
        yield ("step_start", "start")
        raise CredentialRevokedError("revoked")

    _stub_execute(monkeypatch, _revoked)
    task = _task(tmp_path)
    with pytest.raises(CredentialRevokedError):
        asyncio.run(agent_mod._execute_task(client, task, "opencode"))
    assert created and created[0].snapshot_dirs
    assert all(not os.path.exists(p) for p in created[0].snapshot_dirs)
    assert created[0]._tmpdir is None
    assert "__usage_col__" not in task


def test_410_terminal_aborts_snapshot(monkeypatch):
    created = _record_collectors(monkeypatch)
    col = uc.UsageCollector("opencode")
    col.start()
    snapshot = col._tmpdir
    task = {"id": "t-5433-410", "__usage_col__": col}
    monkeypatch.setattr(agent_mod, "record_task_term_cause", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "_cleanup_task_workdir", lambda *a, **k: None)

    class _Res:
        def dispose(self):
            pass

    result = agent_mod._abort_task_terminal(task, "opencode", {}, _Res(), True, "test")
    assert result.get("_error")
    assert created == [col]
    assert snapshot and not os.path.exists(snapshot)
    assert col._tmpdir is None
    assert "__usage_col__" not in task


def test_cloud_timeout_branch_aborts_attached_snapshot(monkeypatch, tmp_path):
    created = _record_collectors(monkeypatch)
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_RETRY_BACKOFF", "0.01")
    for key in ("RUNTIME_TASK_TIMEOUT", "RUNTIME_TASK_TIMEOUT_RETRIES",
                "GRAPE_TASK_TIMEOUT_CONFIG", "RUNTIME_TIMEOUT_TIER",
                "RUNTIME_TASK_TOTAL_BUDGET", "RUNTIME_TOTAL_BUDGET",
                "RUNTIME_PROGRESS_POLL_INTERVAL", "AGENT_SILENT_WINDOW",
                "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)

    async def _cloud_execute(client, task, engine_name=""):
        col = uc.UsageCollector("opencode")
        task["__usage_col__"] = col
        col.start()
        await asyncio.sleep(10)
        return {"exit_code": 0, "text": "never"}

    task = _task(tmp_path, id="t-5433-cloud")
    task["env_extra"] = json.dumps({
        "RUNTIME_TASK_TIMEOUT": "0.05",
        "RUNTIME_TASK_TIMEOUT_RETRIES": "0",
        "RUNTIME_TASK_TOTAL_BUDGET": "0.2",
        "AGENT_SILENT_WINDOW": "0.02",
        "RUNTIME_PROGRESS_POLL_INTERVAL": "0.005",
    })
    client = _LoopClient([task])

    async def _run():
        runner = asyncio.create_task(
            agent_mod._run_loop(client, [4], poll_interval=0.001,
                                heartbeat_interval=999, max_concurrent=20,
                                _execute_fn=_cloud_execute))
        try:
            for _ in range(3000):
                if client.failed:
                    break
                await asyncio.sleep(0.01)
        finally:
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())
    assert created
    assert all(not os.path.exists(p) for p in created[0].snapshot_dirs)
    assert created[0]._tmpdir is None
    assert "__usage_col__" not in task
    assert client.failed and "timed out" in client.failed[0][1]
