"""Issue #6455：A2A 前向跳步提醒按节点本轮终态复核 skipped_nodes，快照带 seq 锚点。

Spec 验收要点：
- 同形态复现（节点在提醒生成后 12 秒内完成）时，提醒不再把该节点列为「本轮未执行」；
- 若保留快照语义，提醒文本显式带 seq 锚点与「以评论链为准」提示；
- 下游不因提醒重复派发节点或重复生成 Spec。
"""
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
    """issue 节点本轮已完成：不再列入 skipped（negative：issue/coding 都未完成时仍是跳过）。"""
    assert compute_skipped_nodes(NODES, "vod", "qa") == ["issue", "coding"]
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"issue"}) == ["coding"]
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"issue", "coding"}) == []


def test_running_node_is_not_skipped():
    """running 节点同样有产物在本轮：不列入 skipped。"""
    assert compute_skipped_nodes(
        NODES, "vod", "qa", terminal_nodes={"coding"}) == ["issue"]


def test_rollback_stays_empty_even_with_terminal_nodes():
    """回滚/重派方向不受终态复核影响：始终空。"""
    assert compute_skipped_nodes(
        NODES, "qa", "coding", terminal_nodes={"issue"}) == []


def test_notice_carries_seq_anchor_when_snapshot_kept():
    """保留快照语义时，文案带 seq 锚点与「以评论链为准」提示。"""
    msg = build_skipped_nodes_notice(
        6455, "coding", ["issue"], scene_id="s", seq=928)
    assert "seq=928" in msg
    assert "以评论链为准" in msg


def test_notice_without_seq_keeps_original_shape():
    """无 seq 锚点时保持原句式，不追加快照提示。"""
    msg = build_skipped_nodes_notice(6455, "coding", ["issue"], scene_id="s")
    assert "seq=" not in msg
    assert "以评论链为准" not in msg


def test_collect_node_terminal_states_reads_completed_and_running(monkeypatch):
    """终态复核：completed / running 事件的节点计入，failed 不计入，按轮次边界收窄。"""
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


# ===== 真 SQLite：旧轮终态不进入本轮 =====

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
    """重开新一轮后，上一轮 completed/残留 running 不得剔出本轮 skipped。"""
    from src.domains.runtime.event_store import append_event, get_events

    num = "#6455"
    # 旧轮：issue 完成、qa 残留 running，随后 Issue 重开进入新一轮。
    append_event(REPO, "issue_opened", "opened", issue_id=num, agent_type="vod")
    append_event(REPO, "a2a_event", "issue done", issue_id=num,
                 agent_type="issue", status="completed")
    append_event(REPO, "a2a_event", "qa stuck", issue_id=num,
                 agent_type="qa", status="running")
    boundary_seq = append_event(REPO, "issue_opened", "reopened new round",
                                issue_id=num, agent_type="vod")
    # 新一轮：issue 仍在跑、coding 已完成。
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
    """跨场景交办不截断已完成终态：节点仅在 handoff 前完成、之后未重跑，仍属本轮。

    复刻 Issue #6455 事件序：issue 在 cross_scene_handoff 前 completed，handoff 后
    vod→coding 复核时不得把它误列为 skipped。
    """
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
    """无跳步不发提醒。"""
    assert build_skipped_nodes_notice(
        6455, "coding", [], scene_id="s", seq=928) == ""


def test_collect_reads_all_terminal_events_beyond_500_page(_round_repo):
    """Issue #6455：>500 终态事件分页全量读——第二页的节点不得被截断漏读。

    种 550 条终态事件（500 issue + 50 coding），按 seq DESC 排序第一页全是
    issue，coding 落在第二页。若分页失效（只读一页），coding 会被漏掉。
    """
    from src.domains.runtime.event_store import append_event

    num = "#6455"
    append_event(REPO, "issue_opened", "opened", issue_id=num, agent_type="vod")
    # 先种 50 条 coding（seq 较低 → 排序在后面 → 落第二页）
    for i in range(50):
        append_event(REPO, "a2a_event", f"coding done {i}", issue_id=num,
                     agent_type="coding", status="completed")
    # 再种 500 条 issue（seq 较高 → 排序在前面 → 落第一页）
    for i in range(500):
        append_event(REPO, "a2a_event", f"issue done {i}", issue_id=num,
                     agent_type="issue", status="completed")

    terminal = collect_node_terminal_states(REPO, "6455")
    assert "issue" in terminal, "第一页 issue 节点应被读取"
    assert "coding" in terminal, "第二页 coding 节点不得被分页截断漏读"
