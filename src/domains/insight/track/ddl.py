"""埋点域 DDL（归属 insight 域；由 db_setup 统一执行）。

沿用仓库既有写法：常量名 `_OBS_*_DDL`，db_setup 显式 import 后放进
`[("表名", _DDL), ...]` 列表；幂等插入用 `INSERT OR IGNORE`（mysql_compat 自动转 MySQL）。

方言约束：SQLite / MySQL 共同子集 —— 不用 JSON 函数、窗口函数、部分索引。
"""

_OBS_TRACK_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_event (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     VARCHAR(64) NOT NULL,
    day          VARCHAR(10) NOT NULL DEFAULT '',
    name         VARCHAR(64) NOT NULL DEFAULT '',
    type         VARCHAR(16) NOT NULL DEFAULT '',
    app_id       VARCHAR(32) NOT NULL DEFAULT '',
    app_version  VARCHAR(32) DEFAULT '',
    channel      VARCHAR(16) DEFAULT '',
    user_id      VARCHAR(32) DEFAULT '',
    org_id       VARCHAR(32) DEFAULT '',
    device_id    VARCHAR(40) DEFAULT '',
    session_id   VARCHAR(40) DEFAULT '',
    page_id      VARCHAR(48) DEFAULT '',
    repo_dim_id  BIGINT DEFAULT 0,
    node_kind    VARCHAR(16) NOT NULL DEFAULT '',
    anon         SMALLINT NOT NULL DEFAULT 0,
    props_json   TEXT DEFAULT '',
    sample_rate  REAL NOT NULL DEFAULT 1,
    client_ts    BIGINT NOT NULL DEFAULT 0,
    server_ts    TEXT DEFAULT (datetime('now')),
    ip_hash      VARCHAR(16) DEFAULT '',
    source       VARCHAR(16) NOT NULL DEFAULT 'client',
    UNIQUE (event_id)
)
"""

_OBS_TRACK_EVENT_DAY_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_obs_track_event_day_name ON obs_track_event (day, name)
"""

_OBS_TRACK_EVENT_PAGE_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_obs_track_event_day_page ON obs_track_event (day, page_id)
"""

_OBS_TRACK_UV_DAY_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_uv_day (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    day         VARCHAR(10) NOT NULL DEFAULT '',
    dim_type    VARCHAR(16) NOT NULL DEFAULT 'app',
    dim_value   VARCHAR(48) NOT NULL DEFAULT '',
    distinct_id VARCHAR(48) NOT NULL DEFAULT '',
    first_ts    TEXT DEFAULT '',
    UNIQUE (day, dim_type, dim_value, distinct_id)
)
"""

_OBS_TRACK_ROLLUP_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_rollup (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    resolution VARCHAR(8)  NOT NULL DEFAULT 'day',
    bucket     VARCHAR(13) NOT NULL DEFAULT '',
    metric     VARCHAR(32) NOT NULL DEFAULT '',
    app_id     VARCHAR(32) NOT NULL DEFAULT '',
    dim_key    VARCHAR(64) NOT NULL DEFAULT '',
    value      REAL NOT NULL DEFAULT 0,
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (resolution, bucket, metric, app_id, dim_key)
)
"""

_OBS_TRACK_DIM_REPO_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_dim_repo (
    repo_dim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key    VARCHAR(256) NOT NULL DEFAULT '',
    org_id      VARCHAR(32) DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (repo_key)
)
"""

_OBS_TRACK_DIM_NODE_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_dim_node (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id     VARCHAR(32) NOT NULL DEFAULT '',
    raw_node   VARCHAR(64) NOT NULL DEFAULT '',
    node_kind  VARCHAR(16) NOT NULL DEFAULT 'other',
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (app_id, raw_node)
)
"""

_OBS_TRACK_EVENT_CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_event_catalog (
    name         VARCHAR(64) PRIMARY KEY,
    type         VARCHAR(16) NOT NULL DEFAULT 'action',
    owner        VARCHAR(32) NOT NULL DEFAULT '',
    schema_json  TEXT NOT NULL DEFAULT '{}',
    status       VARCHAR(8)  NOT NULL DEFAULT 'active',
    since        VARCHAR(32) DEFAULT '',
    description  TEXT DEFAULT ''
)
"""

_OBS_TRACK_INGEST_REJECT_DDL = """
CREATE TABLE IF NOT EXISTS obs_track_ingest_reject (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        VARCHAR(10) NOT NULL DEFAULT '',
    reason     VARCHAR(32) NOT NULL DEFAULT '',
    event_name VARCHAR(64) DEFAULT '',
    cnt        INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (day, reason, event_name)
)
"""

#: db_setup 使用的顺序列表（先表、后索引）
OBS_TRACK_DDL_LIST = [
    ("obs_track_event", _OBS_TRACK_EVENT_DDL),
    ("obs_track_uv_day", _OBS_TRACK_UV_DAY_DDL),
    ("obs_track_rollup", _OBS_TRACK_ROLLUP_DDL),
    ("obs_track_dim_repo", _OBS_TRACK_DIM_REPO_DDL),
    ("obs_track_dim_node", _OBS_TRACK_DIM_NODE_DDL),
    ("obs_track_event_catalog", _OBS_TRACK_EVENT_CATALOG_DDL),
    ("obs_track_ingest_reject", _OBS_TRACK_INGEST_REJECT_DDL),
]