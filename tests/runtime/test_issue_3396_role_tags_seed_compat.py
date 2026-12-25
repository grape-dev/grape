
import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    _sql = (
        "DELETE FROM engine_capabilities WHERE runtime_id IN "
        "(SELECT id FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b3396r-%'))",
        "DELETE FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b3396r-%')",
        "DELETE FROM runtime_credentials WHERE name LIKE 'b3396r-%'",
    )

    def _run():
        with db_lock:
            for s in _sql:
                try:
                    db.cursor().execute(s)
                except Exception:
                    pass
            db.commit()

    _run()
    yield
    _run()


def _client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


def _make_token(name: str) -> str:
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        db.cursor().execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?, 'global')",
            (hashlib.sha256(token.encode()).hexdigest(), name))
        db.commit()
    return token


def _role_caps(rid: int) -> list:
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
    return sorted([r[0] for r in rows if r[0] == "all" or r[0] in KNOWN_AGENT_ROLES])


def _register(client, token, device, runtime: dict):
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": device, "runtimes": [runtime]})
    assert r.status_code == 200, r.text
    return r.json()["runtimes"][0]["id"]


def test_declared_role_tags_seed_capabilities():
    client = _client()
    token = _make_token("b3396r-1")
    rid = _register(client, token, "b3396r-dev1", {"name": "codearts", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["sre"], _role_caps(rid)
    assert es.engine_allows_role(rid, "sre") is True
    assert es.engine_allows_role(rid, "coding") is False
    with db_lock:
        row = db.cursor().execute("SELECT agent_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
    tags = json.loads(row[0] or "[]")
    assert "sre" in tags and "all" not in tags, tags


def test_declined_multi_roles_seed_as_is():
    client = _client()
    token = _make_token("b3396r-2")
    rid = _register(client, token, "b3396r-dev2", {"name": "hermes", "role_tags": ["vod", "chat"]})
    assert _role_caps(rid) == ["chat", "vod"], _role_caps(rid)


def test_no_declaration_keeps_all():
    client = _client()
    token = _make_token("b3396r-3")
    rid = _register(client, token, "b3396r-dev3", {"name": "opencode"})
    assert _role_caps(rid) == ["all"], _role_caps(rid)
    assert es.engine_allows_role(rid, "coding") is True


def test_invalid_declaration_falls_back_to_all():
    client = _client()
    token = _make_token("b3396r-4")
    rid = _register(client, token, "b3396r-dev4",
                    {"name": "atomcode", "role_tags": ["not-a-role", "foo"]})
    assert _role_caps(rid) == ["all"], _role_caps(rid)


def test_legacy_row_declared_tags_gets_reseeded():
    client = _client()
    token = _make_token("b3396r-5")
    rid = _register(client, token, "b3396r-dev5", {"name": "dsh"})
    assert _role_caps(rid) == ["all"]
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET role_tags='[\"sre\"]', tags_user_set=0 WHERE id=?", (rid,))
        db.commit()
    rid2 = _register(client, token, "b3396r-dev5", {"name": "dsh"})
    assert rid2 == rid, (rid, rid2)
    assert _role_caps(rid) == ["sre"], _role_caps(rid)


def test_heartbeat_reseeds_legacy_declared_row():
    client = _client()
    token = _make_token("b3396r-8")
    rid = _register(client, token, "b3396r-dev8", {"name": "hermes"})
    assert _role_caps(rid) == ["all"]
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET role_tags='[\"sre\"]', tags_user_set=0 WHERE id=?", (rid,))
        db.commit()
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == ["sre"], _role_caps(rid)
    assert es.engine_allows_role(rid, "coding") is False


def test_heartbeat_does_not_resurrect_declared_disabled_roles():
    client = _client()
    token = _make_token("b3396r-13")
    rid = _register(client, token, "b3396r-dev13", {"name": "hermes", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["sre"]
    with db_lock:
        db.cursor().execute("UPDATE engine_capabilities SET enabled=0 WHERE runtime_id=?", (rid,))
        db.cursor().execute("UPDATE agent_runtimes SET tags_user_set=0 WHERE id=?", (rid,))
        db.commit()
    assert _role_caps(rid) == []
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == [], "声明角色停用后被心跳复活"
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall()
    assert [tuple(x) for x in rows if ":" not in x[0]] == [("sre", 0)], rows


def test_re_register_does_not_resurrect_declared_disabled_roles():
    client = _client()
    token = _make_token("b3396r-14")
    payload = {"name": "hermes", "role_tags": ["sre"]}
    rid = _register(client, token, "b3396r-dev14", payload)
    with db_lock:
        db.cursor().execute("UPDATE engine_capabilities SET enabled=0 WHERE runtime_id=?", (rid,))
        db.cursor().execute("UPDATE agent_runtimes SET tags_user_set=0 WHERE id=?", (rid,))
        db.commit()
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": "b3396r-dev14", "runtimes": [payload]})
    assert r.status_code == 200, r.text
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall()
    assert [tuple(x) for x in rows if ":" not in x[0]] == [("sre", 0)], rows


def test_register_seed_skips_whole_group_when_sibling_role_disabled():
    client = _client()
    token = _make_token("b3396r-16")
    rid = _register(client, token, "b3396r-dev16", {"name": "codearts", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["sre"]
    with db_lock:
        db.cursor().execute(
            "UPDATE engine_capabilities SET enabled=0 WHERE runtime_id=? AND tag='sre'", (rid,))
        db.commit()
    assert _role_caps(rid) == []
    _register(client, token, "b3396r-dev16",
              {"name": "codearts", "role_tags": ["chat", "sre"]})
    assert _role_caps(rid) == [], "声明组被部分启用（chat 落了 enabled=1）"
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall()
    assert [tuple(x) for x in rows if ":" not in x[0]] == [("sre", 0)], rows


def test_user_set_tags_are_not_overwritten():
    client = _client()
    token = _make_token("b3396r-6")
    rid = _register(client, token, "b3396r-dev6", {"name": "codearts", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["sre"]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'", (rid,))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled) "
                  "VALUES (?, 'coding', 1, 50, 1)", (rid,))
        c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (rid,))
        db.commit()
    rid2 = _register(client, token, "b3396r-dev6", {"name": "codearts", "role_tags": ["sre"]})
    assert rid2 == rid
    assert _role_caps(rid) == ["coding"], _role_caps(rid)


def test_ui_set_roles_not_overwritten_without_user_flag():
    client = _client()
    token = _make_token("b3396r-7")
    rid = _register(client, token, "b3396r-dev7", {"name": "hermes", "role_tags": ["sre"]})
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'", (rid,))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled) "
                  "VALUES (?, 'coding', 1, 50, 1)", (rid,))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled) "
                  "VALUES (?, 'qa', 1, 50, 1)", (rid,))
        db.commit()
    _register(client, token, "b3396r-dev7", {"name": "hermes", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["coding", "qa"], _role_caps(rid)


def test_seed_reads_single_role_source(monkeypatch):
    from src.domains.runtime.routes import runtime as _rt
    monkeypatch.setattr(_rt, "AGENT_TAGS", set(_rt.AGENT_TAGS) | {"demo-role"}, raising=True)
    client = _client()
    token = _make_token("b3396r-9")
    rid = _register(client, token, "b3396r-dev9", {"name": "codearts", "role_tags": ["demo-role"]})
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
    tags = sorted(r[0] for r in rows if ":" not in r[0])
    assert tags == ["demo-role"], tags


def test_heartbeat_backfills_legacy_user_set_empty_roles():
    client = _client()
    token = _make_token("b3396r-10")
    rid = _register(client, token, "b3396r-dev10", {"name": "hermes"})
    assert _role_caps(rid) == ["all"]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'", (rid,))
        c.execute("UPDATE agent_runtimes SET role_tags='', tags_user_set=1 WHERE id=?", (rid,))
        db.commit()
    assert _role_caps(rid) == []
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == ["all"], _role_caps(rid)


def test_heartbeat_keeps_user_set_roles_when_rows_exist():
    client = _client()
    token = _make_token("b3396r-11")
    rid = _register(client, token, "b3396r-dev11", {"name": "codearts", "role_tags": ["sre"]})
    assert _role_caps(rid) == ["sre"]
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET role_tags='[\"qa\"]', tags_user_set=1 WHERE id=?", (rid,))
        db.commit()
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == ["sre"], _role_caps(rid)


def test_heartbeat_does_not_resurrect_disabled_roles():
    client = _client()
    token = _make_token("b3396r-12")
    rid = _register(client, token, "b3396r-dev12", {"name": "hermes"})
    assert _role_caps(rid) == ["all"]
    with db_lock:
        db.cursor().execute("UPDATE engine_capabilities SET enabled=0 WHERE runtime_id=?", (rid,))
        db.cursor().execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (rid,))
        db.commit()
    assert _role_caps(rid) == []
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == [], "停用行被心跳复活了"


def test_heartbeat_backfills_declared_not_all_for_legacy_user_set():
    client = _client()
    token = _make_token("b3396r-13")
    rid = _register(client, token, "b3396r-dev13", {"name": "codearts", "role_tags": []})
    with db_lock:
        db.cursor().execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (rid,))
        db.cursor().execute(
            "UPDATE agent_runtimes SET role_tags='[\"sre\"]', tags_user_set=1 WHERE id=?", (rid,))
        db.commit()
    assert _role_caps(rid) == []
    r = client.post("/api/runtime/heartbeat", headers={"Authorization": f"Bearer {token}"},
                    json={"runtime_ids": [rid]})
    assert r.status_code == 200, r.text
    assert _role_caps(rid) == ["sre"], _role_caps(rid)
