from __future__ import annotations

import pytest

from src.api.a2a_skip_nodes import (
    attach_skipped_nodes,
    build_skipped_nodes_notice,
    compute_skipped_nodes,
)

DEFAULT_NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "qa"},
    {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]

BLOG_NODES = [
    {"id": "vod", "next": "issue"},
    {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "sre", "skip": ["qa"]},
    {"id": "sre", "next": "done"},
]


def test_forward_skip_collects_intervening_nodes():
    assert compute_skipped_nodes(DEFAULT_NODES, "vod", "qa") == ["issue", "coding"]


def test_adjacent_forward_hop_is_not_a_skip():
    assert compute_skipped_nodes(DEFAULT_NODES, "vod", "issue") == []


def test_rollback_hop_is_never_annotated():
    assert compute_skipped_nodes(DEFAULT_NODES, "qa", "coding") == []
    assert compute_skipped_nodes(DEFAULT_NODES, "qa", "vod") == []


def test_same_node_reentry_is_not_a_skip():
    assert compute_skipped_nodes(DEFAULT_NODES, "coding", "coding") == []


@pytest.mark.parametrize("current", ["", "pending_review", "done", "unknown-node"])
def test_unresolvable_current_stage_degrades_to_empty(current):
    assert compute_skipped_nodes(DEFAULT_NODES, current, "sre") == []


def test_target_outside_scene_degrades_to_empty():
    assert compute_skipped_nodes(DEFAULT_NODES, "vod", "deploy") == []


def test_declared_scene_skip_is_not_a_skip():
    assert compute_skipped_nodes(BLOG_NODES, "coding", "sre") == []


def test_skip_declaration_only_excuses_the_departing_node():
    nodes = [
        {"id": "vod", "next": "issue"},
        {"id": "issue", "next": "coding"},
        {"id": "coding", "next": "qa", "skip": ["qa"]},
        {"id": "qa", "next": "sre"},
        {"id": "sre", "next": "done"},
    ]
    assert compute_skipped_nodes(nodes, "coding", "sre") == []
    assert compute_skipped_nodes(nodes, "vod", "sre") == ["issue", "coding", "qa"]


def test_attach_skipped_nodes_omits_empty_list():
    payload = {"issue_number": 1, "context": "x"}
    assert attach_skipped_nodes(payload, []) == {"issue_number": 1, "context": "x"}
    assert "skipped_nodes" not in attach_skipped_nodes(payload, [])


def test_attach_skipped_nodes_writes_non_empty_list_and_keeps_input():
    payload = {"issue_number": 1, "context": "x"}
    out = attach_skipped_nodes(payload, ["issue", "coding"])
    assert out["skipped_nodes"] == ["issue", "coding"]
    assert out["issue_number"] == 1 and out["context"] == "x"
    assert "skipped_nodes" not in payload


def test_notice_names_issue_target_and_skipped_nodes():
    msg = build_skipped_nodes_notice(
        issue_number=2792, target_agent="qa",
        skipped_nodes=["issue", "coding"], scene_id="default")
    assert "#2792" in msg
    assert "qa" in msg
    assert "issue" in msg and "coding" in msg
    assert "default" in msg


def test_notice_for_empty_skip_is_empty():
    assert build_skipped_nodes_notice(
        issue_number=2792, target_agent="qa", skipped_nodes=[]) == ""
