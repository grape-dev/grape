"""Issue #6483：收口/停滞判定的「已交付」认定。

覆盖五条验收：
1. merged 且 merge commit 在基线祖先链 → 已交付；
2. merged 但基线不含该 commit → 待落地；
3. 仅 closed 未合入 → 不判已交付（照常补派）；
4. 同一 Issue 多 PR，命中已合入者即已交付；
5. 判定按 Issue 单次查询，多 finding 不产生 N+1。
"""
import subprocess

from src.api import patrol
from src.api import watchdog_redispatch_guard as guard
from src.domains.runtime import issue_closed_autoclose as autoclose


class _FakeClient:
    def __init__(self, prs):
        self._prs = prs
        self.calls = 0

    def list_prs(self, state="all", **kwargs):
        self.calls += 1
        assert state == "all"
        return self._prs


def _install_client(monkeypatch, prs):
    client = _FakeClient(prs)

    def _fake_client(repo_key):
        return client

    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client", _fake_client)
    return client


def _merged_pr(number, head, merge_sha):
    return {
        "number": number,
        "state": "merged",
        "merged_at": "2026-11-25T00:00:00Z",
        "head": {"ref": head},
        "diff_refs": {"head_sha": merge_sha, "base_sha": "base"},
        "title": f"feat(issue-314): pr {number}",
    }


class TestClassifyIssueDelivery:
    def test_merged_ancestor_is_delivered(self, monkeypatch):
        _install_client(monkeypatch, [_merged_pr(266, "feat/issue-314", "f4b261d2")])
        monkeypatch.setattr(
            autoclose, "_is_merge_commit_ancestor_of_baseline",
            lambda sha, baseline, repo_key="", repo_dir="": True)
        out = autoclose.classify_issue_delivery(
            "gitcode:owner/repo", 314, "weekly-mys")
        assert out["status"] == autoclose.DELIVERY_STATUS_DELIVERED

    def test_merged_not_in_baseline_is_pending_landing(self, monkeypatch):
        _install_client(monkeypatch, [_merged_pr(266, "feat/issue-314", "deadbeef")])
        monkeypatch.setattr(
            autoclose, "_is_merge_commit_ancestor_of_baseline",
            lambda sha, baseline, repo_key="", repo_dir="": False)
        out = autoclose.classify_issue_delivery(
            "gitcode:owner/repo", 314, "weekly-mys")
        assert out["status"] == autoclose.DELIVERY_STATUS_PENDING_LANDING

    def test_closed_not_merged_is_not_delivered(self, monkeypatch):
        _install_client(monkeypatch, [{
            "number": 266, "state": "closed", "head": {"ref": "feat/issue-314"},
            "title": "feat(issue-314): abandoned"}])
        out = autoclose.classify_issue_delivery(
            "gitcode:owner/repo", 314, "weekly-mys")
        assert out["status"] == autoclose.DELIVERY_STATUS_NOT_DELIVERED

    def test_multiple_prs_one_merged_ancestor_is_delivered(self, monkeypatch):
        _install_client(monkeypatch, [
            {"number": 100, "state": "closed", "head": {"ref": "feat/issue-314"},
             "title": "feat(issue-314): old"},
            _merged_pr(266, "feat/issue-314", "f4b261d2"),
            {"number": 300, "state": "open", "head": {"ref": "feat/issue-314"},
             "title": "feat(issue-314): new"},
        ])
        monkeypatch.setattr(
            autoclose, "_is_merge_commit_ancestor_of_baseline",
            lambda sha, baseline, repo_key="", repo_dir="": True)
        out = autoclose.classify_issue_delivery(
            "gitcode:owner/repo", 314, "weekly-mys")
        assert out["status"] == autoclose.DELIVERY_STATUS_DELIVERED

    def test_query_failure_is_unknown_not_undelivered(self, monkeypatch):
        _install_client(monkeypatch, {"error": "network"})
        out = autoclose.classify_issue_delivery(
            "gitcode:owner/repo", 314, "weekly-mys")
        assert out["status"] == autoclose.DELIVERY_STATUS_UNKNOWN


class TestMergeCommitAncestor:
    def test_real_git_ancestor_true_and_false(self, tmp_path):
        repo = str(tmp_path)

        def git(*args):
            return subprocess.run(
                ["git", "-C", repo, *args], capture_output=True, text=True, check=True)

        git("init", "-q", "-b", "weekly-mys")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (tmp_path / "a.txt").write_text("a")
        git("add", "a.txt")
        git("commit", "-q", "-m", "base")
        base = git("rev-parse", "HEAD").stdout.strip()
        git("checkout", "-q", "-b", "side")
        (tmp_path / "b.txt").write_text("b")
        git("add", "b.txt")
        git("commit", "-q", "-m", "side")
        git("checkout", "-q", "weekly-mys")
        git("merge", "-q", "--no-ff", "side", "-m", "merge")
        merge = git("rev-parse", "HEAD").stdout.strip()

        assert autoclose._is_merge_commit_ancestor_of_baseline(
            merge, "weekly-mys", repo_dir=repo) is True
        assert autoclose._is_merge_commit_ancestor_of_baseline(
            base, "weekly-mys", repo_dir=repo) is True
        assert autoclose._is_merge_commit_ancestor_of_baseline(
            "0" * 40, "weekly-mys", repo_dir=repo) is None


class TestPatrolFilterBounded:
    def test_same_issue_queries_once(self, monkeypatch):
        client = _install_client(monkeypatch, [
            _merged_pr(266, "feat/issue-314", "f4b261d2")])
        monkeypatch.setattr(
            autoclose, "_is_merge_commit_ancestor_of_baseline",
            lambda sha, baseline, repo_key="", repo_dir="": True)
        findings = [
            {"repo_key": "gitcode:owner/repo", "issue_id": "#314", "task_id": "a"},
            {"repo_key": "gitcode:owner/repo", "issue_id": "#314", "task_id": "b"},
            {"repo_key": "gitcode:owner/repo", "issue_id": "#314", "task_id": "c"},
        ]
        kept = patrol.filter_delivered_findings(
            findings, baseline_branch="weekly-mys")
        assert kept == []
        assert client.calls == 1

    def test_cross_issue_single_query(self, monkeypatch):
        client = _install_client(monkeypatch, [
            _merged_pr(266, "feat/issue-314", "f4b261d2"),
            _merged_pr(267, "feat/issue-315", "a1b2c3d4"),
        ])
        monkeypatch.setattr(
            autoclose, "_is_merge_commit_ancestor_of_baseline",
            lambda sha, baseline, repo_key="", repo_dir="": True)
        findings = [
            {"repo_key": "gitcode:owner/repo", "issue_id": "#314", "task_id": "a"},
            {"repo_key": "gitcode:owner/repo", "issue_id": "#315", "task_id": "b"},
        ]
        kept = patrol.filter_delivered_findings(
            findings, baseline_branch="weekly-mys")
        assert kept == []
        assert client.calls == 1

    def test_cross_issue_distinct_baseline_without_explicit(self, monkeypatch):
        """Same repo, two issues with different resolved baselines (no explicit
        baseline_branch) — each finding must use its own baseline, not the first
        issue's cached value (MR 3624 r3)."""
        _install_client(monkeypatch, [])

        def _fake_resolve(repo_key, issue_number, explicit="", payload=None):
            return "weekly-08" if str(issue_number) == "#314" else "weekly-09"

        def _fake_classify(repo_key, issue_id, baseline, prs=None):
            if baseline == "weekly-08":
                return {"status": autoclose.DELIVERY_STATUS_DELIVERED}
            return {"status": autoclose.DELIVERY_STATUS_NOT_DELIVERED}

        monkeypatch.setattr(
            autoclose, "resolve_delivery_baseline_branch", _fake_resolve)
        monkeypatch.setattr(
            autoclose, "classify_issue_delivery", _fake_classify)

        findings = [
            {"repo_key": "gitcode:owner/repo", "issue_id": "#314", "task_id": "a"},
            {"repo_key": "gitcode:owner/repo", "issue_id": "#315", "task_id": "b"},
        ]
        kept = patrol.filter_delivered_findings(findings)
        assert len(kept) == 1
        assert kept[0]["issue_id"] == "#315"

    def test_pr_merge_commit_reads_diff_refs(self):
        pr = _merged_pr(266, "feat/issue-314", "f4b261d2")
        assert autoclose._pr_merge_commit(pr) == "f4b261d2"


class TestWatchdogDeliveryGuard:
    def test_delivered_short_circuits_redispatch(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            guard, "resolve_pipeline_terminal_state",
            lambda *a, **k: {"terminal": False, "reason": "", "external_block": False,
                             "qa_passed": False, "matched_marker": ""})
        monkeypatch.setattr(
            guard, "_classify_delivery",
            lambda *a, **k: {"status": "delivered", "prs": [{"number": 266}]})
        monkeypatch.setattr(
            guard, "record_redispatch_skip",
            lambda *a, **k: recorded.append(a))
        out = guard.guard_watchdog_redispatch(
            "gitcode:owner/repo", "314", "coding",
            {"redispatch_mode": "watchdog", "context": "x",
             "baseline_branch": "weekly-mys"})
        assert out["terminal"] is True
        assert out["reason"] == guard.DELIVERY_TERMINAL_REASON
        assert out["delivery_status"] == "delivered"
        assert recorded