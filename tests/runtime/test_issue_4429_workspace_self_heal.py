import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine.repogit import WorkspaceBaselineError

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


def _wt(num="4429", **kw):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num, **kw)
    assert wt, "ensure_issue_worktree(coding) 应成功预置 worktree"
    return wt


def _commit(wt, name, text):
    with open(os.path.join(wt, name), "w", encoding="utf-8") as f:
        f.write(text)
    _git(["add", "-A"], wt)
    r = _git(["commit", "-m", f"add {name}"], wt)
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], wt).stdout.strip()


def _advance_base(git_src, text, path="a.txt"):
    (git_src / path).write_text(text, encoding="utf-8")
    _git(["add", "-A"], str(git_src))
    _git(["commit", "-m", f"base -> {text}"], str(git_src))
    return _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()


def _counts(wt, num="4429"):
    out = _git(["rev-list", "--left-right", "--count",
                f"feat/issue-{num}...origin/main"], wt).stdout
    a, b = out.split()[:2]
    return int(a), int(b)


def _repo_base():
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(REPO), "codebase")


def _preserved_refs(repo_base):
    r = _git(["for-each-ref", "--format=%(refname)", "refs/grape-preserved/"], repo_base)
    return [x for x in (r.stdout or "").splitlines() if x.strip()]


def test_diverged_coding_rebase_self_heal_keeps_own_commit(git_src):
    wt = _wt()
    csha = _commit(wt, "coding-work.txt", "wip")
    _advance_base(git_src, "v2")
    wt2 = _wt()
    assert os.path.isfile(os.path.join(wt2, "coding-work.txt")), "自有提交不得丢失"
    with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "v2", "必须对齐到新基线内容"
    ahead, behind = _counts(wt2)
    assert (ahead, behind) == (1, 0)
    log = _git(["log", "--format=%s", "-1"], wt2).stdout
    assert "add coding-work.txt" in log
    assert csha


def test_diverged_coding_rebase_failure_falls_back_to_reset_replay(git_src, monkeypatch, caplog):
    wt = _wt()
    _commit(wt, "coding-work.txt", "wip")
    _advance_base(git_src, "v2")
    orig = repogit._run_git

    class _Fail:
        returncode = 1
        stdout = ""
        stderr = "forced rebase failure"

    def _fake(args, **kw):
        if "rebase" in args and "--abort" not in args:
            return _Fail()
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    caplog.set_level("INFO")
    wt2 = _wt()
    assert os.path.isfile(os.path.join(wt2, "coding-work.txt")), "重放后自有提交不得丢失"
    with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "v2", "reset 后必须对齐基线内容"
    ahead, behind = _counts(wt2)
    assert (ahead, behind) == (1, 0)
    assert any("strategy=reset_replay" in r.getMessage() for r in caplog.records), \
        "必须记录 reset+重放策略"


def test_diverged_coding_unrecoverable_conflict_blocks_and_preserves(git_src):
    wt = _wt()
    csha = _commit(wt, "a.txt", "local-conflict")
    _advance_base(git_src, "v2")
    with pytest.raises(WorkspaceBaselineError) as ei:
        _wt()
    err = ei.value
    assert err.reason == "diverged_unaligned"
    assert (err.ahead, err.behind) == (1, 1)
    assert err.to_dict()["recovery_endpoint"] == "/api/issues/{issue_id}/workspace/reset"
    assert err.to_dict()["recovery_example"].startswith("curl -X POST")
    assert any(csha[:12] in r for r in _preserved_refs(_repo_base())), \
        "失败前必须保留旧 tip（提交不丢）"


def test_preserve_failure_fails_closed_without_reset(git_src, monkeypatch, caplog):
    wt = _wt()
    csha = _commit(wt, "coding-work.txt", "wip")
    _advance_base(git_src, "v2")
    monkeypatch.setattr(repogit, "_preserve_tip_ref",
                        lambda *a, **kw: {"ref": "", "sha": ""})
    monkeypatch.setattr(repogit, "_preserve_diverged_branch", lambda *a, **kw: "")

    reset_calls = []
    orig = repogit._run_git

    def _spy(args, **kw):
        if "reset" in args:
            reset_calls.append(list(args))
        return orig(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _spy)
    caplog.set_level("WARNING")
    with pytest.raises(WorkspaceBaselineError) as ei:
        _wt()
    assert ei.value.reason == "diverged_unaligned"
    assert not reset_calls, "preserve 失败时禁止 reset（提交可能只余 reflog）"
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == csha, "原 tip 必须保持不变"
    assert any("stage=preserve" in r.getMessage() for r in caplog.records)


def test_request_strict_zero_downgrades_unrecoverable_conflict(git_src):
    wt = _wt()
    _commit(wt, "a.txt", "local-conflict")
    _advance_base(git_src, "v2")
    got = repogit.ensure_issue_worktree(REPO, "coding", "4429", strict_override="0")
    assert got == wt
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], got).stdout.strip() == "feat/issue-4429"


def test_workspace_strict_normalize_and_payload_extraction():
    assert repogit.normalize_workspace_strict("0") == "0"
    assert repogit.normalize_workspace_strict("false") == "0"
    assert repogit.normalize_workspace_strict("OFF") == "0"
    assert repogit.normalize_workspace_strict("1") == "1"
    assert repogit.normalize_workspace_strict("yes") == "1"
    assert repogit.normalize_workspace_strict("") is None
    assert repogit.normalize_workspace_strict("banana") is None
    assert repogit.workspace_strict_from_payload({"workspace_strict": 0}) == "0"
    assert repogit.workspace_strict_from_payload({"payload": {"workspace_strict": "off"}}) == "0"
    assert repogit.workspace_strict_from_payload({"workspace_strict": "bad"}) is None
    assert repogit.workspace_strict_from_payload(None) is None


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


def test_workspace_reset_endpoint_idempotent_and_audited(tmp_path, monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes

    workdir = tmp_path / "issues" / "4429" / "coding"
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)

    events = []
    monkeypatch.setattr("src.domains.runtime.event_store.append_event",
                        lambda **kw: events.append(kw) or 1)

    res = issues_routes.reset_workspace(21220, None, user={"username": "alice"})
    assert res["status"] == "ok" and res["result"] == "absent"
    assert res["existed"] is False and res["idempotent"] is True
    assert events and events[-1]["payload"]["action"] == "workspace_reset"
    assert events[-1]["payload"]["result"] == "absent"
    assert events[-1]["payload"]["workdir"] == str(workdir)

    workdir.mkdir(parents=True)
    removed_calls = []
    monkeypatch.setattr(repogit, "cleanup_issue_worktree",
                        lambda *a, **kw: removed_calls.append(kw) or True)
    res2 = issues_routes.reset_workspace(
        21220, issues_routes._WorkspaceResetBody(agent="coding"),
        user={"username": "alice"})
    assert res2["removed"] is True and res2["result"] == "removed"
    assert removed_calls and removed_calls[-1]["reason"] == "workspace_reset"
    assert events[-1]["payload"]["removed"] is True
    assert events[-1]["actor"] == "alice"
    assert events[-1]["issue_id"] == "#4429"


def test_workspace_reset_endpoint_requires_repo_access(monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    from fastapi import HTTPException

    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr(
        "src.api.deps.check_repo_access",
        lambda *a, **k: (_ for _ in ()).throw(HTTPException(
            status_code=403, detail={"code": 403, "message": "No permission"})))
    cleanup_calls = []
    monkeypatch.setattr(repogit, "cleanup_issue_worktree",
                        lambda *a, **kw: cleanup_calls.append(kw) or True)
    with pytest.raises(HTTPException) as ei:
        issues_routes.reset_workspace(21220, _reset_body(), user={"username": "bob"})
    assert ei.value.status_code == 403
    assert cleanup_calls == []


def test_workspace_reset_api_key_requires_managed_repo(monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    from fastapi import HTTPException

    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos", lambda uid: [])
    with pytest.raises(HTTPException) as ei:
        issues_routes.reset_workspace(
            21220, _reset_body(),
            user={"id": "u1", "auth_type": "api_key", "username": "bob"})
    assert ei.value.status_code == 403



def _reset_body():
    from src.domains.runtime.routes import issues as issues_routes
    return issues_routes._WorkspaceResetBody(agent="coding")


def test_workspace_reset_endpoint_error_returns_non_2xx(tmp_path, monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    from fastapi import HTTPException

    workdir = tmp_path / "issues" / "4429" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)

    def _boom(*a, **kw):
        raise RuntimeError("worktree busy")

    monkeypatch.setattr(repogit, "cleanup_issue_worktree", _boom)
    with pytest.raises(HTTPException) as ei:
        issues_routes.reset_workspace(21220, _reset_body(), user={"username": "alice"})
    assert ei.value.status_code == 500
    assert ei.value.detail["result"] == "error"


def test_workspace_reset_endpoint_archive_refused_returns_409(tmp_path, monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    from fastapi import HTTPException

    workdir = tmp_path / "issues" / "4429" / "coding"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", lambda *a, **kw: False)

    with pytest.raises(HTTPException) as ei:
        issues_routes.reset_workspace(21220, _reset_body(), user={"username": "alice"})
    assert ei.value.status_code == 409
    assert ei.value.detail["result"] == "kept_archive_refused"


def test_workspace_reset_endpoint_rejects_unknown_agent(monkeypatch):
    from src.domains.runtime.routes import issues as issues_routes
    from fastapi import HTTPException

    monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb(("gitcode:owner/repo", "4429")))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    with pytest.raises(HTTPException) as ei:
        issues_routes.reset_workspace(
            21220, issues_routes._WorkspaceResetBody(agent="issue"), user={"username": "alice"})
    assert ei.value.status_code == 400


def test_a2a_reset_endpoint_payload_keeps_workspace_strict():
    raw = {"workspace_strict": "0"}
    assert repogit.workspace_strict_from_payload(raw) == "0"
    raw["workspace_strict"] = repogit.normalize_workspace_strict(raw["workspace_strict"])
    assert raw["workspace_strict"] == "0"


def test_baseline_error_parse_round_trip_includes_recovery():
    err = WorkspaceBaselineError(4429, "/tmp/wt", "weekly-mys",
                                 "feat/issue-4429@abc123", 2, 3, "diverged")
    parsed = repogit.parse_baseline_error_text(str(err))
    assert parsed == err.to_dict()
    assert json.dumps(parsed["recovery_example"]).startswith('"curl')
