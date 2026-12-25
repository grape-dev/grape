from unittest.mock import patch

import time

import pytest
from fastapi import HTTPException, Response

from src.api import git_repo_api
from src.api.git_repo_api import get_pull, list_pull_files, refresh_pull
from src.domains.runtime.vcs import pr_resync

_OLD = "f9cc2200000000000000000000000000000000aaaa"
_NEW = "92f0e9000000000000000000000000000000000000"


def _detail(ref="feat/issue-17", sha=_OLD, mergeable=False):
    return {
        "number": 17,
        "state": "open",
        "mergeable": mergeable,
        "head": {"ref": ref, "sha": sha},
        "base": {"ref": "main"},
        "mergeable_state": {},
    }


def _fake_vcs(branches=None, files=None, compare=None, commit_404=False,
              detail=None, calls=None):
    branches = _detail() if branches is None else branches
    files = [{"filename": "a.py", "patch": {"diff": "old-diff"}}] if files is None else files

    def _req(provider, method, url, token, body=None):
        if calls is not None:
            calls.append((method, url))
        if "/pulls/17/files" in url:
            return files
        if "/pulls/17" in url:
            return dict(detail if detail is not None else _detail())
        if "/compare/" in url:
            if compare is None:
                raise HTTPException(status_code=404, detail={"code": 404})
            return compare
        if "/branches" in url:
            return branches
        if "/commits" in url:
            if commit_404:
                raise HTTPException(status_code=404, detail={"code": 404})
            return []
        return {}

    return _req


@pytest.fixture(autouse=True)
def _clear_caches():
    pr_resync.clear_push_tips()
    pr_resync.clear_branch_tips()
    pr_resync.clear_pull_contexts()
    yield
    pr_resync.clear_push_tips()
    pr_resync.clear_branch_tips()
    pr_resync.clear_pull_contexts()



def test_push_branch_and_tip_gitcode_shape():
    payload = {"ref": "refs/heads/feat/issue-17", "after": _NEW}
    assert pr_resync.push_branch(payload) == "feat/issue-17"
    assert pr_resync.push_head_sha(payload) == _NEW


def test_push_branch_tag_ref_ignored():
    assert pr_resync.push_branch({"ref": "refs/tags/v1"}) == ""


def test_push_deletion_not_resync():
    payload = {"ref": "refs/heads/feat/issue-17", "after": "0" * 40}
    assert pr_resync.push_is_deletion(payload) is True
    assert pr_resync.push_requires_pr_resync(payload, _OLD) is False


def test_push_recreate_and_force_push_need_resync():
    payload = {"ref": "refs/heads/feat/issue-17", "after": _NEW}
    assert pr_resync.push_requires_pr_resync(payload, _OLD) is True
    assert pr_resync.push_requires_pr_resync(payload, "") is True
    assert pr_resync.push_requires_pr_resync(payload, _NEW) is False


def test_push_tip_cache_and_expiry(monkeypatch):
    out = pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/feat/issue-17", "after": _NEW})
    assert out["recorded"] is True
    assert pr_resync.push_tip("gitcode:o/hello", "feat/issue-17") == _NEW
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/feat/issue-17", "after": "0" * 40})
    assert pr_resync.push_tip("gitcode:o/hello", "feat/issue-17") == _NEW


def test_push_tip_ttl_lazy_and_fail_safe(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_PUSH_TIP_TTL", "not-a-number")
    assert pr_resync.push_tip_ttl_seconds() == 300.0
    monkeypatch.setenv("GRAPE_PR_PUSH_TIP_TTL", "-5")
    assert pr_resync.push_tip_ttl_seconds() == 300.0
    monkeypatch.setenv("GRAPE_PR_PUSH_TIP_TTL", "42")
    assert pr_resync.push_tip_ttl_seconds() == 42.0


def test_read_side_branch_and_context_cache():
    pr_resync.remember_branch_tip("gitcode:o/hello", "feat/x", _NEW)
    assert pr_resync.cached_branch_tip("gitcode:o/hello", "feat/x") == _NEW
    ctx = {"head_ref": "feat/x", "remote_sha": _NEW, "unknown": False}
    pr_resync.remember_pull_context("gitcode:o/hello", 17, ctx)
    assert pr_resync.cached_pull_context("gitcode:o/hello", 17)["remote_sha"] == _NEW



def test_head_sync_fields_mismatch_and_missing():
    mismatch = pr_resync.head_sync_fields(_OLD, _NEW, "feat/x", True)
    assert mismatch["head_stale_reason"] == "head_sha_mismatch"
    missing = pr_resync.head_sync_fields(_OLD, "", "feat/x", False)
    assert missing["head_stale_reason"] == "head_branch_missing"
    assert pr_resync.head_sync_fields(_OLD, _OLD, "feat/x", True) == {}


def test_apply_head_sync_overrides_head_sha():
    detail = _detail()
    out = pr_resync.apply_head_sync(detail, _NEW, "feat/issue-17", True)
    assert out["head"]["sha"] == _NEW
    assert out["head_sha_refreshed"] is True
    assert out["recorded_head_sha"] == _OLD
    assert out["stale"]["head_stale_reason"] == "head_sha_mismatch"



def test_head_sync_fields_cache_snapshot_is_provider_snapshot_stale():
    stale = pr_resync.head_sync_fields(_OLD, _NEW, "feat/x", True, tip_source="cache")
    assert stale["head_stale_reason"] == "provider_snapshot_stale"
    live = pr_resync.head_sync_fields(_OLD, _NEW, "feat/x", True, tip_source="branches")
    assert live["head_stale_reason"] == "head_sha_mismatch"
    same = pr_resync.head_sync_fields(_OLD, _OLD, "feat/x", True, tip_source="cache")
    assert same["head_stale_reason"] == "provider_snapshot_stale"


def test_apply_head_sync_cache_snapshot_keeps_recorded_head():
    detail = _detail()
    out = pr_resync.apply_head_sync(detail, _NEW, "feat/issue-17", True,
                                    tip_source="cache")
    assert out["head"]["sha"] == _OLD
    assert not out.get("head_sha_refreshed")
    assert out["not_resynced"] is True
    assert out["head_sha_source"] == "provider_snapshot_stale"
    assert out["recorded_head_sha"] == _OLD
    assert out["remote_head_sha"] == _NEW
    assert out["head_stale_reason"] == "provider_snapshot_stale"
    assert out["stale"]["head_stale_reason"] == "provider_snapshot_stale"


def test_apply_head_sync_push_tip_is_remote_branch_tip():
    detail = _detail()
    out = pr_resync.apply_head_sync(detail, _NEW, "feat/issue-17", True,
                                    tip_source="push")
    assert out["head"]["sha"] == _NEW
    assert out["head_sha_source"] == "remote_branch_tip"


def test_mark_head_unresolved_labels_tip_unresolved():
    detail = _detail()
    out = pr_resync.mark_head_unresolved(detail)
    assert out["not_resynced"] is True
    assert out["head_sha_source"] == "head_tip_unresolved"
    assert out["head_stale_reason"] == "head_tip_unresolved"
    assert out["recorded_head_sha"] == _OLD


def test_get_pull_cache_snapshot_confirmed_by_live_tip():
    _MID = "71c0de0000000000000000000000000000000000"
    pr_resync.remember_branch_tip("gitcode:o/hello", "feat/issue-17", _MID)
    branches = [{"name": "feat/issue-17", "commit": {"sha": _NEW}}]
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _NEW
    assert resp["head_sha_source"] == "remote_branch_tip"


def test_get_pull_cache_equal_recorded_still_backsources_live_tip():
    pr_resync.remember_branch_tip("gitcode:o/hello", "feat/issue-17", _OLD)
    branches = [{"name": "feat/issue-17", "commit": {"sha": _NEW}}]
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _NEW
    assert resp["head_sha_refreshed"] is True
    assert resp["head_sha_source"] == "remote_branch_tip"
    assert resp["stale"]["head_stale_reason"] == "head_sha_mismatch"


def test_get_pull_cache_snapshot_live_unavailable_is_labeled_stale():
    _MID = "71c0de0000000000000000000000000000000000"
    pr_resync.remember_branch_tip("gitcode:o/hello", "feat/issue-17", _MID)

    def _dead_vcs(provider, method, url, token, body=None):
        if "/pulls/17/files" in url:
            return [{"filename": "a.py", "patch": {"diff": "old-diff"}}]
        if "/pulls/17" in url:
            return _detail()
        raise Exception("provider unavailable")

    with patch.object(git_repo_api, "_vcs_req", _dead_vcs), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _dead_vcs), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _OLD
    assert resp["head_sha_source"] == "provider_snapshot_stale"
    assert resp["remote_head_sha"] == _MID
    assert resp["head_stale_reason"] == "provider_snapshot_stale"



def test_get_pull_resyncs_head_sha_to_remote_tip():
    branches = [{"name": "feat/issue-17", "commit": {"sha": _NEW}}]
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _NEW
    assert resp["head_sha_refreshed"] is True
    assert resp["stale"]["head_stale_reason"] == "head_sha_mismatch"
    assert "merge_readiness" in resp


def test_get_pull_missing_branch_warns_without_override():
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=[], commit_404=True)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=[], commit_404=True)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _OLD
    assert resp["stale"]["head_stale_reason"] == "head_branch_missing"


def test_get_pull_consistent_head_no_warning():
    branches = [{"name": "feat/issue-17", "commit": {"sha": _OLD}}]
    detail = _detail(sha=_OLD)
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches, detail=detail)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches, detail=detail)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert "stale" not in resp
    assert resp["head"]["sha"] == _OLD



def test_list_pull_files_stale_refreshes_diff_and_sets_headers():
    branches = [{"name": "feat/issue-17", "commit": {"sha": _NEW}}]
    compare = {"files": [{"filename": "a.py", "patch": {"diff": "new-diff"}}]}
    response = Response()
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches, compare=compare)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches, compare=compare)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = list_pull_files("o", "hello", 17, page=1, per_page=100,
                               user={"id": 1}, p="gitcode", response=response)
    assert isinstance(resp, dict)
    assert resp["files"][0]["diff"] == "new-diff"
    assert "_pagination" in resp
    assert response.headers["X-PR-Head-Stale"] == "true"
    assert response.headers["X-PR-Head-Stale-Reason"] == "head_sha_mismatch"
    assert response.headers["X-PR-Diff-Refreshed"] == "true"


def test_list_pull_files_consistent_keeps_envelope_shape():
    branches = [{"name": "feat/issue-17", "commit": {"sha": _OLD}}]
    detail = _detail(sha=_OLD)
    files = [{"filename": "a.py", "patch": {"diff": "same-diff"}}]
    response = Response()
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches, detail=detail, files=files)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches, detail=detail, files=files)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = list_pull_files("o", "hello", 17, page=1, per_page=100,
                               user={"id": 1}, p="gitcode", response=response)
    assert isinstance(resp, dict)
    assert resp["files"][0]["diff"] == "same-diff"
    assert "_pagination" in resp
    assert "X-PR-Head-Stale" not in response.headers



def test_refresh_pull_reports_and_resyncs():
    branches = [{"name": "feat/issue-17", "commit": {"sha": _NEW}}]
    compare = {"commits": [{"sha": _NEW}]}
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=branches, compare=compare)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=branches, compare=compare)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = refresh_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["refresh"]["refreshed"] is True
    assert resp["refresh"]["head_sha"] == _NEW
    assert resp["refresh"]["trigger"] == "manual"
    assert resp["refresh"]["commits_refreshed"] is True
    assert resp["refresh"]["commits"][0]["sha"] == _NEW
    assert resp["head"]["sha"] == _NEW
    assert resp["mergeable_source"] == "provider_snapshot_stale"
    assert "merge_readiness" in resp


def test_refresh_pull_branch_missing_is_not_refreshed():
    with patch.object(git_repo_api, "_vcs_req", _fake_vcs(branches=[], commit_404=True)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs(branches=[], commit_404=True)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = refresh_pull("o", "hello", 17, user={"id": 1}, p="gitcode")
    assert resp["refresh"]["refreshed"] is False
    assert resp["refresh"]["head_stale_before"]["head_stale_reason"] == "head_branch_missing"
    assert resp["refresh"]["commits_refreshed"] is False


def test_cache_max_entries_lazy_and_fail_safe(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "not-a-number")
    assert pr_resync._cache_max_entries() == 4096
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "-1")
    assert pr_resync._cache_max_entries() == 4096
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "7")
    assert pr_resync._cache_max_entries() == 7


def test_cache_lru_eviction_on_overflow(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "3")
    pr_resync.clear_push_tips()
    for i in range(4):
        pr_resync.note_push_event("gitcode:o/hello", {
            "ref": f"refs/heads/b{i}", "after": _NEW})
    assert pr_resync.push_tip("gitcode:o/hello", "b0") == ""
    for i in (1, 2, 3):
        assert pr_resync.push_tip("gitcode:o/hello", f"b{i}") == _NEW


def test_cache_read_refreshes_lru_order(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "2")
    pr_resync.clear_push_tips()
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/a", "after": _NEW})
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/b", "after": _NEW})
    assert pr_resync.push_tip("gitcode:o/hello", "a") == _NEW
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/c", "after": _NEW})
    assert pr_resync.push_tip("gitcode:o/hello", "a") == _NEW
    assert pr_resync.push_tip("gitcode:o/hello", "b") == ""


def test_cache_expired_keys_swept_on_insert(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "4096")
    monkeypatch.setenv("GRAPE_PR_PUSH_TIP_TTL", "1")
    pr_resync.clear_push_tips()
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/stale", "after": _NEW})
    with pr_resync._TIP_LOCK:
        pr_resync._TIPS._data["gitcode:o/hello|stale"] = (
            time.monotonic() - 1.0, _NEW)
    pr_resync.note_push_event("gitcode:o/hello", {
        "ref": "refs/heads/fresh", "after": _NEW})
    assert len(pr_resync._TIPS) == 1
    assert pr_resync.push_tip("gitcode:o/hello", "stale") == ""


def test_cache_branch_and_context_bounds_apply(monkeypatch):
    monkeypatch.setenv("GRAPE_PR_CACHE_MAX_ENTRIES", "2")
    pr_resync.clear_branch_tips()
    pr_resync.clear_pull_contexts()
    for i in range(3):
        pr_resync.remember_branch_tip("gitcode:o/hello", f"b{i}", _NEW)
        pr_resync.remember_pull_context("gitcode:o/hello", 10 + i,
                                        {"remote_sha": _NEW})
    assert len(pr_resync._BRANCH_TIPS) == 2
    assert len(pr_resync._CONTEXTS) == 2
