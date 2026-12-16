"""Dispatch keeps the scene node binding as the single skill source.

Failure shape behind Issue #887: the handoff prose names skill B while the
scene node binds skill A. Dispatch used A's name with B's id, so the queue
pulled B's package while the guard checked A and the task was refused right
after start. Dispatch now trusts the node binding and moves name and id
together.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import src.api.pipeline_executor as pe

NODE = {"id": "issue", "tag": "issue", "skill": "bound-skill",
        "skill_id": 11, "mode": "emit"}

BOUND_NAME = "bound-skill"
NAMED_NAME = "named-skill"
NAMED_ID = 22


def _emit(node, skill_name, skill_id):
    """Run one emit dispatch and capture what the queue was asked to start."""
    captured = {}

    async def _enqueue(*args):
        (repo_key, seq, agent_type, skill, evt, runtime_id, issue_id, pool_tag,
         sid, spath) = args
        captured.update(skill=skill, skill_id=sid, skill_path=spath,
                        agent_type=agent_type)
        return {"task_id": "t_test"}

    class _Bus:
        async def emit(self, *a, **k):
            return None

    original_bus, original_enqueue = pe._bus, pe._enqueue_lock_aware
    pe._bus, pe._enqueue_lock_aware = _Bus(), _enqueue
    try:
        asyncio.run(pe._dispatch_emit(
            node, "gitcode:example/demo", "#1", 1, {},
            skill_name, skill_id, NAMED_NAME, 0, "issue"))
    finally:
        pe._bus, pe._enqueue_lock_aware = original_bus, original_enqueue
    return captured


def test_named_skill_id_does_not_ride_on_node_skill_name():
    out = _emit(NODE, NAMED_NAME, NAMED_ID)
    assert out["skill"] == BOUND_NAME
    assert out["skill_id"] == 11


def test_node_without_skill_id_clears_borrowed_id():
    node = dict(NODE, skill_id=0)
    out = _emit(node, NAMED_NAME, NAMED_ID)
    assert out["skill"] == BOUND_NAME
    assert out["skill_id"] == 0


def test_same_name_different_id_still_follows_node_binding():
    # A caller can pair the node's name with another skill's id. Comparing
    # names only would let that pair through, so the node id must win even
    # when the names match.
    out = _emit(NODE, BOUND_NAME, NAMED_ID)
    assert out["skill"] == BOUND_NAME
    assert out["skill_id"] == 11


def test_node_without_skill_keeps_explicit_target():
    # A node with no skill (prompt-only) has the explicit target as its only
    # source; dispatch must not clear it.
    node = {"id": "issue", "tag": "issue", "skill": "", "mode": "emit"}
    out = _emit(node, NAMED_NAME, NAMED_ID)
    assert out["skill"] == NAMED_NAME
    assert out["skill_id"] == NAMED_ID


def _dispatch_listeners(mode_fn, node, skill_name, skill_id):
    """Run one serial/parallel dispatch and capture every enqueue call."""
    calls = []

    async def _enqueue(*args):
        (repo_key, seq, agent_type, skill, evt, runtime_id, issue_id, pool_tag,
         sid, spath) = args
        calls.append({"tag": agent_type, "skill": skill, "skill_id": sid,
                      "skill_path": spath})
        return {"ok": True}

    class _Bus:
        async def emit(self, *a, **k):
            return None

    original_bus, original_enqueue = pe._bus, pe._enqueue_lock_aware
    pe._bus, pe._enqueue_lock_aware = _Bus(), _enqueue
    try:
        asyncio.run(mode_fn(node, "gitcode:example/demo", "#1", 1, {},
                            skill_name, skill_id, NAMED_NAME, 0, "n"))
    finally:
        pe._bus, pe._enqueue_lock_aware = original_bus, original_enqueue
    return calls


LISTENER_NODE = {"id": "n", "tag": "n", "mode": "serial", "listeners": [
    {"tag": "sre", "skill": "listener-skill"},
    {"tag": "qa", "skill": "listener-skill-2", "skill_id": 33},
]}


def test_serial_listeners_use_their_own_binding():
    # Each listener must be enqueued with its own skill and id, not the id the
    # handoff carried (Issue #887 shape in serial mode).
    calls = _dispatch_listeners(pe._dispatch_serial, LISTENER_NODE,
                                NAMED_NAME, NAMED_ID)
    assert [(c["tag"], c["skill"], c["skill_id"]) for c in calls] == [
        ("sre", "listener-skill", 0),
        ("qa", "listener-skill-2", 33),
    ]


def test_parallel_listeners_use_their_own_binding():
    calls = _dispatch_listeners(pe._dispatch_parallel, LISTENER_NODE,
                                NAMED_NAME, NAMED_ID)
    got = sorted((c["tag"], c["skill"], c["skill_id"]) for c in calls)
    assert got == [("qa", "listener-skill-2", 33),
                   ("sre", "listener-skill", 0)]
