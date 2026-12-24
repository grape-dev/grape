"""Issue #7171：合入结果与 PR head 的一致性（landed_sha 口径）。

覆盖：发起快照取重读的源分支 tip、落树核对走真实 provider 的提交图/提交树形态、
未判定不记通过、block 模式阻断、事件载荷落树字段。
"""
from __future__ import annotations

import urllib.parse

import pytest
from fastapi import HTTPException

from src.api import git_repo_api
from src.api.git_repo_api import PRMergeBody, get_pull, merge_pull
from src.kernel.landed_sha import (
    evaluate_landed,
    evaluate_source_snapshot,
    event_landed_fields,
)

HEAD_OLD = "a" * 40
HEAD_NEW = "b" * 40
LANDED_OLD = "c" * 40
TREE_OLD = "1" * 40
TREE_NEW = "2" * 40

_USER = {"id": 1, "username": "tester", "auth_type": "session_token"}


# ---------------------------------------------------------------- 纯函数

def test_source_snapshot_uses_initiation_tip_and_flags_stale_recorded_head():
    r = evaluate_source_snapshot(HEAD_OLD, HEAD_NEW, "feat/issue-1")
    assert r["mismatch"] is True
    assert r["reason"] == "head_snapshot_stale"
    assert r["basis"] == HEAD_NEW, "落树基准必须是发起时刻重读的 tip"
    assert r["recorded_head_sha"] == HEAD_OLD
    assert r["source_branch_tip_sha"] == HEAD_NEW


def test_source_snapshot_aligned_has_no_mismatch():
    r = evaluate_source_snapshot(HEAD_NEW, HEAD_NEW)
    assert r["mismatch"] is False
    assert r["basis"] == HEAD_NEW


def test_source_snapshot_unresolved_tip_does_not_fake_pass():
    r = evaluate_source_snapshot(HEAD_OLD, "")
    assert r["mismatch"] is False
    assert r["unknown"] is True
    assert r["basis"] == HEAD_OLD
    assert r["reason"] == "source_tip_unresolved"


def test_landed_same_sha_matched():
    r = evaluate_landed(HEAD_NEW, HEAD_NEW)
    assert r["landed_sha_status"] == "matched"
    assert r["landed_sha_mismatch"] is False


def test_landed_tree_equal_is_equivalent_content():
    r = evaluate_landed(LANDED_OLD, HEAD_NEW, TREE_NEW, TREE_NEW)
    assert r["landed_sha_status"] == "tree_matched"
    assert r["landed_sha_mismatch"] is False


def test_landed_tree_different_alone_is_unverified():
    """提交树不同不单独判 mismatch：merge/squash/rebase 落树含前进的 base。"""
    r = evaluate_landed(LANDED_OLD, HEAD_NEW, TREE_OLD, TREE_NEW)
    assert r["landed_sha_status"] == "unverified"
    assert r["landed_sha_mismatch"] is False
    assert r["landed_sha"] == LANDED_OLD
    assert r["head_sha_at_merge"] == HEAD_NEW


def test_landed_contains_head_is_content_matched():
    r = evaluate_landed(LANDED_OLD, HEAD_NEW, relation="head_in_landed")
    assert r["landed_sha_status"] == "tree_matched"
    assert r["landed_sha_mismatch"] is False
    assert r["landed_sha_reason"] == "landed_contains_head"


def test_landed_older_than_head_is_mismatch_with_real_landed_sha():
    r = evaluate_landed(LANDED_OLD, HEAD_NEW, relation="landed_in_head")
    assert r["landed_sha_status"] == "mismatch"
    assert r["landed_sha_mismatch"] is True
    assert r["landed_sha"] == LANDED_OLD
    assert r["head_sha_at_merge"] == HEAD_NEW


def test_landed_tree_unreadable_is_unverified_not_matched():
    r = evaluate_landed(LANDED_OLD, HEAD_NEW, "", "")
    assert r["landed_sha_status"] == "unverified"
    assert r["landed_sha_mismatch"] is False
    assert r["landed_sha_reason"] == "tree_unresolved"


def test_landed_missing_sha_is_unknown():
    r = evaluate_landed("", HEAD_NEW)
    assert r["landed_sha_status"] == "unknown"
    assert r["landed_sha_reason"] == "landed_sha_unresolved"


# ---------------------------------------------------------------- 事件载荷

def _merged_payload(head=HEAD_OLD, merge_commit="", squash_commit="",
                    method=""):
    pr = {"number": 3870, "head": {"sha": head, "ref": "feat/issue-1"}}
    if merge_commit:
        pr["merge_commit_sha"] = merge_commit
    if squash_commit:
        pr["squash_commit_sha"] = squash_commit
    return {"pull_request": pr, "merge_method": method,
            "object_attributes": {"merge_method": method}}


def test_event_landed_fields_carry_landed_sha():
    f = event_landed_fields(_merged_payload(merge_commit=HEAD_OLD))
    assert f["landed_sha"] == HEAD_OLD
    assert f["head_sha_at_merge"] == HEAD_OLD
    assert f["landed_sha_mismatch"] is False
    assert f["landed_sha_status"] == "matched"


def test_event_landed_fields_extracts_dict_merge_commit():
    """provider 以对象返回 merge_commit 时取其中的 sha，不产出 str(dict)。"""
    payload = {"pull_request": {"head": {"sha": HEAD_NEW},
                                "merge_commit": {"sha": LANDED_OLD}},
               "merge_method": "merge"}
    f = event_landed_fields(payload)
    assert f["landed_sha"] == LANDED_OLD
    assert f["head_sha_at_merge"] == HEAD_NEW
    assert f["landed_sha_status"] == "unverified"


def test_event_landed_fields_ff_mismatch_is_explicit():
    f = event_landed_fields(_merged_payload(head=HEAD_NEW, merge_commit=LANDED_OLD,
                                            method="ff"))
    assert f["landed_sha"] == LANDED_OLD
    assert f["head_sha_at_merge"] == HEAD_NEW
    assert f["landed_sha_status"] == "mismatch"
    assert f["landed_sha_mismatch"] is True


def test_event_landed_fields_non_ff_sha_difference_is_unverified():
    f = event_landed_fields(_merged_payload(head=HEAD_NEW, squash_commit=LANDED_OLD,
                                            method="squash"))
    assert f["landed_sha"] == LANDED_OLD
    assert f["landed_sha_status"] == "unverified"
    assert f["landed_sha_mismatch"] is False


def test_event_landed_fields_object_sha_alone_is_not_matched():
    """只有 object_attributes.sha 时不能当 landed，否则与 head 同值假 matched。"""
    payload = {"object_attributes": {"sha": HEAD_OLD},
               "pull_request": {"head": {"sha": HEAD_OLD}}}
    f = event_landed_fields(payload)
    assert f["landed_sha"] == ""
    assert f["landed_sha_status"] == "unknown"
    assert f["landed_sha_reason"] == "landed_sha_unresolved"
    assert f["landed_sha_mismatch"] is False


# ---------------------------------------------------------------- 合入路径

def _detail(head_sha):
    return {
        "number": 3870,
        "head": {"sha": head_sha, "ref": "feat/issue-1"},
        "base": {"ref": "weekly-mys", "sha": "base" * 10},
        "mergeable": True,
        "can_merge_check": True,
        "approval_reviewers": [{"login": "alice"}],
        "mergeable_state": {
            "approval_reviewers_required_passed": True,
            "merge_request_switch": {"approval_required_reviewers_count": 1},
        },
    }


def _merge(monkeypatch, *, detail, tip_sha, landed_sha, landed_tree="",
           head_tree="", relation="", tip_fn=None):
    """走真实 merge_pull 路径；上游用 provider 形态响应驱动，不 mock 解析函数。"""
    calls = {"gate": [], "merge": 0, "compare": 0, "commits": 0}
    head_at_merge = tip_sha or detail["head"]["sha"]

    def _merge_base():
        if relation == "landed_in_head":
            return landed_sha
        if relation == "head_in_landed":
            return head_at_merge
        if relation == "diverged":
            return "d" * 40
        return ""

    def _fake_vcs_req(provider, method, url, token, body=None):
        if method == "PUT" and url.endswith("/merge"):
            calls["merge"] += 1
            return {"merged": True, "sha": landed_sha}
        if method == "GET" and "/compare/" in url:
            calls["compare"] += 1
            mb = _merge_base()
            return {"merge_base_commit": {"sha": mb} if mb else None,
                    "commits": [], "files": [], "truncated": 0}
        if method == "GET" and "/commits" in url:
            calls["commits"] += 1
            sha = urllib.parse.parse_qs(
                urllib.parse.urlparse(url).query).get("sha", [""])[0]
            tree = landed_tree if sha == landed_sha else head_tree
            return [{"sha": sha, "commit": {"tree": {"sha": tree}}}]
        raise AssertionError(f"unexpected upstream call {method} {url}")

    monkeypatch.setattr(git_repo_api, "_fetch_pull_detail",
                        lambda *a, **k: dict(detail))
    monkeypatch.setattr(git_repo_api, "_pre_merge_qa_gate", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_provider_branch_tip",
                        tip_fn or (lambda *a, **k: {
                            "exists": True, "sha": tip_sha, "source": "branch"}))
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._provider_branch_tip",
                        tip_fn or (lambda *a, **k: {
                            "exists": True, "sha": tip_sha, "source": "branch"}))
    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req)
    monkeypatch.setattr(git_repo_api, "_post_merge_verdict_comment",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(git_repo_api, "_merge_terminal_verdict",
                        lambda *a, **k: "pass")
    monkeypatch.setattr("src.api.merge_gate.run_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.run_post_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.record_gate_log",
                        lambda *a, **k: calls["gate"].append(a[2:5])
                        or None)
    return merge_pull("o", "hello", 3870, PRMergeBody(),
                      user=_USER, p="gitcode"), calls


def test_commit_relation_derives_from_gitcode_merge_base(monkeypatch):
    """GitCode compare 只有 merge_base_commit（无 ahead_by），按等值派生关系。"""
    for merge_base, expected in [
        (LANDED_OLD, "landed_in_head"),
        (HEAD_NEW, "head_in_landed"),
        ("d" * 40, "diverged"),
    ]:
        monkeypatch.setattr(
            git_repo_api, "_vcs_req",
            lambda *a, mb=merge_base, **k: {
                "merge_base_commit": {"sha": mb},
                "base_commit": {"sha": LANDED_OLD},
                "commits": [], "files": [], "truncated": 0})
        monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, mb=merge_base, **k: {
                "merge_base_commit": {"sha": mb},
                "base_commit": {"sha": LANDED_OLD},
                "commits": [], "files": [], "truncated": 0})
        assert git_repo_api._commit_relation(
            "gitcode", "o", "r", LANDED_OLD, HEAD_NEW, "tok") == expected


def test_commit_relation_unresolved_without_merge_base(monkeypatch):
    monkeypatch.setattr(git_repo_api, "_vcs_req",
                        lambda *a, **k: {"commits": [], "files": []})
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: {"commits": [], "files": []})
    assert git_repo_api._commit_relation(
        "gitcode", "o", "r", LANDED_OLD, HEAD_NEW, "tok") == ""


def test_commit_tree_sha_reads_tree_from_provider_commits(monkeypatch):
    monkeypatch.setattr(
        git_repo_api, "_vcs_req",
        lambda *a, **k: [{"sha": LANDED_OLD,
                         "commit": {"tree": {"sha": TREE_OLD}}}])
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: [{"sha": LANDED_OLD,
                         "commit": {"tree": {"sha": TREE_OLD}}}])
    assert git_repo_api._commit_tree_sha(
        "gitcode", "o", "r", LANDED_OLD, "tok") == TREE_OLD


def test_merge_stale_landed_snapshot_alarms_and_returns_real_landed_sha(monkeypatch):
    """快照早于 head：落树内容更旧 → mismatch，响应回传真实 landed_sha。"""
    resp, calls = _merge(
        monkeypatch, detail=_detail(HEAD_NEW), tip_sha=HEAD_NEW,
        landed_sha=LANDED_OLD, relation="landed_in_head")

    assert calls["merge"] == 1
    assert calls["compare"] == 1
    assert resp["landed_sha"] == LANDED_OLD
    assert resp["head_sha_at_merge"] == HEAD_NEW
    assert resp["landed_sha_status"] == "mismatch"
    assert resp["landed_sha_mismatch"] is True
    assert any(g[0] == "post_merge_landed_sha" and g[1] == "alarmed"
               for g in calls["gate"])


def test_merge_repush_uses_initiation_tip_and_records_mismatch(monkeypatch):
    """合入前源分支被重推：以发起时刻 tip 为落树基准，记录头快照偏差。"""
    resp, calls = _merge(
        monkeypatch, detail=_detail(HEAD_OLD), tip_sha=HEAD_NEW,
        landed_sha=HEAD_NEW, landed_tree=TREE_NEW, head_tree=TREE_NEW)

    assert resp["head_sha_at_merge"] == HEAD_NEW, "落树基准必须是重读的 tip"
    assert resp["recorded_head_sha"] == HEAD_OLD
    assert resp["source_branch_tip_sha"] == HEAD_NEW
    assert resp["source_snapshot_mismatch"] is True
    assert resp["landed_sha_status"] == "matched"
    assert any(g[0] == "pre_merge_landed_sha" and g[1] == "alarmed"
               for g in calls["gate"])


def test_merge_initiation_reprobes_live_tip_when_cached_snapshot(monkeypatch):
    """缓存快照不权威：合入发起回源实时 tip，不把落后快照当落树基准。"""
    calls = []

    def _tip(*a, **k):
        calls.append(k.get("use_cache", True))
        if k.get("use_cache") is False:
            return {"exists": True, "sha": HEAD_NEW, "source": "branch"}
        return {"exists": True, "sha": HEAD_OLD, "source": "cache"}

    resp, _ = _merge(
        monkeypatch, detail=_detail(HEAD_OLD), tip_sha=HEAD_NEW,
        landed_sha=HEAD_NEW, landed_tree=TREE_NEW, head_tree=TREE_NEW,
        tip_fn=_tip)

    assert calls == [True, False]
    assert resp["head_sha_at_merge"] == HEAD_NEW
    assert resp["source_snapshot_mismatch"] is True


def test_merge_tree_equal_records_passed(monkeypatch):
    """提交图分叉但两棵树相同 → tree_matched，合入日志记 passed。"""
    resp, calls = _merge(
        monkeypatch, detail=_detail(HEAD_NEW), tip_sha=HEAD_NEW,
        landed_sha=LANDED_OLD, relation="diverged",
        landed_tree=TREE_NEW, head_tree=TREE_NEW)

    assert calls["commits"] == 2
    assert resp["landed_sha_status"] == "tree_matched"
    assert any(g[0] == "post_merge_landed_sha" and g[1] == "passed"
               for g in calls["gate"])


def test_merge_unverified_is_not_recorded_passed(monkeypatch):
    """关系/树都无法判定 → unverified，不得记 passed。"""
    resp, calls = _merge(
        monkeypatch, detail=_detail(HEAD_NEW), tip_sha=HEAD_NEW,
        landed_sha=LANDED_OLD, relation="diverged")

    assert resp["landed_sha_status"] == "unverified"
    assert any(g[0] == "post_merge_landed_sha" and g[1] == "unverified"
               for g in calls["gate"])
    assert not any(g[0] == "post_merge_landed_sha" and g[1] == "passed"
                   for g in calls["gate"])


def test_merge_block_mode_stops_on_stale_head_snapshot(monkeypatch):
    """block 模式：发起快照失配 → 409，且不调用上游 merge。"""
    monkeypatch.setenv("GRAPE_MERGE_LANDED_SHA_MODE", "block")
    with pytest.raises(HTTPException) as exc:
        _merge(monkeypatch, detail=_detail(HEAD_OLD), tip_sha=HEAD_NEW,
               landed_sha=HEAD_NEW, landed_tree=TREE_NEW, head_tree=TREE_NEW)
    assert exc.value.status_code == 409
    assert exc.value.detail["gate"]["phase"] == "pre_merge_landed_sha"
    assert exc.value.detail["gate"]["reason"] == "head_snapshot_stale"


def test_merge_block_mode_stops_on_unresolved_tip(monkeypatch):
    """block 模式：源分支 tip 不可解析 → 409，不能放行未核对的落树。"""
    monkeypatch.setenv("GRAPE_MERGE_LANDED_SHA_MODE", "block")
    with pytest.raises(HTTPException) as exc:
        _merge(monkeypatch, detail=_detail(HEAD_OLD), tip_sha="",
               landed_sha=HEAD_OLD, landed_tree=TREE_OLD, head_tree=TREE_OLD)
    assert exc.value.status_code == 409
    assert exc.value.detail["gate"]["phase"] == "pre_merge_landed_sha"
    assert exc.value.detail["gate"]["reason"] == "source_tip_unresolved"


def test_pulls_get_gitcode_merged_detail_has_no_landed_sha(monkeypatch):
    """GitCode 已合并详情 merge_commit_sha/sha 均为 null：不伪造 landed_sha。"""
    detail = {**_detail(HEAD_OLD), "state": "merged",
              "merged_at": "2026-12-17T23:40:39+08:00",
              "merge_commit_sha": None, "sha": None}
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr(git_repo_api, "_backfill_pull_stats", lambda d, *a, **k: d)
    monkeypatch.setattr(git_repo_api, "_pull_head_context", lambda *a, **k: None)

    resp = get_pull("o", "hello", 3870, user=_USER, p="gitcode")
    assert "landed_sha" not in resp
    assert "landed_sha_mismatch" not in resp


def test_pulls_get_exposes_provider_landed_sha_object_form(monkeypatch):
    """provider 以对象返回落树提交（merge_commit.sha）时回显 landed_sha。"""
    detail = {**_detail(HEAD_OLD), "state": "merged",
              "merge_commit": {"sha": LANDED_OLD}}
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr(git_repo_api, "_backfill_pull_stats", lambda d, *a, **k: d)
    monkeypatch.setattr(git_repo_api, "_pull_head_context", lambda *a, **k: None)

    resp = get_pull("o", "hello", 3870, user=_USER, p="gitcode")
    assert resp["landed_sha"] == LANDED_OLD
    assert resp["head_sha_at_merge"] == HEAD_OLD
    # 详情/事件侧没有提交树，显式标 unverified，不当作一致。
    assert resp["landed_sha_status"] == "unverified"
    assert resp["landed_sha_mismatch"] is False


def test_pulls_get_landed_uses_recorded_head_before_resync(monkeypatch):
    """已合入详情的 head_sha_at_merge 取记录 head，不被 head 重同步换成当前 tip。"""
    detail = {**_detail(HEAD_OLD), "merged": True,
              "merge_commit": {"sha": LANDED_OLD}}
    ctx = {"head_ref": "feat/issue-1", "remote_sha": HEAD_NEW,
           "recorded_sha": HEAD_OLD, "branch_exists": True, "unknown": False,
           "stale": {}}
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail))
    monkeypatch.setattr(git_repo_api, "_backfill_pull_stats", lambda d, *a, **k: d)
    monkeypatch.setattr(git_repo_api, "_pull_head_context", lambda *a, **k: dict(ctx))
    monkeypatch.setattr(git_repo_api, "_refresh_mergeable_after_head_sync",
                        lambda *a, **k: a[5] if len(a) > 5 else k.get("detail"))

    resp = get_pull("o", "hello", 3870, user=_USER, p="gitcode")
    assert resp["head"]["sha"] == HEAD_NEW, "head 重同步仍把详情 head 换成当前 tip"
    assert resp["head_sha_at_merge"] == HEAD_OLD, \
        "landed 对账取合入时的记录 head，不随重同步分叉"
