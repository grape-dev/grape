import inspect
import re

import src.domains.runtime.event_store as event_store
from src.domains.runtime.engine import direct_executor
from src.domains.runtime.pipeline import event_pipeline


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
    monkeypatch.setattr(event_store, "merge_event_payload",
                        lambda seq, updates: calls.setdefault("updates", dict(updates)) and True)
    evt = {"type": "a2a_event", "payload": {"event_kind": "handoff"}}
    event_pipeline._persist_event_a2a_baseline_payload(
        {"GRAPE_SCENE_ID": "scene-1", "GRAPE_WORK_BRANCH": "wb-1"}, evt, 42, "repo")
    assert calls["updates"] == {"source_scene_id": "scene-1", "work_branch": "wb-1"}
    assert evt["payload"]["source_scene_id"] == "scene-1"
    assert evt["payload"]["work_branch"] == "wb-1"


def test_persist_event_a2a_baseline_payload_noop_for_other_events(monkeypatch):
    called = []
    monkeypatch.setattr(event_store, "merge_event_payload",
                        lambda seq, updates: called.append((seq, updates)) or True)
    event_pipeline._persist_event_a2a_baseline_payload(
        {"GRAPE_SCENE_ID": "scene-1"}, {"type": "issue_created", "payload": {}}, 43, "repo")
    assert called == []