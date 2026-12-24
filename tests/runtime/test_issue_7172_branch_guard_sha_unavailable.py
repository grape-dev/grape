"""Issue #7172：分支守卫祖先判定前校验对象可达性并收敛不可解析告警。"""
import io
import logging
import os
import subprocess

import pytest

from src.domains.runtime.engine import branch_guard as bg
from src.kernel.log_dedupe import WindowDeduper

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-7172"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv(bg.SHA_PRECHECK_ENV, raising=False)
    monkeypatch.delenv(bg.SNAPSHOT_ENV, raising=False)
    monkeypatch.delenv(bg.SNAPSHOT_REF_ENV, raising=False)
    bg._sha_unavailable_deduper().reset()
    from src.kernel.session_manager import db
    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass
    yield
    bg._sha_unavailable_deduper().reset()
    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _rev(repo, ref="HEAD"):
    return _git("rev-parse", ref, cwd=repo).stdout.strip()


def _linear_repo(tmp_path, name="repo", count=3):
    repo = tmp_path / name
    repo.mkdir()
    _git("init", cwd=repo)
    _git("checkout", "-b", "main", cwd=repo)
    shas = []
    for i in range(count):
        (repo / f"f{i}.txt").write_text(str(i))
        _git("add", "-A", cwd=repo)
        _git("commit", "-m", f"c{i}", cwd=repo)
        shas.append(_rev(repo))
    return repo, shas


def _repo_with_missing_remote_commit(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", cwd=seed)
    _git("checkout", "-b", BRANCH, cwd=seed)
    (seed / "a.txt").write_text("a")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "c0", cwd=seed)
    c0 = _rev(seed)
    origin = tmp_path / "origin.git"
    _git("init", "--bare", str(origin), cwd=tmp_path)
    _git("remote", "add", "origin", str(origin), cwd=seed)
    _git("push", "origin", BRANCH, cwd=seed)

    local = tmp_path / "local"
    _git("clone", str(origin), str(local), cwd=tmp_path)
    _git("checkout", BRANCH, cwd=local)

    other = tmp_path / "other"
    _git("clone", str(origin), str(other), cwd=tmp_path)
    _git("checkout", BRANCH, cwd=other)
    (other / "b.txt").write_text("b")
    _git("add", "-A", cwd=other)
    _git("commit", "-m", "c1", cwd=other)
    c1 = _rev(other)
    _git("push", "origin", BRANCH, cwd=other)
    return local, origin, c0, c1


def _warnings(caplog, needle="guard_sha_unavailable"):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and needle in r.getMessage()]


def test_existing_sha_skips_fetch(tmp_path, monkeypatch):
    repo, shas = _linear_repo(tmp_path)
    calls = []
    from src.domains.runtime.engine import repogit
    real = repogit._run_git

    def spy(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(repogit, "_run_git", spy)
    assert bg._ancestor_relation(shas[0], shas[2], str(repo)) is True
    assert not [c for c in calls if "fetch" in c]


def test_missing_sha_fetchable_resolves_once(tmp_path, monkeypatch, caplog):
    local, _origin, c0, c1 = _repo_with_missing_remote_commit(tmp_path)
    calls = []
    from src.domains.runtime.engine import repogit
    real = repogit._run_git

    def spy(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(repogit, "_run_git", spy)
    assert bg._ancestor_relation(c0, c1, str(local), repo_key=REPO_KEY,
                                 target=BRANCH) is True
    fetches = [c for c in calls if "fetch" in c]
    assert len(fetches) == 1
    assert not _warnings(caplog)


def test_missing_sha_unfetchable_logs_triple_and_fails_closed(tmp_path, monkeypatch,
                                                              caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "deadbeef" * 5
    assert bg._ancestor_relation(dead, shas[2], str(repo), repo_key=REPO_KEY,
                                 target=BRANCH) is None
    msgs = _warnings(caplog)
    assert len(msgs) == 1
    assert "guard_sha_unavailable" in msgs[0]
    assert f"repo={REPO_KEY}" in msgs[0]
    assert f"sha={dead}" in msgs[0]
    assert f"target={BRANCH}" in msgs[0]


def test_missing_repo_dir_fast_fails_without_git(tmp_path, monkeypatch, caplog):
    missing_dir = tmp_path / "does-not-exist"
    from src.domains.runtime.engine import repogit

    def boom(*_a, **_k):
        raise AssertionError("git must not be invoked for missing repo_dir")

    monkeypatch.setattr(repogit, "_run_git", boom)
    out = bg._ancestor_relation("a" * 40, "b" * 40, str(missing_dir),
                                repo_key=REPO_KEY, target=BRANCH)
    assert out is None
    msgs = _warnings(caplog, "guard_worktree_unavailable")
    assert len(msgs) == 1
    assert str(missing_dir) in msgs[0]
    assert "cannot change to" not in msgs[0]


def test_non_git_dir_fast_fails_without_git(tmp_path, monkeypatch, caplog):
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    from src.domains.runtime.engine import repogit

    def boom(*_a, **_k):
        raise AssertionError("git must not be invoked for non-git repo_dir")

    monkeypatch.setattr(repogit, "_run_git", boom)
    out = bg._ancestor_relation("a" * 40, "b" * 40, str(plain_dir),
                                repo_key=REPO_KEY, target=BRANCH)
    assert out is None
    msgs = _warnings(caplog, "guard_worktree_unavailable")
    assert len(msgs) == 1
    assert str(plain_dir) in msgs[0]


def test_fetch_passes_token_repo_key_and_falls_back_to_sha(tmp_path, monkeypatch,
                                                          caplog):
    local, _origin, c0, c1 = _repo_with_missing_remote_commit(tmp_path)
    calls = []
    from src.domains.runtime.engine import repogit
    real = repogit._run_git

    def spy(args, **kwargs):
        calls.append((list(args), kwargs))
        if "fetch" in args and "refs/heads/no-such-branch" in args:
            return subprocess.CompletedProcess(
                args, 128, "", "fatal: couldn't find remote ref")
        return real(args, **kwargs)

    monkeypatch.setattr(repogit, "_run_git", spy)
    assert bg._ancestor_relation(c0, c1, str(local), repo_key=REPO_KEY,
                                 target="no-such-branch",
                                 token="tk_test") is True
    fetches = [c for c in calls if "fetch" in c[0]]
    assert len(fetches) == 2
    assert "refs/heads/no-such-branch" in fetches[0][0]
    assert c1 in fetches[1][0]
    assert all(kw.get("token") == "tk_test" and kw.get("repo_key") == REPO_KEY
               for _args, kw in fetches)
    assert not _warnings(caplog)


def test_same_triple_warning_throttled_and_window_roll_summarizes(tmp_path, caplog):
    repo, shas = _linear_repo(tmp_path)
    now = [100.0]
    bg._SHA_UNAVAILABLE_DEDUPER = WindowDeduper(60.0, clock=lambda: now[0])
    dead = "cafebabe" * 5
    assert bg._ancestor_relation(dead, shas[2], str(repo), repo_key=REPO_KEY,
                                 target=BRANCH) is None
    assert len(_warnings(caplog)) == 1
    caplog.clear()
    assert bg._ancestor_relation(dead, shas[2], str(repo), repo_key=REPO_KEY,
                                 target=BRANCH) is None
    assert _warnings(caplog) == []
    caplog.clear()
    now[0] = 200.0
    assert bg._ancestor_relation(dead, shas[2], str(repo), repo_key=REPO_KEY,
                                 target=BRANCH) is None
    msgs = _warnings(caplog)
    assert len(msgs) == 2
    assert any("summary" in m and "folded=1" in m for m in msgs)


def test_rollback_switch_restores_legacy_behavior(tmp_path, monkeypatch, caplog):
    repo, shas = _linear_repo(tmp_path)
    monkeypatch.setenv(bg.SHA_PRECHECK_ENV, "off")
    dead = "0123456789abcdef" * 2 + "01234567"
    assert bg._ancestor_relation(dead, shas[2], str(repo), repo_key=REPO_KEY,
                                 target=BRANCH) is None
    assert "merge-base undetermined (rc=128)" in caplog.text
    assert not _warnings(caplog)


def test_check_push_allowed_with_local_sha_surfaces_sha_unavailable(tmp_path, caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "deadbeef" * 5
    verdict = bg.check_push_allowed(
        REPO_KEY, BRANCH, remote_sha=dead, expected_remote_sha=shas[0],
        local_sha=shas[2], repo_dir=str(repo))
    assert verdict["allowed"] is False
    assert verdict["reason"] == "remote_drift"
    assert verdict["drift_relation"] == "undetermined"
    msgs = _warnings(caplog)
    assert msgs and f"repo={REPO_KEY}" in msgs[0] and f"sha={dead}" in msgs[0]
    assert f"target={BRANCH}" in msgs[0]


def test_check_push_allowed_without_local_sha_surfaces_sha_unavailable(tmp_path,
                                                                     caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "feedface" * 5
    verdict = bg.check_push_allowed(
        REPO_KEY, BRANCH, remote_sha=shas[2], expected_remote_sha=dead,
        repo_dir=str(repo))
    assert verdict["allowed"] is False
    assert verdict["drift_relation"] == "undetermined"
    msgs = _warnings(caplog)
    assert msgs and f"sha={dead}" in msgs[0] and f"target={BRANCH}" in msgs[0]


def test_reconcile_pending_surfaces_sha_unavailable(tmp_path, caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "abcd1234" * 5
    bg.save_lease_state(REPO_KEY, BRANCH, expected_remote_sha=dead)
    got = bg.reconcile_pending(REPO_KEY, BRANCH, shas[2], repo_dir=str(repo))
    assert got == dead
    msgs = _warnings(caplog)
    assert msgs and f"sha={dead}" in msgs[0] and f"target={BRANCH}" in msgs[0]


def test_target_base_snapshot_surfaces_sha_unavailable(tmp_path, caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "11112222" * 5
    out = bg.check_target_base_snapshot(
        REPO_KEY, BRANCH, local_sha=dead, repo_dir=str(repo),
        snapshot_sha=shas[0])
    assert out["allowed"] is True
    assert out["reason"] == "cannot_verify"
    assert out["cannot_verify"] == "ancestor_undetermined"
    msgs = _warnings(caplog)
    assert msgs and f"sha={dead}" in msgs[0] and f"target={BRANCH}" in msgs[0]


def test_hook_main_blocks_and_surfaces_sha_unavailable(tmp_path, monkeypatch,
                                                       caplog):
    repo, shas = _linear_repo(tmp_path)
    dead = "9999aaaa" * 5
    monkeypatch.chdir(repo)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "open"})
    bg.save_lease_state(REPO_KEY, BRANCH, expected_remote_sha=shas[0])
    monkeypatch.setattr(
        bg.sys, "stdin",
        io.StringIO(
            f"refs/heads/{BRANCH} {shas[2]} refs/heads/{BRANCH} {dead}\n"))
    assert bg.hook_main([REPO_KEY]) == 1
    msgs = _warnings(caplog)
    assert msgs and f"sha={dead}" in msgs[0]
    assert f"repo={REPO_KEY}" in msgs[0] and f"target={BRANCH}" in msgs[0]


def test_hook_main_allows_when_shas_present_without_fetch(tmp_path, monkeypatch,
                                                          caplog):
    repo, shas = _linear_repo(tmp_path)
    calls = []
    from src.domains.runtime.engine import repogit
    real = repogit._run_git

    def spy(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(repogit, "_run_git", spy)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "open"})
    monkeypatch.setattr(
        bg.sys, "stdin",
        io.StringIO(
            f"refs/heads/{BRANCH} {shas[2]} refs/heads/{BRANCH} {shas[1]}\n"))
    assert bg.hook_main([REPO_KEY]) == 0
    assert not [c for c in calls if "fetch" in c]
    assert not _warnings(caplog)