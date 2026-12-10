"""归档基线守卫：基线被重建后，旧归档不得把握不住的工作区拉回旧线。

归档 manifest 记录归档时刻的 base_tip。若该 tip 已不在当前基线线上（基线被整批
重建），无条件 `reset --hard FETCH_HEAD` 会得到一个既 ahead 又 behind 的分叉，
闸门（WORKSPACE_BASELINE_MISMATCH）此后每次派发都拒。
"""
import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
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
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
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


def _mirror(rk):
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(rk), "codebase")


def _own_commit(wt, name="own.txt", content="work\n"):
    with open(os.path.join(wt, name), "w", encoding="utf-8") as f:
        f.write(content)
    _git(["add", "-A"], wt, check=True)
    _git(["commit", "-m", "fix: own change"], wt, check=True)
    return _git(["rev-parse", "HEAD"], wt, check=True).stdout.strip()


def _archive(rk, num, wt, base_branch="main"):
    res = wg.archive_worktree_before_reset(
        wt, rk, num, "coding", base_branch=base_branch, reason="task_terminal")
    assert res["ok"] is True and res["archived"] is True, res
    return res


def _force_rebuild(rk, num, wt):
    """模拟真实重建：工作区目录与分支 ref 都已消失，只能按基线新建。"""
    subprocess.run(["rm", "-rf", wt], check=True)
    mirror = _mirror(rk)
    _git(["worktree", "prune"], mirror)
    _git(["branch", "-D", f"feat/issue-{num}"], mirror, check=True)
    return _wt(rk, num)


def _rewrite_baseline(git_src, mirror):
    """基线整批重建：旧 tip 不再被新 tip 包含。"""
    _git(["commit", "--amend", "-m", "init (rewritten)"], str(git_src), check=True)
    _git(["fetch", str(git_src), "+refs/heads/main:refs/remotes/origin/main",
          "--force"], mirror, check=True)
    return _git(["rev-parse", "HEAD"], str(git_src), check=True).stdout.strip()


def test_archive_records_base_tip(repo, git_src):
    wt = _wt(repo, "7001")
    _own_commit(wt)
    res = _archive(repo, "7001", wt)
    rec = json.load(open(res["record_path"], encoding="utf-8"))
    assert rec["base_branch"] == "main"
    assert rec["base_tip"] == _git(["rev-parse", "HEAD"], str(git_src),
                                   check=True).stdout.strip()
    manifest = os.path.join(os.path.dirname(res["bundle_path"]), wg.MANIFEST_NAME)
    assert json.load(open(manifest, encoding="utf-8"))["base_tip"] == rec["base_tip"]


def test_rebuild_restores_archive_of_current_baseline(repo):
    wt = _wt(repo, "7002")
    head = _own_commit(wt)
    _archive(repo, "7002", wt)
    rebuilt = _force_rebuild(repo, "7002", wt)
    assert _git(["rev-parse", "HEAD"], rebuilt, check=True).stdout.strip() == head
    rec = wg.load_reset_record(repo, "7002", "coding")
    assert rec and rec.get("archive_stale") is None


def test_rebuild_rejects_archive_of_rewritten_baseline(repo, git_src):
    wt = _wt(repo, "7003")
    _own_commit(wt)
    _archive(repo, "7003", wt)
    new_tip = _rewrite_baseline(git_src, _mirror(repo))
    rebuilt = _force_rebuild(repo, "7003", wt)
    # 工作区留在新基线上，而不是被拉回旧线
    assert _git(["rev-parse", "HEAD"], rebuilt, check=True).stdout.strip() == new_tip
    assert _git(["status", "--porcelain"], rebuilt).stdout.strip() == ""
    rec = wg.load_reset_record(repo, "7003", "coding")
    assert rec["archive_stale"] is True
    assert rec["archive_stale_reason"] == "archive_baseline_rewritten"
    # 不再注入 reset 指引（那条指引会把工作区拉回旧线）
    env, prompt = {}, "BASE"
    out, injected = wg.inject_reset_context(
        {"repo_key": repo, "agent_type": "coding", "issue_id": "#7003"}, env, prompt)
    assert injected is False and out == prompt and env == {}


def test_legacy_archive_without_base_tip_keeps_restore(repo):
    wt = _wt(repo, "7004")
    head = _own_commit(wt)
    res = _archive(repo, "7004", wt)
    for path in (res["record_path"],
                 os.path.join(os.path.dirname(res["bundle_path"]), wg.MANIFEST_NAME)):
        data = json.load(open(path, encoding="utf-8"))
        data.pop("base_tip", None)
        data.pop("base_branch", None)
        open(path, "w", encoding="utf-8").write(json.dumps(data, ensure_ascii=False))
    rebuilt = _force_rebuild(repo, "7004", wt)
    assert _git(["rev-parse", "HEAD"], rebuilt, check=True).stdout.strip() == head

class _FakeCounter:
    """只记录 labels/inc 调用，用来断言埋点接线而不依赖 prometheus。"""

    def __init__(self):
        self.calls = []
        self._labels = {}

    def labels(self, **kw):
        self._labels = kw
        return self

    def inc(self):
        self.calls.append(self._labels.get("result"))


def test_restore_result_label_is_bounded():
    assert repogit._restore_result_label({"ok": True, "reason": "restored"}) == "restored"
    assert repogit._restore_result_label({"reason": "fetch_failed: boom"}) == "fetch_failed"
    assert repogit._restore_result_label({"reason": "brand_new_reason"}) == "unknown"
    assert repogit._restore_result_label({}) == "unknown"


def test_restore_records_result_counter(repo, git_src, monkeypatch):
    fake = _FakeCounter()
    monkeypatch.setattr(repogit, "_restore_total", fake)
    wt = _wt(repo, "7005")
    _own_commit(wt)
    _archive(repo, "7005", wt)
    _force_rebuild(repo, "7005", wt)
    # 首次建树无归档，同样要有一个结果计数
    assert fake.calls == ["no_bundle", "restored"]

    wt = _wt(repo, "7006")
    _own_commit(wt)
    _archive(repo, "7006", wt)
    _rewrite_baseline(git_src, _mirror(repo))
    _force_rebuild(repo, "7006", wt)
    assert fake.calls == ["no_bundle", "restored", "no_bundle",
                          "archive_baseline_rewritten"]


def test_terminal_cleanup_archive_records_base_tip(repo, git_src):
    """真实终态清理入口（不传 base_branch）也要落下基线指纹。"""
    wt = _wt(repo, "7007")
    _own_commit(wt)
    removed = repogit.remove_issue_worktree_if_pushed(repo, "coding", "7007")
    assert removed is True
    bundle = repogit.latest_archived_bundle(repo, "7007", "coding")
    assert bundle
    manifest = json.load(open(os.path.join(os.path.dirname(bundle), wg.MANIFEST_NAME),
                              encoding="utf-8"))
    assert manifest.get("base_tip"), manifest
    assert manifest["base_tip"] == _git(["rev-parse", "HEAD"], str(git_src),
                                        check=True).stdout.strip()
    assert manifest["base_branch"] == "main"


def test_stale_archive_changes_are_not_replayed(repo, git_src):
    """作废的归档连同未提交改动一并放弃，不把旧线内容搬回新基线。"""
    wt = _wt(repo, "7008")
    _own_commit(wt)
    with open(os.path.join(wt, "dirty.txt"), "w", encoding="utf-8") as f:
        f.write("uncommitted\n")
    _archive(repo, "7008", wt)
    _rewrite_baseline(git_src, _mirror(repo))
    rebuilt = _force_rebuild(repo, "7008", wt)
    assert not os.path.exists(os.path.join(rebuilt, "dirty.txt"))
    assert _git(["status", "--porcelain"], rebuilt).stdout.strip() == ""
