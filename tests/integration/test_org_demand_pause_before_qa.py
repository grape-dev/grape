"""Issue #2270 E2E：需求下派在 coding 节点暂停，子任务全部收口后才触发 QA 聚合。

只读编排层验证：真实 DB + 真实 dispatch 状态机；VCS adapter mock。
- stream_end 自动交办到 org_dispatch：必须返回 wait_for_dispatch，不落聚合事件；
- 子任务全部 completed 后 sweep：生成且只生成一条 org_agg 事件（qa 真正出发）。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration

TARGET_A_KEY = "gitcode:issue2270/svc-a"
TARGET_B_KEY = "gitcode:issue2270/svc-b"
SCENE_A = "scene-2270-svc-a"
SCENE_B = "scene-2270-svc-b"


@pytest.fixture(autouse=True)
def _branch_stub(monkeypatch):
    from src.domains.mgmt.routes import org_repos

    monkeypatch.setattr(org_repos, "_repo_branch_names", lambda repo_key: ["main"])


@pytest.fixture
def posted_comments(monkeypatch):
    posted: list[tuple[int, str]] = []
    from src.domains.runtime.vcs.api_client import VcsApiClient

    def _fake_post(self, issue_number, body):
        posted.append((int(issue_number), body or ""))
        return {"ok": True}

    monkeypatch.setattr(VcsApiClient, "post_issue_comment", _fake_post)
    return posted


def _bootstrap(e2e, slug: str, issue_number: int) -> dict:
    e2e.create_org(slug)
    e2e.link_target_repo(TARGET_A_KEY, SCENE_A)
    e2e.link_target_repo(TARGET_B_KEY, SCENE_B)
    e2e.create_org_issue(number=issue_number, title="需求下派收口语义")
    resp = e2e.dispatch([TARGET_A_KEY, TARGET_B_KEY],
                        org_issue_number=issue_number)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _aggregate_events(dispatch_id: str) -> list[tuple]:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        return db.cursor().execute(
            "SELECT seq, status, idempotency_key FROM events "
            "WHERE event_type='a2a_event' AND idempotency_key LIKE ? "
            "ORDER BY seq", (f"org_agg:{dispatch_id}:%",),
        ).fetchall()


def test_dispatch_pauses_at_coding_until_all_children_closed(
        org_e2e, posted_comments):
    e2e = org_e2e
    body = _bootstrap(e2e, "issue2270-wait", 22700)
    dispatch_id = body["dispatch_id"]
    by_repo = {t["repo_key"]: t for t in body["targets"]}

    # 1) 子任务仍在跑：dispatch 节点 stream_end 自动交办必须暂停，不建 qa 事件
    from src.domains.runtime import auto_handoff

    res = auto_handoff.dispatch_next_node({
        "id": "t-2270-dispatch-wait",
        "repo_key": e2e.org_repo_key,
        "agent_type": "coding",
        "issue_id": f"#{22700}",
        "event_seq": 0,
    }, source="stream_end")
    assert res["status"] == "waiting", res
    assert res["reason"] == "wait_for_dispatch", res
    assert _aggregate_events(dispatch_id) == [], "子任务未收口不得触发 QA"

    # 2) 所有下派需求收口后 sweep：qa 聚合事件才真正出发，且只发一次
    for key in (TARGET_A_KEY, TARGET_B_KEY):
        e2e.complete_child_issue(key, by_repo[key]["child_issue_number"])
    e2e.sweep()

    events = _aggregate_events(dispatch_id)
    assert len(events) == 1, events
    assert events[0][1] == "queued", events

    detail = e2e.dispatch_detail(dispatch_id)
    assert detail["status"] == "completed", detail
    assert all(t["status"] == "completed" for t in detail["targets"])

    e2e.sweep()
    assert len(_aggregate_events(dispatch_id)) == 1, "重复 sweep 必须幂等"