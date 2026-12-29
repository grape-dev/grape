
import asyncio
import io
import json

from src.api import git_proxy as gp
from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine.repogit import _issue_branch


def _write_marker(repo_dir, **fields):
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / bg.WORKSPACE_MARKER_FILE).write_text(
        json.dumps(fields, ensure_ascii=False), encoding="utf-8")


def test_issue_branch_prefers_pr_head_ref():
    assert _issue_branch("7463", "4219", "feat/issue-7463") == "feat/issue-7463"


def test_issue_branch_falls_back_when_head_ref_missing():
    assert _issue_branch("7463", "4219") == "feat/issue-7463-pr-4219"
    assert _issue_branch("7463", "4219", "  ") == "feat/issue-7463-pr-4219"


def test_issue_branch_without_pr_unchanged():
    assert _issue_branch("7463") == "feat/issue-7463"
    assert _issue_branch("7463", "") == "feat/issue-7463"


def test_check_pushed_head_ref_allows_matching_branch(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    verdict = bg.check_pushed_head_ref("feat/issue-7463", str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is True


def test_check_pushed_head_ref_blocks_derived_branch(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    verdict = bg.check_pushed_head_ref("feat/issue-7463-pr-4219", str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH
    assert "HEAD:refs/heads/feat/issue-7463" in verdict["message"]


def test_check_pushed_head_ref_ignores_non_pr_worktree(tmp_path):
    _write_marker(tmp_path, issue_number="7463", agent="coding")
    verdict = bg.check_pushed_head_ref("feat/issue-7463-pr-4219", str(tmp_path))
    assert verdict["checked"] is False
    assert verdict["ok"] is True


def test_check_pushed_head_ref_fail_closed_on_corrupt_marker(tmp_path):
    (tmp_path / bg.WORKSPACE_MARKER_FILE).write_text("{not-json", encoding="utf-8")
    verdict = bg.check_pushed_head_ref("any-branch", str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == "marker_unreadable"


def test_hook_main_blocks_mismatch_before_lease(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    monkeypatch.setattr(bg, "_hook_repo_dir", lambda: str(tmp_path))
    monkeypatch.setattr(bg, "_missing_hook_deps", list)
    monkeypatch.setattr(bg, "_mark_guard_checked", lambda: None)
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "open", "number": 4219, "base": "dev"})
    stdin = io.StringIO(
        "refs/heads/feat/issue-7463-pr-4219 aaaa refs/heads/feat/issue-7463-pr-4219 bbbb\n")
    monkeypatch.setattr(bg.sys, "stdin", stdin)
    assert bg._hook_main(["gitcode:owner/repo"]) == 1


def test_parse_receive_pack_refs_reads_commands():
    def pkt(payload: bytes) -> bytes:
        return f"{len(payload) + 4:04x}".encode() + payload

    header = (
        pkt(b"0000 aaaa refs/heads/feat/issue-7463-pr-4219\x00 report-status")
        + b"0000"
    )
    assert bg.parse_receive_pack_refs(header) == ["refs/heads/feat/issue-7463-pr-4219"]


def test_check_receive_pack_refs_blocks_mismatch(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    verdict = bg.check_receive_pack_refs(
        ["refs/heads/feat/issue-7463-pr-4219"], str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is False
    assert verdict["reason"] == bg.REASON_HEAD_REF_MISMATCH


def test_check_receive_pack_refs_allows_matching(tmp_path):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    verdict = bg.check_receive_pack_refs(["refs/heads/feat/issue-7463"], str(tmp_path))
    assert verdict["checked"] is True
    assert verdict["ok"] is True


def test_receive_pack_gate_blocks_and_skips(tmp_path, monkeypatch):
    _write_marker(tmp_path, pr_head_ref="feat/issue-7463")
    import src.domains.runtime.engine.service as svc
    monkeypatch.setattr(
        bg, "fetch_pr_state",
        lambda rk, hr, token="": {"state": "open", "number": 4219, "base": "dev"})

    monkeypatch.setattr(svc, "get_task", lambda task_id: {
        "id": task_id, "repo_key": "gitcode:owner/repo", "cwd": str(tmp_path)})
    user = {"session_kind": "worker", "session_key": "t_7463"}
    blocked = asyncio.run(gp._receive_pack_head_ref_check(
        user, "gitcode:owner/repo", ["refs/heads/feat/issue-7463-pr-4219"]))
    assert blocked["blocked"] is True
    allowed = asyncio.run(gp._receive_pack_head_ref_check(
        user, "gitcode:owner/repo", ["refs/heads/feat/issue-7463"]))
    assert allowed["blocked"] is False

    monkeypatch.setattr(svc, "get_task", lambda task_id: None)
    unknown = asyncio.run(gp._receive_pack_head_ref_check(
        user, "gitcode:owner/repo", ["refs/heads/anything"]))
    assert unknown["blocked"] is False