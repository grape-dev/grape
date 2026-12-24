from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration

TARGET_A_KEY = "gitcode:issue2153/svc-a"
TARGET_B_KEY = "gitcode:issue2153/svc-b"
SCENE_TARGET_A = "scene-2153-svc-a"
SCENE_TARGET_B = "scene-2153-svc-b"


def test_org_pipeline_e2e_happy_path_and_partial_failed(org_e2e, monkeypatch):
    e2e = org_e2e

    e2e.create_org("issue2153-team")
    assert e2e.org_repo_key and e2e.org_scene_id

    e2e.link_target_repo(TARGET_A_KEY, SCENE_TARGET_A)
    e2e.link_target_repo(TARGET_B_KEY, SCENE_TARGET_B)
    linked = {row["repo_key"] for row in e2e.list_org_repos()}
    assert {TARGET_A_KEY, TARGET_B_KEY} <= linked

    e2e.create_org_issue()

    resp = e2e.dispatch([TARGET_A_KEY, TARGET_B_KEY])
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["status"] == "running", created
    by_repo = {t["repo_key"]: t for t in created["targets"]}
    assert set(by_repo) == {TARGET_A_KEY, TARGET_B_KEY}
    assert all(t["status"] == "running" for t in created["targets"])
    assert all(t["child_issue_number"] > 0 for t in created["targets"])

    child_a = by_repo[TARGET_A_KEY]["child_issue_number"]
    child_b = by_repo[TARGET_B_KEY]["child_issue_number"]
    assert {(rk, n) for rk, n in e2e.created_child_issues} == {
        (TARGET_A_KEY, child_a), (TARGET_B_KEY, child_b),
    }
    assert len(e2e.child_issue_rows(TARGET_A_KEY)) == 1
    assert len(e2e.child_issue_rows(TARGET_B_KEY)) == 1

    dispatch_id = created["dispatch_id"]

    e2e.complete_child_issue(TARGET_A_KEY, child_a)
    from src.domains.mgmt import org_dispatch

    original_timeout = org_dispatch.TARGET_TIMEOUT_SECONDS
    monkeypatch.setattr(org_dispatch, "TARGET_TIMEOUT_SECONDS", 0)
    e2e.sweep()
    partial = e2e.dispatch_detail(dispatch_id)
    assert partial["status"] == "partial_failed", partial
    partial_targets = {t["repo_key"]: t for t in partial["targets"]}
    assert partial_targets[TARGET_A_KEY]["status"] == "completed"
    assert partial_targets[TARGET_B_KEY]["status"] == "failed"
    assert "timeout" in partial_targets[TARGET_B_KEY]["error"]

    monkeypatch.setattr(org_dispatch, "TARGET_TIMEOUT_SECONDS", original_timeout)
    retry = e2e.client.post(
        f"/api/orgs/{e2e.org_id}/dispatches/{dispatch_id}/targets/{TARGET_B_KEY}/retry"
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["target"]["status"] == "running"
    assert retry.json()["target"]["child_issue_number"] == child_b

    e2e.complete_child_issue(TARGET_B_KEY, child_b)
    e2e.sweep()
    final = e2e.dispatch_detail(dispatch_id)
    assert final["status"] == "completed", final
    assert all(t["status"] == "completed" for t in final["targets"])
    assert len(e2e.created_child_issues) == 2


def test_repeat_dispatch_is_idempotent(org_e2e):
    e2e = org_e2e
    e2e.create_org("issue2153-idem")
    e2e.link_target_repo(TARGET_A_KEY, SCENE_TARGET_A)
    e2e.link_target_repo(TARGET_B_KEY, SCENE_TARGET_B)
    e2e.create_org_issue(number=21531, title="幂等组织需求")

    first = e2e.dispatch([TARGET_A_KEY, TARGET_B_KEY], org_issue_number=21531)
    assert first.status_code == 201, first.text
    first_body = first.json()
    dispatch_id = first_body["dispatch_id"]
    by_repo = {t["repo_key"]: t for t in first_body["targets"]}
    before_counts = {
        TARGET_A_KEY: len(e2e.child_issue_rows(TARGET_A_KEY)),
        TARGET_B_KEY: len(e2e.child_issue_rows(TARGET_B_KEY)),
    }
    assert before_counts == {TARGET_A_KEY: 1, TARGET_B_KEY: 1}

    busy = e2e.dispatch([TARGET_B_KEY, TARGET_A_KEY], org_issue_number=21531)
    assert busy.status_code == 409, busy.text
    assert busy.json()["detail"]["error_code"] == "DISPATCH_IN_PROGRESS"
    assert len(e2e.created_child_issues) == 2

    for key in (TARGET_A_KEY, TARGET_B_KEY):
        e2e.complete_child_issue(key, by_repo[key]["child_issue_number"])
    e2e.sweep()
    assert e2e.dispatch_detail(dispatch_id)["status"] == "completed"

    again = e2e.dispatch([TARGET_B_KEY, TARGET_A_KEY], org_issue_number=21531)
    assert again.status_code == 200, again.text
    again_body = again.json()
    assert again_body["dispatch_id"] == dispatch_id
    assert {t["repo_key"] for t in again_body["targets"]} == {TARGET_A_KEY, TARGET_B_KEY}
    after_counts = {
        TARGET_A_KEY: len(e2e.child_issue_rows(TARGET_A_KEY)),
        TARGET_B_KEY: len(e2e.child_issue_rows(TARGET_B_KEY)),
    }
    assert after_counts == before_counts
    assert len(e2e.created_child_issues) == 2


def test_cancel_dispatch_cancels_children(org_e2e):
    e2e = org_e2e
    e2e.create_org("issue2153-cancel")
    e2e.link_target_repo(TARGET_A_KEY, SCENE_TARGET_A)
    e2e.link_target_repo(TARGET_B_KEY, SCENE_TARGET_B)
    e2e.create_org_issue(number=21532, title="取消组织需求")

    created = e2e.dispatch([TARGET_A_KEY, TARGET_B_KEY], org_issue_number=21532)
    assert created.status_code == 201, created.text
    dispatch_id = created.json()["dispatch_id"]

    resp = e2e.client.post(f"/api/orgs/{e2e.org_id}/dispatches/{dispatch_id}/cancel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled", resp.json()

    detail = e2e.dispatch_detail(dispatch_id)
    assert detail["status"] == "cancelled", detail
    assert all(t["status"] == "cancelled" for t in detail["targets"])
    for key in (TARGET_A_KEY, TARGET_B_KEY):
        rows = e2e.child_issue_rows(key)
        assert len(rows) == 1
        assert rows[0][1] == "cancelled"
