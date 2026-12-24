"""Issue #6778：凭据通道 fail-fast、delivery 归因与 bundle 幂等重推回归。"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.domains.runtime.agents import failure_info as fi  # noqa: E402
from src.domains.runtime.engine import repogit  # noqa: E402


def _git(cwd, *args):
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return subprocess.run(["git", "-C", cwd, *args], check=True,
                          capture_output=True, text=True, env=env)


def _commit(cwd, name, content, message="c"):
    with open(os.path.join(cwd, name), "w", encoding="utf-8") as f:
        f.write(content)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-m", message)
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


class TestCredentialAttribution:
    def test_judged_on_consumed_core_askpass_not_bystander_script(self, tmp_path):
        # Issue #6778 故障形态：工作区里有 .git-askpass.sh 旁证，但 git push 实际
        # 消费的 core.askpass 未指向它——自检必须按通道判定，不能放行。
        wt = tmp_path / "wt"
        wt.mkdir()
        _git(str(wt), "init")
        script = wt / ".git-askpass.sh"
        script.write_text("#!/bin/sh\necho token\n", encoding="utf-8")
        os.chmod(script, 0o700)

        r = repogit.workspace_credential_channel(str(wt))
        assert r["ok"] is False, r
        assert r["reason"] == "askpass_unset"

        _git(str(wt), "config", "core.askpass", str(script))
        r = repogit.workspace_credential_channel(str(wt))
        assert r["ok"] is True, r
        assert r["askpass"] == str(script)

    def test_write_side_readback_empty_fails_fast(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        _git(str(wt), "init")
        script = wt / ".git-askpass.sh"
        script.write_text("#!/bin/sh\necho token\n", encoding="utf-8")
        os.chmod(script, 0o700)
        _git(str(wt), "config", "core.askpass", str(script))

        # _configure_worktree_askpass 返回空串 = 写/回读失败 → 通道不可用
        r = repogit.workspace_credential_channel(str(wt), askpass_script="")
        assert r["ok"] is False, r
        assert r["reason"] == "askpass_unset"

    def test_core_askpass_pointing_to_missing_script_fails(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        _git(str(wt), "init")
        _git(str(wt), "config", "core.askpass", str(wt / "gone.sh"))
        r = repogit.workspace_credential_channel(str(wt))
        assert r["ok"] is False, r
        assert r["reason"] == "askpass_missing"

    def test_missing_gitdir_is_reported(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        r = repogit.workspace_credential_channel(str(wt))
        assert r["ok"] is False
        assert r["reason"] == "gitdir_missing"

    def test_credential_failure_is_not_permission(self):
        info = fi.failure_info_for_exit(
            errors=[{"error_code": fi.CREDENTIAL_UNAVAILABLE_CODE,
                     "message": "askpass 脚本缺失"}],
            result="", exit_code=1)
        assert info["error_type"] == fi.CREDENTIAL_UNAVAILABLE_ERROR_TYPE
        assert info["phase"] == fi.WORKSPACE_PHASE


class TestDeliveryAttribution:
    @pytest.mark.parametrize("text", [
        "error: failed to push some refs to 'https://gitcode.com/o/r.git'",
        "! [rejected] feat/issue-1 -> feat/issue-1 (non-fast-forward)",
        "! [remote rejected] feat/issue-1 -> feat/issue-1 (pre-receive hook declined)",
        "fatal: unable to push: remote end hung up",
    ])
    def test_push_failure_maps_to_delivery_phase(self, text):
        info = fi.failure_info_for_exit(errors=[text], result="", exit_code=1)
        assert info["phase"] == fi.DELIVERY_PHASE
        assert info["error_type"] == fi.DELIVERY_FAILED_ERROR_TYPE

    def test_credential_text_is_not_delivery(self):
        # 凭据/权限标记在别处归凭据/权限，不能在这里判成交付失败——否则与本 Issue
        # 「与 permission 区分」的目标相反。
        for text in (
            "fatal: could not read Username for 'https://gitcode.com'",
            "fatal: Authentication failed",
            "git@gitcode.com: Permission denied (publickey).",
        ):
            assert not fi.is_delivery_stage_error(text), text

    def test_structured_delivery_code_works_without_english_text(self):
        info = fi.failure_info_for_exit(
            errors=[{"error_code": fi.DELIVERY_FAILED_CODE,
                     "message": "推送被远端拒绝"}],
            result="", exit_code=1)
        assert info["phase"] == fi.DELIVERY_PHASE
        assert info["error_type"] == fi.DELIVERY_FAILED_ERROR_TYPE

    def test_four_entrypoints_all_collapse_push_failure(self):
        msg = "error: failed to push some refs to 'https://gitcode.com/o/r.git'"
        cases = [
            fi.finalize_failure_info(None, result=msg, exit_code=1),
            fi.fallback_failure_info(msg, exit_code=1),
            fi.failure_info_for_exit(None, msg, 1),
            fi.failure_info_for_cascade(result=msg, exit_code=1),
        ]
        for info in cases:
            assert info["error_type"] == fi.DELIVERY_FAILED_ERROR_TYPE, info
            assert info["phase"] == fi.DELIVERY_PHASE, info

    def test_plain_execution_error_stays_execution(self):
        info = fi.failure_info_for_exit(
            errors=["Traceback: KeyError: 'x'"], result="", exit_code=1)
        assert info["phase"] != fi.DELIVERY_PHASE
        assert info["error_type"] != fi.DELIVERY_FAILED_ERROR_TYPE

    def test_classify_root_cause_buckets_delivery(self):
        assert fi.classify_root_cause(
            {"error_type": fi.DELIVERY_FAILED_ERROR_TYPE,
             "phase": fi.DELIVERY_PHASE}) == "delivery"


class TestRepushArchivedBundle:
    def _repos(self, tmp_path):
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True,
                       capture_output=True)
        work = tmp_path / "work"
        subprocess.run(["git", "init", str(work)], check=True, capture_output=True)
        _git(work, "checkout", "-b", "main")
        _commit(work, "base.txt", "base", "base")
        _git(work, "remote", "add", "origin", str(origin))
        _git(work, "push", "-u", "origin", "main")
        _git(work, "checkout", "-b", "feat/issue-6778")
        head = _commit(work, "fix.txt", "fix", "fix: issue 6778")
        bundle = tmp_path / "worktree.bundle"
        _git(work, "bundle", "create", str(bundle), "HEAD")
        base = tmp_path / "base.git"
        subprocess.run(["git", "clone", "--bare", str(origin), str(base)],
                       check=True, capture_output=True)

        monkeypatch_vals = {
            "repo_base_dir": lambda repo_key: str(base),
            "latest_archived_bundle": lambda *a, **k: str(bundle),
            "clone_url_for": lambda repo_key: str(origin),
        }
        return origin, work, base, bundle, head, monkeypatch_vals

    def _patch(self, monkeypatch, vals):
        for name, fn in vals.items():
            monkeypatch.setattr(repogit, name, fn)

    def test_repush_creates_branch_then_is_idempotent(self, tmp_path, monkeypatch):
        origin, _work, _base, _bundle, head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        r1 = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r1["ok"] is True, r1
        assert r1["pushed"] is True and r1["already"] is False
        assert r1["branch"] == "feat/issue-6778"
        assert r1["head"] == head
        assert _git(origin, "rev-parse", "refs/heads/feat/issue-6778").stdout.strip() == head

        r2 = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r2["ok"] is True
        assert r2["already"] is True and r2["pushed"] is False

    def test_repush_refuses_non_fast_forward(self, tmp_path, monkeypatch):
        origin, work, _base, _bundle, _head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        # 远端 feat 分支与 bundle head 分叉：从共同基线另起一条提交链，强制改写远端。
        _git(work, "checkout", "main")
        _commit(work, "other.txt", "other", "diverged remote commit")
        _git(work, "push", "--force", "origin", "main:feat/issue-6778")
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r["ok"] is False
        assert r["code"] == "non_fast_forward"

    def test_repush_without_bundle(self, tmp_path, monkeypatch):
        monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(tmp_path))
        monkeypatch.setattr(repogit, "_is_git_dir", lambda path: True)
        monkeypatch.setattr(repogit, "latest_archived_bundle", lambda *a, **k: "")
        r = repogit.repush_archived_bundle("gitcode:o/r", 1, token="")
        assert r["ok"] is False
        assert r["code"] == "no_bundle"


def test_archive_notice_event_exposes_dirty_counts(monkeypatch):
    captured = {}

    def _append(**kw):
        captured.update(kw)
        return 1

    monkeypatch.setattr("src.domains.runtime.event_store.append_event", _append)
    repogit._record_workspace_archive_notice(
        "gitcode:o/r", 6778, "coding", "t_1", "/tmp/a.patch", 2, 3)
    assert captured["event_type"] == "workspace_archive"
    assert captured["payload"]["dirty_count"] == 2
    assert captured["payload"]["untracked_count"] == 3

    captured.clear()
    repogit._record_workspace_archive_notice(
        "gitcode:o/r", 6778, "coding", "t_1", "/tmp/a.patch", 0, 0)
    assert captured == {}

class TestRepushGuards:
    """repush 不得成为绕过统一推送入口的直推通道。"""

    def _repos(self, tmp_path):
        return TestRepushArchivedBundle()._repos(tmp_path)

    def _patch(self, monkeypatch, vals):
        TestRepushArchivedBundle()._patch(monkeypatch, vals)

    def test_refuses_protected_branch(self, tmp_path, monkeypatch):
        origin, _work, _base, _bundle, _head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="", branch="main")
        assert r["ok"] is False
        assert r["code"] == "branch_not_allowed"

    def test_dry_run_does_not_push(self, tmp_path, monkeypatch):
        origin, _work, _base, _bundle, head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="", dry_run=True)
        assert r["ok"] is True and r["code"] == "dry_run", r
        assert r["pushed"] is False and r["dry_run"] is True
        probe = subprocess.run(
            ["git", "-C", str(origin), "rev-parse", "refs/heads/feat/issue-6778"],
            capture_output=True, text=True)
        assert probe.returncode != 0, "dry-run 不得在远端建分支"

    def test_branch_lease_contention_blocks_push(self, tmp_path, monkeypatch):
        import contextlib

        origin, _work, _base, _bundle, _head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)

        @contextlib.contextmanager
        def _held(repo_key, branch):
            yield {"ok": False, "reason": "branch_locked",
                   "message": f"分支 {branch} 正被其它任务占用"}

        from src.domains.runtime.engine import branch_guard
        monkeypatch.setattr(branch_guard, "branch_lease", _held)
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r["ok"] is False and r["code"] == "branch_locked", r
        probe = subprocess.run(
            ["git", "-C", str(origin), "rev-parse", "refs/heads/feat/issue-6778"],
            capture_output=True, text=True)
        assert probe.returncode != 0, "租约被占用时不得推送"

    def test_remote_descendant_is_already(self, tmp_path, monkeypatch):
        origin, work, _base, _bundle, head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        _git(work, "checkout", "feat/issue-6778")
        _commit(work, "later.txt", "later", "later commit")
        _git(work, "push", "origin", "feat/issue-6778")
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r["ok"] is True and r["already"] is True, r
        assert r["pushed"] is False

    def test_remote_descendant_is_already_with_stale_lease(self, tmp_path, monkeypatch):
        # 租约 expected 非空且远端已前进到 bundle head 的后代：幂等判定必须先于 push
        # 守卫返回 already；若先跑 check_push_allowed 会以 remote_drift 阻断。
        origin, work, _base, _bundle, _head, vals = self._repos(tmp_path)
        self._patch(monkeypatch, vals)
        _git(work, "checkout", "feat/issue-6778")
        _commit(work, "later.txt", "later", "later commit")
        _git(work, "push", "origin", "feat/issue-6778")
        stale_sha = _git(work, "rev-parse", "main").stdout.strip()

        from src.domains.runtime.engine import branch_guard
        monkeypatch.setattr(
            branch_guard, "load_lease_state",
            lambda *a, **k: {"expected_remote_sha": stale_sha})
        r = repogit.repush_archived_bundle(
            "gitcode:o/r", 6778, agent_type="coding", token="")
        assert r["ok"] is True and r["already"] is True, r
        assert r["pushed"] is False


class TestStructuredDeliveryPersistence:
    def test_exit_persists_delivery_error_code(self):
        info = fi.failure_info_for_exit(
            errors=[{"error_code": fi.DELIVERY_FAILED_CODE, "message": "推送被拒绝"}],
            result="", exit_code=1)
        assert info["error_code"] == fi.DELIVERY_FAILED_CODE

    def test_finalize_and_cascade_use_structured_code_without_text(self):
        entry = {"error_code": fi.DELIVERY_FAILED_CODE, "message": "推送被拒绝"}
        final = fi.finalize_failure_info(None, exit_code=1, errors=[entry])
        cascade = fi.failure_info_for_cascade(exit_code=1, errors=[entry])
        for info in (final, cascade):
            assert info["phase"] == fi.DELIVERY_PHASE, info
            assert info["error_type"] == fi.DELIVERY_FAILED_ERROR_TYPE, info
            assert info["error_code"] == fi.DELIVERY_FAILED_CODE, info


class _FakeRepushCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_kw):
        return self

    def fetchone(self):
        return self._row


class _FakeRepushDb:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _FakeRepushCursor(self._row)


class TestRepushRoute:
    def _setup(self, monkeypatch, row, result=None, token="tok"):
        from src.domains.runtime.routes import issues as issues_routes
        monkeypatch.setattr(issues_routes, "_rt_db", _FakeRepushDb(row))
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.public.get_gitcode_token",
                            lambda **k: token)
        events = []
        monkeypatch.setattr("src.domains.runtime.event_store.append_event",
                            lambda **kw: events.append(kw) or 1)
        monkeypatch.setattr(repogit, "repush_archived_bundle",
                            lambda *a, **k: dict(result or {}))
        return issues_routes, events

    def test_unknown_issue_404(self, monkeypatch):
        from fastapi import HTTPException
        issues_routes, _ = self._setup(monkeypatch, None)
        with pytest.raises(HTTPException) as ei:
            issues_routes.repush_workspace(1, None, user={"username": "alice"})
        assert ei.value.status_code == 404

    def test_requires_repo_access_403(self, monkeypatch):
        from fastapi import HTTPException
        issues_routes, _ = self._setup(monkeypatch, ("gitcode:o/r", "6778"))
        monkeypatch.setattr(
            "src.api.deps.check_repo_access",
            lambda *a, **k: (_ for _ in ()).throw(HTTPException(
                status_code=403, detail={"code": 403, "message": "No permission"})))
        with pytest.raises(HTTPException) as ei:
            issues_routes.repush_workspace(1, None, user={"username": "alice"})
        assert ei.value.status_code == 403

    def test_guard_blocked_returns_409(self, monkeypatch):
        from fastapi import HTTPException
        issues_routes, _ = self._setup(
            monkeypatch, ("gitcode:o/r", "6778"),
            result={"ok": False, "code": "branch_not_allowed", "reason": "x"})
        with pytest.raises(HTTPException) as ei:
            issues_routes.repush_workspace(1, None, user={"username": "alice"})
        assert ei.value.status_code == 409
        assert ei.value.detail["repush_code"] == "branch_not_allowed"

    def test_success_writes_audit_and_reports_dry_run(self, monkeypatch):
        issues_routes, events = self._setup(
            monkeypatch, ("gitcode:o/r", "6778"),
            result={"ok": True, "code": "dry_run", "branch": "feat/issue-6778",
                    "head": "abc", "pushed": False, "already": False,
                    "dry_run": True, "mr": {}})
        res = issues_routes.repush_workspace(
            1, issues_routes._WorkspaceRepushBody(agent="coding", dry_run=True),
            user={"username": "alice"})
        assert res["status"] == "ok" and res["dry_run"] is True
        assert events and events[-1]["payload"]["action"] == "workspace_repush"
        assert events[-1]["payload"]["dry_run"] is True
        assert events[-1]["actor"] == "alice"
