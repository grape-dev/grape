"""Issue #7985：seed 对存量行回填 schema 等字段，同时保留 status 与 since。

扩展/新增既有事件的 props 后重启会刷新存量行 schema_json，但不会复活 retired
事件，也不会覆盖既有 since；重复播种保持幂等。
"""
import json
import sqlite3

from src.domains.insight.track import catalog, ddl as _ddl


# #7962 扩展前的存量行：sys.heartbeat 3 props、cli.cmd.exec 5 props
_STALE_SCHEMA = {
    "sys.heartbeat": {
        "local_pv": {"type": "integer", "min": 0},
        "local_events": {"type": "integer", "min": 0},
        "dropped": {"type": "integer", "min": 0},
    },
    "cli.cmd.exec": {
        "command": {"type": "string", "max": 32},
        "ok": {"type": "boolean"},
        "exit_code": {"enum": ["ok", "nonzero"]},
        "duration_ms": {"type": "integer", "min": 0, "max": 600000},
        "harness": {"enum": ["claude", "cursor", "codex", "windsurf",
                             "vscode", "terminal"]},
    },
}


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(dict(_ddl.OBS_TRACK_DDL_LIST)[_ddl.TABLE_CATALOG])
    return conn


def _row(conn, name):
    return conn.execute(
        "SELECT type, owner, schema_json, status, since, description "
        "FROM grape_t_obs_track_event_catalog WHERE name=?", (name,)
    ).fetchone()


def _declared(entry):
    schema_json = "{}"
    if entry.get("props"):
        schema_json = json.dumps(entry["props"], ensure_ascii=False, sort_keys=True)
    return (entry["type"], catalog.OWNER, schema_json,
            str(entry.get("description") or ""))


def _insert_existing(conn, name, props, status, since):
    conn.execute(
        "INSERT INTO grape_t_obs_track_event_catalog "
        "(name, type, owner, schema_json, status, since, description) "
        "VALUES (?, ?, ?, ?, ?, ?, '')",
        (name, catalog.BY_NAME[name]["type"], catalog.OWNER,
         json.dumps(props, ensure_ascii=False, sort_keys=True), status, since),
    )


def test_seed_refreshes_stale_schema_and_preserves_status_and_since():
    conn = _conn()
    existing = {
        "sys.heartbeat": ("active", "2026-11-30"),
        "cli.cmd.exec": ("retired", "2026-09-01"),
    }
    for name, props in _STALE_SCHEMA.items():
        _insert_existing(conn, name, props, *existing[name])

    catalog.seed(conn)

    for name, (status, since) in existing.items():
        declared_type, declared_owner, declared_schema, declared_desc = _declared(
            catalog.BY_NAME[name]
        )
        assert _row(conn, name) == (
            declared_type, declared_owner, declared_schema,
            status, since, declared_desc,
        ), name


def test_seed_field_sync_is_idempotent():
    conn = _conn()
    catalog.seed(conn)
    before = {e["name"]: _row(conn, e["name"]) for e in catalog.EVENT_CATALOG}

    assert catalog.seed(conn) == 0
    after = {e["name"]: _row(conn, e["name"]) for e in catalog.EVENT_CATALOG}
    assert after == before


def test_seed_preserves_retired_event_and_old_since_across_repeated_runs():
    conn = _conn()
    _insert_existing(conn, "tool.invoke",
                     {"tool": {"type": "string", "max": 32}},
                     "retired", "2026-08-15")

    catalog.seed(conn)
    first = _row(conn, "tool.invoke")
    catalog.seed(conn)
    second = _row(conn, "tool.invoke")

    assert first == second
    expected = _declared(catalog.BY_NAME["tool.invoke"])
    assert first == (*expected[:3], "retired", "2026-08-15", expected[3])
