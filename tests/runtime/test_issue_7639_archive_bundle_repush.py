"""Issue #7639：终态/推迟重置前归档 bundle、自愈重推、有界终态与 stderr 落库。"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.domains.runtime.engine import cleanup, repogit  # noqa: E402
from src.domains.runtime.engine import delivery_verify as dv  # noqa: E402
from src.domains.runtime.engine import service  # noqa: E402
from src.domains.runtime.engine import worktree_guard as wg  # noqa: E402

REPO = "gitcode:owner/repo7639"


def _git(cwd, *args, check=False):
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return subprocess.run(["git", "-C", str(cwd), *args], check=check,
                          capture_output=True, text=True, env=env)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-b", "main", check=True)
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(src, "add", "-A", check=True)
    _git(src, "commit", "-m", "init", check=True)
    return src


@pytest.fixture
def ws_repo(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    return REPO


def _wt(repo, num="7639", pr_number=""):
    wt = repogit.ensure_issue_worktree(repo, "coding", num, pr_number=pr_number)
    assert wt and os.path.isdir(wt)
    _git(wt, "config", "user.email", "test@example.com", check=True)
    _git(wt, "config", "user.name", "Test User", check=True)
    return wt


def _commit(wt, name, content, message="unpushed work"):
    with open(os.path.join(wt, name), "w", encoding="utf-8") as f:
        f.write(content)
    _git(wt, "add", name, check=True)
    _git(wt, "commit", "-m", message, check=True)
    return _git(wt, "rev-parse", "HEAD").stdout.strip()


def _verify_bundle(bundle_path, cwd=None):
    r = subprocess.run(["git", "bundle", "verify", bundle_path],
                       capture_output=True, text=True, cwd=cwd)
    assert r.returncode == 0, r.stderr


# ===== A：终态与重置推迟前归档 worktree.bundle =====


def test_terminal_cleanup_archives_worktree_bundle(ws_repo, git_src):
    wt = _wt(ws_repo, "7639")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7639")
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7639", task_id="t7639-terminal") is True
    assert not os.path.isdir(wt)
    rec = wg.load_reset_record(ws_repo, "7639", "coding")
    assert rec and rec.get("bundle_path"), rec
    bundle = rec["bundle_path"]
    assert os.path.basename(bundle) == wg.BUNDLE_NAME
    assert os.path.isfile(bundle)
    _verify_bundle(bundle, cwd=str(git_src))


def test_deferred_reset_archives_bundle_and_is_idempotent(ws_repo, monkeypatch, git_src):
    wt = _wt(ws_repo, "7640")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7640")
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: {"t-successor"})
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7640", task_id="t-predecessor") is False
    assert os.path.isdir(wt)
    rec_path = wg.deferred_reset_record_path(ws_repo, "7640", "coding")
    assert os.path.isfile(rec_path)
    with open(rec_path, encoding="utf-8") as f:
        deferred = json.load(f)
    assert deferred["reset_deferred"] is True
    bundle = deferred.get("bundle_path") or ""
    assert bundle and os.path.isfile(bundle), deferred
    _verify_bundle(bundle, cwd=str(git_src))
    snapshots = wg.issue_archive_dirs(ws_repo, "7640", "coding")
    assert len(snapshots) == 1
    # 同任务+工作区重复推迟：幂等复用既有归档，不重复产快照
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7640", task_id="t-predecessor") is False
    assert len(wg.issue_archive_dirs(ws_repo, "7640", "coding")) == 1


def test_deferred_reset_rearchives_after_new_commit(ws_repo, monkeypatch, git_src):
    wt = _wt(ws_repo, "7643")
    _commit(wt, "fix.txt", "v1\n", "fix: issue 7643 v1")
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: {"t-successor"})
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7643", task_id="t-predecessor") is False
    assert len(wg.issue_archive_dirs(ws_repo, "7643", "coding")) == 1
    new_head = _commit(wt, "fix.txt", "v2\n", "fix: issue 7643 v2")
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7643", task_id="t-predecessor") is False
    snapshots = wg.issue_archive_dirs(ws_repo, "7643", "coding")
    assert len(snapshots) == 2
    rec = wg.load_reset_record(ws_repo, "7643", "coding")
    assert rec and rec.get("head") == new_head, rec
    _verify_bundle(rec["bundle_path"], cwd=str(git_src))


def test_cleanup_refuses_when_archive_write_fails(ws_repo, monkeypatch):
    wt = _wt(ws_repo, "7644")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7644")
    monkeypatch.setattr(wg, "_atomic_json_write", lambda *a, **k: False)
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7644", task_id="t7644") is False
    assert os.path.isdir(wt)
    assert wg.issue_archive_dirs(ws_repo, "7644", "coding") == []


def test_normal_delivery_creates_no_archive(tmp_path, monkeypatch):
    origin, _base, _bundle, _head = _make_bare_and_bundle(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(origin))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    wt = _wt(REPO, "7642")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7642")
    _git(wt, "push", "--no-verify", "origin", "feat/issue-7642", check=True)
    assert repogit.remove_issue_worktree_if_pushed(
        REPO, "coding", "7642", task_id="t7642-normal") is True
    assert wg.issue_archive_dirs(REPO, "7642", "coding") == []


def test_deferred_reset_clean_pushed_creates_no_archive(tmp_path, monkeypatch):
    origin, _base, _bundle, _head = _make_bare_and_bundle(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(origin))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: {"t-successor"})
    wt = _wt(REPO, "7645")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7645")
    _git(wt, "push", "--no-verify", "origin", "feat/issue-7645", check=True)
    assert repogit.remove_issue_worktree_if_pushed(
        REPO, "coding", "7645", task_id="t7645-defer",
        base_branch="main") is False
    assert os.path.isdir(wt)
    assert wg.issue_archive_dirs(REPO, "7645", "coding") == []


def test_remote_unreachable_keeps_worktree_and_archives_bundle(ws_repo, monkeypatch, git_src):
    wt = _wt(ws_repo, "7641")
    _commit(wt, "fix.txt", "fix\n", "fix: issue 7641")
    monkeypatch.setattr(repogit, "_run_git_retry", lambda *a, **k: None)
    assert repogit.remove_issue_worktree_if_pushed(
        ws_repo, "coding", "7641", task_id="t7641-unreachable") is False
    assert os.path.isdir(wt)
    rec = wg.load_reset_record(ws_repo, "7641", "coding")
    assert rec and rec.get("bundle_path") and os.path.isfile(rec["bundle_path"]), rec
    _verify_bundle(rec["bundle_path"], cwd=str(git_src))


# ===== C：push/fetch stderr 落入 task_messages.output =====

TASK_C = "t_issue_7639_c"


@pytest.fixture()
def clean_task_c():
    from src.kernel.session_manager import db, db_lock
    def _clean():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM task_messages WHERE task_id=?", (TASK_C,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK_C,))
            db.commit()
        with service._GIT_DELIVERY_TOOL_TRACKERS_LOCK:
            service._GIT_DELIVERY_TOOL_TRACKERS.pop(TASK_C, None)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                  "agent_type, status, prompt) VALUES (?, 's1', 1, ?, 'coding', "
                  "'running', 'p')", (TASK_C, REPO))
        db.commit()
    yield
    _clean()


def test_push_fetch_stderr_lands_in_task_messages_output(clean_task_c):
    from src.kernel.session_manager import db, db_lock
    push_err = "error: failed to push some refs to 'https://example.com/o/r.git'"
    fetch_err = "fatal: unable to access 'https://example.com/o/r.git': Could not resolve host"
    service.report_messages(TASK_C, [
        {"type": "tool_use", "data": {
            "tool": "bash", "input": {"command": "git push origin feat/issue-7639"},
            "tool_call_id": "c-push"}},
        {"type": "tool_result", "data": {
            "text": push_err, "tool": "bash", "tool_call_id": "c-push"}},
        {"type": "tool_use", "data": {
            "tool": "bash",
            "input": json.dumps({"command": "git -C . fetch origin"}),
            "tool_call_id": "c-fetch"}},
        {"type": "tool_result", "data": fetch_err},
        {"type": "tool_use", "data": {
            "tool": "bash", "input": {"command": "ls -la"}, "tool_call_id": "c-ls"}},
        {"type": "tool_result", "data": {
            "text": "total 0", "tool": "bash", "tool_call_id": "c-ls",
            "stderr": "harmless warning"}},
    ])
    with db_lock:
        rows = db.cursor().execute(
            "SELECT seq, type, output FROM task_messages WHERE task_id=? ORDER BY seq",
            (TASK_C,)).fetchall()
    by_seq = {int(r[0]): (r[1], r[2] or "") for r in rows}
    assert push_err in by_seq[2][1], by_seq
    assert fetch_err in by_seq[4][1], by_seq
    assert by_seq[6][1] == "", "非 push/fetch 工具结果不得写 output"


def test_push_result_without_prior_tool_use_lands_in_output(clean_task_c):
    from src.kernel.session_manager import db, db_lock
    err = "! [rejected] feat/issue-7639 -> feat/issue-7639 (non-fast-forward)"
    service.report_messages(TASK_C, [{"type": "tool_result", "data": err}])
    with db_lock:
        row = db.cursor().execute(
            "SELECT output FROM task_messages WHERE task_id=? AND type='tool_result' "
            "ORDER BY seq DESC LIMIT 1", (TASK_C,)).fetchone()
    assert row and err in (row[0] or "")


def test_non_push_tool_with_git_marker_not_written_to_output(clean_task_c):
    from src.kernel.session_manager import db, db_lock
    content = "error: pathspec 'x' does not match any file(s) known to git"
    service.report_messages(TASK_C, [
        {"type": "tool_use", "data": {
            "tool": "bash", "input": {"command": "ls -la"}, "tool_call_id": "c-ls"}},
        {"type": "tool_result", "data": {
            "text": content, "tool": "bash", "tool_call_id": "c-ls"}},
    ])
    with db_lock:
        row = db.cursor().execute(
            "SELECT output FROM task_messages WHERE task_id=? AND type='tool_result' "
            "ORDER BY seq DESC LIMIT 1", (TASK_C,)).fetchone()
    assert row and (row[0] or "") == "", "已知非 push/fetch 工具命中标记不得写 output"


# ===== B：待复核凭 bundle 自愈重推 + 无 bundle 有界终态 =====


def _make_bare_and_bundle(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True,
                   capture_output=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-b", "main", check=True)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "-A", check=True)
    _git(work, "commit", "-m", "base", check=True)
    _git(work, "remote", "add", "origin", str(origin), check=True)
    _git(work, "push", "-u", "origin", "main", check=True)
    _git(work, "checkout", "-b", "feat/issue-7639", check=True)
    (work / "fix.txt").write_text("fix\n", encoding="utf-8")
    _git(work, "add", "-A", check=True)
    _git(work, "commit", "-m", "fix: issue 7639", check=True)
    head = _git(work, "rev-parse", "HEAD").stdout.strip()
    bundle = tmp_path / "worktree.bundle"
    _git(work, "bundle", "create", str(bundle), "HEAD", check=True)
    base = tmp_path / "base.git"
    subprocess.run(["git", "clone", "--bare", str(origin), str(base)],
                   check=True, capture_output=True)
    return origin, base, bundle, head


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_k):
        return self

    def fetchone(self):
        return self._row


class _FakeDb:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _FakeCursor(self._row)


def test_repush_endpoint_creates_branch_and_is_idempotent(tmp_path, monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    origin, base, bundle, head = _make_bare_and_bundle(tmp_path)
    monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(base))
    monkeypatch.setattr(repogit, "latest_archived_bundle", lambda *a, **k: str(bundle))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(origin))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:o/r", "7639")))
    monkeypatch.setattr("src.domains.runtime.routes.issues.check_repo_write_access",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_gitcode_token",
                        lambda **k: "tok")
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)
    # F14: mock branch_guard.fetch_pr_state to avoid real GitCode API 401
    from src.domains.runtime.engine import branch_guard as _bg
    monkeypatch.setattr(_bg, "fetch_pr_state", lambda *a, **k: {})

    body = issues_routes._WorkspaceRepushBody(agent="coding")
    user = {"username": "alice", "id": "u1", "auth_type": "jwt"}
    r1 = issues_routes.repush_workspace(1, body, user=user)
    assert r1["status"] == "ok" and r1["pushed"] is True and r1["already"] is False
    assert _git(origin, "rev-parse", "refs/heads/feat/issue-7639").stdout.strip() == head
    r2 = issues_routes.repush_workspace(1, body, user=user)
    assert r2["status"] == "ok" and r2["already"] is True and r2["pushed"] is False


def test_recheck_pending_repushes_once_then_resolves(monkeypatch):
    calls = {"repush": 0, "find": 0}
    pr = {"number": 9001, "issues": [{"number": 97639}]}

    def _find(repo_key, num):
        calls["find"] += 1
        return ([], "") if calls["find"] == 1 else ([pr], "")

    monkeypatch.setattr(dv, "find_delivery_prs", _find)
    monkeypatch.setattr(dv, "_recheck_bundle_path",
                        lambda *a, **k: "/tmp/worktree.bundle")
    seen = {}

    def _repush(*a, **k):
        calls["repush"] += 1
        seen.update(k)
        return {"ok": True, "branch": "feat/issue-97639", "head": "abc",
                "pushed": True, "already": False, "code": "ok", "reason": "pushed"}

    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit.repush_archived_bundle", _repush)

    out = dv.recheck_pending_delivery(
        {"repo_key": REPO, "issue": 97639, "agent_type": "coding"},
        origin_task="t_origin_97639")
    assert out["delivered"] is True and out["prs"] == [9001]
    assert calls["repush"] == 1
    assert seen.get("origin_task") == "t_origin_97639"
    assert out["repush_attempted"] is True

    # 已尝试过 repush：后续复核不再重复调用
    monkeypatch.setattr(dv, "find_delivery_prs", lambda rk, n: ([], ""))
    out2 = dv.recheck_pending_delivery(
        {"repo_key": REPO, "issue": 97639, "repush_attempted": True})
    assert out2["delivered"] is False and calls["repush"] == 1
    assert out2["repush_attempted"] is True


def test_recheck_repush_forbidden_reaches_bounded_terminal(monkeypatch):
    monkeypatch.setenv(dv.ENV_DELIVERY_RECHECK_MAX_ROUNDS, "2")
    monkeypatch.setattr(dv, "find_delivery_prs", lambda rk, n: ([], ""))
    monkeypatch.setattr(dv, "_recheck_bundle_path", lambda *a, **k: "/tmp/worktree.bundle")
    calls = {"n": 0}

    def _repush(*a, **k):
        calls["n"] += 1
        return {"ok": False, "code": "push_failed",
                "reason": "403 Forbidden: permission denied"}

    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit.repush_archived_bundle", _repush)
    e = {"repo_key": REPO, "issue": 97642, "agent_type": "coding"}
    out1 = dv.recheck_pending_delivery(e)
    assert out1["delivered"] is False and out1["repush_attempted"] is True
    assert out1["recheck_rounds"] == 1 and out1["terminal"] is False
    e.update({"repush_attempted": out1["repush_attempted"],
              "repush_result": out1["repush"],
              "recheck_rounds": out1["recheck_rounds"]})
    out2 = dv.recheck_pending_delivery(e)
    assert out2["recheck_rounds"] == 2 and out2["terminal"] is True
    assert out2["terminal_code"] == dv.DELIVERY_RECHECK_TERMINAL_CODE
    assert "403" in out2["reason"] and out2["next_step"]
    assert calls["n"] == 1


def _run_sweeper_to_terminal(monkeypatch, *, num, tid, bundle_path, repush=None):
    """把一条待复核记录跑到终态，返回 (最终记录, 事件列表)。"""
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock

    events = []
    monkeypatch.setenv(dv.ENV_DELIVERY_RECHECK_MAX_ROUNDS, "2")
    monkeypatch.setattr(dv, "find_delivery_prs", lambda rk, n: ([], ""))
    monkeypatch.setattr(dv, "_recheck_bundle_path", lambda *a, **k: bundle_path)
    if repush is not None:
        monkeypatch.setattr(
            "src.domains.runtime.engine.repogit.repush_archived_bundle", repush)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event",
                        lambda **kw: events.append(kw) or len(events))
    entry = dv.pending_recheck_entry(
        {"code": dv.DELIVERY_CODE_PR_QUERY_PENDING, "issue_number": num,
         "repo_key": REPO}, "coding-cli-1")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "issue_id, agent_type, event_type, status, prompt, cwd, skill, errors, "
            "completed_at) VALUES (?, 's1', 0, ?, ?, 'coding', 'a2a_event', "
            "'completed', 'p', '/tmp', 'coding-cli-1', ?, ?)",
            (tid, REPO, f"#{num}", json.dumps([entry]),
             datetime.now(timezone.utc).isoformat()))
        db.commit()
    try:
        # F14: first sweep updates rounds 0→1 (not terminal yet), returns 1 changed task
        assert dv.recheck_pending_deliveries_once(limit=50) == 1
        dv.recheck_pending_deliveries_once(limit=50)
        with db_lock:
            raw = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]
        final = [x for x in json.loads(raw) if isinstance(x, dict)
                 and x.get("issue") == num][0]
        return final, events
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            db.commit()


def test_sweeper_persists_rounds_and_terminal_event(monkeypatch):
    final, events = _run_sweeper_to_terminal(
        monkeypatch, num=97641, tid="t_issue_7639_terminal", bundle_path="")
    assert final["error_code"] == dv.DELIVERY_RECHECK_TERMINAL_CODE
    assert final["terminal"] is True
    assert final["recheck_rounds"] == 2
    assert final["next_step"] and "bundle" in final["next_step"]
    assert final["bundle_path"] == ""
    assert len(events) == 1
    ev = events[0]
    assert ev["event_type"] == "delivery_recheck_terminal"
    payload = ev["payload"]
    assert payload["terminal_code"] == dv.DELIVERY_RECHECK_TERMINAL_CODE
    assert payload["next_step"] == final["next_step"]
    assert payload["recheck_rounds"] == 2
    assert payload["bundle_path"] == ""


def test_sweeper_terminal_event_carries_bundle_path(monkeypatch):
    bundle = "/tmp/issue7639-archive/worktree.bundle"
    seen = {}

    def _repush(*a, **k):
        seen.update(k)
        return {"ok": False, "code": "push_failed", "reason": "403 Forbidden"}

    final, events = _run_sweeper_to_terminal(
        monkeypatch, num=97643, tid="t_issue_7639_terminal_bundle",
        bundle_path=bundle, repush=_repush)
    assert final["error_code"] == dv.DELIVERY_RECHECK_TERMINAL_CODE
    assert final["recheck_rounds"] == 2
    assert final["bundle_path"] == bundle
    assert len(events) == 1
    assert events[0]["payload"]["bundle_path"] == bundle
    assert seen.get("origin_task") == "t_issue_7639_terminal_bundle"
