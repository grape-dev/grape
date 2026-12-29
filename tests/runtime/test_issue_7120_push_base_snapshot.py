"""Issue #7120：push 前以派发快照校验交付分支基线，防分叉覆盖。

覆盖 ``branch_guard.check_target_base_snapshot``：
- 交付分支包含派发快照 → 放行；
- 交付分支基于分叉/更旧基线（不含快照）→ 阻断 base_fork；
- 非 feat 分支 / 无快照 → 跳过（不改变原有推送行为）；
- 快照对象本地缺失 → fail-open 并标 cannot_verify；
- 目标基线推进（快照不变）→ 判定结果不翻转。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-7120"


@pytest.fixture(autouse=True)
def _no_ambient_snapshot(monkeypatch):
    monkeypatch.delenv(bg.SNAPSHOT_ENV, raising=False)
    monkeypatch.delenv(bg.SNAPSHOT_REF_ENV, raising=False)


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _rev(repo, ref="HEAD"):
    return _git("rev-parse", ref, cwd=repo).stdout.strip()


def _repo_with_branch(tmp_path):
    """base(b0←b1←b2)；feat 分支从 b1 起：b1←f1。返回 (repo, shas)。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    _git("checkout", "-b", "main", cwd=repo)
    shas = []
    for i in range(3):
        (repo / f"f{i}.txt").write_text(str(i))
        _git("add", "-A", cwd=repo)
        _git("commit", "-m", f"c{i}", cwd=repo)
        shas.append(_rev(repo))
    _git("checkout", "-b", BRANCH, shas[1], cwd=repo)
    (repo / "work.txt").write_text("work")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "work", cwd=repo)
    shas.append(_rev(repo))
    return repo, shas


def test_allowed_when_delivery_branch_contains_snapshot(tmp_path):
    repo, shas = _repo_with_branch(tmp_path)
    out = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=shas[3], repo_dir=str(repo),
        snapshot_sha=shas[1], snapshot_ref="weekly-mys")
    assert out["allowed"] is True
    assert out["reason"] == "ok"


def test_blocked_when_delivery_branch_diverged_from_snapshot(tmp_path):
    """分支基于更早的 b0，不含快照 b2 → 阻断分叉覆盖。"""
    repo, shas = _repo_with_branch(tmp_path)
    _git("checkout", "-b", "side", shas[0], cwd=repo)
    (repo / "side.txt").write_text("side")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "side", cwd=repo)
    side = _rev(repo)
    out = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=side, repo_dir=str(repo),
        snapshot_sha=shas[2], snapshot_ref="weekly-mys")
    assert out["allowed"] is False
    assert out["reason"] == bg.REASON_BASE_FORK
    assert out["message"]


def test_skipped_for_non_delivery_branch(tmp_path):
    repo, shas = _repo_with_branch(tmp_path)
    out = bg.check_target_base_snapshot(
        REPO_KEY, "weekly-mys", local_sha=shas[2], repo_dir=str(repo),
        snapshot_sha=shas[1])
    assert out["allowed"] is True
    assert out["reason"] == "not_delivery_branch"


def test_skipped_when_no_snapshot(tmp_path):
    repo, shas = _repo_with_branch(tmp_path)
    out = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=shas[3], repo_dir=str(repo))
    assert out["allowed"] is True
    assert out["reason"] == "skipped_no_snapshot"


def test_fail_open_when_snapshot_object_missing(tmp_path):
    repo, shas = _repo_with_branch(tmp_path)
    out = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=shas[3], repo_dir=str(repo),
        snapshot_sha="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
    assert out["allowed"] is True
    assert out["reason"] == "cannot_verify"
    assert out["cannot_verify"] == "snapshot_object_missing"


def test_baseline_advance_does_not_flip_verdict(tmp_path):
    """快照不变时，目标基线推进不得把已放行的判定翻回阻断。"""
    repo, shas = _repo_with_branch(tmp_path)
    snap = shas[1]
    first = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=shas[3], repo_dir=str(repo),
        snapshot_sha=snap)
    assert first["allowed"] is True
    _git("checkout", "main", cwd=repo)
    (repo / "later.txt").write_text("later")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "later", cwd=repo)
    second = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=shas[3], repo_dir=str(repo),
        snapshot_sha=snap)
    assert second["allowed"] is True
    assert second["reason"] == first["reason"]