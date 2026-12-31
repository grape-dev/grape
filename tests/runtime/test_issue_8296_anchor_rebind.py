from __future__ import annotations

import json
import subprocess

import pytest

from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _write_marker(repo_dir, **fields):
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / bg.WORKSPACE_MARKER_FILE).write_text(
        json.dumps(fields, ensure_ascii=False), encoding="utf-8")


def _marker(repo_dir):
    return json.loads((repo_dir / bg.WORKSPACE_MARKER_FILE).read_text(encoding="utf-8"))


def _capture_audit(monkeypatch):
    audits = []
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    return audits


def _capture_lease(monkeypatch):
    calls = []

    def _save(repo_key, head_branch, **fields):
        calls.append({"repo_key": repo_key, "head_branch": head_branch, **fields})
        return {"repo_key": repo_key, "head_branch": head_branch, **fields}

    monkeypatch.setattr(bg, "save_lease_state", _save)
    return calls


def test_closed_anchor_rebinds_fallback_branch_and_syncs_lease(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9001",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    calls = _capture_lease(monkeypatch)
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": True, "rejected": False, "state": "closed", "number": 9001,
        "head_ref": "feat/issue-5020-old", "base_ref": "dev-zrr", "reason": ""})

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO,
        remote_sha="a" * 40)

    assert verdict["checked"] is True
    assert verdict["ok"] is True
    assert verdict["reason"] == bg.REASON_ANCHOR_REBOUND
    assert verdict["anchor_reason"] == "anchor_pr_closed"
    assert verdict["head_ref"] == "feat/issue-5020"
    assert verdict["lease_synced"] is True

    marker = _marker(tmp_path)
    assert marker["pr_head_ref"] == "feat/issue-5020"
    assert marker["branch"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    assert bg.read_workspace_head_ref(str(tmp_path)) == ("ok", "feat/issue-5020")
    assert calls == [{"repo_key": REPO, "head_branch": "feat/issue-5020",
                      "pr_number": 0, "base_branch": "dev-zrr",
                      "expected_remote_sha": "a" * 40}]
    assert len(audits) == 1
    event, detail = audits[-1]
    assert event == "branch_guard_anchor_change"
    assert detail["anchor_action"] == "rebind"
    assert "fail_open" not in detail
    assert "allow_result" not in detail
    assert detail["repo_key"] == REPO
    assert detail["issue"] == "5020"
    assert detail["old_head_ref"] == "feat/issue-5020-old"
    assert detail["new_head_ref"] == "feat/issue-5020"
    assert detail["reason"] == "anchor_pr_closed"
    assert detail["lease_synced"] is True


def test_anchor_head_of_other_issue_unbinds_without_pr_query(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9002",
                  pr_head_ref="feat/issue-5055", branch="feat/issue-5055")

    def _unexpected_query(*args, **kwargs):
        raise AssertionError("other-issue anchor head must detach without PR query")

    monkeypatch.setattr(bg, "fetch_pr_state_by_number", _unexpected_query)
    calls = _capture_lease(monkeypatch)

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is True
    assert verdict["reason"] == bg.REASON_ANCHOR_REBOUND
    assert verdict["anchor_reason"] == "anchor_head_other_issue"
    assert verdict["head_ref"] == "feat/issue-5020"
    marker = _marker(tmp_path)
    assert marker["pr_head_ref"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    assert "feat/issue-5055" not in json.dumps(marker, ensure_ascii=False)
    assert bg.read_workspace_head_ref(str(tmp_path)) == ("ok", "feat/issue-5020")
    assert calls == [{"repo_key": REPO, "head_branch": "feat/issue-5020",
                      "pr_number": 0, "base_branch": "dev-zrr"}]

    second = bg.check_pushed_head_ref(
        "feat/issue-5055", str(tmp_path), repo_key=REPO)
    assert second["checked"] is True
    assert second["ok"] is False
    assert second["reason"] == bg.REASON_HEAD_REF_MISMATCH


def test_open_inflight_anchor_still_blocks_non_head_branch(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  pr_number="9003", pr_head_ref="feat/issue-5020",
                  branch="feat/issue-5020")
    _capture_lease(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": True, "rejected": False, "state": "open", "number": 9003,
        "head_ref": "feat/issue-5020", "base_ref": "dev", "reason": ""})

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020-pr-4219", str(tmp_path), repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert _marker(tmp_path)["pr_number"] == "9003"
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020"


def test_unverifiable_anchor_pr_query_keeps_mismatch_block(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  pr_number="9004", pr_head_ref="feat/issue-5020-old",
                  branch="feat/issue-5020-old")
    _capture_lease(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": None, "rejected": False, "state": "", "number": 9004,
        "head_ref": "", "base_ref": "", "reason": "pr_query_failed: timeout"})

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020-old"


def test_receive_pack_rebinds_closed_anchor(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9005",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    calls = _capture_lease(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": True, "rejected": False, "state": "closed", "number": 9005,
        "head_ref": "feat/issue-5020-old", "base_ref": "dev-zrr", "reason": ""})

    verdict = bg.check_receive_pack_refs(
        ["refs/heads/feat/5020-fix", "refs/heads/dev"], str(tmp_path),
        repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH

    verdict = bg.check_receive_pack_refs(
        ["refs/heads/feat/issue-5020"], str(tmp_path), repo_key=REPO)
    assert verdict["checked"] is True
    assert verdict["ok"] is True
    assert verdict["reason"] == bg.REASON_ANCHOR_REBOUND
    assert verdict["head_ref"] == "feat/issue-5020"
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020"
    assert calls[0]["head_branch"] == "feat/issue-5020"


def test_register_workspace_anchor_uploads_pr_anchor_and_lease(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9006",
                  pr_head_ref="feat/issue-5055", branch="feat/issue-5055")
    calls = _capture_lease(monkeypatch)

    out = bg.register_workspace_anchor(
        str(tmp_path), "feat/issue-5020", pr_number="9123",
        pr_head_sha="b" * 40, base_branch="dev-zrr",
        expected_remote_sha="c" * 40, repo_key=REPO)

    assert out["ok"] is True
    assert out["lease_synced"] is True
    marker = _marker(tmp_path)
    assert marker["pr_number"] == "9123"
    assert marker["pr_head_ref"] == "feat/issue-5020"
    assert marker["pr_head_sha"] == "b" * 40
    assert marker["pr_head_available"] is True
    assert calls == [{"repo_key": REPO, "head_branch": "feat/issue-5020",
                      "pr_number": 9123, "base_branch": "dev-zrr",
                      "expected_remote_sha": "c" * 40}]


def test_write_workspace_marker_clears_stale_anchor_on_reprepare(tmp_path):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  pr_number="9007", pr_head_ref="feat/issue-5055",
                  pr_head_sha="d" * 40, pr_head_available=True,
                  pr_head_head_check="verified", pr_head_hint="old anchor")

    repogit._write_workspace_marker(
        str(tmp_path), "5020", "coding", baseline="dev-zrr",
        branch="feat/issue-5020")

    marker = _marker(tmp_path)
    assert marker["branch"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    for key in ("pr_head_ref", "pr_head_sha", "pr_head_available",
                "pr_head_head_check", "pr_head_hint"):
        assert key not in marker


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content, branch=None):
    if branch:
        assert _git(["checkout", "-B", branch], str(src)).returncode == 0
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


@pytest.fixture
def src_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setattr(repogit, "_install_branch_guard_hook", lambda *a, **k: None)
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def test_ensure_worktree_unbinds_other_issue_anchor_head(src_repo, monkeypatch):
    other_sha = _commit(src_repo, "other.txt", "other issue\n",
                        branch="feat/issue-5055")
    _git(["checkout", "main"], str(src_repo))
    audits = _capture_audit(monkeypatch)
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": other_sha, "ref": "feat/issue-5055", "reason": ""})

    wt = repogit.ensure_issue_worktree(
        REPO, "coding", "5020", pr_number="9008", author_pr_head=True)

    assert wt
    assert wt.replace("\\", "/").endswith("/issues/5020/coding")
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5020"
    marker = repogit._read_workspace_marker(wt)
    assert marker["branch"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    assert "pr_head_ref" not in marker
    assert "pr_head_sha" not in marker
    unbind = [d for e, d in audits if e == "branch_guard_anchor_change"
              and d.get("anchor_action") == "unbind"]
    assert unbind, "expected anchor unbind audit"
    assert unbind[-1]["repo_key"] == REPO
    assert unbind[-1]["issue"] == "5020"
    assert unbind[-1]["old_head_ref"] == "feat/issue-5055"
    assert unbind[-1]["new_head_ref"] == ""
    assert unbind[-1]["reason"] == "anchor_head_other_issue"
    assert unbind[-1]["pr_number"] == "9008"


def test_anchor_query_403_keeps_mismatch_block(tmp_path, monkeypatch):
    from src.domains.runtime.vcs import api_client

    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  pr_number="9010", pr_head_ref="feat/issue-5020-old",
                  branch="feat/issue-5020-old")
    calls = _capture_lease(monkeypatch)

    class _Client:
        def get_pr(self, n):
            return {"error": "HTTP 403 forbidden", "status_code": 403,
                    "error_code": "forbidden"}

    monkeypatch.setattr(api_client, "create_client",
                        lambda repo_key, token="": _Client())

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO, token="t")

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert calls == []
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020-old"


def test_anchor_query_transient_retries_bounded_and_fails_closed(tmp_path, monkeypatch):
    from src.domains.runtime.vcs import api_client

    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  pr_number="9011", pr_head_ref="feat/issue-5020-old",
                  branch="feat/issue-5020-old")
    _capture_lease(monkeypatch)
    attempts = {"n": 0}

    class _Client:
        def get_pr(self, n):
            attempts["n"] += 1
            return {"error": "timed out", "error_code": "network_error"}

    monkeypatch.setattr(api_client, "create_client",
                        lambda repo_key, token="": _Client())
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO, token="t")

    assert attempts["n"] == 3
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020-old"


def test_head_ref_mismatch_message_interpolates_error_code():
    msg = bg._head_ref_mismatch_message("feat/a", "feat/b")
    assert f"[{bg.ERR_CODE_HEAD_REF_MISMATCH}]" in msg
    assert "[branch-head-ref-mismatch]" in msg


def test_receive_pack_batch_reject_does_not_rebind(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9012",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    calls = _capture_lease(monkeypatch)
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": True, "rejected": False, "state": "closed", "number": 9012,
        "head_ref": "feat/issue-5020-old", "base_ref": "dev-zrr", "reason": ""})

    verdict = bg.check_receive_pack_refs(
        ["refs/heads/feat/issue-5020", "refs/heads/dev"], str(tmp_path),
        repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert calls == []
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020-old"


def test_anchor_rebind_rolls_back_marker_on_lease_failure(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9013",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    monkeypatch.setattr(bg, "fetch_pr_state_by_number", lambda repo_key, pr_number, token="": {
        "found": True, "rejected": False, "state": "closed", "number": 9013,
        "head_ref": "feat/issue-5020-old", "base_ref": "dev-zrr", "reason": ""})

    def _fail(*args, **kwargs):
        raise RuntimeError("lease store unavailable")

    monkeypatch.setattr(bg, "save_lease_state", _fail)

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO)

    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    marker = _marker(tmp_path)
    assert marker["pr_number"] == "9013"
    assert marker["pr_head_ref"] == "feat/issue-5020-old"


def test_ensure_worktree_unbinds_closed_same_issue_anchor(src_repo, monkeypatch):
    same_sha = _commit(src_repo, "same.txt", "closed anchor\n",
                       branch="feat/issue-5020")
    _git(["checkout", "main"], str(src_repo))
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": same_sha, "ref": "feat/issue-5020", "state": "closed", "reason": ""})

    wt = repogit.ensure_issue_worktree(
        REPO, "coding", "5020", pr_number="9014", author_pr_head=True)

    assert wt
    assert wt.replace("\\", "/").endswith("/issues/5020/coding")
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5020"
    marker = repogit._read_workspace_marker(wt)
    assert marker["branch"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    assert "pr_head_ref" not in marker
    assert "pr_head_sha" not in marker


def test_ensure_worktree_missing_pr_state_keeps_pr_workstation(src_repo, monkeypatch):
    same_sha = _commit(src_repo, "same.txt", "missing state\n",
                       branch="feat/issue-5020")
    _git(["checkout", "main"], str(src_repo))
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": same_sha, "ref": "feat/issue-5020", "reason": ""})
    monkeypatch.setattr(repogit, "resolve_pr_state_from_api", lambda *a, **k: {
        "found": False, "error_class": "missing", "state": "", "number": 9019,
        "sha": "", "head_ref": "", "base_sha": "", "base_ref": "",
        "mergeable": None, "conflict_passed": None,
        "reason": "pr_query_rejected: not found"})

    wt = repogit.ensure_issue_worktree(
        REPO, "coding", "5020", pr_number="9019", delivery_sha=same_sha,
        author_pr_head=True)

    assert wt
    assert wt.replace("\\", "/").endswith("/issues/5020/pr-9019/coding")
    marker = repogit._read_workspace_marker(wt)
    assert marker["pr_number"] == "9019"


def _fake_cli_result(returncode, stdout="", stderr=""):
    import types
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_pre_push_cli_404_keeps_anchor_and_blocks(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9016",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    calls = _capture_lease(monkeypatch)
    invocations = []
    timeouts = []

    def _run(args, **kwargs):
        invocations.append(list(args))
        timeouts.append(kwargs.get("timeout"))
        return _fake_cli_result(
            148, "",
            'Error: HTTP 404: {"error_code":404,"error_code_name":"UN_KNOW",'
            '"error_message":"merge request not found"}')

    monkeypatch.setattr(repogit.subprocess, "run", _run)
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO)

    assert len(invocations) == 1
    assert timeouts == [8.0]
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    marker = _marker(tmp_path)
    assert marker["pr_head_ref"] == "feat/issue-5020-old"
    assert marker["pr_number"] == "9016"
    assert calls == []


def test_pre_push_cli_unclassified_error_stays_blocked(tmp_path, monkeypatch):
    _write_marker(tmp_path, issue_number="5020", agent="coding",
                  baseline="dev-zrr", pr_number="9017",
                  pr_head_ref="feat/issue-5020-old", branch="feat/issue-5020-old")
    _capture_lease(monkeypatch)
    invocations = []

    def _run(args, **kwargs):
        invocations.append(list(args))
        return _fake_cli_result(1, "", "Error: connection reset by peer")

    monkeypatch.setattr(repogit.subprocess, "run", _run)
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)

    verdict = bg.check_pushed_head_ref(
        "feat/issue-5020", str(tmp_path), repo_key=REPO)

    assert len(invocations) == 3
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert _marker(tmp_path)["pr_number"] == "9017"
    assert _marker(tmp_path)["pr_head_ref"] == "feat/issue-5020-old"


def test_ensure_worktree_unbinds_closed_anchor_with_delivery_sha(src_repo, monkeypatch):
    same_sha = _commit(src_repo, "same.txt", "closed anchor\n",
                       branch="feat/issue-5020")
    _git(["checkout", "main"], str(src_repo))

    def _unexpected_pr_head(*args, **kwargs):
        raise AssertionError("delivery_sha present, PR head lookup must not be used")

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _unexpected_pr_head)
    monkeypatch.setattr(repogit, "resolve_pr_state_from_api", lambda *a, **k: {
        "found": True, "error_class": "", "state": "closed", "number": 9018,
        "sha": same_sha, "head_ref": "feat/issue-5020", "base_sha": "",
        "base_ref": "main", "mergeable": None, "conflict_passed": None,
        "reason": ""})

    wt = repogit.ensure_issue_worktree(
        REPO, "coding", "5020", pr_number="9018", delivery_sha=same_sha,
        author_pr_head=True)

    assert wt
    assert wt.replace("\\", "/").endswith("/issues/5020/coding")
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5020"
    marker = repogit._read_workspace_marker(wt)
    assert marker["branch"] == "feat/issue-5020"
    assert marker["pr_number"] == ""
    assert "pr_head_ref" not in marker
    assert "pr_head_sha" not in marker


def test_pr_query_cli_timeout_env_override_and_floor(monkeypatch):
    calls = []

    def _run(args, **kwargs):
        calls.append(kwargs.get("timeout"))
        return _fake_cli_result(0, json.dumps({"number": 1, "state": "open"}), "")

    monkeypatch.setattr(repogit.subprocess, "run", _run)
    monkeypatch.delenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, raising=False)
    monkeypatch.setenv(repogit.PR_QUERY_CLI_TIMEOUT_ENV, "2.5")
    assert repogit._pr_query_cli_timeout_seconds() == 2.5
    repogit._query_pr_payload_via_cli(REPO, 1)
    assert calls == [2.5]

    monkeypatch.setenv(repogit.PR_QUERY_CLI_TIMEOUT_ENV, "0.01")
    assert repogit._pr_query_cli_timeout_seconds() == repogit.PR_QUERY_TIMEOUT_FLOOR_SECONDS
    monkeypatch.setenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, "0.05")
    assert repogit._pr_query_cli_timeout_seconds() == 0.05
    monkeypatch.setenv(repogit.PR_QUERY_CLI_TIMEOUT_ENV, "1.25")
    assert repogit._pr_query_cli_timeout_seconds() == 1.25
    monkeypatch.delenv(repogit.PR_QUERY_CLI_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, raising=False)
    assert repogit._pr_query_cli_timeout_seconds() == repogit.PR_QUERY_CLI_TIMEOUT_SECONDS


def test_pr_state_query_total_budget_env_override_and_floor(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    monkeypatch.delenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, raising=False)
    monkeypatch.delenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, raising=False)
    assert (repogit._pr_state_query_total_budget_seconds()
            == repogit.PR_STATE_QUERY_TOTAL_BUDGET_SECONDS)

    monkeypatch.setenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, "7.5")
    assert repogit._pr_state_query_total_budget_seconds() == 7.5

    monkeypatch.setenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, "0.01")
    assert (repogit._pr_state_query_total_budget_seconds()
            == repogit.PR_QUERY_TIMEOUT_FLOOR_SECONDS)
    monkeypatch.setenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, "0.05")
    assert repogit._pr_state_query_total_budget_seconds() == 0.05
    monkeypatch.setenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, "1.5")
    assert repogit._pr_state_query_total_budget_seconds() == 1.5

    monkeypatch.setenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, "not-a-number")
    assert (repogit._pr_state_query_total_budget_seconds()
            == repogit.PR_STATE_QUERY_TOTAL_BUDGET_SECONDS)
    assert any("PR_STATE_QUERY_TOTAL_BUDGET_SECONDS" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)

    # Behavioural guard: the env-configured budget bounds the retry loop.
    clock = [0.0]
    monkeypatch.setattr(repogit.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repogit.time, "sleep",
                        lambda dt: clock.__setitem__(0, clock[0] + dt))
    timeouts = []

    def _transport(repo_key, n, token="", use_cli=False, timeout=None):
        timeouts.append(timeout)
        clock[0] += max(0.0, float(timeout or 0.0))
        raise RuntimeError("upstream timed out")

    monkeypatch.setattr(repogit, "_pr_state_query_transport", _transport)
    monkeypatch.delenv(repogit.PR_QUERY_TIMEOUT_FLOOR_ENV, raising=False)
    monkeypatch.delenv(repogit.PR_QUERY_CLI_TIMEOUT_ENV, raising=False)
    monkeypatch.setenv(repogit.PR_STATE_QUERY_TOTAL_BUDGET_ENV, "1.0")
    out = repogit._empty_pr_state()
    out["number"] = 1
    res = repogit._fetch_pr_state_with_retries(
        out, REPO, 1, "", attempts=3, use_cli=True)
    assert res["error_class"] == "transient"
    assert timeouts == [1.0], f"预算应限制首轮超时并终止重试: {timeouts}"
    assert clock[0] <= 1.0
