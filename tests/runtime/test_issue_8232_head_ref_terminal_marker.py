import asyncio
import io
import json

from src.api import git_proxy as gp
from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine import repogit as rg


def _write_marker(repo_dir, **fields):
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / bg.WORKSPACE_MARKER_FILE).write_text(
        json.dumps(fields, ensure_ascii=False), encoding="utf-8")


def _read_marker(repo_dir):
    return json.loads(
        (repo_dir / bg.WORKSPACE_MARKER_FILE).read_text(encoding="utf-8"))


def test_check_pushed_head_ref_allows_new_branch_after_merge(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev", pr_head_available=True,
                  pr_head_sha="aaaa")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "merged", "number": 4977, "base": "dev"})
    verdict = bg.check_pushed_head_ref(
        "fix/issue-8214-context-view-migration", str(tmp_path),
        repo_key="gitcode:grape-dev/grape")
    assert verdict["checked"] is True
    assert verdict["ok"] is True
    assert verdict["reason"] == "pr_terminal"
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "dev"
    # check_* is read-only: marker untouched until the real push path applies cleanup
    assert _read_marker(tmp_path).get("pr_head_ref") == "dev"
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    marker = _read_marker(tmp_path)
    assert "pr_head_ref" not in marker
    assert "pr_head_sha" not in marker
    verdict2 = bg.check_pushed_head_ref(
        "fix/issue-8214-context-view-migration", str(tmp_path),
        repo_key="gitcode:grape-dev/grape")
    assert verdict2["ok"] is True
    assert verdict2["reason"] == "no_pr"


def test_check_pushed_head_ref_allows_new_branch_after_closed(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "closed", "number": 4977, "base": "dev"})
    verdict = bg.check_pushed_head_ref(
        "fix/issue-8214-context-view-migration", str(tmp_path),
        repo_key="gitcode:grape-dev/grape")
    assert verdict["ok"] is True
    assert verdict["reason"] == "pr_terminal"
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "feat/issue-4977"
    assert _read_marker(tmp_path).get("pr_head_ref") == "feat/issue-4977"
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_check_pushed_head_ref_still_blocks_when_pr_open(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "open", "number": 4219, "base": "dev"})
    verdict = bg.check_pushed_head_ref("feat/issue-7463-pr-4219", str(tmp_path),
                                       repo_key="gitcode:owner/repo")
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert "pr_head_ref" in _read_marker(tmp_path)


def test_check_pushed_head_ref_no_open_pr_allows(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")
    monkeypatch.setattr(bg, "fetch_pr_state", lambda rk, hr, token="": {})
    verdict = bg.check_pushed_head_ref("any-new-branch", str(tmp_path),
                                       repo_key="gitcode:owner/repo")
    assert verdict["ok"] is True
    assert verdict["reason"] == "no_open_pr"


def test_check_pushed_head_ref_fails_closed_on_pr_query_error(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")

    def _boom(rk, hr, token=""):
        raise bg.BranchGuardStateError(
            bg.REASON_CODE_RUNTIME_ERROR, "pr query failed", "RuntimeError")

    monkeypatch.setattr(bg, "fetch_pr_state", _boom)
    verdict = bg.check_pushed_head_ref("any-new-branch", str(tmp_path),
                                       repo_key="gitcode:owner/repo")
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == "pr_state_unavailable"


def test_check_receive_pack_refs_allows_new_branch_after_merge(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "merged", "number": 4977, "base": "dev"})
    verdict = bg.check_receive_pack_refs(
        ["refs/heads/fix/issue-8214-context-view-migration"], str(tmp_path),
        repo_key="gitcode:grape-dev/grape")
    assert verdict["checked"] is True
    assert verdict["ok"] is True
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "dev"
    assert _read_marker(tmp_path).get("pr_head_ref") == "dev"
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_check_receive_pack_refs_still_blocks_when_pr_open(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "open", "number": 4219, "base": "dev"})
    verdict = bg.check_receive_pack_refs(
        ["refs/heads/feat/issue-7463-pr-4219"], str(tmp_path),
        repo_key="gitcode:owner/repo")
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH


def test_check_receive_pack_refs_queries_pr_once_for_many_refs(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")
    calls = []

    def _fetch(rk, hr, token=""):
        calls.append(hr)
        return {"state": "merged", "number": 4977, "base": "dev"}

    monkeypatch.setattr(bg, "fetch_pr_state", _fetch)
    verdict = bg.check_receive_pack_refs(
        ["refs/heads/a", "refs/heads/b", "refs/heads/c"], str(tmp_path),
        repo_key="gitcode:grape-dev/grape")
    assert verdict["ok"] is True
    assert calls == ["dev"]
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "dev"
    assert _read_marker(tmp_path).get("pr_head_ref") == "dev"


def test_check_pushed_head_ref_reuses_terminal_cache(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")
    calls = []

    def _fetch(rk, hr, token=""):
        calls.append(hr)
        return {"state": "merged", "number": 4977, "base": "dev"}

    monkeypatch.setattr(bg, "fetch_pr_state", _fetch)
    cache = {}
    for branch in ("one", "two"):
        verdict = bg.check_pushed_head_ref(
            branch, str(tmp_path), repo_key="gitcode:grape-dev/grape",
            terminal_cache=cache)
        assert verdict["ok"] is True
        assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "dev"
    assert calls == ["dev"]


def test_check_push_allowed_merged_defers_marker_cleanup(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977", pr_head_available=True,
                  pr_head_sha="aaaa")
    verdict = bg.check_push_allowed(
        "gitcode:grape-dev/grape", "feat/issue-4977",
        pr_state="merged", pr_number=4977, base_branch="dev",
        repo_dir=str(tmp_path))
    assert verdict["allowed"] is False
    assert verdict["reason"] == "pr_merged"
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "feat/issue-4977"
    assert _read_marker(tmp_path).get("pr_head_ref") == "feat/issue-4977"
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_check_push_allowed_closed_defers_marker_cleanup(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977", pr_head_available=True,
                  pr_head_sha="aaaa")
    verdict = bg.check_push_allowed(
        "gitcode:grape-dev/grape", "feat/issue-4977",
        pr_state="closed", pr_number=4977, base_branch="dev",
        repo_dir=str(tmp_path))
    assert verdict["allowed"] is False
    assert verdict["reason"] == "pr_closed"
    assert verdict[bg.MARKER_PR_HEAD_CLEANUP_KEY] == "feat/issue-4977"
    assert _read_marker(tmp_path).get("pr_head_ref") == "feat/issue-4977"
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_check_push_allowed_merged_keeps_unrelated_marker(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-8888")
    verdict = bg.check_push_allowed(
        "gitcode:grape-dev/grape", "feat/issue-4977",
        pr_state="merged", pr_number=4977, base_branch="dev",
        repo_dir=str(tmp_path))
    assert verdict["allowed"] is False
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is False
    assert _read_marker(tmp_path).get("pr_head_ref") == "feat/issue-8888"


def test_clear_marker_keeps_other_workspace_fields(tmp_path):
    _write_marker(tmp_path, pr_head_ref="dev", pr_head_sha="aaaa",
                  workspace_identity={"head_sha": "bbbb"},
                  branch_delivered=True, issue_number="8232")
    verdict = {"marker_pr_head_cleanup": "dev"}
    assert bg.apply_marker_pr_head_cleanup(verdict, str(tmp_path)) is True
    marker = _read_marker(tmp_path)
    assert "pr_head_ref" not in marker
    assert marker["workspace_identity"] == {"head_sha": "bbbb"}
    assert marker["branch_delivered"] is True
    assert marker["issue_number"] == "8232"


def test_check_pushed_head_ref_without_repo_key_keeps_legacy_block(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    verdict = bg.check_pushed_head_ref("feat/issue-7463-pr-4219", str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH


def test_repush_dry_run_keeps_marker_and_real_push_applies_cleanup(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977")
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "merged", "number": 4977, "base": "dev"})
    monkeypatch.setattr(bg, "load_lease_state",
                        lambda rk, br: {"expected_remote_sha": "b" * 40})
    args = (str(tmp_path), "https://example.invalid/grape.git", "a" * 40,
            "feat/issue-4977", "", "vcs-token", "gitcode:grape-dev/grape")
    out, err = rg._repush_guarded_push(*args, dry_run=True)
    assert out is None
    assert err[0] == "guard_blocked"
    assert _read_marker(tmp_path).get("pr_head_ref") == "feat/issue-4977"
    out2, err2 = rg._repush_guarded_push(*args, dry_run=False)
    assert out2 is None
    assert err2[0] == "guard_blocked"
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_hook_main_applies_terminal_marker_cleanup(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="dev")
    monkeypatch.setattr(bg, "_hook_repo_dir", lambda: str(tmp_path))
    monkeypatch.setattr(bg, "_missing_hook_deps", list)
    monkeypatch.setattr(bg, "_mark_guard_checked", lambda: None)
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "merged", "number": 4977, "base": "dev"})
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_initial_expected", lambda *a, **k: "bbbb")
    monkeypatch.setattr(bg, "check_workflow_scope_push",
                        lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(bg, "_advise_workflow_scope_unknown", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "bbbb")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {})
    monkeypatch.setattr(bg, "record_pending_push", lambda *a, **k: None)
    stdin = io.StringIO(
        "refs/heads/fix/new-branch aaaa refs/heads/fix/new-branch bbbb\n")
    monkeypatch.setattr(bg.sys, "stdin", stdin)
    assert bg._hook_main(["gitcode:grape-dev/grape"]) == 0
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_git_proxy_receive_pack_passes_token_and_cleans_marker(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977")
    import src.domains.runtime.engine.service as svc
    monkeypatch.setattr(svc, "get_task", lambda task_id: {
        "id": task_id, "repo_key": "gitcode:owner/repo", "cwd": str(tmp_path)})
    tokens = []

    def _fetch(rk, hr, token=""):
        tokens.append(token)
        return {"state": "merged", "number": 4977, "base": "dev"}

    monkeypatch.setattr(bg, "fetch_pr_state", _fetch)
    user = {"session_kind": "worker", "session_key": "t_8232"}
    verdict = asyncio.run(gp._receive_pack_head_ref_check(
        user, "gitcode:owner/repo",
        ["refs/heads/fix/new-branch"], token="vcs-token"))
    assert verdict["blocked"] is False
    assert tokens == ["vcs-token"]
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_git_proxy_receive_pack_derives_token_from_workflow_probe(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-4977")
    import src.domains.runtime.engine.service as svc
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(svc, "get_task", lambda task_id: {
        "id": task_id, "repo_key": "gitcode:owner/repo", "cwd": str(tmp_path)})
    monkeypatch.setattr(mgmt_public, "workflow_probe_token",
                        lambda repo_key: "probe-token")
    tokens = []

    def _fetch(rk, hr, token=""):
        tokens.append(token)
        return {"state": "closed", "number": 4977, "base": "dev"}

    monkeypatch.setattr(bg, "fetch_pr_state", _fetch)
    user = {"session_kind": "worker", "session_key": "t_8232"}
    verdict = asyncio.run(gp._receive_pack_head_ref_check(
        user, "gitcode:owner/repo", ["refs/heads/fix/new-branch"]))
    assert verdict["blocked"] is False
    assert tokens == ["probe-token"]
    assert "pr_head_ref" not in _read_marker(tmp_path)


def test_fetch_pr_state_uses_vcs_api_token_when_present(monkeypatch):
    import src.domains.runtime.vcs.api_client as api_client
    captured = {}

    class _Client:
        def __init__(self, provider, token, owner, repo):
            captured.update(provider=provider, token=token,
                            owner=owner, repo=repo)

        def list_prs(self, state="all", head="", **kwargs):
            return [{"state": "merged", "number": 4977, "base": {"ref": "dev"},
                     "head": {"ref": head}}]

    monkeypatch.setattr(api_client, "VcsApiClient", _Client)
    pr = bg.fetch_pr_state("gitcode:grape-dev/grape", "feat/issue-4977",
                           token="vcs-token-xyz")
    assert captured["token"] == "vcs-token-xyz"
    assert captured["provider"] == "gitcode"
    assert pr["state"] == "merged"