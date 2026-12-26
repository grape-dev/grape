import time
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.domains.insight.migrations import track_obs_tables as track_migrations
from src.domains.insight.track import privacy, routes, store, voice
from src.kernel.session_manager import db, db_lock

KEY = "unit-test-voice-key-0123456789"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    track_migrations.ensure_track_tables()
    track_migrations.ensure_track_voice_tables()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", KEY)
    privacy._digest.cache_clear()
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = 0.0
    voice._daily.clear()
    yield
    privacy._digest.cache_clear()


@pytest.fixture
def rows(monkeypatch):
    captured = []
    monkeypatch.setattr(store.voice_writer, "enqueue",
                        lambda row: captured.append(row) or True)
    return captured


def _app(user=None):
    app = FastAPI()
    app.include_router(routes.router)
    if user is not None:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return app


def _client(user=None):
    return TestClient(_app(user))


def _body(**overrides):
    body = {"app_id": "grape-kit", "kind": "complaint", "text": "hello voice"}
    body.update(overrides)
    return body


USER = {"id": "u-voice", "org_id": "o-voice", "token": "grape_voice"}


def test_voice_requires_auth():
    resp = _client().post("/api/track/voice", json=_body())
    assert resp.status_code == 401


def test_voice_rejects_session_token():
    resp = _client({"id": "u-tk", "token": "tk_0123456789abcdef"}).post(
        "/api/track/voice", json=_body())
    assert resp.status_code == 403
    assert resp.json()["code"] == "TOKEN_TYPE_NOT_ALLOWED"


def test_voice_endpoint_is_retired_without_writing(rows):
    resp = _client(USER).post("/api/track/voice", json=_body())
    assert resp.status_code == 410
    assert resp.json()["code"] == "VOICE_INGEST_RETIRED"
    assert resp.json()["replacement"] == "/api/feedback"
    assert rows == []


def test_voice_endpoint_adds_no_db_rows(rows):
    marker = f"retired-{int(time.time() * 1000)}-{time.time_ns()}"
    resp = _client(USER).post("/api/track/voice",
                              json=_body(text=marker, app_id="grape-cli"))
    assert resp.status_code == 410
    assert rows == []
    with db_lock:
        cnt = db.execute(
            f"SELECT COUNT(*) FROM {store.ddl.TABLE_VOICE} WHERE text=?",
            (marker,)).fetchone()[0]
    assert cnt == 0


def test_voice_validation_helper_still_rejects_bad_shapes():
    bad = [
        _body(foo="bar"),
        _body(app_id="other"),
        {"kind": "wish", "text": "x"},
        _body(kind="other"),
        {"app_id": "grape-kit", "kind": "wish"},
        _body(text=""),
        _body(text="a" * 2001),
        _body(install_id="i" * 129),
        _body(repo_ref="r" * 257),
    ]
    for body in bad:
        with pytest.raises(voice.VoiceValidationError):
            voice.validate_voice(body)


def test_voice_validator_strips_controls_and_redacts():
    item = voice.validate_voice(
        _body(text="a\x00b\x01c\r\nd\x7f\x85e Bearer abcdef1234567890"))
    assert "a\x00" not in item["text"]
    assert "abcdef1234567890" not in item["text"]
    assert "[REDACTED]" in item["text"]


REDACTION_CASES = (
    ("call Bearer abcdef1234567890", ("abcdef1234567890",)),
    ("ghp_AbCdEf1234567890 sk-1234567890abcdef glpat-abcdef123456 grape_abcdef123456 tk_abcdef123456",
     ("AbCdEf1234567890", "1234567890abcdef", "abcdef123456")),
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
     ("eyJhbGciOiJIUzI1NiJ9", "dozjgNryP4J3jVmNHl0w5N")),
    ("password=hunter2 secret:abc123 token=xyz789 api_key=KEY12345 private_key=PRIV678",
     ("hunter2", "abc123", "xyz789", "KEY12345", "PRIV678")),
    ("mail alice@example.com now", ("alice@example.com",)),
    ("tel 13800138000 now", ("13800138000",)),
    ("id 11010519491231002X now", ("11010519491231002X",)),
    ("card 6222020200001234567 now", ("6222020200001234567",)),
    ("host 192.168.1.100 down", ("192.168.1.100",)),
    ("https://user:secretpass@example.com/path?access_token=abcdef123456&page=2",
     ("secretpass", "abcdef123456")),
    ("path /root/deploy/.env open", ("/root/deploy",)),
)


@pytest.mark.parametrize("sample,secrets", REDACTION_CASES)
def test_voice_redacts_sensitive_forms(sample, secrets):
    stored = voice.sanitize_text(sample)
    assert "[REDACTED]" in stored
    for secret in secrets:
        assert secret not in stored, (sample, secret, stored)


def test_voice_install_id_never_stored_plaintext():
    raw = "install-plain-abc-123"
    assert privacy.device_ref(raw) == privacy.device_ref(raw)
    ref = privacy.device_ref(raw)
    assert raw not in ref
    assert len(ref) == 32 and all(c in "0123456789abcdef" for c in ref)


def test_health_exposes_voice_writer_stats():
    resp = _client(USER).get("/api/track/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["voice_queue_pressure"] >= 0
    assert {"queued", "written", "dropped", "failed"} <= set(data["voice"])


def test_existing_track_endpoints_unaffected(rows, monkeypatch):
    client = _client(USER)
    resp = client.get("/api/track/health")
    assert resp.status_code == 200 and resp.json()["ok"] is True

    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)
    batch = [{"event_id": "e-reg-1", "name": "grape.panel.live", "type": "pageview",
              "ts": int(time.time() * 1000), "page": {"id": "panel"}}]
    resp = client.post("/api/track/collect",
                       json={"app": {"id": "grape-kit", "version": "0.0.0"}, "batch": batch})
    assert resp.status_code == 202, resp.text
    assert resp.json()["accepted"] == 1


def test_voice_migration_idempotent_and_indexes():
    track_migrations.ensure_track_voice_tables()
    track_migrations.ensure_track_voice_tables()
    with db_lock:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        indexes = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "grape_t_obs_track_voice" in tables
    assert {"ix_grape_t_obs_track_voice_received_app",
            "ix_grape_t_obs_track_voice_app_install_received"} <= indexes


def test_cleanup_removes_expired_voice_rows():
    old_ms = int((time.time() - (store.VOICE_RETENTION_DAYS + 1) * 86400) * 1000)
    new_ms = int(time.time() * 1000)
    ids = ["voice-cleanup-old", "voice-cleanup-new"]
    with db_lock:
        c = db.cursor()
        for rid, ts in zip(ids, (old_ms, new_ms)):
            c.execute(
                f"INSERT OR REPLACE INTO {store.ddl.TABLE_VOICE} "
                "(id, app_id, kind, text, install_id, repo_ref, folded, client_ts, received_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (rid, "grape-kit", "wish", "cleanup probe", "", "", 0, ts, ts))
        db.commit()
    store.cleanup(days=store.RETENTION_DAYS, batch=10)
    with db_lock:
        left = {r[0] for r in db.execute(
            f"SELECT id FROM {store.ddl.TABLE_VOICE} WHERE id IN (?,?)", tuple(ids)).fetchall()}
    assert left == {"voice-cleanup-new"}


def test_voice_capacity_evicts_stale_days_then_lru(monkeypatch):
    voice._daily.clear()
    monkeypatch.setattr(voice, "_MAX_KEYS", 2)
    day1 = int(datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    day2 = int(datetime(2026, 1, 2, 12, tzinfo=timezone.utc).timestamp() * 1000)
    assert voice.reserve_folded("grape-kit", "a", day1) == (False, True)
    assert voice.reserve_folded("grape-kit", "b", day1) == (False, True)
    assert voice.reserve_folded("grape-kit", "c", day2) == (False, True)
    assert set(voice._daily) == {("grape-kit", "c")}
    assert voice.reserve_folded("grape-kit", "d", day2) == (False, True)
    assert voice.reserve_folded("grape-kit", "c", day2) == (False, True)
    assert voice.reserve_folded("grape-kit", "e", day2) == (False, True)
    assert set(voice._daily) == {("grape-kit", "c"), ("grape-kit", "e")}