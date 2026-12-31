import asyncio
import glob
import json
import os
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import takeover as takeover_mod
from src.domains.runtime.engine import worktree_guard as wg


def _git(args, cwd, check=False):
    r = subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)
    if check:
        assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src), check=True)
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src), check=True)
    _git(["commit", "-m", "init"], str(src), check=True)
    return src


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    return str(tmp_path / "ws")


@pytest.fixture
def repo(git_src, ws, monkeypatch):
    rk = "gitcode:owner/repo"
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    return rk


def _wt(rk, num, agent="coding"):
    wt = repogit.ensure_issue_worktree(rk, agent, num)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def _task(issue="4619", task_id="t-wip-1"):
    return {
        "id": task_id,
        "repo_key": "gitcode:owner/repo",
        "issue_id": f"#{issue}",
        "agent_type": "coding",
    }


def test_snapshot_manual_recovery_and_cleanup(repo):
    wt = _wt(repo, "4619")
    base_sha = _git(["rev-parse", "main"], wt, check=True).stdout.strip()
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v1-modified\n")
    with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
        f.write("untracked work\n")

    res = wg.wip_snapshot_before_retry(
        wt, repo, "4619", "coding", "t-wip-1", base_branch="main")
    assert res["ok"] and res["created"], res
    assert res["commit"] and res["ref"] == "refs/grape/wip/t-wip-1"
    assert os.path.isfile(res["meta_path"])
    meta = wg.load_wip_snapshot(repo, "4619", "t-wip-1")
    assert meta["base"] == base_sha
    assert meta["base_branch"] == "main"
    assert meta["base_relation"] in ("equal", "ahead")

    _git(["reset", "--hard", "HEAD"], wt, check=True)
    os.remove(os.path.join(wt, "new.txt"))
    assert _git(["status", "--porcelain"], wt).stdout.strip() == ""

    _git(["stash", "apply", meta["wip_commit"]], wt, check=True)
    src_untracked = os.path.join(meta["untracked_dir"], "new.txt")
    with open(src_untracked, encoding="utf-8") as f:
        content = f.read()
    with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
        f.write(content)
    task = _task(issue="4619", task_id="t-wip-1")
    task["cwd"] = wt
    assert wg.clear_wip_snapshot_for_task(task) is True
    with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "v1-modified\n"
    with open(os.path.join(wt, "new.txt"), encoding="utf-8") as f:
        assert f.read() == "untracked work\n"
    assert "a.txt" in _git(["status", "--porcelain"], wt).stdout
    assert "new.txt" in _git(["status", "--porcelain"], wt).stdout
    assert not os.path.exists(res["meta_path"])
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_clean_worktree_makes_no_snapshot(repo):
    wt = _wt(repo, "4620")
    res = wg.wip_snapshot_before_retry(wt, repo, "4620", "coding", "t-wip-2")
    assert res["ok"] and not res["created"], res
    assert res["ref"] == ""
    assert not os.path.exists(wg.wip_snapshot_path(repo, "4620", "t-wip-2"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_worktree_identity_mismatch_is_ignored(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _git(["init", "-b", "main"], str(other), check=True)
    (other / "x.txt").write_text("x\n", encoding="utf-8")
    res = wg.wip_snapshot_before_retry(str(other), repo, "4619", "coding", "t-wip-3")
    assert res["ok"] is False and res["reason"] == "not_issue_worktree"

    wt = _wt(repo, "4622")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty\n")
    wrong_repo = wg.wip_snapshot_before_retry(
        wt, "gitcode:other/repo", "4622", "coding", "t-wip-3a")
    assert wrong_repo["ok"] is False and wrong_repo["reason"] == "not_issue_worktree"
    wrong_agent = wg.wip_snapshot_before_retry(
        wt, repo, "4622", "qa", "t-wip-3b")
    assert wrong_agent["ok"] is False and wrong_agent["reason"] == "not_issue_worktree"
    empty_agent = wg.wip_snapshot_before_retry(
        wt, repo, "4622", "", "t-wip-3c")
    assert empty_agent["ok"] is False and empty_agent["reason"] == "not_issue_worktree"


def test_stash_create_failure_is_fail_closed(repo, monkeypatch):
    wt = _wt(repo, "4623")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty\n")
    orig = repogit._run_git

    class _Fail:
        returncode = 1
        stdout = ""
        stderr = "stash create failed"

    def _fake(args, **kw):
        if list(args[-2:]) == ["stash", "create"]:
            return _Fail()
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    res = wg.wip_snapshot_before_retry(
        wt, repo, "4623", "coding", "t-wip-5", base_branch="main")
    assert res["ok"] is False and res["created"] is False
    assert res["reason"] == "stash_create_failed"
    assert not os.path.exists(wg.wip_snapshot_path(repo, "4623", "t-wip-5"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_update_ref_failure_cleans_snapshot_dir(repo, monkeypatch):
    wt = _wt(repo, "4624")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v2\n")
    orig = repogit._run_git

    class _Fail:
        returncode = 1
        stdout = ""
        stderr = "ref failed"

    def _fake(args, **kw):
        if "update-ref" in args:
            return _Fail()
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    res = wg.wip_snapshot_before_retry(wt, repo, "4624", "coding", "t-wip-ref")
    assert res["ok"] is False and res["reason"] == "update_ref_failed"
    assert not os.path.exists(wg.wip_snapshot_dir(repo, "4624", "t-wip-ref"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_meta_write_failure_cleans_ref_and_dir(repo, monkeypatch):
    wt = _wt(repo, "4625")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v3\n")
    monkeypatch.setattr(wg, "_atomic_json_write", lambda path, data: False)
    res = wg.wip_snapshot_before_retry(wt, repo, "4625", "coding", "t-wip-meta")
    assert res["ok"] is False and res["reason"] == "meta_write_failed"
    assert not os.path.exists(wg.wip_snapshot_dir(repo, "4625", "t-wip-meta"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_repeated_snapshot_replaces_previous_and_clears_stale_untracked(repo):
    wt = _wt(repo, "4641")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("first\n")
    with open(os.path.join(wt, "old.txt"), "w", encoding="utf-8") as f:
        f.write("old\n")
    first = wg.wip_snapshot_before_retry(
        wt, repo, "4641", "coding", "t-wip-repeat", base_branch="main")
    assert first["created"] and first["ref"], first

    _git(["reset", "--hard", "HEAD"], wt, check=True)
    os.remove(os.path.join(wt, "old.txt"))
    with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
        f.write("new\n")
    second = wg.wip_snapshot_before_retry(
        wt, repo, "4641", "coding", "t-wip-repeat", base_branch="main")
    assert second["created"], second
    meta = wg.load_wip_snapshot(repo, "4641", "t-wip-repeat")
    assert meta["wip_commit"] == "" and meta["ref"] == ""
    assert not os.path.exists(os.path.join(meta["untracked_dir"], "old.txt"))
    assert os.path.isfile(os.path.join(meta["untracked_dir"], "new.txt"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_repeated_snapshot_failure_preserves_previous_snapshot(repo, monkeypatch):
    wt = _wt(repo, "4640")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("first\n")
    with open(os.path.join(wt, "old.txt"), "w", encoding="utf-8") as f:
        f.write("old\n")
    first = wg.wip_snapshot_before_retry(
        wt, repo, "4640", "coding", "t-wip-keep", base_branch="main")
    assert first["created"] and first["ref"], first
    old_ref_sha = _git(["rev-parse", first["ref"]], wt, check=True).stdout.strip()

    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("second\n")
    with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
        f.write("new\n")
    monkeypatch.setattr(wg, "_atomic_json_write", lambda path, data: False)
    second = wg.wip_snapshot_before_retry(
        wt, repo, "4640", "coding", "t-wip-keep", base_branch="main")
    assert second["ok"] is False and second["reason"] == "meta_write_failed"
    meta = wg.load_wip_snapshot(repo, "4640", "t-wip-keep")
    assert meta["wip_commit"] == first["commit"]
    assert _git(["rev-parse", first["ref"]], wt,
                check=True).stdout.strip() == old_ref_sha
    assert os.path.isfile(os.path.join(meta["untracked_dir"], "old.txt"))
    assert not os.path.exists(os.path.join(meta["untracked_dir"], "new.txt"))


def test_rollback_update_ref_failure_warns_and_keeps_backup(repo, monkeypatch):
    wt = _wt(repo, "4643")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("first\n")
    with open(os.path.join(wt, "old.txt"), "w", encoding="utf-8") as f:
        f.write("old\n")
    first = wg.wip_snapshot_before_retry(
        wt, repo, "4643", "coding", "t-wip-refbackup", base_branch="main")
    assert first["created"] and first["ref"], first
    old_ref_sha = _git(["rev-parse", first["ref"]], wt, check=True).stdout.strip()

    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("second\n")
    with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
        f.write("new\n")
    monkeypatch.setattr(wg, "_atomic_json_write", lambda path, data: False)
    orig = repogit._run_git

    class _Fail:
        returncode = 1
        stdout = ""
        stderr = "cannot lock ref"

    def _fake(args, **kw):
        if "update-ref" in args and args[-1] == old_ref_sha:
            return _Fail()
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    warnings = []
    monkeypatch.setattr(wg.log, "warning",
                        lambda msg, *a, **k: warnings.append(str(msg)))
    second = wg.wip_snapshot_before_retry(
        wt, repo, "4643", "coding", "t-wip-refbackup", base_branch="main")
    assert second["ok"] is False and second["reason"] == "meta_write_failed"
    assert any("rollback ref failed" in w for w in warnings), warnings
    snap_dir = wg.wip_snapshot_dir(repo, "4643", "t-wip-refbackup")
    backups = glob.glob(os.path.join(
        os.path.dirname(snap_dir),
        "." + os.path.basename(snap_dir) + ".backup-*"))
    assert backups, "rollback update-ref 失败必须保留 backup 供人工恢复"
    meta = wg.load_wip_snapshot(repo, "4643", "t-wip-refbackup")
    assert os.path.isfile(os.path.join(meta["untracked_dir"], "old.txt"))
    assert not os.path.exists(os.path.join(meta["untracked_dir"], "new.txt"))


def test_clear_for_task_removes_orphan_ref_without_meta(repo):
    wt = _wt(repo, "4642")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("orphan work\n")
    res = wg.wip_snapshot_before_retry(
        wt, repo, "4642", "coding", "t-wip-orphan", base_branch="main")
    assert res["created"] and res["ref"], res
    os.remove(res["meta_path"])
    task = _task(issue="4642", task_id="t-wip-orphan")
    task["cwd"] = wt
    assert wg.clear_wip_snapshot_for_task(task) is True
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""
    assert not os.path.exists(res["snapshot_dir"])


def test_inject_wip_context_write_failure_does_not_inject(repo, monkeypatch):
    wt = _wt(repo, "4626")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty\n")
    res = wg.wip_snapshot_before_retry(wt, repo, "4626", "coding", "t-wip-7")
    assert res["created"]
    monkeypatch.setattr(wg, "_atomic_json_write", lambda path, data: False)
    task = _task(issue="4626", task_id="t-wip-7")
    env = {}
    prompt, injected = wg.inject_wip_context(task, env, "BASE", wt_dir=wt)
    assert injected is False and prompt == "BASE" and env == {}


def test_inject_wip_context_once(repo):
    wt = _wt(repo, "4621")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty\n")
    res = wg.wip_snapshot_before_retry(wt, repo, "4621", "coding", "t-wip-4")
    assert res["created"]

    task = _task(issue="4621", task_id="t-wip-4")
    env = {}
    prompt, injected = wg.inject_wip_context(task, env, "BASE", wt_dir=wt)
    assert injected is True
    assert "WIP commit" in prompt and env["GRAPE_WIP_SNAPSHOT_REF"] == res["ref"]
    assert json.loads(env["GRAPE_WIP_SNAPSHOT_INFO"])["task_id"] == "t-wip-4"

    env2 = {}
    prompt2, injected2 = wg.inject_wip_context(task, env2, "BASE", wt_dir=wt)
    assert injected2 is False and prompt2 == "BASE" and env2 == {}


def test_takeover_helper_preserves_uncommitted_work(repo):
    wt = _wt(repo, "4627")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("takeover work\n")
    task = {
        "id": "t-wip-takeover",
        "cwd": wt,
        "repo_key": repo,
        "issue_id": "#4627",
        "agent_type": "coding",
        "env_extra": json.dumps({"GRAPE_WORK_BRANCH": "main"}),
    }
    res = takeover_mod._wip_snapshot_for_task(task)
    assert res["created"] is True, res
    meta = wg.load_wip_snapshot(repo, "4627", "t-wip-takeover")
    assert meta and meta["base"]


def test_requeue_terminate_wires_wip_snapshot(repo, monkeypatch):
    wt = _wt(repo, "4628")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("requeue work\n")
    from src.kernel.session_manager import db as _proc_db, db_lock as _proc_lock
    monkeypatch.setattr(takeover_mod, "db", _proc_db)
    monkeypatch.setattr(takeover_mod, "db_lock", _proc_lock)
    tid = "t_i4619_requeue_wip"
    seq = 4619001
    now = "2026-12-22T00:00:00+00:00"

    def _wipe():
        with _proc_lock:
            c = _proc_db.cursor()
            for sql, args in (
                ("DELETE FROM takeover_sessions WHERE task_id=?", (tid,)),
                ("DELETE FROM agent_tasks WHERE id=?", (tid,)),
                ("DELETE FROM events WHERE seq=?", (seq,)),
                ("DELETE FROM task_messages WHERE task_id=?", (tid,)),
                ("DELETE FROM session_api_tokens WHERE session_key=?", (tid,)),
            ):
                try:
                    c.execute(sql, args)
                except Exception:
                    pass
            _proc_db.commit()

    _wipe()
    try:
        from src.domains.runtime.engine.env_extra_security import encrypt_env_extra
        sealed = encrypt_env_extra({"GRAPE_WORK_BRANCH": "main"})
        with _proc_lock:
            c = _proc_db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, status, prompt, cwd, skill_files, env_extra, skill, "
                "issue_id, event_seq, started_at, errors, attempts, created_at) "
                "VALUES (?,?,?,?,?,?, 'x', ?, '{}', ?, 'coding-cli-1', ?, ?, ?, NULL, 1, ?)",
                (tid, "sess-" + tid, 4, repo, "coding", "running", wt,
                 sealed, "#4628", seq, now, now))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, "
                "status, summary, result) VALUES (?,?,?,?,?,?,'A2A: → coding','')",
                (seq, repo, "a2a_event", "#4628", "coding", "running"))
            _proc_db.commit()
        out = takeover_mod.terminate_for_requeue(
            tid, reason="test", actor="test", revoke_worker=False)
        assert out["wip_snapshot"]["created"] is True, out
        meta = wg.load_wip_snapshot(repo, "4628", tid)
        base_sha = _git(["rev-parse", "main"], wt, check=True).stdout.strip()
        assert meta and meta["base"] == base_sha
        assert meta["base_branch"] == "main"
        assert meta["base_relation"] in ("equal", "ahead")
    finally:
        _wipe()


def test_cleanup_reclaims_old_wip_dirs_and_refs_but_keeps_active(repo, ws, monkeypatch):
    wt = _wt(repo, "4699")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("cleanup work\n")
    tasks = ["t1", "t2", "t3", "t4"]
    for task_id in tasks:
        res = wg.wip_snapshot_before_retry(
            wt, repo, "4699", "coding", task_id, base_branch="main")
        assert res["created"], res
    for task_id in tasks[:3]:
        meta_path = wg.wip_snapshot_path(repo, "4699", task_id)
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        meta["notified_at"] = "2026-12-22T00:00:00+00:00"
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f)
    base_ts = time.time() - 100
    for offset, task_id in ((0, "t4"), (10, "t1"), (20, "t2"), (30, "t3")):
        snap_dir = wg.wip_snapshot_dir(repo, "4699", task_id)
        os.utime(snap_dir, (base_ts + offset, base_ts + offset))
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "2")
    from src.domains.runtime.engine import cleanup
    cleaned, failed = cleanup._prune_bundle_retention(ws)
    assert failed == 0 and cleaned >= 1
    assert not os.path.isdir(wg.wip_snapshot_dir(repo, "4699", "t1"))
    refs = _git(["for-each-ref", "--format=%(refname)",
                 "refs/grape/wip"], wt, check=True).stdout.split()
    assert "refs/grape/wip/t1" not in refs
    for kept in ("t2", "t3", "t4"):
        assert os.path.isdir(wg.wip_snapshot_dir(repo, "4699", kept))
        assert f"refs/grape/wip/{kept}" in refs


class FakeClient:
    def __init__(self, task_dicts):
        self.queue = list(task_dicts)
        self.completed = []
        self.failed = []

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

    async def task_start(self, task_id):
        return {"status": "running"}

    async def complete(self, task_id, text, exit_code=0, **kw):
        self.completed.append((task_id, text, exit_code))
        return {"status": "ok"}

    async def fail(self, task_id, reason, **kw):
        self.failed.append((task_id, reason))
        return {"status": "ok"}

    async def requeue(self, task_id):
        pass

    async def get_task_state(self, task_id):
        return ""


def _drive(client):
    async def _run():
        await agent_mod._run_loop(client, [4], poll_interval=0.001,
                                  heartbeat_interval=999, max_concurrent=20)

    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=1.5))
    except asyncio.TimeoutError:
        pass


@pytest.fixture(autouse=True)
def _fast_timeout(monkeypatch):
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_RETRY_BACKOFF", "0.01")
    for _env_key in (
        "RUNTIME_TASK_TIMEOUT", "RUNTIME_TASK_TIMEOUT_RETRIES",
        "GRAPE_TASK_TIMEOUT_CONFIG", "RUNTIME_TIMEOUT_TIER",
        "RUNTIME_TASK_TOTAL_BUDGET", "RUNTIME_TOTAL_BUDGET",
        "RUNTIME_PROGRESS_POLL_INTERVAL", "AGENT_SILENT_WINDOW",
        "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW",
    ):
        monkeypatch.delenv(_env_key, raising=False)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)


def _timeout_task(wt, repo, retries="1"):
    return {
        "id": "t-e2e-wip-1",
        "agent_type": "coding",
        "repo_key": repo,
        "issue_id": "#4619",
        "prompt": "p",
        "cwd": wt,
        "env_extra": json.dumps({
            "RUNTIME_TASK_TIMEOUT": "0.05",
            "RUNTIME_TASK_TIMEOUT_RETRIES": retries,
            "RUNTIME_TASK_TOTAL_BUDGET": "2",
            "GRAPE_WORK_BRANCH": "main",
        }),
    }


def test_no_retry_timeout_does_not_snapshot(repo, monkeypatch):
    wt = _wt(repo, "4629")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("final timeout work\n")

    async def _fake_execute(client, task, engine_name=""):
        await asyncio.sleep(2)

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    client = FakeClient([_timeout_task(wt, repo, retries="0")])
    _drive(client)
    assert client.failed
    assert wg.load_wip_snapshot(repo, "4629", "t-e2e-wip-1") is None
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_diverged_base_is_preserved_and_recorded(repo):
    wt = _wt(repo, "4631")
    base_sha = _git(["rev-parse", "main"], wt, check=True).stdout.strip()
    with open(os.path.join(wt, "head.txt"), "w", encoding="utf-8") as f:
        f.write("head commit\n")
    _git(["add", "head.txt"], wt, check=True)
    _git(["commit", "-m", "head advance"], wt, check=True)
    tree = _git(["rev-parse", f"{base_sha}^{{tree}}"], wt, check=True).stdout.strip()
    other = _git(["commit-tree", tree, "-p", base_sha, "-m", "base advance"],
                 wt, check=True).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", other], wt, check=True)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty on diverged base\n")

    res = wg.wip_snapshot_before_retry(
        wt, repo, "4631", "coding", "t-wip-diverged", base_branch="main")
    assert res["created"] is True, res
    meta = wg.load_wip_snapshot(repo, "4631", "t-wip-diverged")
    assert meta["base_relation"] == "diverged"
    assert meta["wip_commit"]


def test_base_resolved_from_workspace_marker_without_upstream(repo):
    wt = _wt(repo, "4632")
    base_sha = _git(["rev-parse", "main"], wt, check=True).stdout.strip()
    _git(["branch", "--unset-upstream"], wt)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty detached\n")
    res = wg.wip_snapshot_before_retry(
        wt, repo, "4632", "coding", "t-wip-marker")
    assert res["created"] is True, res
    meta = wg.load_wip_snapshot(repo, "4632", "t-wip-marker")
    assert meta["base"] == base_sha
    assert meta["base_branch"] == "main"


def test_base_relation_git_failure_is_unknown_not_diverged(repo, monkeypatch):
    wt = _wt(repo, "4633")
    orig = repogit._run_git

    def _fake(args, **kw):
        if "merge-base" in args:
            return None
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    assert wg._wip_base_relation(wt, "a" * 40, "b" * 40, "") == "unknown"


def test_clear_failure_returns_false_and_keeps_dir(repo, monkeypatch):
    wt = _wt(repo, "4634")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("clear fail\n")
    res = wg.wip_snapshot_before_retry(
        wt, repo, "4634", "coding", "t-wip-clear")
    assert res["created"] is True

    monkeypatch.setattr(wg.shutil, "rmtree",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))
    assert wg.clear_wip_snapshot(wt, repo, "4634", "t-wip-clear") is False
    assert os.path.isdir(wg.wip_snapshot_dir(repo, "4634", "t-wip-clear"))
    monkeypatch.undo()
    assert wg.clear_wip_snapshot(wt, repo, "4634", "t-wip-clear") is True
    assert not os.path.exists(wg.wip_snapshot_dir(repo, "4634", "t-wip-clear"))
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


def test_start_takeover_wires_wip_snapshot(repo, monkeypatch):
    wt = _wt(repo, "4635")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("takeover real work\n")
    from src.kernel.session_manager import db as _proc_db, db_lock as _proc_lock
    from src.domains.runtime.engine import service as rt
    from src.domains.runtime.engine.env_extra_security import encrypt_env_extra
    monkeypatch.setattr(takeover_mod, "db", _proc_db)
    monkeypatch.setattr(takeover_mod, "db_lock", _proc_lock)
    monkeypatch.setattr(rt, "cancel_task", lambda tid: None)
    monkeypatch.setattr(rt, "mark_task_takeover", lambda tid: {"status": "taking_over"})
    monkeypatch.setattr(takeover_mod, "build_bundle",
                        lambda **kw: ({}, [], {}))
    tid = "t_i4619_takeover_wip"
    seq = 4619002
    now = "2026-12-22T00:00:00+00:00"

    def _wipe():
        with _proc_lock:
            c = _proc_db.cursor()
            for sql, args in (
                ("DELETE FROM takeover_sessions WHERE task_id=?", (tid,)),
                ("DELETE FROM agent_tasks WHERE id=?", (tid,)),
                ("DELETE FROM events WHERE seq=?", (seq,)),
                ("DELETE FROM session_api_tokens WHERE session_key LIKE ?",
                 (f"takeover:{tid}%",)),
            ):
                try:
                    c.execute(sql, args)
                except Exception:
                    pass
            _proc_db.commit()

    _wipe()
    try:
        with _proc_lock:
            c = _proc_db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, status, prompt, cwd, skill_files, env_extra, skill, "
                "issue_id, event_seq, started_at, errors, attempts, created_at, "
                "user_id, account) VALUES (?,?,?,?,?,?, 'x', ?, '{}', ?, "
                "'coding-cli-1', ?, ?, ?, NULL, 1, ?, 1, 'tester')",
                (tid, "sess-" + tid, 4, repo, "coding", "running", wt,
                 encrypt_env_extra({"GRAPE_WORK_BRANCH": "main"}),
                 "#4635", seq, now, now))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, "
                "status, summary, result) VALUES (?,?,?,?,?,?,'A2A: → coding','')",
                (seq, repo, "a2a_event", "#4635", "coding", "running"))
            _proc_db.commit()
        out = takeover_mod._start_takeover(
            repo_key=repo, issue_number="4635",
            user={"id": 1, "username": "tester"},
            agent_type="coding", host="test-host")
        assert out["reused"] is False
        assert out["wip_snapshot"]["created"] is True, out
        meta = wg.load_wip_snapshot(repo, "4635", tid)
        assert meta and meta["base"]
        assert meta["base_branch"] == "main"
    finally:
        _wipe()


def _stub_worker_execution(monkeypatch, captured):
    from src.domains.runtime.engine import agent as _a
    from src.domains.runtime.engine import dependency_check as _dc
    from src.domains.runtime.engine import session_tmpdir as _st
    from src.domains.runtime.engine import usage_collect as _uc

    class _UC:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    class _Client:
        def __init__(self):
            self.queue = []
            self.completed = []
            self.failed = []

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

        async def task_start(self, tid, *a, **k):
            return {"status": "running"}

        async def report_messages(self, *a, **k):
            return {"status": "ok"}

        async def complete(self, task_id, text, exit_code=0, **kw):
            self.completed.append((task_id, text, exit_code))
            return {"status": "ok"}

        async def fail(self, task_id, reason, **kw):
            self.failed.append((task_id, reason))
            return {"status": "ok"}

        async def get_task_env(self, tid):
            return {}

    async def _fake_stream(prompt, cwd, **kwargs):
        captured["prompt"] = prompt
        captured["env"] = dict(kwargs.get("env_extra") or {})
        yield ("done", {"exit_code": 0, "text": "done", "errors": []})

    monkeypatch.setattr(_a, "_backfill_task_event_type", lambda task: False)
    monkeypatch.setattr(_a, "_get_task_token", lambda task: "tok")
    monkeypatch.setattr(_a, "_materialize_worker_skill",
                        lambda task, env, prompt, skill_dir: prompt)
    monkeypatch.setattr(_a, "_normalize_prompt_skill_path",
                        lambda task, env, prompt, skill_dir: prompt)
    async def _noop_gate(*a, **k):
        return None
    monkeypatch.setattr(_a, "_skill_consistency_gate", _noop_gate)
    monkeypatch.setattr(_a, "_stream_runtime_async", _fake_stream)
    monkeypatch.setattr(_a, "_report_llm_usage", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(_a, "_cleanup_task_workdir", lambda *a, **k: None)
    monkeypatch.setattr(_dc, "validate_task_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(_dc, "validate_workspace_execution_env", lambda *a, **k: None)
    monkeypatch.setattr(_st, "ensure_session_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr(_st, "verify_session_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr(_uc, "UsageCollector", _UC)
    monkeypatch.setattr(repogit, "ensure_agents_md_present",
                        lambda *a, **k: {"restored": False})
    return _Client()


@pytest.fixture
def retained_worker(tmp_path, monkeypatch):
    from src.domains.runtime.engine import engine_session

    wt = tmp_path / "coding"
    wt.mkdir()
    stream = agent_mod._stream_runtime_async
    client = _stub_worker_execution(monkeypatch, {})
    monkeypatch.setattr(agent_mod, "_stream_runtime_async", stream)
    monkeypatch.setattr(repogit, "ensure_issue_worktree", lambda *a, **kw: str(wt))
    monkeypatch.setattr(engine_session, "start_session_for_task",
                        lambda tid, **kw: {"ok": True, "session_id": "session-" + tid})

    async def execute(tid):
        task = dict(_task("8700", tid), cwd=str(wt), prompt="self-check",
                    env_extra={"GRAPE_WORK_BRANCH": "main"}, event_type="issue_opened")
        return await agent_mod._execute_task(client, task, "opencode")

    return wt, execute


@pytest.mark.parametrize("first_exit", [0, 1])
def test_worker_redispatch_releases_retained_worktree(retained_worker, monkeypatch, first_exit):
    from src.domains.runtime.engine import executor

    wt, execute = retained_worker
    keep = wt / "draft.txt"
    keep.write_text("pending", encoding="utf-8")
    holders = []

    def stream(*args, **kwargs):
        holders.append(repogit._read_workspace_lease(str(wt))["task_id"])
        code = first_exit if len(holders) == 1 else 0
        yield "done", {"exit_code": code, "text": "ready", "errors": []}

    monkeypatch.setattr(executor, "stream_runtime", stream)
    for tid, code in (("t-first", first_exit), ("t-retry", 0)):
        result = asyncio.run(execute(tid))
        assert result and result.get("exit_code") == code, result
    assert holders == ["t-first", "t-retry"]
    assert not repogit.workspace_lease_live(str(wt))
    assert keep.read_text(encoding="utf-8") == "pending"


def test_cancelled_worker_keeps_lease_until_writer_exits(retained_worker, monkeypatch):
    from src.domains.runtime.engine import executor

    wt, execute = retained_worker
    entered = threading.Event()
    finish = threading.Event()
    released = threading.Event()
    original = repogit.release_workspace_lease

    def release(*args, **kwargs):
        result = original(*args, **kwargs)
        released.set()
        return result

    def stream(*args, **kwargs):
        entered.set()
        finish.wait(15)
        for _ in range(300):
            yield "text", "output"

    monkeypatch.setattr(executor, "stream_runtime", stream)
    monkeypatch.setattr(repogit, "release_workspace_lease", release)

    async def cancel():
        task = asyncio.create_task(execute("t-busy"))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not released.is_set()
            assert not repogit.begin_workspace_lease(str(wt), "other", session_id="next")
        finally:
            finish.set()
        assert await asyncio.to_thread(released.wait, 5)
        assert not repogit.workspace_lease_live(str(wt))

    asyncio.run(cancel())


def test_execute_task_impl_injects_wip_notice_and_clears_on_success(repo, monkeypatch):
    wt = _wt(repo, "4636")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("previous attempt work\n")
    task = {
        "id": "t-wip-real-exec",
        "agent_type": "coding",
        "repo_key": repo,
        "issue_id": "#4636",
        "prompt": "p",
        "cwd": wt,
        "env_extra": {"GRAPE_WORK_BRANCH": "main"},
        "event_type": "a2a_event",
    }
    res = wg.wip_snapshot_for_task(task)
    assert res["created"] is True, res
    monkeypatch.setattr(repogit, "ensure_issue_worktree",
                        lambda *a, **k: wt)
    captured = {}
    client = _stub_worker_execution(monkeypatch, captured)
    result = asyncio.run(agent_mod._execute_task_impl(client, task, "opencode"))
    assert result and not result.get("_error"), result
    assert "WIP commit" in captured["prompt"]
    assert captured["env"].get("GRAPE_WIP_SNAPSHOT_INFO")
    assert wg.load_wip_snapshot(repo, "4636", "t-wip-real-exec") is None
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""


@pytest.mark.parametrize("done_payload", [
    None,
    {"_error": "stream failed", "exit_code": 1, "errors": ["stream failed"]},
])
def test_execute_task_impl_keeps_wip_snapshot_on_failure(repo, monkeypatch,
                                                         done_payload):
    wt = _wt(repo, "4638")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("failed attempt work\n")
    task = {
        "id": "t-wip-failed-exec",
        "agent_type": "coding",
        "repo_key": repo,
        "issue_id": "#4638",
        "prompt": "p",
        "cwd": wt,
        "env_extra": {"GRAPE_WORK_BRANCH": "main"},
        "event_type": "a2a_event",
    }
    res = wg.wip_snapshot_for_task(task)
    assert res["created"] is True, res
    monkeypatch.setattr(repogit, "ensure_issue_worktree",
                        lambda *a, **k: wt)
    captured = {}
    client = _stub_worker_execution(monkeypatch, captured)

    async def _fake_stream(prompt, cwd, **kwargs):
        if done_payload is not None:
            yield ("done", dict(done_payload))
        elif False:
            yield ("done", {})

    monkeypatch.setattr(agent_mod, "_stream_runtime_async", _fake_stream)
    asyncio.run(agent_mod._execute_task_impl(client, task, "opencode"))
    meta = wg.load_wip_snapshot(repo, "4638", "t-wip-failed-exec")
    assert meta and meta["wip_commit"] == res["commit"]
    assert os.path.isdir(res["snapshot_dir"])


def test_timeout_retry_through_execute_task_impl_wires_snapshot_and_injection(repo, monkeypatch):
    wt = _wt(repo, "4637")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("timeout through real impl\n")
    calls = []
    captured = {}
    client = _stub_worker_execution(monkeypatch, captured)

    async def _fake_stream(prompt, cwd, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(2)
        captured["prompt"] = prompt
        captured["env"] = dict(kwargs.get("env_extra") or {})
        yield ("done", {"exit_code": 0, "text": "done after retry", "errors": []})

    monkeypatch.setattr(agent_mod, "_stream_runtime_async", _fake_stream)
    monkeypatch.setattr(repogit, "ensure_issue_worktree", lambda *a, **k: wt)
    task = _timeout_task(wt, repo, retries="1")
    task["id"] = "t-e2e-real-wip"
    task["issue_id"] = "#4637"
    task["prompt"] = "p"
    task["env_extra"] = json.dumps({
        "RUNTIME_TASK_TIMEOUT": "0.05",
        "RUNTIME_TASK_TIMEOUT_RETRIES": "1",
        "RUNTIME_TASK_TOTAL_BUDGET": "2",
        "GRAPE_WORK_BRANCH": "main",
    })
    client.queue = [task]
    _drive(client)
    assert len(calls) == 2, calls
    assert "WIP commit" in captured["prompt"]
    assert captured["env"].get("GRAPE_WIP_SNAPSHOT_INFO")
    assert wg.load_wip_snapshot(repo, "4637", "t-e2e-real-wip") is None
    assert _git(["for-each-ref", "refs/grape/wip"], wt).stdout.strip() == ""
