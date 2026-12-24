import hashlib
import os
from contextlib import contextmanager

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_4807.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_HOST = "t4807-host"
_ENGINE = "t4807-opencode"
_CRED = "t4807-worker"


def _user():
    return {"id": 4807, "username": "t4807", "auth_type": "jwt", "org_id": ""}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't4807-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't4807-%'")
        db.commit()


def _mk_local_engine(installed=1, healthy=1, host=_HOST):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status, host_name) "
            "VALUES (0,?,?,?,?,'global','',0,'online',?)",
            (_ENGINE, _ENGINE, installed, healthy, host))
        db.commit()
        return c.lastrowid


def _mk_credential_device():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?,?,?, 'active')",
            (hashlib.sha256(_CRED.encode()).hexdigest(), _CRED, _CRED, "global", "t4807"))
        db.commit()


def _mk_credential(name, device_name, scope="global", owner_name="t4807"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?,?,?, 'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, device_name, scope, owner_name))
        db.commit()
        return c.lastrowid


def _mk_remote_engine(credential_id, installed=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,?,0,'global','',0,'offline')",
            (credential_id, _ENGINE, _ENGINE, installed))
        db.commit()
        return c.lastrowid


def _local_host():
    from src.kernel.host_identity import engine_host
    host = (engine_host() or "").strip()
    assert host, "engine_host() 为空，无法构造自注册 host 凭据场景"
    return host


def _engine_rows(payload):
    return payload["runtimes"] if isinstance(payload, dict) and "runtimes" in payload else payload


@contextmanager
def _no_other_installed_local_engines():
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT id, installed FROM agent_runtimes WHERE credential_id=0 AND name NOT LIKE 't4807-%'"
        ).fetchall()
        c.execute("UPDATE agent_runtimes SET installed=0 WHERE credential_id=0 AND name NOT LIKE 't4807-%'")
        db.commit()
    try:
        yield
    finally:
        with db_lock:
            c = db.cursor()
            for rid, installed in rows:
                c.execute("UPDATE agent_runtimes SET installed=? WHERE id=?", (installed, rid))
            db.commit()


def _devices_with_engine(payload, engine=_ENGINE):
    return [d for d in payload["devices"]
            if any((r.get("name") or "") == engine for r in d.get("runtimes", []))]


def test_local_device_hidden_when_no_installed_engine():
    _clean()
    _mk_local_engine(installed=0, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    payload = get_runtime_devices(user=_user(), page=1, page_size=100)
    assert _devices_with_engine(payload) == [], payload


def test_local_device_recovers_without_duplicate_after_engine_discovered():
    _clean()
    rid = _mk_local_engine(installed=0, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices
    from src.domains.mgmt.user import db as user_db

    assert _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100)) == []

    user_db.save_agent_runtimes([{
        "name": _ENGINE, "installed": True, "healthy": True, "version": "1.0.0",
        "cli_path": "/usr/bin/opencode", "probe_status": "ok", "probe_latency": 1,
        "local_skills": [], "local_skills_detail": [],
    }], host_name=_HOST)

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    assert local[0]["credential_id"] == 0, local[0]
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["id"] == rid, runtime
    assert runtime["health"] == "online", runtime


def test_local_device_visible_when_installed_but_offline():
    _clean()
    _mk_local_engine(installed=1, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["health"] == "offline", runtime


def test_offline_engine_keeps_engine_card_and_device_card():
    _clean()
    _mk_local_engine(installed=1, healthy=0)
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices

    engines_payload = get_agent_runtimes(user=_user(), page=1, page_size=100)
    engines = engines_payload["runtimes"] if isinstance(engines_payload, dict) else engines_payload
    row = next((r for r in engines if (r.get("name") or "").lower() == _ENGINE), None)
    assert row is not None, engines
    assert row["health"] == "offline", row
    assert row["installed"] is True, row

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["installed"] is True and runtime["health"] == "offline", runtime


def test_credential_device_unaffected_without_engines():
    _clean()
    _mk_credential_device()
    from src.domains.mgmt.routes.settings import get_runtime_devices

    payload = get_runtime_devices(user=_user(), page=1, page_size=100)
    names = {d["name"] for d in payload["devices"]}
    assert _CRED in names, names
    assert _devices_with_engine(payload) == [], payload


def test_refresh_persists_full_snapshot_including_uninstalled(monkeypatch):
    _clean()
    import src.domains.runtime.public as runtime_public
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.routes import settings as settings_routes

    monkeypatch.setattr(runtime_public, "discover_runtimes",
                        lambda: [{"name": _ENGINE, "installed": False}])
    monkeypatch.setattr(runtime_public, "probe_local_engines",
                        lambda discovered: [{"name": _ENGINE, "installed": False,
                                             "healthy": False, "probe_status": "failed"}])
    monkeypatch.setattr(runtime_public, "scan_local_skills_with_detail", lambda name: [])
    captured = {}
    monkeypatch.setattr(user_db, "save_agent_runtimes",
                        lambda agents, host_name="": captured.update(agents=agents, host=host_name))

    out = settings_routes.refresh_agent_runtimes(user=_user())
    assert out == {"runtimes": []}, out
    assert captured["agents"] == [{"name": _ENGINE, "installed": False,
                                   "healthy": False, "probe_status": "failed"}], captured


def test_probe_loop_shares_refresh_persist_path(monkeypatch):
    _clean()
    import src.domains.runtime.public as runtime_public
    from src.domains.mgmt.user import db as user_db
    from src.api.server_tasks import probe_local_runtimes_once

    monkeypatch.setattr(runtime_public, "discover_runtimes",
                        lambda: [{"name": _ENGINE, "installed": True},
                                 {"name": _ENGINE + "-gone", "installed": False}])
    monkeypatch.setattr(runtime_public, "probe_local_engines",
                        lambda discovered: [{"name": _ENGINE, "installed": True,
                                             "healthy": True, "probe_status": "ok"},
                                            {"name": _ENGINE + "-gone", "installed": False,
                                             "healthy": False, "probe_status": "missing"}])
    monkeypatch.setattr(runtime_public, "scan_local_skills_with_detail",
                        lambda name: [{"name": "t4807-skill"}])
    captured = {}
    monkeypatch.setattr(user_db, "save_agent_runtimes",
                        lambda agents, host_name="": captured.update(agents=agents, host=host_name))

    assert probe_local_runtimes_once() == 1
    assert [a["name"] for a in captured["agents"]] == [_ENGINE, _ENGINE + "-gone"], captured
    uninstalled = captured["agents"][1]
    assert uninstalled["installed"] is False, uninstalled
    assert "local_skills_detail" not in uninstalled, uninstalled
    assert captured["agents"][0]["local_skills_detail"] == [{"name": "t4807-skill"}], captured
    assert captured["host"], captured


def test_host_credential_card_hidden_when_no_installed_engine():
    _clean()
    host = _local_host()
    cid = _mk_credential("t4807-host-cred", host)
    _mk_local_engine(installed=0, healthy=0, host=host)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    with _no_other_installed_local_engines():
        payload = get_runtime_devices(user=_user(), page=1, page_size=100)
    assert [d for d in payload["devices"] if d.get("credential_id") == cid] == [], payload
    assert payload["total"] == len(payload["devices"]), payload


def test_host_credential_card_recovers_after_engine_reinstalled():
    _clean()
    host = _local_host()
    cid = _mk_credential("t4807-host-cred", host)
    rid = _mk_local_engine(installed=0, healthy=0, host=host)
    from src.domains.mgmt.routes.settings import get_runtime_devices
    from src.domains.mgmt.user import db as user_db

    with _no_other_installed_local_engines():
        assert [d for d in get_runtime_devices(user=_user(), page=1, page_size=100)["devices"]
                if d.get("credential_id") == cid] == []

        user_db.save_agent_runtimes([{
            "name": _ENGINE, "installed": True, "healthy": True, "version": "1.0.0",
            "cli_path": "/usr/bin/opencode", "probe_status": "ok", "probe_latency": 1,
            "local_skills": [], "local_skills_detail": [],
        }], host_name=host)

        cards = [d for d in get_runtime_devices(user=_user(), page=1, page_size=100)["devices"]
                 if d.get("credential_id") == cid]
    assert len(cards) == 1, cards
    runtime = next(r for r in cards[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["id"] == rid, runtime
    assert runtime["health"] == "online" and runtime["installed"] is True, runtime
    assert cards[0]["health"] == "online", cards[0]


def test_host_credential_card_kept_offline_when_installed_but_unhealthy():
    _clean()
    host = _local_host()
    cid = _mk_credential("t4807-host-cred", host)
    _mk_local_engine(installed=1, healthy=0, host=host)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    with _no_other_installed_local_engines():
        cards = [d for d in get_runtime_devices(user=_user(), page=1, page_size=100)["devices"]
                 if d.get("credential_id") == cid]
    assert len(cards) == 1, cards
    runtime = next(r for r in cards[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["installed"] is True and runtime["health"] == "offline", runtime
    assert cards[0]["health"] == "offline", cards[0]


def test_remote_worker_device_unaffected_by_local_host_rule():
    _clean()
    cid = _mk_credential("t4807-remote-cred", "t4807-remote-host")
    _mk_remote_engine(cid, installed=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    cards = [d for d in get_runtime_devices(user=_user(), page=1, page_size=100)["devices"]
             if d.get("credential_id") == cid]
    assert len(cards) == 1, cards
    assert cards[0]["device_name"] == "t4807-remote-host", cards[0]
    assert any(r["name"] == _ENGINE for r in cards[0]["runtimes"]), cards[0]


def test_engine_list_hides_uninstalled_local_row():
    _clean()
    rid = _mk_local_engine(installed=0, healthy=0)
    from src.domains.mgmt.routes.settings import get_agent_runtimes

    rows = _engine_rows(get_agent_runtimes(user=_user(), page=1, page_size=100))
    assert [r for r in rows if r.get("id") == rid] == [], rows

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET installed=1, healthy=1 WHERE id=?", (rid,))
        db.commit()

    rows = _engine_rows(get_agent_runtimes(user=_user(), page=1, page_size=100))
    assert [r for r in rows if r.get("id") == rid and r.get("is_local")], rows
