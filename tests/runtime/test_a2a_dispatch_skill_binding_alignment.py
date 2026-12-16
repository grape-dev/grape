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


def test_node_without_skill_keeps_explicit_target():
    # A node with no skill (prompt-only) has the explicit target as its only
    # source; dispatch must not clear it.
    node = {"id": "issue", "tag": "issue", "skill": "", "mode": "emit"}
    out = _emit(node, NAMED_NAME, NAMED_ID)
    assert out["skill"] == NAMED_NAME
    assert out["skill_id"] == NAMED_ID