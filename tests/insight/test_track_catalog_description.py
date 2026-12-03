"""埋点目录 seed 的 description 落库与回填（sqlite 内存库，不碰真实库）。

整点：grape_t_obs_track_event_catalog.description 之前全空——EVENT_CATALOG 没写文案、
seed 把值写死成 ""。这里锁住三件事：
1. 首次播种：每条事件的 description 真的写进表；
2. 存量行回填：INSERT OR IGNORE 命中不了老行，老行（description 空）要被 UPDATE 补上；
3. 幂等：重复播种不重复计数、描述保持稳定。
"""
import sqlite3

from src.domains.insight.track import catalog

_DDL = (
    "CREATE TABLE grape_t_obs_track_event_catalog ("
    "name TEXT PRIMARY KEY, type TEXT, owner TEXT, schema_json TEXT, "
    "status TEXT, since TEXT, description TEXT)"
)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(_DDL)
    return conn


def test_seed_writes_description_for_every_event():
    conn = _conn()

    added = catalog.seed(conn)

    assert added == len(catalog.EVENT_CATALOG)
    rows = dict(conn.execute("SELECT name, description FROM grape_t_obs_track_event_catalog"))
    for e in catalog.EVENT_CATALOG:
        assert rows[e["name"]] == e["description"], e["name"]
        assert rows[e["name"]], f"{e['name']} 描述为空"


def test_seed_backfills_existing_rows():
    """上线前的存量行（description 空）要被回填，而不是永远空着。"""
    conn = _conn()
    conn.execute(
        "INSERT INTO grape_t_obs_track_event_catalog "
        "(name, type, owner, schema_json, status, since, description) "
        "VALUES ('grape.chat', 'pageview', 'grape-dsh', '{}', 'active', '2026-11-30', '')"
    )

    added = catalog.seed(conn)

    assert added == len(catalog.EVENT_CATALOG) - 1, "已存在的行不该重复计数"
    desc = conn.execute(
        "SELECT description FROM grape_t_obs_track_event_catalog WHERE name='grape.chat'"
    ).fetchone()[0]
    assert desc == catalog.BY_NAME["grape.chat"]["description"]


def test_seed_is_idempotent():
    conn = _conn()
    catalog.seed(conn)

    assert catalog.seed(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM grape_t_obs_track_event_catalog").fetchone()[0] == len(
        catalog.EVENT_CATALOG
    )