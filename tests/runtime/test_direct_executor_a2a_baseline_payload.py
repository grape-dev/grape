import ast
import inspect
import re

import src.domains.runtime.event_store as event_store
from src.domains.runtime.engine import direct_executor
from src.domains.runtime.pipeline import event_pipeline

PERSIST_FN = "_persist_event_a2a_baseline_payload"


def _called_names(func):
    """Return names of direct calls inside a function's AST body."""
    tree = ast.parse(inspect.getsource(func))
    return [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]


def test_event_pipeline_exposes_symbols_imported_by_direct_executor():
    src = inspect.getsource(direct_executor._execute_agent_inner)
    m = re.search(r"from src\.domains\.runtime\.pipeline\.event_pipeline import \((.*?)\)", src, re.S)
    assert m, "direct_executor._execute_agent_inner no longer imports from event_pipeline"
    names = [n.strip() for n in m.group(1).replace("\n", " ").split(",") if n.strip()]
    assert names
    missing = [n for n in names if not hasattr(event_pipeline, n)]
    assert missing == [], "symbols missing in event_pipeline: %s" % missing


def test_persist_event_a2a_baseline_payload_fills_from_env_extra(monkeypatch):
    calls = {}

    def fake_merge(seq, updates):
        calls["seq"] = seq
        calls["updates"] = dict(updates)
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", fake_merge)
    evt = {"type": "a2a_event", "payload": {"event_kind": "handoff"}}
    event_pipeline._persist_event_a2a_baseline_payload(
        {"GRAPE_SCENE_ID": "scene-1", "GRAPE_WORK_BRANCH": "wb-1"}, evt, 42, "repo")
    assert calls == {"seq": 42, "updates": {"source_scene_id": "scene-1", "work_branch": "wb-1"}}
    assert evt["payload"]["source_scene_id"] == "scene-1"
    assert evt["payload"]["work_branch"] == "wb-1"


def test_persist_event_a2a_baseline_payload_noop_for_other_events(monkeypatch):
    called = []

    def fake_merge(seq, updates):
        called.append((seq, updates))
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", fake_merge)
    event_pipeline._persist_event_a2a_baseline_payload(
        {"GRAPE_SCENE_ID": "scene-1"}, {"type": "issue_created", "payload": {}}, 43, "repo")
    assert called == []


def test_persist_event_a2a_baseline_payload_narrows_exceptions(monkeypatch):
    """Only expected exception types are swallowed (CS3-02); unexpected ones propagate."""
    def boom(seq, updates):
        raise RuntimeError("bug-not-swallowed")

    monkeypatch.setattr(event_store, "merge_event_payload", boom)
    evt = {"type": "cross_scene_handoff", "payload": {"event_kind": "handoff"}}
    try:
        event_pipeline._persist_event_a2a_baseline_payload(
            {"GRAPE_SCENE_ID": "scene-1"}, evt, 44, "repo")
    except RuntimeError:
        pass
    else:
        raise AssertionError("unexpected exception type must not be swallowed")


def test_direct_task_and_enqueue_paths_call_persist_event_a2a_baseline_payload():
    """Both production call sites (CS8-02 regression shape) must keep the call."""
    for fn in (event_pipeline._create_direct_task, event_pipeline._enqueue_pipeline_task):
        assert PERSIST_FN in _called_names(fn), "%s lost %s call" % (fn.__name__, PERSIST_FN)
