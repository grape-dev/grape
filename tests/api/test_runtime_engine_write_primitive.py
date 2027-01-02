import contextlib
import json
import sqlite3

import pytest

from src.domains.runtime import public as rt


@pytest.fixture()
def runtime_db(monkeypatch):
    from src.kernel import session_manager as sm
    db = sqlite3.connect(':memory:')
    sm.db.backup(db)
    for table in ('agent_runtimes', 'runtime_credentials', 'engine_capabilities'):
        db.execute(f"DELETE FROM {table}")
    db.execute("INSERT INTO runtime_credentials (id, status, token_hash, name)"
               " VALUES (5, 'active', 'x', 'cred-5')")
    db.commit()

    @contextlib.contextmanager
    def _tx():
        c = db.cursor()
        yield c
        db.commit()

    @contextlib.contextmanager
    def _cursor(write=False, hold_process_lock=True):
        c = db.cursor()
        yield c
        if write:
            db.commit()

    monkeypatch.setattr(rt, '_any_tx', _tx)
    monkeypatch.setattr(rt, '_any_cursor', _cursor)
    yield db
    db.close()


def _seed(runtime_db, name, **cols):
    cols.setdefault('scope', 'global')
    cols.setdefault('owner_id', '')
    cols.setdefault('credential_id', 0)
    cols['name'] = name
    keys = ', '.join(cols)
    marks = ', '.join('?' for _ in cols)
    cur = runtime_db.execute(
        f"INSERT INTO agent_runtimes ({keys}) VALUES ({marks})", tuple(cols.values()))
    runtime_db.commit()
    return cur.lastrowid


def test_upsert_local_runtimes_updates_existing(runtime_db):
    rid = _seed(runtime_db, 'opencode', host_name='host-a', status='offline',
                last_seen_at='2026-11-13T00:00:00+00:00')
    out = rt.upsert_local_runtimes(
        [{"name": "OpenCode", "installed": True, "healthy": True, "display_name": "OpenCode"}],
        "global", "", "host-a", "2026-11-13T16:00:00+00:00")
    assert out["upserted"] == 1 and out["inserted"] == 0
    assert out["ids"] == {"opencode": rid}
    status, display_name, seen = runtime_db.execute(
        "SELECT status, display_name, last_seen_at FROM agent_runtimes WHERE id=?",
        (rid,)).fetchone()
    assert status == 'online'
    assert display_name == 'OpenCode'
    assert seen == '2026-11-13T16:00:00+00:00'


def test_upsert_local_runtimes_rebinds_host_owned_row(runtime_db):
    rid = _seed(runtime_db, 'opencode', host_name='', status='offline')
    out = rt.upsert_local_runtimes(
        [{"name": "opencode", "installed": True, "healthy": True}],
        "global", "", "host-a", "T")
    assert out["ids"] == {"opencode": rid}
    assert runtime_db.execute(
        "SELECT host_name FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0] == 'host-a'


def test_upsert_local_runtimes_inserts_new_agent(runtime_db):
    out = rt.upsert_local_runtimes(
        [{"name": "qa-bot", "installed": True, "healthy": True}],
        "global", "", "host-a", "T")
    assert out["inserted"] == 1
    rows = runtime_db.execute(
        "SELECT name, installed, host_name, agent_tags FROM agent_runtimes").fetchall()
    assert len(rows) == 1
    name, installed, host_name, tags = rows[0]
    assert (name, installed, host_name) == ('qa-bot', 1, 'host-a')
    derived = json.loads(tags or '[]')
    assert 'all' in derived and 'scope:global' in derived
    assert runtime_db.execute(
        "SELECT COUNT(*) FROM engine_capabilities WHERE runtime_id=? AND enabled=1",
        (out["ids"]["qa-bot"],)).fetchone()[0] == len(derived)


def test_upsert_local_runtimes_skips_uninstalled_new_agent(runtime_db):
    out = rt.upsert_local_runtimes([{"name": "nope", "installed": False}],
                                   "global", "", "host-a", "T")
    assert out == {"upserted": 0, "inserted": 0, "pruned": 0, "deduped": 0, "ids": {}}
    assert runtime_db.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0] == 0


def test_upsert_local_runtimes_prunes_stale_names_only(runtime_db):
    _seed(runtime_db, 'gone-1', host_name='host-a')
    _seed(runtime_db, 'gone-2', host_name='host-a')
    _seed(runtime_db, 'other-host', host_name='host-b')
    out = rt.upsert_local_runtimes(
        [{"name": "keeper", "installed": True, "healthy": True}],
        "global", "", "host-a", "T")
    assert out["pruned"] == 2
    assert sorted(r[0] for r in runtime_db.execute(
        "SELECT name FROM agent_runtimes")) == ['keeper', 'other-host']


def test_stale_cleanup_keeps_credential_owned_rows(runtime_db):
    cred_rid = _seed(runtime_db, 'gone-1', host_name='host-a', credential_id=5)
    _seed(runtime_db, 'gone-2', host_name='host-a')
    out = rt.upsert_local_runtimes(
        [{"name": "keeper", "installed": True, "healthy": True}],
        "global", "", "host-a", "T")
    assert out["pruned"] == 1
    assert runtime_db.execute(
        "SELECT name FROM agent_runtimes WHERE id=?", (cred_rid,)).fetchone() == ('gone-1',)


def test_ensure_default_runtime_prefers_online_row(runtime_db):
    _seed(runtime_db, 'opencode', host_name='h1', status='offline',
          last_seen_at='2026-11-13T00:00:00+00:00')
    online = _seed(runtime_db, 'opencode', host_name='h2', status='online',
                   last_seen_at='2026-11-14T00:00:00+00:00')
    out = rt.ensure_default_runtime("opencode", "Opencode", 1, "/usr/bin/oc",
                                    "1.0", 1, "opencode", "global")
    assert out == {"id": online, "created": False}


def test_ensure_default_runtime_skips_inactive_credential_row(runtime_db):
    runtime_db.execute("UPDATE runtime_credentials SET status='revoked' WHERE id=5")
    runtime_db.commit()
    _seed(runtime_db, 'opencode', host_name='h1', status='online', credential_id=5)
    out = rt.ensure_default_runtime("opencode", "Opencode", 1, "/usr/bin/oc",
                                    "1.0", 1, "opencode", "global")
    assert out["created"] is True
    row = runtime_db.execute(
        "SELECT scope, owner_id FROM agent_runtimes WHERE id=?", (out["id"],)).fetchone()
    assert row == ('global', '')


def test_set_agent_tags_serializes_json(runtime_db):
    rid = _seed(runtime_db, 'opencode')
    assert rt.set_agent_tags(rid, ["sre", "qa"]) == 1
    assert json.loads(runtime_db.execute(
        "SELECT agent_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]) == ["sre", "qa"]
