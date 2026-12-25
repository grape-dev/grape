from __future__ import annotations

import pytest

from src.api.a2a_skip_nodes import (
    collect_node_terminal_states,
    build_skipped_nodes_notice,
    compute_skipped_nodes,
)

NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "qa"},
    {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]


def test_completed_node_is_not_skipped():
    assert compute_skipped_nodes(NODES, "vod", "qa") == ["issue", "coding"]
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"issue"}) == ["coding"]
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"issue", "coding"}) == []


def test_running_node_is_not_skipped():
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"coding"}) == ["issue"]


def test_rollback_stays_empty_even_with_terminal_nodes():
    assert compute_skipped_nodes(
        NODES, "qa", "coding", terminal_nodes={"issue"}) == []


def test_notice_carries_seq_anchor_when_snapshot_kept():
    msg = build_skipped_nodes_notice(
        6455, "coding", ["issue"], scene_id="s", seq=928)
    assert "seq=928" in msg
    assert "以评论链为准" in msg


def test_notice_without_seq_keeps_original_shape():
    msg = build_skipped_nodes_notice(6455, "coding", ["issue"], scene_id="s")
    assert "seq=" not in msg
    assert "以评论链为准" not in msg


def test_collect_node_terminal_states_reads_completed_and_running(monkeypatch):
    calls = []

    def _fake_events(repo_key, **kw):
        calls.append(kw)
        if kw.get("event_types"):
            return [{"seq": 100}]
        return [
            {"agent_type": "issue", "status": "completed"},
            {"agent_type": "coding", "status": "running"},
            {"agent_type": "qa", "status": "failed"},
        ]

    monkeypatch.setattr(
        "src.domains.runtime.event_store.get_events", _fake_events)
    assert collect_node_terminal_states("repo", "6455") == {"issue", "coding"}
    terminal_call = next(c for c in calls if c.get("status"))
    assert terminal_call["after_seq"] == 100
    assert terminal_call["status"] == ("completed", "running")



REPO = "gitcode:test/issue6455-round"


@pytest.fixture()
def _round_repo():
    from src.kernel.session_manager import db, db_lock

    def _cleanup():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
            db.commit()

    _cleanup()
    yield
    _cleanup()


def test_collect_ignores_prior_round_terminal_states(_round_repo):
    from src.domains.runtime.event_store import append_event, get_events

    num = "#6455"
    append_event(REPO, "issue_opened", "opened", issue_id=num, agent_type="vod")
    append_event(REPO, "a2a_event", "issue done", issue_id=num,
                 agent_type="issue", status="completed")
    append_event(REPO, "a2a_event", "qa stuck", issue_id=num,
                 agent_type="qa", status="running")
    boundary_seq = append_event(REPO, "issue_opened", "reopened new round",
                                issue_id=num, agent_type="vod")
    append_event(REPO, "a2a_event", "issue running", issue_id=num,
                 agent_type="issue", status="running")
    append_event(REPO, "a2a_event", "coding done", issue_id=num,
                 agent_type="coding", status="completed")

    assert collect_node_terminal_states(REPO, "6455") == {"issue", "coding"}
    narrowed = get_events(REPO, issue_id=num, status=("completed", "running"),
                         after_seq=boundary_seq)
    assert {e["agent_type"] for e in narrowed} == {"issue", "coding"}


def test_collect_keeps_terminal_states_carried_across_cross_scene_handoff(
        _round_repo):
    from src.domains.runtime.event_store import append_event

    num = "#6455"
    append_event(REPO, "issue_opened", "opened", issue_id=num, agent_type="vod")
    append_event(REPO, "a2a_event", "issue done", issue_id=num,
                 agent_type="issue", status="completed")
    append_event(REPO, "cross_scene_handoff", "handoff to coding scene",
                 issue_id=num, agent_type="vod")

    terminal = collect_node_terminal_states(REPO, "6455")
    assert "issue" in terminal
    assert compute_skipped_nodes(NODES, "vod", "coding",
                                 terminal_nodes=terminal) == []


def test_notice_empty_when_no_skipped():
    assert build_skipped_nodes_notice(
        6455, "coding", [], scene_id="s", seq=928) == ""


def test_collect_reads_all_terminal_events_beyond_500_page(_round_repo):
    from src.domains.runtime.event_store import append_event

    num = "#6455"
    append_event(REPO, "issue_opened", "opened", issue_id=num, agent_type="vod")
    for i in range(50):
        append_event(REPO, "a2a_event", f"coding done {i}", issue_id=num,
                     agent_type="coding", status="completed")
    for i in range(500):
        append_event(REPO, "a2a_event", f"issue done {i}", issue_id=num,
                     agent_type="issue", status="completed")

    terminal = collect_node_terminal_states(REPO, "6455")
    assert "issue" in terminal, "第一页 issue 节点应被读取"
    assert "coding" in terminal, "第二页 coding 节点不得被分页截断漏读"
