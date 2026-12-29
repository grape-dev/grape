import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.domains.insight.migrations.track_obs_tables import ensure_track_tables
from src.domains.insight.track import routes, store, token
from src.domains.insight.track import validate as val

APP_ID = "grape-dsh"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    ensure_track_tables()


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", "unit-test-key-0123456789")
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = 0.0


def _authed_app(user: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    if user is not None:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return app


def _pageview(eid: str) -> dict:
    return {"event_id": eid, "name": "grape.panel.live", "type": "pageview",
            "ts": int(time.time() * 1000), "page": {"id": "panel"}}


_ROW_FIELDS = (
    "event_id", "day", "name", "type", "app_id", "app_version", "channel",
    "user_id", "org_id", "device_id", "session_id", "page_id", "repo_dim_id",
    "node_kind", "anon", "props_json", "sample_rate", "client_ts", "ip_hash",
    "source", "contract_version",
)


def _captured(row) -> dict:
    return dict(zip(_ROW_FIELDS, row))


def test_check_payload_meta_has_contract_version_default():
    payload = {"app": {"id": APP_ID, "version": "1.2.3"},
               "batch": [_pageview("e-meta-cv")]}
    meta, events, rejected = val.check_payload(payload)
    assert meta["contract_version"] == ""
    assert meta["app_version"] == "1.2.3"
    assert len(events) == 1 and not rejected


def test_collect_persists_contract_version_and_header_wins_app_version(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    app = _authed_app({"id": "u-cv", "org_id": "o-cv", "token": "grape_cv"})
    payload = {"app": {"id": APP_ID, "version": "0.0.0"},
               "batch": [_pageview("e-cv-1")]}
    resp = TestClient(app).post(
        "/api/track/collect", json=payload,
        headers={"x-grape-app": APP_ID,
                 "X-Grape-Contract-Version": "2.3.2-RC1",
                 "x-grape-app-version": "9.9.9"})
    assert resp.status_code == 202, resp.text
    assert len(captured) == 1
    row = _captured(captured[0])
    assert row["contract_version"] == "2.3.2-rc1"
    assert row["app_version"] == "9.9.9"


def test_collect_app_version_falls_back_to_payload_and_tolerates_bad_headers(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    app = _authed_app({"id": "u-cv2", "org_id": "o-cv2", "token": "grape_cv2"})
    payload = {"app": {"id": APP_ID, "version": "1.2.3"},
               "batch": [_pageview("e-cv-2")]}
    resp = TestClient(app).post(
        "/api/track/collect", json=payload,
        headers={"x-grape-app": APP_ID,
                 "X-Grape-Contract-Version": "bad version!",
                 "x-grape-app-version": "bad value!"})
    assert resp.status_code == 202, resp.text
    row = _captured(captured[0])
    assert row["contract_version"] == ""
    assert row["app_version"] == "1.2.3"


def test_collect_legacy_version_header_still_parsed(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    app = _authed_app({"id": "u-cv3", "org_id": "o-cv3", "token": "grape_cv3"})
    payload = {"app": {"id": APP_ID, "version": "0.0.0"},
               "batch": [_pageview("e-cv-3")]}
    resp = TestClient(app).post(
        "/api/track/collect", json=payload,
        headers={"x-grape-app": APP_ID, "x-grape-version": "legacy-4"})
    assert resp.status_code == 202, resp.text
    assert _captured(captured[0])["app_version"] == "legacy-4"


def test_collect_anon_persists_contract_version(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    captured = []
    monkeypatch.setattr(store.writer, "enqueue", lambda row: captured.append(row) or True)
    issued = token.issue("dev-cv-anon", APP_ID, "u-cv-anon")
    payload = {"device_token": issued,
               "app": {"id": APP_ID, "version": "0.0.0"},
               "device": {"device_id": "dev-cv-anon", "session_id": "s1"},
               "batch": [_pageview("e-cv-anon")]}
    resp = TestClient(_authed_app()).post(
        "/api/track/collect-anon", json=payload,
        headers={"x-grape-app": APP_ID,
                 "X-Grape-Contract-Version": "2.3.2rc1",
                 "x-grape-app-version": "8.8.8"})
    assert resp.status_code == 202, resp.text
    row = _captured(captured[0])
    assert row["contract_version"] == "2.3.2rc1"
    assert row["app_version"] == "8.8.8"


def test_migration_adds_contract_version_column_idempotently(tmp_path):
    from src.domains.insight.migrations import track_event_contract_version_column as mig

    assert mig.MIGRATION["version"] == "202612280003"
    assert mig.MIGRATION["domains"] == ("insight",)
    assert callable(mig.MIGRATION["post_check"])

    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    conn.execute(
        "CREATE TABLE grape_t_obs_track_event "
        "(id VARCHAR(36) PRIMARY KEY, event_id VARCHAR(64) NOT NULL DEFAULT '')")
    conn.commit()

    mig.add_track_event_contract_version_column(conn=conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(grape_t_obs_track_event)")}
    assert "contract_version" in cols
    mig.add_track_event_contract_version_column(conn=conn)
    mig.verify_track_event_contract_version_column(conn=conn)

    conn.execute("DROP TABLE grape_t_obs_track_event")
    conn.commit()
    with pytest.raises(Exception):
        mig.verify_track_event_contract_version_column(conn=conn)
    conn.close()