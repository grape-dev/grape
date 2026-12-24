import secrets

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine.role_caps import ensure_role_caps, role_rows
from src.domains.runtime.public import role_caps_inventory


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                      "(SELECT id FROM agent_runtimes WHERE name LIKE 'b3396bf-%')")
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'b3396bf-%'")
            db.commit()
    _run()
    yield
    _run()


def _mk_engine(name, role_tags="", user_set=0, creds=(), derived=True, roles=()):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, credential_id, scope, owner_id, host_name, "
            "installed, healthy, status, role_tags, tags_user_set) "
            "VALUES (?, 0, 'user', '44', 'b3396bf-host', 1, 1, 'online', ?, ?)",
            (name, role_tags, user_set))
        rid = c.lastrowid
        tags = list(creds) + (["engine:opencode", "scene:default", "scope:global"] if derived else [])
        tags += list(roles)
        for t in tags:
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)", (rid, t))
        db.commit()
        return rid


def _caps(rid):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 ORDER BY tag",
            (rid,)).fetchall()
    return [r[0] for r in rows]


class TestEnsureRoleCaps:
    def test_derived_only_without_declaration_backfills_all(self):
        rid = _mk_engine("b3396bf-a")
        _tags, roles = role_rows(db.cursor(), rid)
        assert roles == []
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert written == ["all"]
        assert "all" in _caps(rid)

    def test_derived_only_with_declaration_backfills_declared(self):
        rid = _mk_engine("b3396bf-b", role_tags='["sre"]')
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert written == ["sre"], written
        assert "all" not in _caps(rid)
        assert "sre" in _caps(rid)

    def test_multi_role_declaration_backfills_all_roles(self):
        rid = _mk_engine("b3396bf-m", role_tags='["sre","qa"]')
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert sorted(written) == ["qa", "sre"], written
        caps = _caps(rid)
        assert "sre" in caps and "qa" in caps, caps
        assert "all" not in caps

    def test_illegal_declaration_falls_back_to_all(self):
        rid = _mk_engine("b3396bf-c", role_tags='["not-a-role"]')
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert written == ["all"]

    def test_user_set_empty_roles_is_backfilled_as_legacy(self):
        rid = _mk_engine("b3396bf-d", user_set=1)
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert written == ["all"]
        assert ("all" in [t for t in _caps(rid) if ":" not in t])

    def test_existing_role_rows_not_overwritten(self):
        rid = _mk_engine("b3396bf-e", roles=("chat",))
        written = ensure_role_caps(db.cursor(), rid)
        db.commit()
        assert written == []
        assert "all" not in _caps(rid)

    def test_unknown_runtime_is_noop(self):
        assert ensure_role_caps(db.cursor(), 987654321) == []


class TestLocalDiscoveryBackfill:
    def test_local_discovery_update_path_backfills_all(self):
        from src.domains.runtime.public import upsert_local_runtimes
        name = "b3396bf-" + secrets.token_hex(3)
        rid = _mk_engine(name)
        assert all(":" in t for t in _caps(rid))
        upsert_local_runtimes(
            [{"name": name, "display_name": name, "installed": True, "healthy": True,
              "cli_path": "/bin/true", "version": "0", "pip_package": ""}],
            "user", "44", "b3396bf-host", "2026-11-23T00:00:00+00:00")
        assert "all" in _caps(rid), _caps(rid)

    def test_local_discovery_respects_declaration(self):
        from src.domains.runtime.public import upsert_local_runtimes
        name = "b3396bf-" + secrets.token_hex(3)
        rid = _mk_engine(name, role_tags='["sre"]')
        upsert_local_runtimes(
            [{"name": name, "display_name": name, "installed": True, "healthy": True,
              "cli_path": "/bin/true", "version": "0", "pip_package": ""}],
            "user", "44", "b3396bf-host", "2026-11-23T00:00:00+00:00")
        assert "sre" in _caps(rid) and "all" not in _caps(rid), _caps(rid)


def test_disabled_role_row_is_not_reopened():
    rid = _mk_engine("b3396bf-f")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,0)", (rid, "all"))
        db.commit()
    _tags, roles = role_rows(db.cursor(), rid)
    assert roles == []
    assert ensure_role_caps(db.cursor(), rid) == []
    db.commit()
    with db_lock:
        rows = db.cursor().execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=? AND tag='all'", (rid,)).fetchall()
    assert rows == [("all", 0)], rows


def test_ensure_is_idempotent_when_disabled_row_exists():
    rid = _mk_engine("b3396bf-g")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,0)", (rid, "all"))
        db.commit()
    for _ in range(3):
        assert ensure_role_caps(db.cursor(), rid) == []
        db.commit()


def test_role_caps_inventory_counts_disabled_rows():
    from src.domains.runtime.public import role_caps_inventory

    rid_off = _mk_engine("b3396inv-off")
    rid_on = _mk_engine("b3396inv-on")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,0)", (rid_off, "all"))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)", (rid_on, "all"))
        db.commit()
    inv = role_caps_inventory()
    assert inv.get(rid_off) == {"total": 1, "enabled": 0}, inv.get(rid_off)
    assert inv.get(rid_on) == {"total": 1, "enabled": 1}, inv.get(rid_on)


def test_role_caps_inventory_ignores_non_domain_tags():
    rid = _mk_engine("b3396bf-m4")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,0)", (rid, "bogus"))
        db.commit()
    inv = role_caps_inventory([rid])
    assert rid not in inv or inv[rid]["total"] == 0, inv


def test_role_caps_inventory_scopes_to_given_ids():
    rid_a = _mk_engine("b3396bf-m2a", roles=["all"])
    rid_b = _mk_engine("b3396bf-m2b", roles=["all"])
    inv = role_caps_inventory([rid_a])
    assert inv.get(rid_a) == {"total": 1, "enabled": 1}, inv
    assert rid_b not in inv, inv
    assert role_caps_inventory([]) == {}



def test_role_tag_domain_order_is_stable():
    from src.domains.runtime.public import role_tag_domain
    d = role_tag_domain()
    assert d[0] == "all"
    assert list(d[1:]) == sorted(d[1:]), d
    assert role_tag_domain() == d


def test_ensure_role_caps_logs_backfill(caplog):
    import logging
    rid = _mk_engine("b3396bf-log")
    with db_lock:
        db.cursor().execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (rid,))
        db.commit()
    with caplog.at_level(logging.INFO):
        written = ensure_role_caps(db.cursor(), rid, declared=[], user_set=0, source="probe")
    assert written == ["all"], written
    assert any("role caps backfilled" in r.getMessage() and str(rid) in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]


def test_ensure_skips_when_role_row_appears_concurrently():
    rid = _mk_engine("b3396bf-race")
    with db_lock:
        db.cursor().execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (rid,))
        db.commit()

    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)", (rid, "chat"))
        db.commit()
        written = ensure_role_caps(c, rid, declared=[], user_set=0, source="probe")
        db.commit()
    assert written == [], written
    tags = sorted(t for (t,) in db.cursor().execute(
        "SELECT tag FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall())
    assert tags == ["chat"], tags
