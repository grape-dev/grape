import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.domains.insight.migrations.track_obs_tables import ensure_track_tables
from src.domains.insight.track import catalog, routes, store
from src.domains.insight.track import validate as val


@pytest.fixture(scope="module", autouse=True)
def _schema():
    ensure_track_tables()


@pytest.fixture(autouse=True)
def _clear(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", "unit-test-key-0123456789")
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = 0.0


def _client():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u-i8546", "org_id": "o-i8546", "token": "grape_i8546"}
    return TestClient(app)


def _evt(eid, name, **props):
    return {"event_id": eid, "name": name, "type": "action",
            "ts": int(time.time() * 1000), "props": props}


def _col(name: str) -> int:
    cols = store._INSERT_SQL.split("(", 1)[1].split(")", 1)[0]
    names = [c.strip() for c in cols.split(",")]
    return names.index(name) - (1 if names and names[0] == "id" else 0)


def test_catalog_has_new_events_tool_invoke_extended_props_and_repo_ref():
    for name in ("voice.capture", "voice.prompt", "app.start"):
        assert name in catalog.BY_NAME, name
    assert set(catalog.BY_NAME["voice.capture"]["props"]) >= {"origin", "kind", "ok"}
    assert set(catalog.BY_NAME["voice.prompt"]["props"]) >= {"matched"}
    assert set(catalog.BY_NAME["app.start"]["props"]) >= {"version", "first_run", "channel"}
    tool = catalog.BY_NAME["tool.invoke"]
    assert tool.get("repo_ref") is True
    assert {"tool", "duration_ms", "outcome", "channel", "category",
            "write", "handoff", "err", "session_kind"} <= set(tool["props"])
    assert catalog.CATALOG_VERSION > "2026-12-01"


def test_new_events_and_tool_invoke_props_accepted_and_invalid_enum_rejected(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    batch = [
        _evt("e-8546-1", "voice.capture", origin="conversation", kind="wish", ok=True),
        _evt("e-8546-2", "voice.prompt", matched=True),
        _evt("e-8546-3", "app.start", version="1.2.3", first_run=True,
             channel="release"),
        _evt("e-8546-4", "tool.invoke", tool="grape_issue", duration_ms=42,
             outcome="ok", channel="cli", category="issue", write=True,
             handoff=True, err="none", session_kind="coding"),
        _evt("e-8546-5", "voice.capture", origin="conversation", kind="bad", ok=True),
    ]
    resp = _client().post("/api/track/collect", json={
        "app": {"id": "grape-dsh", "version": "1.2.3"},
        "batch": batch})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["accepted"] == 4
    assert body["rejected"] == 1
    assert len(captured) == 4


def test_agent_type_and_agent_node_validation_and_truncation():
    evt, why = val.check_event({
        "event_id": "e-8546-ag1", "name": "tool.invoke",
        "ts": int(time.time() * 1000),
        "props": {"tool": "t", "agent_type": "coding", "agent_node": "delivery"}})
    assert why is None
    assert evt["agent_type"] == "coding"
    assert evt["agent_node"] == "delivery"
    assert evt["props"]["agent_type"] == "coding"
    assert evt["props"]["agent_node"] == "delivery"

    missing, why = val.check_event(_evt("e-8546-ag2", "tool.invoke", tool="t"))
    assert why is None
    assert (missing["agent_type"], missing["agent_node"]) == ("", "")

    for bad in ({"agent_type": 123}, {"agent_node": ["qa"]}):
        out, why = val.check_event(_evt("e-8546-ag3", "tool.invoke", tool="t", **bad))
        assert out is None
        assert val.normalize_reason(why) == "bad_type"

    long, why = val.check_event(_evt(
        "e-8546-ag4", "tool.invoke", tool="t",
        agent_type="a" * 40, agent_node="b" * 80))
    assert why is None
    assert long["agent_type"] == "a" * 32
    assert long["agent_node"] == "b" * 64


def test_agent_fields_use_redacted_props_values():
    evt, why = val.check_event(_evt(
        "e-8546-ag-red", "tool.invoke", tool="t",
        agent_type="tk_abcdefghijk", agent_node="/ho" "me/alice/secret"))
    assert why is None
    assert evt["props"]["agent_type"] == "[redacted]"
    assert evt["props"]["agent_node"] == "[redacted]"
    assert evt["agent_type"] == "[redacted]"
    assert evt["agent_node"] == "[redacted]"


def test_collect_persists_agent_type_and_agent_node_columns(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    resp = _client().post("/api/track/collect", json={
        "app": {"id": "grape-dsh", "version": "1.2.3", "channel": "release"},
        "batch": [_evt("e-8546-row", "tool.invoke", tool="t",
                       agent_type="qa", agent_node="review")]})
    assert resp.status_code == 202, resp.text
    assert len(captured) == 1
    row = captured[0]
    assert row[_col("agent_type")] == "qa"
    assert row[_col("agent_node")] == "review"
    assert row[_col("channel")] == "release"
    assert row[_col("contract_version")] == ""