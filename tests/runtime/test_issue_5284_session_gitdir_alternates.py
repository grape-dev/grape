import errno
import logging
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine.repogit import WorkspaceBaselineError

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, check=False, text=True)


def _commit(repo, name, text):
    path = os.path.join(repo, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    assert _git(["add", "-A"], repo).returncode == 0
    r = _git(["commit", "-m", text], repo)
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], repo).stdout.strip()


def _src_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    _commit(str(src), "a.txt", "v1")
    return src


def _empty_session_sharing(tmp_path, source):
    """空的 bare gitdir，经 alternates 共享 source 对象库（对齐 clone --shared 形态）。"""
    session = tmp_path / "session.git"
    assert subprocess.run(["git", "init", "--bare", str(session)],
                          capture_output=True, check=False, text=True).returncode == 0
    info = session / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_bytes(str(source / "objects").encode("utf-8") + b"\n")
    return session


def _mock_readonly_prefix(monkeypatch, prefixes):
    real_open = os.open
    if isinstance(prefixes, (str, bytes, os.PathLike)):
        prefixes = [prefixes]
    roots = tuple(os.path.abspath(str(p)) for p in prefixes)

    def _fake_open(path, flags, *args, **kwargs):
        target = os.path.abspath(str(path))
        if any(target == r or target.startswith(r + os.sep) for r in roots):
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _fake_open)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    src = _src_repo(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    wt = repogit.ensure_issue_worktree(REPO, "coding", "5284")
    assert wt and os.path.isdir(wt)
    return src, wt


def test_relocate_writes_alternates_and_sees_post_migration_commit(
        workspace, monkeypatch):
    src, wt = workspace
    _git(["checkout", "-b", "feat/delivery"], str(src))
    delivery_sha = _commit(str(src), "delivery.txt", "delivery")
    base = repogit.repo_base_dir(REPO)
    assert _git(["fetch", "--no-tags", "origin", "feat/delivery"], base).returncode == 0
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    _mock_readonly_prefix(monkeypatch, gitdir)

    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(common, "objects") in f.read()
    assert _git(["cat-file", "-e", delivery_sha + "^{commit}"], wt).returncode == 0


def test_reuse_gate_repairs_dangling_alternates(workspace):
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    alt = os.path.join(session, "objects", "info", "alternates")
    with open(alt, "w", encoding="utf-8", newline="\n") as f:
        f.write("/nonexistent/grape-alternates/objects\n")

    status = repogit.ensure_worktree_git_writable(REPO, wt)
    assert status["writable"] is True, status
    with open(alt, encoding="utf-8") as f:
        assert os.path.join(repogit.repo_base_dir(REPO), "objects") in f.read()


def test_reuse_gate_degrades_readonly_when_alternates_and_base_unavailable(
        workspace, monkeypatch, tmp_path):
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    with open(os.path.join(session, "objects", "info", "alternates"),
              "w", encoding="utf-8", newline="\n") as f:
        f.write("/nonexistent/grape-alternates/objects\n")
    monkeypatch.setattr(repogit, "repo_base_dir",
                        lambda repo_key: str(tmp_path / "missing-base"))

    status = repogit.ensure_worktree_git_writable(REPO, wt)
    assert status["writable"] is False
    assert status["mode"] == "readonly"
    assert "alternates target missing" in status["reason"]


def test_align_fetches_missing_delivery_object_from_base(tmp_path):
    src = _src_repo(tmp_path)
    base = tmp_path / "base"
    assert subprocess.run(["git", "clone", str(src), str(base)],
                          capture_output=True, check=False, text=True).returncode == 0
    wt = tmp_path / "wt"
    assert subprocess.run(["git", "clone", str(src), str(wt)],
                          capture_output=True, check=False, text=True).returncode == 0
    _git(["config", "user.email", "base@example.com"], str(base))
    _git(["config", "user.name", "Base"], str(base))
    _git(["checkout", "-b", "feat/delivery"], str(base))
    delivery_sha = _commit(str(base), "d.txt", "delivery")

    assert _git(["cat-file", "-e", delivery_sha + "^{commit}"], str(wt)).returncode != 0
    out = repogit.align_worktree_to_delivery(str(wt), delivery_sha, base=str(base))
    assert out["aligned"] is True, out
    assert _git(["rev-parse", "HEAD"], str(wt)).stdout.strip() == delivery_sha


def test_align_failure_logs_warning_and_reason_checkout_failed(tmp_path, caplog):
    src = _src_repo(tmp_path)
    wt = tmp_path / "wt"
    assert subprocess.run(["git", "clone", str(src), str(wt)],
                          capture_output=True, check=False, text=True).returncode == 0
    missing_sha = "1" * 40
    caplog.set_level(logging.WARNING)

    out = repogit.align_worktree_to_delivery(
        str(wt), missing_sha, base=str(src))
    assert out["aligned"] is False
    assert out["reason"] == "checkout_failed"
    msgs = [r.getMessage() for r in caplog.records]
    assert any("delivery alignment checkout failed" in m for m in msgs)
    assert any(missing_sha[:12] in m for m in msgs)


def test_relocate_on_shallow_base_writes_alternates_and_sees_post_commit(tmp_path):
    src = _src_repo(tmp_path)
    base = tmp_path / "base"
    r = subprocess.run(
        ["git", "clone", "--depth", "1", "file://" + str(src), str(base)],
        capture_output=True, check=False, text=True)
    assert r.returncode == 0, r.stderr
    _git(["config", "user.email", "base@example.com"], str(base))
    _git(["config", "user.name", "Base"], str(base))
    wt = tmp_path / "wt"
    assert _git(["worktree", "add", "-b", "feat/issue-5284", str(wt), "main"],
                str(base)).returncode == 0

    gitdir = repogit.resolve_gitdir(str(wt))
    common = repogit.git_common_dir(gitdir)
    moved = repogit._relocate_gitdir_to_session(REPO, str(wt), gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(common, "objects") in f.read()

    _git(["checkout", "-b", "feat/delivery"], str(base))
    delivery_sha = _commit(str(base), "delivery.txt", "delivery")
    assert _git(["cat-file", "-e", delivery_sha + "^{commit}"],
                str(wt)).returncode == 0
    assert _git(["checkout", "--detach", delivery_sha], str(wt)).returncode == 0


def test_session_worktree_gitdir_writes_alternates_on_shallow_base(tmp_path):
    src = _src_repo(tmp_path)
    base = tmp_path / "base.git"
    r = subprocess.run(
        ["git", "clone", "--bare", "--depth", "1", "file://" + str(src), str(base)],
        capture_output=True, check=False, text=True)
    assert r.returncode == 0, r.stderr
    _git(["config", "user.email", "base@example.com"], str(base))
    _git(["config", "user.name", "Base"], str(base))
    assert _git(["branch", "feat/issue-5284", "main"], str(base)).returncode == 0
    issue_dir = tmp_path / "issue"

    assert repogit._create_worktree_with_session_gitdir(
        REPO, str(issue_dir), str(base), "feat/issue-5284", "main") is True
    session = os.path.join(str(issue_dir), repogit._SESSION_GITDIR_NAME)
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(str(base), "objects") in f.read()

    tree = _git(["rev-parse", "main^{tree}"], str(base)).stdout.strip()
    r = _git(["commit-tree", tree, "-m", "post-build"], str(base))
    assert r.returncode == 0, r.stderr
    post_sha = r.stdout.strip()
    assert _git(["cat-file", "-e", post_sha + "^{commit}"],
                str(issue_dir)).returncode == 0
    assert _git(["checkout", "--detach", post_sha],
                str(issue_dir)).returncode == 0


def test_bring_delivery_object_uses_repo_key_fallback(tmp_path, monkeypatch):
    src = _src_repo(tmp_path)
    base = tmp_path / "base"
    wt = tmp_path / "wt"
    for dest in (base, wt):
        assert subprocess.run(["git", "clone", str(src), str(dest)],
                              capture_output=True, check=False, text=True).returncode == 0
    _git(["config", "user.email", "base@example.com"], str(base))
    _git(["config", "user.name", "Base"], str(base))
    _git(["checkout", "-b", "feat/delivery"], str(base))
    delivery_sha = _commit(str(base), "d.txt", "delivery")
    assert _git(["cat-file", "-e", delivery_sha + "^{commit}"],
                str(wt)).returncode != 0
    monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(base))

    ok, detail = repogit._bring_delivery_object_to_worktree(
        str(wt), delivery_sha, repo_key=REPO)
    assert ok, detail
    assert _git(["cat-file", "-e", delivery_sha + "^{commit}"],
                str(wt)).returncode == 0


def test_baseline_error_reason_keeps_checkout_failed(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    base = tmp_path / "base"
    base.mkdir()
    sha = "a" * 40
    monkeypatch.setattr(repogit, "ensure_delivery_commit",
                        lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(repogit, "readonly_errno_reason", lambda *a, **kw: "")
    monkeypatch.setattr(repogit, "worktree_head_sha", lambda *a, **kw: "b" * 40)
    monkeypatch.setattr(
        repogit, "align_worktree_to_delivery",
        lambda *a, **kw: {"aligned": False, "old_sha": "b" * 40,
                          "new_sha": "b" * 40,
                          "reason": "checkout_failed", "stderr": "fatal: bad object"})
    from src.domains.runtime.engine import worktree_guard
    monkeypatch.setattr(worktree_guard, "verify_inspector_head",
                        lambda *a, **kw: {"ok": False, "reason": "head_mismatch",
                                          "message": "mismatch"})

    with pytest.raises(WorkspaceBaselineError) as ei:
        repogit._align_inspector_delivery(
            str(wt), str(base), 5284, "feat/issue-5284",
            delivery_info={}, delivery_sha=sha, strict_delivery=True)
    assert "checkout_failed" in ei.value.reason
    assert "head_mismatch" in ei.value.reason


def test_workspace_preflight_failure_is_not_process_killed():
    from src.domains.runtime.agents.failure_info import (
        classify_phase,
        failure_info_for_exit,
    )

    fi = failure_info_for_exit(
        ["workspace baseline mismatch: issue=#5284 reason=head_mismatch"],
        exit_code=-1)
    assert fi["phase"] == "workspace"
    assert fi["error_type"] == "WorkspaceSetupError"
    assert fi["phase_label"] == "工作区准备阶段"

    fi2 = failure_info_for_exit(
        ["[workspace_unavailable] Issue #5284 工作区不可用"], exit_code=-1)
    assert fi2["phase"] == "workspace"
    assert classify_phase(-9) == "terminated"
    assert classify_phase(-9, "process killed by SIGKILL") == "terminated"


def test_repair_session_alternates_refuses_shared_base_rewrite(tmp_path, monkeypatch):
    base = tmp_path / "codebase"
    (base / "objects" / "info").mkdir(parents=True)
    alt = base / "objects" / "info" / "alternates"
    alt.write_text("/upstream/objects\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(repogit, "repo_base_dir", lambda _key: str(base))

    reason = repogit._repair_session_alternates(REPO, str(base), "")
    assert "must not be rewritten" in reason
    assert alt.read_text(encoding="utf-8") == "/upstream/objects\n"

    reason = repogit._repair_session_alternates(REPO, str(tmp_path / "wt"), str(base))
    assert "must not be rewritten" in reason
    assert alt.read_text(encoding="utf-8") == "/upstream/objects\n"


def test_reused_session_worktree_repairs_missing_baseline_ref(workspace):
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved

    _git(["update-ref", "-d", "refs/remotes/origin/main"], wt)
    assert _git(["rev-parse", "--verify", "--quiet",
                 "refs/remotes/origin/main^{commit}"], wt).returncode != 0
    base = repogit.repo_base_dir(REPO)
    base_sha = _git(["rev-parse", "main"], base).stdout.strip()

    err = repogit._ensure_baseline_tracking_ref(wt, base, "main")
    assert err == ""
    assert _git(["rev-parse", "refs/remotes/origin/main^{commit}"],
                wt).stdout.strip() == base_sha
    co = _git(["checkout", "--detach", "origin/main"], wt)
    assert co.returncode == 0, co.stderr
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == base_sha


def test_missing_baseline_ref_returns_reason_when_base_has_no_ref(tmp_path):
    issue = tmp_path / "issue"
    base = tmp_path / "base-empty"
    for d in (issue, base):
        d.mkdir()
        _git(["init"], str(d))
    err = repogit._ensure_baseline_tracking_ref(str(issue), str(base), "weekly-13")
    assert "missing and not repairable" in err
    assert _git(["rev-parse", "--verify", "--quiet",
                 "refs/remotes/origin/weekly-13"], str(issue)).returncode != 0

def test_write_session_alternates_uses_lf_only(tmp_path):
    """alternates 由 git 按字节解析，必须显式 LF，不能随平台写成 CRLF。"""
    source = tmp_path / "base"
    (source / "objects").mkdir(parents=True)
    session = tmp_path / "session"
    assert repogit._write_session_alternates(str(session), str(source)) == ""
    data = (session / "objects" / "info" / "alternates").read_bytes()
    assert data.endswith(b"\n")
    assert b"\r" not in data


def test_copy_base_tracking_refs_rebuilds_symbolic_ref(tmp_path):
    """clone 形态的 refs/remotes/origin/HEAD 是 symref，须过滤后单独重建。

    直接 update 同一目标会被 git 整批拒绝，导致所有 ref 都不落盘。
    """
    src = _src_repo(tmp_path)
    sha = _git(["rev-parse", "HEAD"], str(src)).stdout.strip()
    source = tmp_path / "base.git"
    assert subprocess.run(["git", "clone", "--bare", str(src), str(source)],
                          capture_output=True, check=False, text=True).returncode == 0
    assert _git(["update-ref", "refs/remotes/origin/main", sha],
                str(source)).returncode == 0
    assert _git(["symbolic-ref", "refs/remotes/origin/HEAD",
                 "refs/remotes/origin/main"], str(source)).returncode == 0
    session = _empty_session_sharing(tmp_path, source)

    repogit._copy_base_tracking_refs(str(session), str(source))

    assert _git(["rev-parse", "refs/remotes/origin/main"],
                str(session)).stdout.strip() == sha
    assert _git(["symbolic-ref", "refs/remotes/origin/HEAD"],
                str(session)).stdout.strip() == "refs/remotes/origin/main"


def test_copy_base_tracking_refs_falls_back_when_batch_has_bad_ref(tmp_path):
    """批量是单事务，一个坏 ref 不能把可用 ref 一起丢掉；失败分支逐条重试。"""
    src = _src_repo(tmp_path)
    sha = _git(["rev-parse", "HEAD"], str(src)).stdout.strip()
    source = tmp_path / "base.git"
    assert subprocess.run(["git", "clone", "--bare", str(src), str(source)],
                          capture_output=True, check=False, text=True).returncode == 0
    assert _git(["update-ref", "refs/remotes/origin/main", sha],
                str(source)).returncode == 0
    broken = source / "refs" / "remotes" / "origin" / "broken"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("1" * 40 + "\n", encoding="ascii")
    session = _empty_session_sharing(tmp_path, source)

    repogit._copy_base_tracking_refs(str(session), str(source))

    assert _git(["rev-parse", "refs/remotes/origin/main"],
                str(session)).stdout.strip() == sha
    assert _git(["rev-parse", "--verify", "--quiet",
                 "refs/remotes/origin/broken"], str(session)).returncode != 0


def test_reuse_gate_repairs_crlf_alternates(workspace):
    """存量 CRLF 脏 alternates 必须被复用闸门识别并以 LF 重写（自愈）。"""
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    alt = os.path.join(session, "objects", "info", "alternates")
    with open(alt, "wb") as f:
        f.write((os.path.join(common, "objects") + "\r\n").encode("utf-8"))

    status = repogit.ensure_worktree_git_writable(REPO, wt)
    assert status["writable"] is True, status
    with open(alt, "rb") as f:
        data = f.read()
    assert data.endswith(b"\n")
    assert b"\r" not in data
