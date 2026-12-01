"""埋点域 DDL（归属 insight 域；由 db_setup 统一执行）。

沿用仓库既有写法：常量名 `_OBS_*_DDL`，db_setup 显式 import 后放进
`[("表名", _DDL), ...]` 列表；幂等插入用 `INSERT OR IGNORE`（mysql_compat 自动转 MySQL）。

字段注释：单一事实来源写成 MySQL 形态（列级 `COMMENT '…'`），由 `_dialect_ddl()` 适配——
MySQL 原样保留（`SHOW FULL COLUMNS` / `information_schema.COLUMNS.COLUMN_COMMENT` 可读），
SQLite 剥掉（SQLite 不支持列注释，直接执行会语法错误）。进程启动时后端已固定，故在 import 期解析一次。
存量库（先建表、后加注释）由迁移 `202611300012 track-column-comments` 补齐。

方言约束：SQLite / MySQL 共同子集 —— 不用 JSON 函数、窗口函数、部分索引。
"""

import re

from src.kernel.mysql_compat import get_db_backend

#: 列注释不能带分号、不能含 `--`（SQL 解析器会在建表语句里截断）；本项目约定只用中文短语。
_COMMENT_RE = re.compile(r"\s+COMMENT\s+'(?:[^']|'')*'")


def _strip_column_comments(sql: str) -> str:
    """剥掉列级 COMMENT（给 SQLite 用：SQLite 无列注释语法）。"""
    return _COMMENT_RE.sub("", sql)


def _dialect_ddl(sql: str) -> str:
    try:
        backend = get_db_backend()
    except Exception:  # noqa: BLE001 - 后端未配置时按 SQLite 处理（最保守）
        backend = "sqlite"
    return sql if backend == "mysql" else _strip_column_comments(sql)


_OBS_TRACK_EVENT_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_event (
    id           INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '自增主键',
    event_id     VARCHAR(64) NOT NULL COMMENT '事件唯一ID，客户端生成，幂等去重键',
    day          VARCHAR(10) NOT NULL DEFAULT '' COMMENT '事件归属日 YYYY-MM-DD，按钳制后的时间戳计算',
    name         VARCHAR(64) NOT NULL DEFAULT '' COMMENT '事件全名，取值见 events.json 事件目录',
    type         VARCHAR(16) NOT NULL DEFAULT '' COMMENT '事件类型：pageview 页面浏览 / action 行为',
    app_id       VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识，来自上报头 x-grape-app',
    app_version  VARCHAR(32) DEFAULT '' COMMENT '客户端版本号',
    channel      VARCHAR(16) DEFAULT '' COMMENT '来源渠道：web / desktop / cli',
    user_id      VARCHAR(32) DEFAULT '' COMMENT '用户ID，匿名通道上报时为空',
    org_id       VARCHAR(32) DEFAULT '' COMMENT '组织ID，匿名通道上报时为空',
    device_id    VARCHAR(40) DEFAULT '' COMMENT '设备ID，客户端本地生成',
    session_id   VARCHAR(40) DEFAULT '' COMMENT '会话ID，一次访问一个',
    page_id      VARCHAR(48) DEFAULT '' COMMENT '页面或面板标识，pageview 类事件必填',
    repo_dim_id  BIGINT DEFAULT 0 COMMENT '仓库维度ID，指向 obs_track_dim_repo，0=未关联仓库',
    node_kind    VARCHAR(16) NOT NULL DEFAULT '' COMMENT '归一后的标准节点，如 coding/review；原始值仍留在 props_json',
    anon         SMALLINT NOT NULL DEFAULT 0 COMMENT '是否匿名通道上报：1匿名 0认证',
    props_json   TEXT DEFAULT '' COMMENT '事件属性原始JSON，只进不查，按需离线解析',
    sample_rate  REAL NOT NULL DEFAULT 1 COMMENT '采样率，1表示未采样；小于1表示按比例保留',
    client_ts    BIGINT NOT NULL DEFAULT 0 COMMENT '客户端时间戳（毫秒），与服务器时间偏差超过7天会被钳制',
    server_ts    TEXT DEFAULT (datetime('now')) COMMENT '服务端接收时间',
    ip_hash      VARCHAR(16) DEFAULT '' COMMENT '客户端IP的短哈希，用于限流与排障，不存明文IP',
    source       VARCHAR(16) NOT NULL DEFAULT 'client' COMMENT '来源：client 客户端自采 / server 服务端补采',
    UNIQUE (event_id)
)
"""

_OBS_TRACK_UV_DAY_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_uv_day (
    id          INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '自增主键',
    day         VARCHAR(10) NOT NULL DEFAULT '' COMMENT '统计日 YYYY-MM-DD',
    dim_type    VARCHAR(16) NOT NULL DEFAULT 'app' COMMENT '去重维度类型：app 应用 / page 页面 / repo 仓库',
    dim_value   VARCHAR(48) NOT NULL DEFAULT '' COMMENT '去重维度的取值，与 dim_type 组合使用',
    distinct_id VARCHAR(48) NOT NULL DEFAULT '' COMMENT '去重主体：用户ID或设备ID',
    first_ts    TEXT DEFAULT '' COMMENT '该主体当日首次出现时间',
    UNIQUE (day, dim_type, dim_value, distinct_id)
)
"""

_OBS_TRACK_ROLLUP_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_rollup (
    id         INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '自增主键',
    resolution VARCHAR(8)  NOT NULL DEFAULT 'day' COMMENT '汇总粒度：day 按天 / hour 按小时',
    bucket     VARCHAR(13) NOT NULL DEFAULT '' COMMENT '时间桶，按粒度取 YYYY-MM-DD 或 YYYY-MM-DD HH',
    metric     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '指标名，如 event_cnt / uv',
    app_id     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识',
    dim_key    VARCHAR(64) NOT NULL DEFAULT '' COMMENT '维度键，形如 page:panel，全局汇总为空串',
    value      REAL NOT NULL DEFAULT 0 COMMENT '指标值',
    updated_at TEXT DEFAULT (datetime('now')) COMMENT '最近一次汇总写入时间',
    UNIQUE (resolution, bucket, metric, app_id, dim_key)
)
"""

_OBS_TRACK_DIM_REPO_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_dim_repo (
    repo_dim_id INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '仓库维度ID，事件表只存这个整数',
    repo_key    VARCHAR(256) NOT NULL DEFAULT '' COMMENT '仓库唯一键，形如 gitcode:org/repo',
    org_id      VARCHAR(32) DEFAULT '' COMMENT '仓库所属组织ID',
    created_at  TEXT DEFAULT (datetime('now')) COMMENT '首次登记时间',
    UNIQUE (repo_key)
)
"""

_OBS_TRACK_DIM_NODE_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_dim_node (
    id         INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '自增主键',
    app_id     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识',
    raw_node   VARCHAR(64) NOT NULL DEFAULT '' COMMENT '客户端上报的原始节点名，截断到64字符',
    node_kind  VARCHAR(16) NOT NULL DEFAULT 'other' COMMENT '归一后的节点类型，未命中别名表时为 other',
    updated_at TEXT DEFAULT (datetime('now')) COMMENT '最近一次出现时间',
    UNIQUE (app_id, raw_node)
)
"""

_OBS_TRACK_EVENT_CATALOG_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_event_catalog (
    name         VARCHAR(64) PRIMARY KEY COMMENT '事件全名，主键',
    type         VARCHAR(16) NOT NULL DEFAULT 'action' COMMENT '事件类型：pageview / action',
    owner        VARCHAR(32) NOT NULL DEFAULT '' COMMENT '事件归属方，用于拒收时定责',
    schema_json  TEXT NOT NULL DEFAULT '{}' COMMENT '属性校验schema，服务端按它做类型与枚举校验',
    status       VARCHAR(8)  NOT NULL DEFAULT 'active' COMMENT '状态：active 收数中 / retired 已下线（下线后上报会被拒收）',
    since        VARCHAR(32) DEFAULT '' COMMENT '事件启用的版本或日期',
    description  TEXT DEFAULT '' COMMENT '事件用途说明'
)
"""

_OBS_TRACK_INGEST_REJECT_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS obs_track_ingest_reject (
    id         INTEGER PRIMARY KEY AUTOINCREMENT COMMENT '自增主键',
    day        VARCHAR(10) NOT NULL DEFAULT '' COMMENT '拒收发生日 YYYY-MM-DD',
    reason     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '拒收原因：unknown_event 未登记事件 / enum_mismatch 枚举越界 / clock_skew 时间戳偏差过大',
    event_name VARCHAR(64) DEFAULT '' COMMENT '被拒事件名，无法解析时为空串',
    cnt        INTEGER NOT NULL DEFAULT 0 COMMENT '当日该原因的累计次数，每拒收一次加一',
    updated_at TEXT DEFAULT (datetime('now')) COMMENT '最近一次累加时间',
    UNIQUE (day, reason, event_name)
)
"""

# 对外常量：按当前后端解析成可直接执行的 DDL（MySQL 带注释 / SQLite 已剥注释）。
_OBS_TRACK_EVENT_DDL = _dialect_ddl(_OBS_TRACK_EVENT_DDL_MYSQL)
_OBS_TRACK_UV_DAY_DDL = _dialect_ddl(_OBS_TRACK_UV_DAY_DDL_MYSQL)
_OBS_TRACK_ROLLUP_DDL = _dialect_ddl(_OBS_TRACK_ROLLUP_DDL_MYSQL)
_OBS_TRACK_DIM_REPO_DDL = _dialect_ddl(_OBS_TRACK_DIM_REPO_DDL_MYSQL)
_OBS_TRACK_DIM_NODE_DDL = _dialect_ddl(_OBS_TRACK_DIM_NODE_DDL_MYSQL)
_OBS_TRACK_EVENT_CATALOG_DDL = _dialect_ddl(_OBS_TRACK_EVENT_CATALOG_DDL_MYSQL)
_OBS_TRACK_INGEST_REJECT_DDL = _dialect_ddl(_OBS_TRACK_INGEST_REJECT_DDL_MYSQL)

_OBS_TRACK_EVENT_DAY_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_obs_track_event_day_name ON obs_track_event (day, name)
"""

_OBS_TRACK_EVENT_PAGE_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_obs_track_event_day_page ON obs_track_event (day, page_id)
"""


def column_comments() -> dict[str, dict[str, str]]:
    """表名 → {列名: 注释}，从 MySQL 形态的建表语句里解析（迁移补注释用，单一口径）。"""
    out: dict[str, dict[str, str]] = {}
    for table, ddl in (
        ("obs_track_event", _OBS_TRACK_EVENT_DDL_MYSQL),
        ("obs_track_uv_day", _OBS_TRACK_UV_DAY_DDL_MYSQL),
        ("obs_track_rollup", _OBS_TRACK_ROLLUP_DDL_MYSQL),
        ("obs_track_dim_repo", _OBS_TRACK_DIM_REPO_DDL_MYSQL),
        ("obs_track_dim_node", _OBS_TRACK_DIM_NODE_DDL_MYSQL),
        ("obs_track_event_catalog", _OBS_TRACK_EVENT_CATALOG_DDL_MYSQL),
        ("obs_track_ingest_reject", _OBS_TRACK_INGEST_REJECT_DDL_MYSQL),
    ):
        cols: dict[str, str] = {}
        for line in ddl.splitlines():
            m = re.match(r"\s*([a-z_][a-z0-9_]*)\s+\w", line)
            c = re.search(r"COMMENT\s+'((?:[^']|'')*)'", line)
            if m and c:
                cols[m.group(1)] = c.group(1).replace("''", "'")
        out[table] = cols
    return out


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