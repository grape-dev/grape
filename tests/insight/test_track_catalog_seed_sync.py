"""Issue #7985：seed 对存量行的 schema_json 等字段回填（sqlite 内存库，不碰真实库）。

整点：seed 只用 INSERT OR IGNORE + description UPDATE，扩展/新增既有事件的 props 后重启
不会刷新存量行 schema_json，DB 目录与 EVENT_CATALOG 声明漂移（sys.heartbeat 3 vs 5、
cli.cmd.exec 5 vs 7）。这里锁住：预置旧 schema 行 → seed → DB 行与 EVENT_CATALOG 逐字段
一致，且重复播种幂等。
"""
import json
import sqlite3

from src.domains.insight.track import catalog

_DDL = (
    "CREATE TABLE grape_t_obs_track_event_catalog ("
    "name TEXT PRIMARY KEY, type TEXT, owner TEXT, schema_json TEXT, "
    "status TEXT, since TEXT, description TEXT)"
)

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
    conn.execute(_DDL)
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
    return (entry["type"], catalog.OWNER, schema_json, "active",
            catalog.CATALOG_VERSION, str(entry.get("description") or ""))


def test_seed_refreshes_stale_schema_on_existing_rows():
    conn = _conn()
    for name, props in _STALE_SCHEMA.items():
        conn.execute(
            "INSERT INTO grape_t_obs_track_event_catalog "
            "(name, type, owner, schema_json, status, since, description) "
            "VALUES (?, ?, ?, ?, 'active', '2026-11-30', '')",
            (name, catalog.BY_NAME[name]["type"], catalog.OWNER,
             json.dumps(props, ensure_ascii=False, sort_keys=True)),
        )

    catalog.seed(conn)

    for name in _STALE_SCHEMA:
        assert _row(conn, name) == _declared(catalog.BY_NAME[name]), name


def test_seed_field_sync_is_idempotent():
    conn = _conn()
    catalog.seed(conn)
    before = {e["name"]: _row(conn, e["name"]) for e in catalog.EVENT_CATALOG}

    assert catalog.seed(conn) == 0
    after = {e["name"]: _row(conn, e["name"]) for e in catalog.EVENT_CATALOG}
    assert after == before