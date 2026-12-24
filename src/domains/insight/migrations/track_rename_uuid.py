from __future__ import annotations

import logging
import uuid
from typing import Any

log = logging.getLogger(__name__)

_MOVE_BATCH = 500

_ID_NAMESPACE = uuid.UUID("3f2a1c88-4d1e-5b6a-9c27-0e5d7a9b1f42")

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

_PK_COLUMN = {
    "grape_t_obs_track_dim_repo": "repo_dim_id",
    "grape_t_obs_track_event_catalog": "name",
}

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
    from src.kernel.session_manager import _is_mysql_backend

    if _is_mysql_backend():
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        rows = cursor.fetchall()
        return {str(r[0]) for r in rows}
    cursor.execute(f"PRAGMA table_info({table})")
    return {str(r[1]) for r in cursor.fetchall()}


def migrate(conn: Any = None) -> int:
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
            for _name, create in _ddl.OBS_TRACK_DDL_LIST:
                cursor.execute(create)
            cursor.execute(_ddl._OBS_TRACK_EVENT_DAY_IDX_DDL)
            cursor.execute(_ddl._OBS_TRACK_EVENT_PAGE_IDX_DDL)
            cursor.execute(_ddl._OBS_TRACK_AUDIT_IDX_DDL)

            repo_map: dict[str, str] = {}
            if _table_exists(cursor, "obs_track_dim_repo"):
                for row in cursor.execute("SELECT repo_dim_id FROM obs_track_dim_repo").fetchall():
                    repo_map[str(row[0])] = _pk_uuid("obs_track_dim_repo", row[0])

            for old_table, new_table, cols in LEGACY:
                if not _table_exists(cursor, old_table):
                    continue
                have = _columns(cursor, old_table)
                cols = tuple(c for c in cols if c in have)
                if not cols:
                    log.warning(f"track rename: {old_table} 没有可搬的列，跳过")
                    continue
                pk_col = _PK_COLUMN.get(new_table, "id")
                old_pk = _LEGACY_PK.get(old_table, "id")
                col_sql = ", ".join(cols)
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
                _off = 0 if pk_in_cols else 1
                repo_idx = (cols.index("repo_dim_id") + _off) if "repo_dim_id" in cols else -1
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
                    chunk = cursor.fetchall()
                    if not chunk:
                        break
                    last_pk = chunk[-1][pk_idx]
                    for row in chunk:
                        values = list(row)
                        old_id = values[pk_idx]
                        if repo_idx >= 0:
                            values[repo_idx] = repo_map.get(str(values[repo_idx]), "")
                        new_pk = _pk_uuid(old_table, old_id)
                        if new_pk_in_cols:
                            batch.append(tuple(values))
                        else:
                            values.pop(pk_idx)
                            batch.append((new_pk, *values))
                        if len(batch) >= _MOVE_BATCH:
                            cursor.executemany(insert_sql, batch)
                            moved += len(batch)
                            batch.clear()
                if batch:
                    cursor.executemany(insert_sql, batch)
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
