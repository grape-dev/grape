from unittest.mock import patch

import pytest
from fastapi import HTTPException

from src.api import git_repo_api
from src.api.git_repo_api import PRMergeBody, get_pull, merge_pull, refresh_pull
from src.api.merge_readiness import evaluate_merge_readiness


def _detail(mergeable=True, can_merge_check=True, reviewers_passed=True,
            required_count=1, approval_reviewers=None):
    return {
        "number": 1340,
        "head": {"sha": "reviewed-abc"},
        "mergeable": mergeable,
        "can_merge_check": can_merge_check,
        "approval_reviewers": [] if approval_reviewers is None else approval_reviewers,
        "mergeable_state": {
            "approval_reviewers_required_passed": reviewers_passed,
            "approval_approvers_required_passed": True,
            "approval_approvers_result": 2,
            "merge_request_switch": {
                "review_mode": "approval",
                "merge_method": "ff",
                "approval_required_reviewers_count": required_count,
            },
        },
    }



def test_pr_1340_combo_pending_review_with_missing_items():
    r = evaluate_merge_readiness(_detail(mergeable=True, can_merge_check=False,
                                         reviewers_passed=False, required_count=1,
                                         approval_reviewers=[]))
    assert r["ready"] is False
    assert r["verdict"] == "not_mergeable"
    assert r["label"] == "待评审/不可合入"
    codes = [m["code"] for m in r["missing"]]
    assert "can_merge_check" in codes
    assert "approval_reviewers_required_passed" in codes
    assert "reviewers_not_assigned" in codes
    assert "待指定评审人" in r["summary"]


def test_all_true_is_ready():
    r = evaluate_merge_readiness(_detail(approval_reviewers=[{"login": "alice"}]))
    assert r["ready"] is True
    assert r["verdict"] == "ready"
    assert r["label"] == "可合入"
    assert r["missing"] == []


def test_reviewers_empty_and_count_ge_1_always_pending():
    for count in (1, 2):
        r = evaluate_merge_readiness(_detail(reviewers_passed=False,
                                             required_count=count,
                                             approval_reviewers=[]))
        assert r["ready"] is False
        assert r["verdict"] == "pending_review"
        assert "reviewers_not_assigned" in [m["code"] for m in r["missing"]]
        assert "待指定评审人" in r["summary"]


def test_count_zero_skips_reviewer_check():
    r = evaluate_merge_readiness(_detail(reviewers_passed=False, required_count=0,
                                         approval_reviewers=[]))
    assert r["ready"] is True
    assert r["verdict"] == "ready"


def test_missing_can_merge_check_not_ready_with_warning():
    d = _detail()
    d.pop("can_merge_check")
    r = evaluate_merge_readiness(d)
    assert r["ready"] is False
    assert "can_merge_check" in [m["code"] for m in r["missing"]]
    assert r["warnings"]


def test_wrong_field_path_does_not_silently_pass():
    d = _detail()
    d.pop("can_merge_check")
    d["mergeable_state"]["can_merge_check"] = True
    r = evaluate_merge_readiness(d)
    assert r["ready"] is False
    assert "can_merge_check" in [m["code"] for m in r["missing"]]


def test_missing_mergeable_not_ready_with_warning():
    d = _detail()
    d.pop("mergeable")
    r = evaluate_merge_readiness(d)
    assert r["ready"] is False
    assert r["verdict"] == "not_mergeable"
    assert "mergeable" in [m["code"] for m in r["missing"]]
    assert any("mergeable 字段缺失" in w for w in r["warnings"])


def test_missing_reviewers_count_not_ready_with_warning():
    d = _detail()
    d["mergeable_state"]["merge_request_switch"].pop(
        "approval_required_reviewers_count")
    r = evaluate_merge_readiness(d)
    assert r["ready"] is False
    assert "approval_required_reviewers_count" in [m["code"] for m in r["missing"]]
    assert any("approval_required_reviewers_count 字段缺失" in w for w in r["warnings"])


@pytest.mark.parametrize("bad_count", ["1", 1.5, True, {"n": 1}])
def test_invalid_reviewers_count_not_ready_with_warning(bad_count):
    d = _detail()
    d["mergeable_state"]["merge_request_switch"][
        "approval_required_reviewers_count"] = bad_count
    r = evaluate_merge_readiness(d)
    assert r["ready"] is False
    assert "approval_required_reviewers_count" in [m["code"] for m in r["missing"]]
    assert any("取值非法" in w for w in r["warnings"])


def test_schema_all_missing_gitcode_is_not_mergeable():
    r = evaluate_merge_readiness({"number": 1340})
    assert r["ready"] is False
    assert r["verdict"] == "not_mergeable"
    codes = [m["code"] for m in r["missing"]]
    assert {"mergeable", "can_merge_check", "approval_required_reviewers_count"} <= set(codes)
    assert r["warnings"]


def test_schema_all_missing_non_gitcode_is_unknown():
    r = evaluate_merge_readiness({"number": 1340}, "github")
    assert r["verdict"] == "unknown"
    assert r["ready"] is False


def test_non_gitcode_provider_is_unknown():
    r = evaluate_merge_readiness(_detail(), "github")
    assert r["verdict"] == "unknown"
    assert r["ready"] is False



def test_terminal_merged_with_missing_merge_fields_is_merged():
    d = _detail(mergeable=False)
    d.pop("can_merge_check")
    d["state"] = "merged"
    r = evaluate_merge_readiness(d)
    assert r["verdict"] == "merged"
    assert r["label"] == "已合并"
    assert r["ready"] is True
    assert r["missing"] == []
    assert {"mergeable", "can_merge_check", "approval_reviewers"} <= set(r["fields"])


def test_terminal_closed_with_missing_merge_fields_is_closed():
    d = _detail(mergeable=False)
    d.pop("can_merge_check")
    d["state"] = "closed"
    r = evaluate_merge_readiness(d)
    assert r["verdict"] == "closed"
    assert r["label"] == "已关闭"
    assert r["ready"] is False
    assert r["missing"] == []
    assert "待评审/不可合入" not in r["summary"]


@pytest.mark.parametrize("patch", [
    {"state": "  MERGED  "},
    {"state": " Closed "},
    {"state": "open", "merged": True},
    {"state": "open", "merged_at": "2026-12-28T10:00:00Z"},
    {"state": "", "merged_by": {"login": "alice"}},
])
def test_terminal_state_normalization_and_merged_evidence(patch):
    d = {"number": 1340, **patch}
    r = evaluate_merge_readiness(d)
    assert r["verdict"] in ("merged", "closed")
    assert r["missing"] == []
    assert r["ready"] is (r["verdict"] == "merged")


def test_non_terminal_open_still_reports_missing_fields():
    d = {"number": 1340, "state": "open", "mergeable": False}
    r = evaluate_merge_readiness(d)
    assert r["verdict"] == "not_mergeable"
    assert r["ready"] is False
    codes = [m["code"] for m in r["missing"]]
    assert "mergeable" in codes and "can_merge_check" in codes


def test_get_pull_terminal_merged_payload_is_complete():
    detail = _terminal_detail("merged")
    with patch.object(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail)), \
            patch("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 1340, user={"id": 1}, p="gitcode")
    mr = resp["merge_readiness"]
    assert mr["verdict"] == "merged"
    assert mr["label"] == "已合并"
    assert mr["ready"] is True
    assert mr["missing"] == []
    assert mr["warnings"] == []


def test_get_pull_terminal_closed_payload_not_blocking_label():
    detail = _terminal_detail("closed")
    with patch.object(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail)), \
            patch("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 1340, user={"id": 1}, p="gitcode")
    mr = resp["merge_readiness"]
    assert mr["verdict"] == "closed"
    assert mr["label"] == "已关闭"
    assert mr["ready"] is False
    assert mr["missing"] == []
    assert "待评审/不可合入" not in mr["summary"]


def test_refresh_pull_terminal_matches_get_pull():
    detail = _terminal_detail("merged")
    with patch.object(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail)), \
            patch("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = refresh_pull("o", "hello", 1340, user={"id": 1}, p="gitcode")
    mr = resp["merge_readiness"]
    assert mr["verdict"] == "merged"
    assert mr["label"] == "已合并"
    assert mr["ready"] is True
    assert mr["missing"] == []
    assert resp["refresh"]["refreshed"] is False


def _terminal_detail(state):
    d = _detail(mergeable=False)
    d.pop("can_merge_check")
    d["state"] = state
    return d


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_merge_route_blocks_terminal_pr_without_upstream_merge(state):
    with pytest.raises(HTTPException) as exc:
        _merge_with(_terminal_detail(state))
    assert exc.value.status_code == 409
    gate = exc.value.detail["gate"]
    assert gate["phase"] == "pre_merge_readiness"
    assert gate["verdict"] == state
    assert gate["missing"] == []


def test_get_pull_attaches_merge_readiness():
    detail = _detail(mergeable=True, can_merge_check=False, reviewers_passed=False)
    with patch.object(git_repo_api, "_vcs_req", lambda *a, **k: dict(detail)), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: dict(detail)), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("o", "hello", 1340, user={"id": 1}, p="gitcode")
    assert resp["merge_readiness"]["ready"] is False
    assert resp["merge_readiness"]["label"] == "待评审/不可合入"
    assert "待指定评审人" in resp["merge_readiness"]["summary"]



_USER = {"id": 1, "username": "tester", "auth_type": "session_token"}


def _merge_with(detail, provider="gitcode"):
    calls = []

    def _fake_vcs_req(provider, method, url, token, body=None):
        calls.append((method, url))
        if method == "GET" and "/pulls/1340" in url:
            return dict(detail)
        if method == "POST" and "/comments" in url:
            return {"id": 9001, "note_id": 9001}
        if method == "GET" and "/comments/9001" in url:
            return {"id": 9001, "body": "verdict"}
        return {"merged": True, "sha": "abc"}

    with patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake_vcs_req), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.api.merge_gate.run_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.run_post_merge_gate", return_value={"decision": "passed"}), \
            patch("src.api.merge_gate.record_gate_log"):
        return merge_pull("o", "hello", 1340, PRMergeBody(), user=_USER, p=provider), calls


def test_merge_route_blocks_when_not_ready():
    with pytest.raises(HTTPException) as exc:
        _merge_with(_detail(mergeable=True, can_merge_check=False,
                            reviewers_passed=False, approval_reviewers=[]))
    assert exc.value.status_code == 409
    gate = exc.value.detail["gate"]
    assert gate["phase"] == "pre_merge_readiness"
    assert "reviewers_not_assigned" in [m["code"] for m in gate["missing"]]


def test_merge_route_schema_all_missing_blocks():
    with pytest.raises(HTTPException) as exc:
        _merge_with({"number": 1340})
    assert exc.value.status_code == 409
    gate = exc.value.detail["gate"]
    assert gate["phase"] == "pre_merge_readiness"
    assert gate["verdict"] == "not_mergeable"
    assert gate["missing"]


def test_merge_route_unknown_provider_fail_open():
    resp, calls = _merge_with(_detail(), provider="github")
    assert resp["merged"] is True and resp["sha"] == "abc"
    assert resp["landed_sha"] == "abc"
    assert any(m == "PUT" and url.endswith("/merge") for m, url in calls)


def test_merge_route_ready_passes():
    resp, calls = _merge_with(_detail(approval_reviewers=[{"login": "alice"}]))
    assert resp["merged"] is True and resp["sha"] == "abc"
    assert resp["landed_sha"] == "abc"
    assert any(m == "PUT" and url.endswith("/merge") for m, url in calls)
