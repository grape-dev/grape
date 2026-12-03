"""埋点 7 张表改名 + UUID 主键重建（A6 表名前缀 / A12 字符串主键）。

背景（架构守护 3.0 复审 BLOCKED）：
- A6：grape 主控系统的业务表一律 `grape_t_` 前缀；原表名 `obs_track_*` 不合口径。
- A12：新增表禁自增主键；原 6 张表用 `INTEGER PRIMARY KEY AUTOINCREMENT`。

做法（与 `webhook_rejects_uuid_pk.py` 同一套口径）：
1. 先按新口径建 7 张新表（DDL 来自 `track/ddl.py`，与新装库/`_NEW_TABLES` 同一份常量）；
2. 旧表存在就把行搬进新表，主键按旧行 id **确定性派生** `uuid5(NS, "<旧表>:<旧 id>")`，
   使重试幂等；`grape_t_obs_track_event.repo_dim_id` 从旧的整数换码换成对应的仓库 UUID
   （由旧 `obs_track_dim_repo` 的行 id 派生，搬迁时在内存里建映射）；
3. 旧表 DROP（危险 DDL，只走 `_destructive_ddl` 唯一入口，过 min_code_version 门槛；
   被拦截则 raise 不盖章，下次启动重试）；
4. post_check 复核：旧表已无、7 张新表在位且主键是 VARCHAR(36)。

幂等：新表 `CREATE TABLE IF NOT EXISTS`；搬运用 INSERT IGNORE；旧表不存在即跳过。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

log = logging.getLogger(__name__)

#: 派生主键的固定命名空间：与旧表名 + 旧行 id 一起决定新主键，保证重试落到同一主键。
_ID_NAMESPACE = uuid.UUID("3f2a1c88-4d1e-5b6a-9c27-0e5d7a9b1f42")

#: 旧表 → (新表, 需要搬运的列)。主键列新表统一叫 id（dim_repo 是 repo_dim_id，catalog 是 name）。
LEGACY = (
    ("obs_track_dim_repo", "grape_t_obs_track_dim_repo",
     ("repo_key", "org_id", "created_at")),
    ("obs_track_dim_node", "grape_t_obs_track_dim_node",
     ("app_id", "raw_node", "node_kind", "updated_at")),
    ("obs_track_event_catalog", "grape_t_obs_track_event_catalog",
     ("name", "type", "owner", "schema_json", "status", "since", "description")),
    ("obs_track_event", "grape_t_obs_track_event",
     ("event_id", "day", "name", "type", "app_id", "app_version", "channel", "user_id",
      "org_id", "device_id", "session_id", "page_id", "repo_dim_id", "node_kind", "anon",
      "props_json", "sample_rate", "client_ts", "server_ts", "ip_hash", "source")),
    ("obs_track_uv_day", "grape_t_obs_track_uv_day",
     ("day", "dim_type", "dim_value", "distinct_id", "first_ts")),
    ("obs_track_rollup", "grape_t_obs_track_rollup",
     ("resolution", "bucket", "metric", "app_id", "dim_key", "value", "updated_at")),
    ("obs_track_ingest_reject", "grape_t_obs_track_ingest_reject",
     ("day", "reason", "event_name", "cnt", "updated_at")),
)

#: 新表主键列名（其余表是 id，dim_repo 用 repo_dim_id，catalog 用业务自然键 name）。
_PK_COLUMN = {
    "grape_t_obs_track_dim_repo": "repo_dim_id",
    "grape_t_obs_track_event_catalog": "name",
}

#: 旧表的主键列名——旧 schema 里 dim_repo/catalog 没有 id 列，直接按自然键搬
#: （写死 "SELECT id" 会在 MySQL 上报 1054 Unknown column 'id'，迁移永久失败不盖章）。
_LEGACY_PK = {
    "obs_track_dim_repo": "repo_dim_id",
    "obs_track_event_catalog": "name",
}


def _pk_uuid(old_table: str, old_id: Any) -> str:
    return uuid.uuid5(_ID_NAMESPACE, f"{old_table}:{old_id}").hex


def _table_exists(cursor: Any, name: str) -> bool:
    from src.kernel.session_manager import _is_mysql_backend

    if _is_mysql_backend():
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (name,))
    else:
        cursor.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (name,))
    row = cursor.fetchone()
    return bool(row and int(row[0] or 0))


def migrate(conn: Any = None) -> int:
    """建新表 + 搬行（派生 UUID 主键）+ 删旧表；返回搬运行数。"""
    from src.api import db_setup as _ds
    from src.kernel.session_manager import _is_mysql_backend
    from src.domains.insight.track import ddl as _ddl

    target = _ds.db if conn is None else conn
    is_mysql = _is_mysql_backend()
    ignore = "INSERT IGNORE" if is_mysql else "INSERT OR IGNORE"
    ph = "%s" if is_mysql else "?"
    moved = 0

    with _ds.db_lock:
        cursor = target.cursor()
        try:
            # 存量库不跑老轨 _create_tables()，新表必须由本迁移建（否则新名字永不落地）。
            for _name, create in _ddl.OBS_TRACK_DDL_LIST:
                cursor.execute(create)
            cursor.execute(_ddl._OBS_TRACK_EVENT_DAY_IDX_DDL)
            cursor.execute(_ddl._OBS_TRACK_EVENT_PAGE_IDX_DDL)

            # 旧仓库维度 id(整数) → 新 repo_dim_id(uuid)，先建映射再搬事件行。
            repo_map: dict[str, str] = {}
            if _table_exists(cursor, "obs_track_dim_repo"):
                for row in cursor.execute("SELECT repo_dim_id FROM obs_track_dim_repo").fetchall():
                    repo_map[str(row[0])] = _pk_uuid("obs_track_dim_repo", row[0])

            for old_table, new_table, cols in LEGACY:
                if not _table_exists(cursor, old_table):
                    continue
                pk_col = _PK_COLUMN.get(new_table, "id")
                old_pk = _LEGACY_PK.get(old_table, "id")
                col_sql = ", ".join(cols)
                # 旧主键不在搬运列里时单独 SELECT 出来；在搬运列里（catalog 的 name）就随列一起取
                pk_in_cols = old_pk in cols
                sel = f"{col_sql}" if pk_in_cols else f"{old_pk}, {col_sql}"
                pk_idx = cols.index(old_pk) if pk_in_cols else 0
                new_pk_in_cols = pk_col in cols
                if new_pk_in_cols:
                    insert_sql = (
                        f"{ignore} INTO {new_table} ({col_sql}) "
                        f"VALUES ({', '.join([ph] * len(cols))})"
                    )
                else:
                    insert_sql = (
                        f"{ignore} INTO {new_table} ({pk_col}, {col_sql}) "
                        f"VALUES ({', '.join([ph] * (len(cols) + 1))})"
                    )
                rows = cursor.execute(f"SELECT {sel} FROM {old_table}")
                for row in rows.fetchall():
                    values = list(row)
                    old_id = values[pk_idx]
                    if old_table == "obs_track_event":
                        # 第 13 列（0 起）是 repo_dim_id，旧的整数换成新 UUID
                        idx = cols.index("repo_dim_id")
                        values[idx] = repo_map.get(str(values[idx]), "")
                    new_pk = _pk_uuid(old_table, old_id)
                    if new_pk_in_cols:
                        cursor.execute(insert_sql, tuple(values))
                    else:
                        # 旧主键单独取出后要从 values 里剔掉，否则参数比占位符多一个
                        values.pop(pk_idx)
                        cursor.execute(insert_sql, (new_pk, *values))
                    moved += int(getattr(cursor, "rowcount", 0) or 0)

            for old_table, _new_table, _cols in LEGACY:
                if not _table_exists(cursor, old_table):
                    continue
                if not _ds._destructive_ddl(cursor, f"DROP TABLE {old_table}",
                                            kind_hint="cleanup"):
                    raise RuntimeError(
                        f"track rename migration: DROP {old_table} blocked by cleanup gate "
                        "(min_code_version), not stamped")
            target.commit()
        finally:
            cursor.close()
    log.info(f"track rename/uuid: moved {moved} row(s) into grape_t_obs_track_* (UUID pk)")
    return moved


def _pk_type_ok(cursor: Any) -> tuple[bool, list[str]]:
    """7 张新表的主键形态复核：字符串族 + 主键（VARCHAR(36) / catalog 的 name 为 VARCHAR(64)）。"""
    from src.kernel.session_manager import _is_mysql_backend

    bad: list[str] = []
    if _is_mysql_backend():
        cursor.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY "
            "FROM information_schema.columns WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME LIKE 'grape_t_obs_track%%' AND COLUMN_KEY='PRI'")
        got = {str(r[0]): (str(r[1]), str(r[2] or "").lower()) for r in cursor.fetchall()}
    else:
        got = {}
        for table in (t for t in _pk_column_map()):
            cursor.execute(f"PRAGMA table_info({table})")
            for r in cursor.fetchall():
                if int(r[5] or 0) > 0:
                    got[table] = (str(r[1]), str(r[2] or "").lower())
    for table, pk in _pk_column_map().items():
        hit = got.get(table)
        if not hit or hit[0] != pk or not hit[1].startswith("varchar"):
            bad.append(f"{table}.{pk}={hit}")
    return not bad, bad


def _pk_column_map() -> dict[str, str]:
    return {
        "grape_t_obs_track_event": "id",
        "grape_t_obs_track_uv_day": "id",
        "grape_t_obs_track_rollup": "id",
        "grape_t_obs_track_dim_repo": "repo_dim_id",
        "grape_t_obs_track_dim_node": "id",
        "grape_t_obs_track_event_catalog": "name",
        "grape_t_obs_track_ingest_reject": "id",
    }


def converged(conn: Any = None) -> None:
    """post_check：旧表已清空、7 张新表在位且主键合规；不收敛 raise（不盖章）。"""
    from src.api import db_setup as _ds

    target = _ds.db if conn is None else conn
    with _ds.db_lock:
        cursor = target.cursor()
        try:
            left = [old for old, _n, _c in LEGACY if _table_exists(cursor, old)]
            missing = [new for _o, new, _c in LEGACY if not _table_exists(cursor, new)]
            pk_ok, bad = _pk_type_ok(cursor)
        finally:
            cursor.close()
    if left or missing or not pk_ok:
        raise RuntimeError(
            f"track rename migration not converged: legacy_left={left} missing={missing} "
            f"bad_pk={bad}")