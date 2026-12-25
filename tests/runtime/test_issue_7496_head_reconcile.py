from __future__ import annotations

import subprocess

import pytest

from src.domains.runtime.engine import repogit, review_anchor
from src.api import git_repo_api

RK = "gitcode:owner/repo"
ISSUE = "7496"
_OLD = "a" * 40
_NEW = "b" * 40


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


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
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()




class TestReconcileHeadSources:

    def test_consistent_sources_pass_with_evidence_chain(self):
        out = review_anchor.reconcile_head_sources(
            _OLD, _OLD, current_sha=_OLD, tip_source="branch",
            read_at="2026-12-18T00:00:00+00:00")
        assert out["status"] == review_anchor.HEAD_RECONCILE_CONSISTENT
        assert out["pass"] is True
        assert out["authoritative_sha"] == _OLD
        ev = out["evidence"]
        assert ev["branch_tip_sha"] == _OLD
        assert ev["pulls_head_sha"] == _OLD
        assert ev["branch_tip_source"] == "branch"
        assert ev["pulls_head_source"] == "pulls.get:head.sha"
        assert ev["read_at"] == "2026-12-18T00:00:00+00:00"

    def test_recheck_reconciles_transient_snapshot(self):
        calls = {"n": 0}

        def _recheck():
            calls["n"] += 1
            return {"branch_tip_sha": _OLD, "pulls_head_sha": _OLD}

        out = review_anchor.reconcile_head_sources(
            _OLD, _NEW, current_sha=_OLD, recheck=_recheck)
        assert calls["n"] == 1
        assert out["status"] == review_anchor.HEAD_RECONCILE_CONSISTENT
        assert out["pass"] is True
        assert out["rechecked"] is True
        assert out["reason"] == "recheck_reconciled"
        assert out["evidence"]["pulls_head_sha"] == _OLD

    def test_pulls_snapshot_lag_passes_without_head_mismatch(self):
        out = review_anchor.reconcile_head_sources(
            _OLD, _NEW, current_sha=_OLD,
            recheck=lambda: {"branch_tip_sha": _OLD, "pulls_head_sha": _NEW})
        assert out["status"] == review_anchor.HEAD_RECONCILE_PULLS_LAG
        assert out["pass"] is True
        assert out["reason"] == "pulls_snapshot_lag"
        assert out["evidence"]["pulls_head_sha"] == _NEW

    def test_real_divergence_blocks(self):
        out = review_anchor.reconcile_head_sources(
            _NEW, _OLD, current_sha=_OLD,
            recheck=lambda: {"branch_tip_sha": _NEW, "pulls_head_sha": _OLD})
        assert out["status"] == review_anchor.HEAD_RECONCILE_DIVERGED
        assert out["pass"] is False

    def test_tip_unresolved_is_explicit_not_pass(self):
        out = review_anchor.reconcile_head_sources("", _OLD, current_sha=_OLD)
        assert out["status"] == review_anchor.HEAD_RECONCILE_TIP_UNRESOLVED
        assert out["pass"] is False
        assert out["reason"] == "branch_tip_unresolved"

    def test_pulls_missing_uses_tip_authority_with_evidence(self):
        out = review_anchor.reconcile_head_sources(_OLD, "", current_sha=_OLD)
        assert out["status"] == review_anchor.HEAD_RECONCILE_TIP_ONLY
        assert out["pass"] is True
        assert out["evidence"]["pulls_head_sha"] == ""




def _install_tip(monkeypatch, sha):
    monkeypatch.setattr(
        git_repo_api, "resolve_live_pr_head_tip",
        lambda repo_key, pr_number, token="": {"sha": sha, "ref": "main",
                                               "source": "branch"})


def _install_pulls(monkeypatch, sha):
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda repo_key, pr_number, token="", **kw: {
            "sha": sha, "ref": "main", "reason": ""})


def test_guard_passes_when_head_actual_matches_tip_but_pulls_lags(
        src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    _install_tip(monkeypatch, init_sha)
    _install_pulls(monkeypatch, _NEW)
    info: dict = {}
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, "", delivery_info=info, token="", pr_number="11769",
        repo_key=RK, delivery_sha=init_sha)
    assert res["aligned"] is True, res
    assert res["head_check"] == repogit.DELIVERY_HEAD_CHECK_VERIFIED, res
    assert res["head_reconcile"] == review_anchor.HEAD_RECONCILE_PULLS_LAG
    assert res["head_evidence"]["pulls_head_sha"] == _NEW
    assert repogit.worktree_head_sha(wt) == init_sha


def test_guard_blocks_true_divergence(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    _install_tip(monkeypatch, _NEW)
    _install_pulls(monkeypatch, init_sha)
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit._align_inspector_delivery(
            wt, base, ISSUE, "", delivery_info={}, token="", pr_number="11769",
            repo_key=RK, delivery_sha=init_sha)
    assert ei.value.reason == "delivery_head_diverged"
    assert repogit.worktree_head_sha(wt) == init_sha




def test_fallback_comment_distinguishes_divergence_from_lag():
    diverged = review_anchor.compose_fallback_comment(
        _OLD, _NEW, reason="delivery_head_diverged",
        evidence={"branch_tip_sha": _NEW, "pulls_head_sha": _OLD,
                  "branch_tip_source": "branch",
                  "pulls_head_source": "pulls.get:head.sha",
                  "read_at": "2026-12-18T00:00:00+00:00"})
    assert "真实分叉" in diverged
    assert _NEW in diverged and _OLD in diverged
    assert "对账时点" in diverged
    lag = review_anchor.compose_fallback_comment(
        _OLD, _NEW, reason="delivery_head_unrefreshable",
        evidence={"branch_tip_sha": _OLD, "pulls_head_sha": _NEW,
                  "read_at": "2026-12-18T00:00:00+00:00"})
    assert "真实分叉" not in lag
    assert "权威分支 tip sha" in lag