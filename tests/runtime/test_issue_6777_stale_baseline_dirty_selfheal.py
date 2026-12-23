"""Issue #6777：归档回放导致 stale_baseline_dirty 死循环的自愈与 reset 归档清理。

覆盖 Spec 验收：
1. ahead==0 脏树（多为终态归档回放所致）自动幂等归档后 reset，不再抛 stale_baseline_dirty；
2. ahead>0 脏树仍 fail-closed，不重置用户未推送提交；
3. workspace/reset 清理该 Issue 该角色的历史归档快照（避免旧归档回放再次污染）。
"""
import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine.repogit import WorkspaceBaselineError
from src.domains.runtime.engine import worktree_guard as wg

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    _git(["config", "receive.denyCurrentBranch", "ignore"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num)
    assert wt, "ensure_issue_worktree(coding) 应成功预置 worktree"
    return wt


def _advance_base(git_src, text, path="base-only.txt"):
    (git_src / path).write_text(text, encoding="utf-8")
    _git(["add", "-A"], str(git_src))
    _git(["commit", "-m", f"base -> {text}"], str(git_src))
    return _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _counts(wt):
    out = _git(["rev-list", "--left-right", "--count", "HEAD...origin/main"], wt).stdout
    a, b = out.split()[:2]
    return int(a), int(b)


def test_dirty_ahead_zero_archives_then_resets(git_src):
    """ahead==0 的脏树（归档回放形态）自动存档 + reset，不再抛 stale_baseline_dirty。"""
    wt = _wt("6777a")
    _write(os.path.join(wt, "a.txt"), "local-edit")
    _write(os.path.join(wt, "replayed.txt"), "stale-artifact")
    _advance_base(git_src, "v2")

    st = repogit.ensure_workspace_baseline_materialized(
        REPO, wt, "main", issue_num="6777a", agent_type="coding")

    assert st["rematerialized"] is True
    assert st["contains_baseline"] is True
    assert st["behind"] == 0
    assert st["archive_dir"] and os.path.isdir(st["archive_dir"])
    # 归档保全了已回放产物：manifest 记录 dirty/untracked 与快照
    with open(os.path.join(st["archive_dir"], "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    assert manifest["dirty"]
    assert manifest["untracked"] == ["replayed.txt"]
    assert os.path.isfile(os.path.join(st["archive_dir"], "dirty.patch"))
    # 工作区回到基线：tracked 改动被 reset，归档过的未跟踪产物被移除
    with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "v1"
    assert not os.path.exists(os.path.join(wt, "replayed.txt"))
    assert _counts(wt) == (0, 0)


def test_dirty_ahead_commits_still_fail_closed(git_src):
    """有未推送提交（ahead>0）的脏树仍 fail-closed，不误重置用户提交。"""
    wt = _wt("6777b")
    _write(os.path.join(wt, "local.txt"), "local")
    _git(["add", "-A"], wt)
    _git(["commit", "-m", "local"], wt)
    _write(os.path.join(wt, "a.txt"), "uncommitted")
    _advance_base(git_src, "v2")

    with pytest.raises(WorkspaceBaselineError) as ei:
        repogit.ensure_workspace_baseline_materialized(
            REPO, wt, "main", issue_num="6777b", agent_type="coding")
    assert ei.value.reason == "stale_baseline_dirty"
    assert os.path.isfile(os.path.join(wt, "local.txt")), "本地提交不得丢失"


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_kw):
        return self

    def fetchone(self):
        return self._row


class _FakeDb:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _FakeCursor(self._row)


def test_workspace_reset_clears_issue_archives(tmp_path, monkeypatch):
    """reset 成功后清理该 Issue 该角色的归档，保留其它角色归档。"""
    from src.domains.runtime.routes import issues as issues_routes

    workdir = tmp_path / "issues" / "6777" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "6777")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", lambda *a, **kw: True)

    issue_root = os.path.join(wg.reset_archive_root(REPO), "6777")

    def _archive(stamp, agent):
        d = os.path.join(issue_root, stamp)
        os.makedirs(d)
        with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"agent": agent}, f)
        _write(os.path.join(d, "worktree.bundle"), "b")
        return d

    coding_archive = _archive("20261214T000000Z-aaaa", "coding")
    qa_archive = _archive("20261214T000001Z-bbbb", "qa")

    res = issues_routes.reset_workspace(
        21220, issues_routes._WorkspaceResetBody(agent="coding"),
        user={"username": "alice"})

    assert res["status"] == "ok"
    assert res["archive_cleared"] == 1
    assert not os.path.isdir(coding_archive)
    assert os.path.isdir(qa_archive), "其它角色的归档不得被连带删除"


def test_workspace_reset_preserves_non_snapshot_dirs(tmp_path, monkeypatch):
    """reset 清理只回收时间戳快照，运维手工创建/改名的同层目录保留（Issue #4374）。"""
    from src.domains.runtime.routes import issues as issues_routes

    workdir = tmp_path / "issues" / "6777" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "6777")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", lambda *a, **kw: True)

    issue_root = os.path.join(wg.reset_archive_root(REPO), "6777")
    stale = os.path.join(issue_root, "20261214T000000Z-aaaa")
    os.makedirs(stale)
    with open(os.path.join(stale, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"agent": "coding"}, f)
    # 运维手工目录：带 manifest 且 agent 匹配，但名字不是快照——不得被当作快照删除
    manual = os.path.join(issue_root, "manual-notes")
    os.makedirs(manual)
    with open(os.path.join(manual, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"agent": "coding"}, f)

    res = issues_routes.reset_workspace(
        21220, issues_routes._WorkspaceResetBody(agent="coding"),
        user={"username": "alice"})

    assert res["status"] == "ok"
    assert res["archive_cleared"] == 1
    assert not os.path.isdir(stale)
    assert os.path.isdir(manual), "非快照目录不得被 reset 回收"


def test_workspace_reset_keeps_record_of_preserved_archive(tmp_path, monkeypatch):
    """记录指向本次新保全的归档时保留，旧快照的记录才清除（重置告知不失效）。"""
    from src.domains.runtime.engine import worktree_guard as wg_mod
    from src.domains.runtime.routes import issues as issues_routes

    workdir = tmp_path / "issues" / "6777" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "6777")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)

    issue_root = os.path.join(wg.reset_archive_root(REPO), "6777")
    stale = os.path.join(issue_root, "20261214T000000Z-aaaa")
    os.makedirs(stale)
    with open(os.path.join(stale, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"agent": "coding"}, f)
    record_path = wg.reset_record_path(REPO, "6777", "coding")

    def _fake_cleanup(*_a, **_kw):
        # 模拟 cleanup 为本次现场写新快照 + 指向它的 reset record
        fresh = os.path.join(issue_root, "20261214T000002Z-ffff")
        os.makedirs(fresh)
        with open(os.path.join(fresh, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"agent": "coding"}, f)
        wg._atomic_json_write(record_path, {"agent": "coding", "archive_dir": fresh})
        return True

    monkeypatch.setattr(repogit, "cleanup_issue_worktree", _fake_cleanup)

    res = issues_routes.reset_workspace(
        21220, issues_routes._WorkspaceResetBody(agent="coding"),
        user={"username": "alice"})

    assert res["status"] == "ok"
    assert not os.path.isdir(stale)
    assert os.path.isfile(record_path), "指向被保留归档的记录不得清除"


def test_workspace_reset_keep_archive_true_preserves(tmp_path, monkeypatch):
    """keep_archive=true 时保留归档（供运维手工恢复未推送提交）。"""
    from src.domains.runtime.routes import issues as issues_routes

    workdir = tmp_path / "issues" / "6777" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "6777")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", lambda *a, **kw: True)

    archive = os.path.join(wg.reset_archive_root(REPO), "6777", "20261214T000000Z-cccc")
    os.makedirs(archive)
    with open(os.path.join(archive, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"agent": "coding"}, f)

    res = issues_routes.reset_workspace(
        21220, issues_routes._WorkspaceResetBody(agent="coding", keep_archive=True),
        user={"username": "alice"})

    assert res["archive_cleared"] == 0
    assert os.path.isdir(archive)