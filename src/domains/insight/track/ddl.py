
import re

from src.kernel.mysql_compat import get_db_backend

_COMMENT_RE = re.compile(r"\s+COMMENT\s+'(?:[^']|'')*'")


def _strip_column_comments(sql: str) -> str:
    return _COMMENT_RE.sub("", sql)


def _dialect_ddl(sql: str) -> str:
    try:
        backend = get_db_backend()
    except Exception:
        backend = "sqlite"
    return sql if backend == "mysql" else _strip_column_comments(sql)


_PK_COMMENT = "主键，应用侧生成的 UUID4，禁自增"

_OBS_TRACK_EVENT_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_event (
    id           VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    event_id     VARCHAR(64) NOT NULL COMMENT '事件唯一ID，客户端生成，幂等去重键',
    day          VARCHAR(10) NOT NULL DEFAULT '' COMMENT '事件归属日 YYYY-MM-DD，按钳制后的时间戳计算',
    name         VARCHAR(64) NOT NULL DEFAULT '' COMMENT '事件全名，取值见 events.json 事件目录',
    type         VARCHAR(16) NOT NULL DEFAULT '' COMMENT '事件类型：pageview 页面浏览 / action 行为',
    app_id       VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识，来自上报头 x-grape-app',
    app_version  VARCHAR(32) DEFAULT '' COMMENT '客户端版本号',
    channel      VARCHAR(16) DEFAULT '' COMMENT '来源渠道：web / desktop / cli',
    user_id      VARCHAR(32) DEFAULT '' COMMENT '宿主用户ID的PBKDF2伪名（32hex，不可反推，口径见 docs/track-ingest-budget.md「隐私字段」），匿名通道为空',
    org_id       VARCHAR(32) DEFAULT '' COMMENT '组织ID的PBKDF2伪名（32hex），匿名通道上报时为空',
    device_id    VARCHAR(40) DEFAULT '' COMMENT '设备ID的PBKDF2伪名（32hex，客户端原始值不入库）',
    session_id   VARCHAR(40) DEFAULT '' COMMENT '会话ID，一次访问一个',
    page_id      VARCHAR(48) DEFAULT '' COMMENT '页面或面板标识，pageview 类事件必填',
    repo_dim_id  VARCHAR(36) DEFAULT '' COMMENT '仓库维度ID（UUID），指向 grape_t_obs_track_dim_repo，空串=未关联仓库',
    node_kind    VARCHAR(16) NOT NULL DEFAULT '' COMMENT '归一后的标准节点，如 coding/review；原始值仍留在 props_json',
    anon         SMALLINT NOT NULL DEFAULT 0 COMMENT '是否匿名通道上报：1匿名 0认证',
    props_json   TEXT DEFAULT '' COMMENT '事件属性原始JSON，只进不查，按需离线解析',
    sample_rate  REAL NOT NULL DEFAULT 1 COMMENT '采样率，1表示未采样；小于1表示按比例保留',
    client_ts    BIGINT NOT NULL DEFAULT 0 COMMENT '客户端时间戳（毫秒），与服务器时间偏差超过7天会被钳制',
    server_ts    TEXT DEFAULT (datetime('now')) COMMENT '服务端接收时间',
    ip_hash      VARCHAR(16) DEFAULT '' COMMENT '客户端IP的PBKDF2伪名（16hex），用于限流与排障，不存明文IP',
    source       VARCHAR(16) NOT NULL DEFAULT 'client' COMMENT '来源：client 客户端自采 / server 服务端补采',
    UNIQUE (event_id)
)
"""

_OBS_TRACK_UV_DAY_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_uv_day (
    id          VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    day         VARCHAR(10) NOT NULL DEFAULT '' COMMENT '统计日 YYYY-MM-DD',
    dim_type    VARCHAR(16) NOT NULL DEFAULT 'app' COMMENT '去重维度类型：app 应用 / page 页面 / repo 仓库',
    dim_value   VARCHAR(48) NOT NULL DEFAULT '' COMMENT '去重维度的取值，与 dim_type 组合使用',
    distinct_id VARCHAR(48) NOT NULL DEFAULT '' COMMENT '去重主体：用户ID或设备ID',
    first_ts    TEXT DEFAULT '' COMMENT '该主体当日首次出现时间',
    UNIQUE (day, dim_type, dim_value, distinct_id)
)
"""

_OBS_TRACK_ROLLUP_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_rollup (
    id         VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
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
CREATE TABLE IF NOT EXISTS grape_t_obs_track_dim_repo (
    repo_dim_id VARCHAR(36) PRIMARY KEY COMMENT '仓库维度ID（应用侧生成 UUID4），事件表只存这个字符串',
    repo_key    VARCHAR(256) NOT NULL DEFAULT '' COMMENT '仓库唯一键，形如 gitcode:org/repo',
    org_id      VARCHAR(32) DEFAULT '' COMMENT '仓库所属组织ID',
    created_at  TEXT DEFAULT (datetime('now')) COMMENT '首次登记时间',
    UNIQUE (repo_key)
)
"""

_OBS_TRACK_DIM_NODE_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_dim_node (
    id         VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    app_id     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识',
    raw_node   VARCHAR(64) NOT NULL DEFAULT '' COMMENT '客户端上报的原始节点名，截断到64字符',
    node_kind  VARCHAR(16) NOT NULL DEFAULT 'other' COMMENT '归一后的节点类型，未命中别名表时为 other',
    updated_at TEXT DEFAULT (datetime('now')) COMMENT '最近一次出现时间',
    UNIQUE (app_id, raw_node)
)
"""

_OBS_TRACK_EVENT_CATALOG_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_event_catalog (
    name         VARCHAR(64) PRIMARY KEY COMMENT '事件全名，主键（业务自然键）',
    type         VARCHAR(16) NOT NULL DEFAULT 'action' COMMENT '事件类型：pageview / action',
    owner        VARCHAR(32) NOT NULL DEFAULT '' COMMENT '事件归属方，用于拒收时定责',
    schema_json  TEXT NOT NULL DEFAULT '{}' COMMENT '属性校验schema，服务端按它做类型与枚举校验',
    status       VARCHAR(8)  NOT NULL DEFAULT 'active' COMMENT '状态：active 收数中 / retired 已下线（下线后上报会被拒收）',
    since        VARCHAR(32) DEFAULT '' COMMENT '事件启用的版本或日期',
    description  TEXT DEFAULT '' COMMENT '事件用途说明'
)
"""

_OBS_TRACK_INGEST_REJECT_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_ingest_reject (
    id         VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    day        VARCHAR(10) NOT NULL DEFAULT '' COMMENT '拒收发生日 YYYY-MM-DD',
    reason     VARCHAR(32) NOT NULL DEFAULT '' COMMENT '拒收原因，固定枚举见 validate.REJECT_REASONS（unknown_event/enum_mismatch/bad_type/bad_shape/too_large/missing_event_id/not_allowed_on_anon/app_mismatch/clock_skew）',
    event_name VARCHAR(64) DEFAULT '' COMMENT '被拒事件名，无法解析时为空串',
    cnt        INTEGER NOT NULL DEFAULT 0 COMMENT '当日该原因的累计次数，每拒收一次加一',
    updated_at TEXT DEFAULT (datetime('now')) COMMENT '最近一次累加时间',
    UNIQUE (day, reason, event_name)
)
"""

_OBS_TRACK_AUDIT_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_audit (
    id            VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    event_type    VARCHAR(48) NOT NULL DEFAULT '' COMMENT '审计事件类型，如 device_token_issued',
    actor_user_id VARCHAR(32) DEFAULT '' COMMENT '操作者（宿主）用户ID的PBKDF2伪名（32hex）',
    app_id        VARCHAR(32) DEFAULT '' COMMENT '应用标识',
    device_id     VARCHAR(40) DEFAULT '' COMMENT '被签发令牌的设备ID的PBKDF2伪名（32hex）',
    ip            VARCHAR(64) DEFAULT '' COMMENT '来源IP的 HMAC-SHA256 截断值（16 hex，不可逆；禁存明文IP）',
    detail_json   TEXT DEFAULT '' COMMENT '附加信息JSON，禁含令牌/正文/内网地址',
    created_at    TEXT DEFAULT (datetime('now')) COMMENT '记录时间'
)
"""

_OBS_TRACK_VOICE_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS grape_t_obs_track_voice (
    id          VARCHAR(36) PRIMARY KEY COMMENT '主键，应用侧生成的 UUID4，禁自增',
    app_id      VARCHAR(32) NOT NULL DEFAULT '' COMMENT '应用标识：grape-kit / grape-cli',
    kind        VARCHAR(32) NOT NULL DEFAULT '' COMMENT '声音类型：complaint / wish / error_report',
    text        TEXT DEFAULT '' COMMENT '服务端脱敏后的声音正文，原文不落库',
    install_id  VARCHAR(40) DEFAULT '' COMMENT '设备ID的PBKDF2伪名（32hex），客户端原始值不入库',
    repo_ref    VARCHAR(256) DEFAULT '' COMMENT '仓库唯一键，可空',
    folded      SMALLINT NOT NULL DEFAULT 0 COMMENT '是否超过同源UTC日窗上限被折叠：1折叠 0正常',
    client_ts   BIGINT NOT NULL DEFAULT 0 COMMENT '服务端接收时刻（毫秒），与 received_at 同刻',
    received_at BIGINT NOT NULL DEFAULT 0 COMMENT '服务端接收时刻（毫秒）'
)
"""

_OBS_TRACK_AUDIT_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_grape_t_obs_track_audit_created
    ON grape_t_obs_track_audit (created_at)
"""

_OBS_TRACK_EVENT_DDL = _dialect_ddl(_OBS_TRACK_EVENT_DDL_MYSQL)
_OBS_TRACK_UV_DAY_DDL = _dialect_ddl(_OBS_TRACK_UV_DAY_DDL_MYSQL)
_OBS_TRACK_ROLLUP_DDL = _dialect_ddl(_OBS_TRACK_ROLLUP_DDL_MYSQL)
_OBS_TRACK_DIM_REPO_DDL = _dialect_ddl(_OBS_TRACK_DIM_REPO_DDL_MYSQL)
_OBS_TRACK_DIM_NODE_DDL = _dialect_ddl(_OBS_TRACK_DIM_NODE_DDL_MYSQL)
_OBS_TRACK_EVENT_CATALOG_DDL = _dialect_ddl(_OBS_TRACK_EVENT_CATALOG_DDL_MYSQL)
_OBS_TRACK_INGEST_REJECT_DDL = _dialect_ddl(_OBS_TRACK_INGEST_REJECT_DDL_MYSQL)
_OBS_TRACK_AUDIT_DDL = _dialect_ddl(_OBS_TRACK_AUDIT_DDL_MYSQL)
_OBS_TRACK_VOICE_DDL = _dialect_ddl(_OBS_TRACK_VOICE_DDL_MYSQL)

_OBS_TRACK_EVENT_DAY_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_grape_t_obs_track_event_day_name
    ON grape_t_obs_track_event (day, name)
"""

_OBS_TRACK_EVENT_PAGE_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_grape_t_obs_track_event_day_page
    ON grape_t_obs_track_event (day, page_id)
"""

_OBS_TRACK_VOICE_RECEIVED_APP_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_grape_t_obs_track_voice_received_app
    ON grape_t_obs_track_voice (received_at, app_id)
"""

_OBS_TRACK_VOICE_APP_INSTALL_RECEIVED_IDX_DDL = """
CREATE INDEX IF NOT EXISTS ix_grape_t_obs_track_voice_app_install_received
    ON grape_t_obs_track_voice (app_id, install_id, received_at)
"""

TABLE_EVENT = "grape_t_obs_track_event"
TABLE_UV_DAY = "grape_t_obs_track_uv_day"
TABLE_ROLLUP = "grape_t_obs_track_rollup"
TABLE_DIM_REPO = "grape_t_obs_track_dim_repo"
TABLE_DIM_NODE = "grape_t_obs_track_dim_node"
TABLE_CATALOG = "grape_t_obs_track_event_catalog"
TABLE_REJECT = "grape_t_obs_track_ingest_reject"
TABLE_AUDIT = "grape_t_obs_track_audit"
TABLE_VOICE = "grape_t_obs_track_voice"

LEGACY_TABLES = (
    "obs_track_event",
    "obs_track_uv_day",
    "obs_track_rollup",
    "obs_track_dim_repo",
    "obs_track_dim_node",
    "obs_track_event_catalog",
    "obs_track_ingest_reject",
)


def column_comments() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for table, ddl in (
        (TABLE_EVENT, _OBS_TRACK_EVENT_DDL_MYSQL),
        (TABLE_UV_DAY, _OBS_TRACK_UV_DAY_DDL_MYSQL),
        (TABLE_ROLLUP, _OBS_TRACK_ROLLUP_DDL_MYSQL),
        (TABLE_DIM_REPO, _OBS_TRACK_DIM_REPO_DDL_MYSQL),
        (TABLE_DIM_NODE, _OBS_TRACK_DIM_NODE_DDL_MYSQL),
        (TABLE_CATALOG, _OBS_TRACK_EVENT_CATALOG_DDL_MYSQL),
        (TABLE_REJECT, _OBS_TRACK_INGEST_REJECT_DDL_MYSQL),
        (TABLE_AUDIT, _OBS_TRACK_AUDIT_DDL_MYSQL),
        (TABLE_VOICE, _OBS_TRACK_VOICE_DDL_MYSQL),
    ):
        cols: dict[str, str] = {}
        for line in ddl.splitlines():
            m = re.match(r"\s*([a-z_][a-z0-9_]*)\s+\w", line)
            c = re.search(r"COMMENT\s+'((?:[^']|'')*)'", line)
            if m and c:
                cols[m.group(1)] = c.group(1).replace("''", "'")
        out[table] = cols
    return out


OBS_TRACK_DDL_LIST = [
    (TABLE_EVENT, _OBS_TRACK_EVENT_DDL),
    (TABLE_UV_DAY, _OBS_TRACK_UV_DAY_DDL),
    (TABLE_ROLLUP, _OBS_TRACK_ROLLUP_DDL),
    (TABLE_DIM_REPO, _OBS_TRACK_DIM_REPO_DDL),
    (TABLE_DIM_NODE, _OBS_TRACK_DIM_NODE_DDL),
    (TABLE_CATALOG, _OBS_TRACK_EVENT_CATALOG_DDL),
    (TABLE_REJECT, _OBS_TRACK_INGEST_REJECT_DDL),
    (TABLE_AUDIT, _OBS_TRACK_AUDIT_DDL),
    (TABLE_VOICE, _OBS_TRACK_VOICE_DDL),
]