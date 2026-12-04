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

#: 搬行批大小：攒满一次 executemany，避免逐行往返把持锁时间放大（双轨 CS4-13）。
_MOVE_BATCH = 500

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


def _columns(cursor: Any, table: str) -> set[str]:
    """旧表实际有哪些列——最早版本的 obs_track_event 没有 node_kind，
    写死列清单会让 `SELECT ... node_kind` 在存量库上永久失败（1054）不盖章。"""
    from src.kernel.session_manager import _is_mysql_backend

    if _is_mysql_backend():
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        rows = cursor.fetchall()
        return {str(r[0]) for r in rows}
    # PRAGMA table_info 的第 0 列是 cid，列名在第 1 列（按 0 取会把 int 当列名）
    cursor.execute(f"PRAGMA table_info({table})")
    return {str(r[1]) for r in cursor.fetchmany(10000)}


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
            # 审计表按 created_at 前缀清理；013 路径此前漏建该索引（双轨 CS1-17），
            # 与 010/011 的 INDEXES 清单保持同一口径。
            cursor.execute(_ddl._OBS_TRACK_AUDIT_IDX_DDL)

            # 旧仓库维度 id(整数) → 新 repo_dim_id(uuid)，先建映射再搬事件行。
            repo_map: dict[str, str] = {}
            if _table_exists(cursor, "obs_track_dim_repo"):
                cursor.execute("SELECT repo_dim_id FROM obs_track_dim_repo")
                while True:
                    row = cursor.fetchone()
                    if not row:
                        break
                    repo_map[str(row[0])] = _pk_uuid("obs_track_dim_repo", row[0])

            for old_table, new_table, cols in LEGACY:
                if not _table_exists(cursor, old_table):
                    continue
                # 只搬旧表真有的列（各环境部署的旧版本列集不同）
                have = _columns(cursor, old_table)
                cols = tuple(c for c in cols if c in have)
                if not cols:
                    log.warning(f"track rename: {old_table} 没有可搬的列，跳过")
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
                # values 里旧主键在最前（不在搬运列时），下标要整体后移一位
                _off = 0 if pk_in_cols else 1
                repo_idx = (cols.index("repo_dim_id") + _off) if "repo_dim_id" in cols else -1
                # 分块读：每页一条独立 SELECT + fetchall()，结果集读完即关闭。
                # 同一个游标随后写新表就不会打断读取（双轨 CS4-17 Critical：共用游标
                # 时 executemany 会重置未读完的结果集，>500 行直接静默丢行）。
                # 用旧主键作 keyset 游标（ORDER BY + WHERE pk > last），不依赖 OFFSET。
                last_pk = None
                batch: list[tuple] = []
                while True:
                    if last_pk is None:
                        cursor.execute(
                            f"SELECT {sel} FROM {old_table} "
                            f"ORDER BY {old_pk} LIMIT {_MOVE_BATCH}")
                    else:
                        cursor.execute(
                            f"SELECT {sel} FROM {old_table} WHERE {old_pk} > {ph} "
                            f"ORDER BY {old_pk} LIMIT {_MOVE_BATCH}", (last_pk,))
                    chunk = []
                    while True:
                        _row = cursor.fetchone()
                        if not _row:
                            break
                        chunk.append(_row)
                    if not chunk:
                        break
                    last_pk = chunk[-1][pk_idx]
                    for row in chunk:
                        values = list(row)
                        old_id = values[pk_idx]
                        if repo_idx >= 0:
                            # 旧仓库维度 id(整数) → 新 UUID；映射不到（维度行缺失）就记空串
                            values[repo_idx] = repo_map.get(str(values[repo_idx]), "")
                        new_pk = _pk_uuid(old_table, old_id)
                        if new_pk_in_cols:
                            batch.append(tuple(values))
                        else:
                            # 旧主键单独取出后要从 values 里剔掉，否则参数比占位符多一个
                            values.pop(pk_idx)
                            batch.append((new_pk, *values))
                        if len(batch) >= _MOVE_BATCH:
                            for _values in batch:
                                cursor.execute(insert_sql, _values)
                            moved += len(batch)
                            batch.clear()
                if batch:
                    for _values in batch:
                        cursor.execute(insert_sql, _values)
                    moved += len(batch)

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
        got = {}
        while True:
            _row = cursor.fetchone()
            if not _row:
                break
            got[str(_row[0])] = (str(_row[1]), str(_row[2] or "").lower())
    else:
        got = {}
        for table in (t for t in _pk_column_map()):
            cursor.execute(f"PRAGMA table_info({table})")
            while True:
                _row = cursor.fetchone()
                if not _row:
                    break
                if int(_row[5] or 0) > 0:
                    got[table] = (str(_row[1]), str(_row[2] or "").lower())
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