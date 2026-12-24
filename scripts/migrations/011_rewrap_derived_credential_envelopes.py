from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import uuid

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

TASK_ENVELOPE_PREFIX = "enc:v1:"

LEGACY_KIDS = ("derived", "dev", "hkdf2-")

DEV_KEY = b"0" * 32

MANIFEST = [
    ("user_credentials", ["config_json"]),
    ("external_identities", ["access_token", "refresh_token"]),
    ("grape_t_repo_platforms", ["bot_token_enc"]),
    ("grape_t_bot_accounts", ["token_enc"]),
    ("grape_t_oauth_channels", ["client_id_enc", "client_secret_enc"]),
    ("grape_t_plugin_credential_vault", ["secret"]),
    ("grape_t_user_llm_credentials", ["api_key_enc"]),
    ("grape_t_repo_llm_credentials", ["api_key_enc"]),
    ("grape_t_sandbox_provider_config", ["api_key_enc"]),
    ("grape_t_install_records", ["token_cipher"]),
    ("grape_t_repo_credentials", ["value"]),
    ("grape_t_system_credentials", ["value"]),
    ("agent_tasks", ["env_extra"]),
    ("user_accounts", ["gitcode_api_token", "github_api_token", "feishu_app_secret",
                       "huawei_cloud_ak", "huawei_cloud_sk", "hw_iam_password"]),
    ("managed_repos", ["bot_gitee_token", "bot_gitlab_token", "bot_github_token",
                       "bot_gitcode_token", "webhook_secret", "gitee_webhook_token",
                       "gitlab_webhook_token", "github_webhook_token",
                       "gitcode_webhook_token"]),
    ("devops_agent_session", ["im_app_secret", "repo_gitcode_token", "repo_github_token"]),
    ("chat_agent_session", ["im_app_secret"]),
]

JSON_MANIFEST = [
    ("oauth_states", ["data_json"]),
]

_UNLISTED_LIKE_PATTERNS = ("%derived:%", "%derived-%", "%hkdf2-%", "%dev:%")

_SCAN_FETCH_BATCH_SIZE = 1000

_BACKUP_TABLE_PREFIX = "grape_t_rewrap_011_bak_"
_LEGACY_BACKUP_TABLE_PREFIXES = ("grape_rewrap_011_bak_",)
_DEFAULT_BATCH_SIZE = 500

_INTERNAL_TABLES = frozenset({"grape_t_schema_migrations"})


def _split_envelope(raw: str) -> tuple[str, str] | None:
    if not raw:
        return None
    prefix = ""
    body = raw
    if raw.startswith(TASK_ENVELOPE_PREFIX):
        prefix = TASK_ENVELOPE_PREFIX
        body = raw[len(TASK_ENVELOPE_PREFIX):]
    parts = body.split(":", 2)
    if len(parts) != 3 or not parts[0]:
        return None
    return prefix, body


def _is_legacy_kid(kid: str) -> bool:
    return kid in ("derived", "dev") or kid.startswith("derived-") or kid.startswith("hkdf2-")


def _is_legacy_scalar_envelope(raw: str) -> bool:
    got = _split_envelope(raw)
    return bool(got and _is_legacy_kid(got[1].split(":", 1)[0]))


def _json_has_legacy_envelope(raw: str) -> bool:
    import json as _json

    try:
        obj = _json.loads(raw)
    except (TypeError, ValueError):
        return False

    def walk(node) -> bool:
        if isinstance(node, str):
            return _is_legacy_scalar_envelope(node)
        if isinstance(node, dict):
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    return walk(obj)


class _RingAccessError(RuntimeError):
    pass


def _legacy_key_for_kid(kid: str) -> bytes | None:
    if kid == "dev":
        return DEV_KEY
    try:
        from src.domains.mgmt.auth import credential_crypto as _cc
        _ring_key = _cc._get_key_by_id(kid)
    except (ImportError, ModuleNotFoundError):
        raise
    except Exception as e:
        raise _RingAccessError(
            f"密钥环访问失败（kid={kid}）：{type(e).__name__}: {e}") from e
    if _ring_key:
        return _ring_key
    from src.kernel.security_config import derived_credential_key_for_kid
    return derived_credential_key_for_kid(kid)


def _decrypt_envelope(body: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    kid, nonce_b64, ct_b64 = body.split(":", 2)
    key = _legacy_key_for_kid(kid)
    if key is None:
        raise KeyError(f"no key for kid={kid}")
    plain = AESGCM(key).decrypt(base64.b64decode(nonce_b64), base64.b64decode(ct_b64), None)
    return plain.decode()


def _ph(conn) -> str:
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").strip().lower()
    if backend in ("mysql", "rds", "1", "true"):
        return "%s"
    if backend in ("sqlite", "0", "false"):
        return "?"
    cur = conn.cursor()
    try:
        cur.execute("SELECT %s", (1,))
        cur.fetchall()
        return "%s"
    except Exception:
        return "?"


def _mysql_current_database(cur) -> str:
    cur.execute("SELECT DATABASE()")
    row = cur.fetchone()
    return str(row[0] or "").strip() if row else ""


class _TopologyError(RuntimeError):
    pass


def _probe_mysql_topology(conn) -> str | None:
    if _ph(conn) != "%s":
        return None
    cur = conn.cursor()
    db = _mysql_current_database(cur)
    if not db:
        raise _TopologyError(
            "MySQL 当前连接没有默认库（SELECT DATABASE() 为空），无法探测表拓扑；"
            "请用 DEVOPS_DB_NAME 或 DEVOPS_DB_URL 指定目标库后重跑")

    from src.kernel.db import SCHEMAS
    tables = [t for t, _ in MANIFEST] + [t for t, _ in JSON_MANIFEST]
    table_marks = ",".join(["%s"] * len(tables))
    cur.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        f"WHERE table_schema=DATABASE() AND table_name IN ({table_marks})",
        tuple(tables))
    if cur.fetchall():
        os.environ["GRAPE_SCHEMA_MODE"] = "0"
        return "bare"

    schema_marks = ",".join(["%s"] * len(SCHEMAS))
    cur.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        f"WHERE table_schema IN ({schema_marks}) AND table_name IN ({table_marks})",
        tuple(SCHEMAS) + tuple(tables))
    found_schemas = sorted({str(row[0]) for row in (cur.fetchall() or [])})
    if found_schemas:
        raise _TopologyError(
            f"检测到 schema 模式（清单表位于 grape_* schema：{'/'.join(found_schemas)}，"
            f"当前库 {db} 内没有清单裸表）：本脚本仅支持按域单库裸表模式"
            "（生产三库：一个域一个库、库内裸表）；请把 DEVOPS_DB_* 改为按域连接各域库"
            "（mgmt/runtime/insight 各自库名）后重跑，或改用对应的 schema 迁移方案")
    raise _TopologyError(
        f"当前库 {db} 内既没有清单中的裸表，也没有在 {'/'.join(SCHEMAS)} schema 中"
        "找到清单表：请确认 DEVOPS_DB_NAME/DEVOPS_DB_URL 指向的是 mgmt/runtime/insight 的"
        "域库（三库按域执行）；连错库时不会按「无需变更」放行")


def _existing(conn, table: str, columns: list[str]) -> list[str]:
    cur = conn.cursor()
    if _ph(conn) == "%s":
        if not _mysql_current_database(cur):
            raise RuntimeError(
                "MySQL 当前连接没有默认库（SELECT DATABASE() 为空），无法确认表是否存在；"
                "请用 DEVOPS_DB_NAME 或 DEVOPS_DB_URL 指定目标库后重跑")
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=DATABASE() AND table_name=%s", (table,))
        have = {row[0] for row in (cur.fetchall() or [])}
    else:
        cur.execute(f"PRAGMA table_info(`{table}`)")
        have = {row[1] for row in (cur.fetchall() or [])}
    return [c for c in columns if c in have]


def _scan(conn, table: str, column: str, ph: str) -> list[str]:
    cur = conn.cursor()
    if ph == "%s":
        cur.execute(f"SELECT DISTINCT BINARY `{column}` FROM `{table}` "
                    f"WHERE BINARY `{column}` LIKE {ph}", ("%:%:%",))
    else:
        cur.execute(f"SELECT DISTINCT `{column}` FROM `{table}` "
                    f"WHERE `{column}` LIKE {ph}", ("%:%:%",))
    out = []
    for (val,) in cur.fetchall() or []:
        if not val:
            continue
        if isinstance(val, (bytes, bytearray)):
            try:
                val = val.decode("utf-8")
            except Exception:
                continue
        got = _split_envelope(str(val))
        if not got:
            continue
        _prefix, body = got
        kid = body.split(":", 1)[0]
        if _is_legacy_kid(kid):
            out.append(str(val))
    return out


def _rewrap_json_value(raw: str, encrypt) -> dict | None:
    import json as _json

    try:
        obj = _json.loads(raw)
    except (TypeError, ValueError):
        return None
    stats = {"kinds": {}, "new_kinds": {}, "total": 0, "ready": 0,
             "undecodable": [], "failed": []}

    def walk(node):
        if isinstance(node, str):
            got = _split_envelope(node)
            if not got:
                return node
            prefix, body = got
            kid = body.split(":", 1)[0]
            if not _is_legacy_kid(kid):
                return node
            stats["total"] += 1
            stats["kinds"][kid] = stats["kinds"].get(kid, 0) + 1
            try:
                plain = _decrypt_envelope(body)
            except (ImportError, ModuleNotFoundError, _RingAccessError):
                raise
            except Exception:
                stats["undecodable"].append(kid)
                return node
            try:
                sealed = encrypt(plain)
            except Exception:
                stats["failed"].append(kid)
                return node
            new_kid = sealed.split(":", 1)[0]
            if _is_legacy_kid(new_kid):
                stats["failed"].append(new_kid)
                return node
            stats["new_kinds"][new_kid] = stats["new_kinds"].get(new_kid, 0) + 1
            stats["ready"] += 1
            return prefix + sealed

        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    new_obj = walk(obj)
    if not stats["total"]:
        return None
    stats["new"] = _json.dumps(new_obj, ensure_ascii=False, separators=(",", ":"))
    return stats


def _scan_json(conn, table: str, column: str, ph: str) -> list[str]:
    cur = conn.cursor()
    if ph == "%s":
        cur.execute(f"SELECT DISTINCT BINARY `{column}` FROM `{table}` "
                    f"WHERE BINARY `{column}` LIKE {ph}", ("%:%:%",))
    else:
        cur.execute(f"SELECT DISTINCT `{column}` FROM `{table}` "
                    f"WHERE `{column}` LIKE {ph}", ("%:%:%",))
    out = []
    for (v,) in cur.fetchall() or []:
        if not v:
            continue
        if isinstance(v, (bytes, bytearray)):
            try:
                v = v.decode("utf-8")
            except Exception:
                continue
        out.append(str(v))
    return out


def _manifest_covered_columns() -> dict[str, set[str]]:
    covered: dict[str, set[str]] = {}
    for table, columns in MANIFEST:
        covered.setdefault(table, set()).update(columns)
    for table, columns in JSON_MANIFEST:
        covered.setdefault(table, set()).update(columns)
    return covered


def _quote_ident(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def _is_textish_column_type(declared: str) -> bool:
    kind = (declared or "").strip().upper()
    if not kind:
        return True
    return any(marker in kind for marker in ("CHAR", "TEXT", "CLOB", "JSON", "STRING"))


def _is_excluded_unlisted_table(table: str) -> bool:
    name = table.lower()
    return (name.startswith(_BACKUP_TABLE_PREFIX)
            or any(name.startswith(p) for p in _LEGACY_BACKUP_TABLE_PREFIXES)
            or name.startswith("sqlite_")
            or name in _INTERNAL_TABLES)


def _list_text_columns(conn, ph: str) -> dict[str, list[str]]:
    cur = conn.cursor()
    tables: dict[str, list[str]] = {}
    if ph == "%s":
        cur.execute(
            "SELECT c.table_name, c.column_name, c.data_type "
            "FROM information_schema.columns c "
            "INNER JOIN information_schema.tables t "
            "ON t.table_schema=c.table_schema AND t.table_name=c.table_name "
            "WHERE c.table_schema=DATABASE() AND t.table_type='BASE TABLE' "
            "ORDER BY c.table_name, c.ordinal_position")
        for row in cur.fetchall() or []:
            table = str(row[0] or "")
            column = str(row[1] or "")
            data_type = str(row[2] or "")
            if not table or _is_excluded_unlisted_table(table):
                continue
            bucket = tables.setdefault(table, [])
            if _is_textish_column_type(data_type):
                bucket.append(column)
        return tables

    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    names = [str(row[0]) for row in (cur.fetchall() or []) if row and row[0]]
    for table in names:
        if _is_excluded_unlisted_table(table):
            continue
        columns: list[str] = []
        cur.execute(f"PRAGMA table_info({_quote_ident(table)})")
        for row in cur.fetchall() or []:
            if len(row) < 3:
                continue
            column, declared = str(row[1] or ""), str(row[2] or "")
            if _is_textish_column_type(declared):
                columns.append(column)
        tables[table] = columns
    return tables


def _count_suspected_envelopes(raw: str) -> int:
    got = _split_envelope(raw)
    if got and _is_legacy_kid(got[1].split(":", 1)[0]):
        return 1
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return 0

    count = 0

    def walk(node) -> None:
        nonlocal count
        if isinstance(node, str):
            got_inner = _split_envelope(node)
            if got_inner and _is_legacy_kid(got_inner[1].split(":", 1)[0]):
                count += 1
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(obj)
    return count


def _scan_unlisted_column(conn, table: str, column: str, ph: str) -> int:
    expr = (f"CAST({_quote_ident(column)} AS CHAR)" if ph == "%s"
            else f"CAST({_quote_ident(column)} AS TEXT)")
    where = " OR ".join(f"{expr} LIKE {ph}" for _ in _UNLISTED_LIKE_PATTERNS)
    cur = conn.cursor()
    cur.execute(
        f"SELECT {_quote_ident(column)} FROM {_quote_ident(table)} WHERE {where}",
        tuple(_UNLISTED_LIKE_PATTERNS))
    hits = 0
    for (value,) in cur.fetchall() or []:
        if not value:
            continue
        if isinstance(value, (bytes, bytearray)):
            try:
                value = value.decode("utf-8")
            except Exception:
                continue
        hits += _count_suspected_envelopes(str(value))
    return hits


def _scan_unlisted(conn) -> dict:
    ph = _ph(conn)
    covered = _manifest_covered_columns()
    tables = _list_text_columns(conn, ph)
    sites: dict[tuple[str, str], int] = {}
    scanned_columns = 0
    for table, columns in tables.items():
        covered_columns = covered.get(table, set())
        for column in columns:
            if column in covered_columns:
                continue
            scanned_columns += 1
            count = _scan_unlisted_column(conn, table, column, ph)
            if count:
                sites[(table, column)] = count
    return {"sites": sites, "tables": len(tables), "columns": scanned_columns}


def _table_primary_key(conn, table: str, ph: str) -> str | None:
    cur = conn.cursor()
    if ph == "%s":
        cur.execute(
            "SELECT column_name FROM information_schema.key_column_usage "
            "WHERE table_schema=DATABASE() AND table_name=%s "
            "AND constraint_name='PRIMARY' ORDER BY ordinal_position",
            (table,))
        cols = [str(row[0]) for row in (cur.fetchall() or []) if row and row[0]]
    else:
        cur.execute(f"PRAGMA table_info({_quote_ident(table)})")
        rows = []
        for row in (cur.fetchall() or []):
            if len(row) < 6:
                continue
            try:
                order = int(row[5] or 0)
            except (TypeError, ValueError):
                order = 0
            if order > 0:
                rows.append((order, str(row[1])))
        cols = [name for _order, name in sorted(rows)]
    return cols[0] if len(cols) == 1 else None


def _scan_keyed_rows(conn, table: str, column: str, ph: str,
                     *, json_column: bool = False):
    pk_col = _table_primary_key(conn, table, ph)
    if not pk_col:
        return None
    cur = conn.cursor()
    t_q = _quote_ident(table)
    c_q = _quote_ident(column)
    pk_q = _quote_ident(pk_col)
    col_expr = f"BINARY {c_q}" if ph == "%s" else c_q
    like_clause = " OR ".join(f"{col_expr} LIKE {ph}" for _ in _UNLISTED_LIKE_PATTERNS)
    select_expr = f"BINARY {c_q}" if ph == "%s" else c_q
    cur.execute(
        f"SELECT {pk_q}, {select_expr} FROM {t_q} "
        f"WHERE ({col_expr} LIKE {ph}) AND ({like_clause})",
        ("%:%:%",) + tuple(_UNLISTED_LIKE_PATTERNS))
    values: list[str] = []
    pk_map: dict[str, list] = {}
    while True:
        batch = cur.fetchmany(_SCAN_FETCH_BATCH_SIZE)
        if not batch:
            break
        for pk, val in batch:
            if val is None:
                continue
            if isinstance(val, (bytes, bytearray)):
                try:
                    val = val.decode("utf-8")
                except Exception:
                    continue
            raw = str(val)
            if not raw:
                continue
            if json_column:
                if not _json_has_legacy_envelope(raw):
                    continue
            elif not _is_legacy_scalar_envelope(raw):
                continue
            if isinstance(pk, (bytes, bytearray)):
                try:
                    pk = pk.decode("utf-8")
                except Exception:
                    pass
            if raw not in pk_map:
                pk_map[raw] = []
                values.append(raw)
            pk_map[raw].append(pk)
    return pk_col, values, pk_map


def _iter_plan_sites(conn, keyed: bool = False):
    from src.domains.mgmt.auth.credential_crypto import encrypt

    ph = _ph(conn)
    for table, columns in MANIFEST:
        cols = _existing(conn, table, columns)
        if not cols:
            continue
        for col in cols:
            pk_col = None
            pk_map = None
            keyed_scan = (_scan_keyed_rows(conn, table, col, ph)
                          if keyed else None)
            if keyed_scan is not None:
                pk_col, values, pk_map = keyed_scan
            else:
                values = _scan(conn, table, col, ph)
            if not values:
                continue
            ready, undecodable, rewrite_failed = [], [], []
            stat = {"total": len(values), "ready": 0, "undecodable": 0, "failed": 0,
                    "kinds": {}}
            for raw in values:
                got = _split_envelope(raw)
                if not got:
                    continue
                prefix, body = got
                kid = body.split(":", 1)[0]
                stat["kinds"][kid] = stat["kinds"].get(kid, 0) + 1
                try:
                    plain = _decrypt_envelope(body)
                except (ImportError, ModuleNotFoundError, _RingAccessError):
                    raise
                except Exception:
                    undecodable.append((table, col, kid))
                    stat["undecodable"] += 1
                    continue
                try:
                    sealed = encrypt(plain)
                except Exception:
                    rewrite_failed.append((table, col, kid))
                    stat["failed"] += 1
                    continue
                new_kid = sealed.split(":", 1)[0]
                if _is_legacy_kid(new_kid):
                    rewrite_failed.append((table, col, new_kid))
                    stat["failed"] += 1
                    continue
                ready.append((table, col, raw, prefix + sealed, new_kid, kid,
                              pk_col, pk_map.get(raw) if pk_col else None))
                stat["ready"] += 1
            yield f"{table}.{col}", stat, ready, undecodable, rewrite_failed

    for table, columns in JSON_MANIFEST:
        cols = _existing(conn, table, columns)
        if not cols:
            continue
        for col in cols:
            pk_col = None
            pk_map = None
            keyed_scan = (_scan_keyed_rows(conn, table, col, ph, json_column=True)
                          if keyed else None)
            if keyed_scan is not None:
                pk_col, values, pk_map = keyed_scan
            else:
                values = _scan_json(conn, table, col, ph)
            if not values:
                continue
            ready, undecodable, rewrite_failed = [], [], []
            stat = {"total": 0, "ready": 0, "undecodable": 0, "failed": 0,
                    "kinds": {}, "values": 0}
            for raw in values:
                got = _rewrap_json_value(raw, encrypt)
                if not got:
                    continue
                stat["total"] += got["total"]
                stat["ready"] += got["ready"]
                stat["undecodable"] += len(got["undecodable"])
                stat["failed"] += len(got["failed"])
                for k, n in got["kinds"].items():
                    stat["kinds"][k] = stat["kinds"].get(k, 0) + n
                undecodable.extend((table, col, k) for k in got["undecodable"])
                rewrite_failed.extend((table, col, k) for k in got["failed"])
                if got["ready"]:
                    ready.append((table, col, raw, got["new"],
                                  "+".join(sorted(got["new_kinds"])),
                                  "+".join(sorted(got["kinds"])),
                                  pk_col, pk_map.get(raw) if pk_col else None))
                    stat["values"] += 1
            yield f"{table}.{col}(json)", stat, ready, undecodable, rewrite_failed


def _plan(conn, collect_ready: bool = True) -> dict:
    plan = {"ready": [], "undecodable": [], "rewrite_failed": [], "sites": {}}
    for site, stat, ready, undecodable, rewrite_failed in _iter_plan_sites(conn):
        plan["sites"][site] = stat
        if collect_ready:
            plan["ready"].extend(ready)
        plan["undecodable"].extend(undecodable)
        plan["rewrite_failed"].extend(rewrite_failed)
    return plan


def _pk_text(pk) -> str:
    if isinstance(pk, (bytes, bytearray)):
        try:
            return pk.decode("utf-8")
        except Exception:
            return repr(pk)
    return str(pk)


def _create_backup_table(conn) -> str:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bak = f"{_BACKUP_TABLE_PREFIX}{ts}_{os.getpid()}"
    cur = conn.cursor()
    if _ph(conn) == "?":
        cur.execute(f"CREATE TABLE {bak} (bak_id VARCHAR(36) PRIMARY KEY, "
                    f"row_seq BIGINT NOT NULL, table_name VARCHAR(191), "
                    f"column_name VARCHAR(191), row_pk VARCHAR(191), old_value MEDIUMTEXT, "
                    f"new_value MEDIUMTEXT, backed_up_at VARCHAR(32))")
        cur.execute(f"CREATE INDEX idx_{bak}_row_seq ON {bak} (row_seq, bak_id)")
    else:
        cur.execute(f"CREATE TABLE {bak} (bak_id VARCHAR(36) PRIMARY KEY, "
                    f"row_seq BIGINT NOT NULL, table_name VARCHAR(191), "
                    f"column_name VARCHAR(191), row_pk VARCHAR(191), old_value MEDIUMTEXT, "
                    f"new_value MEDIUMTEXT, backed_up_at VARCHAR(32), "
                    f"KEY idx_row_seq (row_seq, bak_id))")
    conn.commit()
    return bak


def _insert_backup_rows(conn, bak: str, rows) -> int:
    if not rows:
        return 0
    cur = conn.cursor()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ph = _ph(conn)
    cur.execute(f"SELECT COALESCE(MAX(row_seq), 0) FROM {bak}")
    row = cur.fetchone()
    seq = int(row[0] or 0) if row else 0
    params = []
    for table, col, old, new, _nk, _ok, _pk_col, row_pks in rows:
        if row_pks:
            for pk in row_pks:
                seq += 1
                params.append((str(uuid.uuid4()), seq, table, col, _pk_text(pk), old, new, now))
        else:
            seq += 1
            params.append((str(uuid.uuid4()), seq, table, col, None, old, new, now))
    if not params:
        return 0
    cur.executemany(
        f"INSERT INTO {bak} (bak_id, row_seq, table_name, column_name, row_pk, "
        f"old_value, new_value, backed_up_at) "
        f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
        params,
    )
    return len(params)


def _update_sql(table: str, col: str, pk_col: str | None, ph: str) -> str:
    t_q = _quote_ident(table)
    c_q = _quote_ident(col)
    match = f"BINARY {c_q}={ph}" if ph == "%s" else f"{c_q}={ph}"
    if pk_col:
        p_q = _quote_ident(pk_col)
        return f"UPDATE {t_q} SET {c_q}={ph} WHERE {p_q}={ph} AND {match}"
    return f"UPDATE {t_q} SET {c_q}={ph} WHERE {match}"

def _execute_update_batch(cur, sql: str, params: list[tuple], ph: str) -> int:
    if not params:
        return 0
    if ph == "%s":
        total = 0
        for one in params:
            cur.execute(sql, one)
            total += max(int(getattr(cur, "rowcount", 0) or 0), 0)
        return total
    cur.executemany(sql, params)
    return max(int(getattr(cur, "rowcount", 0) or 0), 0)


def _update_ready_rows(conn, rows) -> int:
    changed = 0
    cur = conn.cursor()
    ph = _ph(conn)
    grouped: dict[tuple[str, str, str | None], list[tuple]] = {}
    for table, col, old, new, _nk, _ok, pk_col, row_pks in rows:
        if pk_col and row_pks:
            bucket = grouped.setdefault((table, col, pk_col), [])
            for pk in row_pks:
                bucket.append((new, pk, old))
        else:
            grouped.setdefault((table, col, None), []).append((new, old))
    for (table, col, pk_col), params in grouped.items():
        changed += _execute_update_batch(
            cur, _update_sql(table, col, pk_col, ph), params, ph)
    return changed


def _apply_stream(conn, batch_size: int = 500) -> dict:
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    out = {"sites": {}, "ready_total": 0, "values_total": 0,
           "undecodable": [], "rewrite_failed": [],
           "changed": 0, "backup_table": None, "backed": 0}
    for site, stat, ready, undecodable, rewrite_failed in _iter_plan_sites(conn, keyed=True):
        out["sites"][site] = stat
        out["ready_total"] += stat["ready"]
        out["values_total"] += stat.get("values", stat["ready"])
        out["undecodable"].extend(undecodable)
        out["rewrite_failed"].extend(rewrite_failed)
        if not ready:
            continue
        if out["backup_table"] is None:
            out["backup_table"] = _create_backup_table(conn)
        for i in range(0, len(ready), batch_size):
            chunk = ready[i:i + batch_size]
            try:
                n_bak = _insert_backup_rows(conn, out["backup_table"], chunk)
                n_changed = _update_ready_rows(conn, chunk)
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            out["backed"] += n_bak
            out["changed"] += n_changed
            print(f"[011] 进度 {site}: batch={i // batch_size + 1} "
                  f"backup={out['backed']} rewrapped={out['changed']}")
    return out

_BACKUP_TABLE_RE = re.compile(r"^grape_t_rewrap_011_bak_[A-Za-z0-9_]+$")


def _rollback_from_backup(conn, backup_table: str, batch_size: int = 500) -> dict:
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    if not _BACKUP_TABLE_RE.match(backup_table or ""):
        raise ValueError(
            "备份表名不合法：必须是 grape_t_rewrap_011_bak_<UTC>_<pid> 形式")
    bak_cols = _existing(conn, backup_table,
                         ["bak_id", "row_seq", "table_name", "column_name", "row_pk",
                          "old_value", "new_value"])
    missing = [c for c in ("table_name", "column_name", "old_value", "new_value")
               if c not in bak_cols]
    if missing:
        raise RuntimeError(
            f"备份表 {backup_table} 结构不完整，缺少列：{','.join(missing)}")
    has_pk = "row_pk" in bak_cols
    has_seq = "row_seq" in bak_cols and "bak_id" in bak_cols
    covered = _manifest_covered_columns()
    ph = _ph(conn)
    pk_cols: dict[str, str | None] = {}
    out = {"restored": 0, "processed": 0, "batches": 0}
    select_pk = "row_pk" if has_pk else "NULL"
    bak_q = _quote_ident(backup_table)
    if has_seq:
        base_sql = (
            f"SELECT bak_id, row_seq, table_name, column_name, {select_pk}, new_value, old_value "
            f"FROM {bak_q} WHERE (row_seq > {ph} OR (row_seq = {ph} AND bak_id > {ph})) "
            f"ORDER BY row_seq, bak_id LIMIT {ph}")
    else:
        base_sql = (
            f"SELECT table_name, column_name, {select_pk}, new_value, old_value "
            f"FROM {bak_q} ORDER BY table_name, column_name, {select_pk}, new_value, old_value "
            f"LIMIT {ph} OFFSET {ph}")
    offset = 0
    last_seq = 0
    last_id = ""
    while True:
        read_cur = conn.cursor()
        try:
            if has_seq:
                read_cur.execute(base_sql, (last_seq, last_seq, last_id, batch_size))
            else:
                read_cur.execute(base_sql, (batch_size, offset))
            rows = read_cur.fetchall() or []
        finally:
            try:
                read_cur.close()
            except Exception:
                pass
        if not rows:
            break
        if has_seq:
            last_id, last_seq = rows[-1][0], rows[-1][1]
        else:
            offset += len(rows)
        out["batches"] += 1
        grouped: dict[tuple[str, str, str | None], list[tuple]] = {}
        for row in rows:
            if has_seq:
                _bak_id, _row_seq, table, col, row_pk, new_val, old_val = row
            else:
                table, col, row_pk, new_val, old_val = row
            table = str(table or "")
            col = str(col or "")
            if not table or not col or col not in covered.get(table, set()):
                raise RuntimeError(
                    f"备份表含非受管表列：{table}.{col}（拒绝回滚）")
            if table not in pk_cols:
                pk_cols[table] = _table_primary_key(conn, table, ph)
            pk_col = pk_cols[table] if row_pk not in (None, "") else None
            if pk_col:
                grouped.setdefault((table, col, pk_col), []).append(
                    (old_val, row_pk, new_val))
            else:
                grouped.setdefault((table, col, None), []).append(
                    (old_val, new_val))
        write_cur = conn.cursor()
        for (table, col, pk_col), params in grouped.items():
            out["restored"] += _execute_update_batch(
                write_cur, _update_sql(table, col, pk_col, ph), params, ph)
        try:
            write_cur.close()
        except Exception:
            pass
        conn.commit()
        out["processed"] += len(rows)
        print(f"[011] 回滚进度: batch={out['batches']} processed={out['processed']} "
              f"restored={out['restored']}")
    return out


def _connect_for_rollback():
    dep_error = _preflight()
    if dep_error:
        print(f"[011] 依赖预检失败：{dep_error}", file=sys.stderr)
        return None, 2
    conn, db_error = _db_connection()
    if db_error:
        print(f"[011] {db_error}", file=sys.stderr)
        return None, 2
    try:
        _probe_mysql_topology(conn)
    except _TopologyError as e:
        print(f"[011] 数据库拓扑检查失败：{e}", file=sys.stderr)
        return conn, 2
    except Exception as e:
        print(f"[011] 数据库拓扑/连接检查失败：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, 2
    return conn, None


def _db_connection():
    try:
        from src.kernel import session_manager
        return session_manager.db, ""
    except Exception as e:
        return None, f"数据库连接初始化失败（依赖/连接错误）：{type(e).__name__}: {e}"


def _target_kid() -> str:
    from src.domains.mgmt.auth.credential_crypto import _get_current_key
    from src.kernel.security_config import credential_key_material_error_for
    kid, key = _get_current_key()
    kid = (kid or "").strip()
    if not kid or not re.fullmatch(r"[A-Za-z0-9_.-]+", kid):
        raise RuntimeError(
            "拒绝执行：当前签发 kid 为空或含非法字符（仅允许字母/数字/_/./-；"
            "credential_keys 须按 kid:base64-32B 规范化），请修正配置后重跑")
    if _is_legacy_kid(kid):
        raise RuntimeError(
            f"拒绝执行：当前签发 kid={kid} 属 dev/历史派生/hkdf2 家族，不能用它重封；"
            "请把独立 credential_keys kid 配置为签发密钥后重跑")
    material_error = credential_key_material_error_for(kid, key)
    if material_error:
        raise RuntimeError(
            f"拒绝执行：当前签发 kid={kid} 的密钥材料不独立（{material_error}）；"
            "不能用它与 JWT_SECRET/dev 公钥同源的密钥重封，请改用随机 32 字节"
            "独立 credential_keys 后重跑")
    return kid


def _preflight() -> str:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as e:
        return (f"无法导入 cryptography（{type(e).__name__}: {e}）——请用已安装依赖的 "
                "Python 运行（如 .venv/bin/python3）；缺依赖时「解不开」不代表凭据不可恢复")
    return ""


def _residue_exit(accepted: bool) -> int:
    if accepted:
        print("[011] --accept-undecodable：已确认接受残留不可解信封")
        return 0
    print("[011] 仍有不可解残留：按「解不开」清单里的表.列(kid)重配凭据；"
          "确认接受残留后重跑并加 --accept-undecodable", file=sys.stderr)
    return 3


def _build_arg_parser():
    parser = argparse.ArgumentParser(
        description="011：把 JWT_SECRET 派生/dev 密钥封的凭据信封重封到独立 credential_keys"
                    "（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不改数据（默认）")
    parser.add_argument("--apply", action="store_true", help="备份后改写")
    parser.add_argument("--rollback", metavar="BACKUP_TABLE",
                        help="按本脚本生成的备份表反向恢复（优先 row_pk 主键定位；默认连当前域库）")
    parser.add_argument("--accept-undecodable", action="store_true",
                        help="apply 后仍有不可解残留时也返回 0（默认返回 3）")
    parser.add_argument("--no-scan-unlisted", action="store_true",
                        help="跳过未登记表列疑似信封扫描（默认扫描；跳过则不证明覆盖完整）")
    parser.add_argument("--accept-unlisted", action="store_true",
                        help="未登记表列命中疑似历史信封时仍继续（默认报告并返回 2）")
    parser.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH_SIZE,
                        help=f"--apply/--rollback 时每批备份+更新/回滚+提交的行数（默认 {_DEFAULT_BATCH_SIZE}）")
    return parser


def _validate_cli_args(args) -> int | None:
    if args.batch_size <= 0:
        print("[011] --batch-size 必须为正整数", file=sys.stderr)
        return 2
    if args.apply and args.dry_run:
        print("[011] --dry-run 与 --apply 不能同时给", file=sys.stderr)
        return 2
    if getattr(args, "rollback", None):
        if args.apply or args.dry_run:
            print("[011] --rollback 不能与 --apply/--dry-run 同时给", file=sys.stderr)
            return 2
        if not _BACKUP_TABLE_RE.match(args.rollback):
            print("[011] --rollback 表名必须为 grape_t_rewrap_011_bak_<UTC>_<pid> 形式",
                  file=sys.stderr)
            return 2
    return None


def _connect_and_validate_target(args):
    dep_error = _preflight()
    if dep_error:
        print(f"[011] 依赖预检失败：{dep_error}", file=sys.stderr)
        return None, "", 2
    conn, db_error = _db_connection()
    if db_error:
        print(f"[011] {db_error}", file=sys.stderr)
        return None, "", 2
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").lower()
    target = (f"mysql {os.environ.get('DEVOPS_DB_HOST', '?')}:"
              f"{os.environ.get('DEVOPS_DB_PORT', '3306')}/"
              f"{os.environ.get('DEVOPS_DB_NAME', '?')}") if backend == "mysql" else \
             os.environ.get("DEVOPS_DB_PATH") or "<session default>"
    print(f"[011] 目标库: {target}")
    try:
        topology = _probe_mysql_topology(conn)
    except _TopologyError as e:
        print(f"[011] 数据库拓扑检查失败：{e}", file=sys.stderr)
        return conn, "", 2
    except Exception as e:
        print(f"[011] 数据库拓扑/连接检查失败：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, "", 2
    if topology == "bare":
        print("[011] MySQL 拓扑：按域单库裸表（脚本内部固定 GRAPE_SCHEMA_MODE=0，无需手工设置）")
    if not os.environ.get("JWT_SECRET"):
        print("[011] 本进程环境里没有 JWT_SECRET：历史 derived 信封会全部判为解不开，"
              "请先 `set -a && . /etc/grape/grape.env && set +a`。"
              "注意 security.json 的 jwt.secret_keys 不参与本脚本（历史派生用的是哪一份"
              "无从判断），此时 `解不开 N` 不等于「换过密钥」，不能据此判定凭据损坏。",
              file=sys.stderr)
    try:
        kid = _target_kid()
    except Exception as e:
        print(f"[011] 当前签发密钥不可用：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, "", 2
    if _is_legacy_kid(kid):
        print(f"[011] 拒绝执行：当前签发 kid={kid} 仍属派生/dev 密钥"
              "（先按脚本头部第 1 步在 security.json 配置独立 credential_keys）", file=sys.stderr)
        return conn, "", 2
    print(f"[011] 目标签发 kid={kid}（独立密钥）")
    return conn, kid, None


def _scan_unlisted_checked(conn, args):
    scan_skipped = bool(args.no_scan_unlisted)
    if scan_skipped:
        print("[011] 未登记表列扫描：--no-scan-unlisted 已跳过（本次结果不证明覆盖完整）")
        return 0, True, None
    try:
        unlisted = _scan_unlisted(conn)
    except Exception as e:
        print(f"[011] 未登记表列扫描失败：{type(e).__name__}: {e}；"
              "无法证明覆盖完整（排查后重跑，或显式 --no-scan-unlisted）", file=sys.stderr)
        return 0, False, 2
    unlisted_hits = sum(unlisted["sites"].values())
    print(f"[011] 未登记表列扫描：覆盖 {unlisted['tables']} 个基表，"
          f"扫描 {unlisted['columns']} 个未登记文本/JSON 列；"
          f"疑似历史信封命中 {unlisted_hits} 处")
    for (table, column), count in sorted(unlisted["sites"].items()):
        print(f"     {table}.{column}={count}")
    if unlisted_hits and not args.accept_unlisted:
        preview = ", ".join(f"{t}.{c}={n}"
                            for (t, c), n in sorted(unlisted["sites"].items()))
        print("[011] 未登记表列仍含疑似历史信封（覆盖不完整，不能据此认定迁移后与 "
              "JWT_SECRET 脱钩）：先补 MANIFEST/JSON_MANIFEST 或排查清理后重跑，"
              "确认接受后加 --accept-unlisted", file=sys.stderr)
        print(f"[011] 命中清单: {preview}", file=sys.stderr)
        return unlisted_hits, False, 2
    if unlisted_hits:
        print("[011] --accept-unlisted：未登记命中已显式接受，继续按 MANIFEST 迁移")
    return unlisted_hits, False, None


def _plan_or_apply(conn, args):
    if args.apply:
        try:
            applied = _apply_stream(conn, args.batch_size)
        except Exception as e:
            print(f"[011] 备份/重封阶段数据库错误：{type(e).__name__}: {e}；"
                  "部分数据可能已提交，请停写复核后重跑", file=sys.stderr)
            return None, 0, 0, None, None, 2
        plan = {
            "sites": applied["sites"],
            "ready": [],
            "undecodable": applied["undecodable"],
            "rewrite_failed": applied["rewrite_failed"],
        }
        return plan, applied["values_total"], applied["changed"], applied["backup_table"], applied, None
    try:
        plan = _plan(conn, collect_ready=False)
    except Exception as e:
        print(f"[011] 计划阶段数据库错误：{type(e).__name__}: {e}", file=sys.stderr)
        return None, 0, 0, None, None, 2
    values_n = sum(s.get("values", s["ready"]) for s in plan["sites"].values())
    return plan, values_n, 0, None, None, None


def _print_plan(plan, values_n) -> tuple[int, int]:
    total = sum(s["total"] for s in plan["sites"].values())
    ready_n = sum(s["ready"] for s in plan["sites"].values())
    print(f"[011] 命中派生/dev 信封 {total} 个；可重封 {ready_n} 个"
          f"（涉及 {values_n} 处值）；"
          f"解不开 {len(plan['undecodable'])}；重封失败 {len(plan['rewrite_failed'])}")
    for site, stat in sorted(plan["sites"].items()):
        _extra = f" values={stat['values']}" if "values" in stat else ""
        print(f"     {site}: total={stat['total']} ready={stat['ready']} "
              f"undecodable={stat['undecodable']} failed={stat['failed']}"
              f"{_extra} kids={stat['kinds']}")
    if plan["undecodable"]:
        preview = ", ".join(f"{t}.{c}({k})" for t, c, k in plan["undecodable"][:10])
        print(f"[011] 解不开（保持原样，需重配凭据）: {preview}", file=sys.stderr)
    if plan["rewrite_failed"]:
        preview = ", ".join(f"{t}.{c}({k})" for t, c, k in plan["rewrite_failed"][:10])
        print(f"[011] 重封失败（保持原样）: {preview}", file=sys.stderr)
    return total, ready_n


def _verify_after_apply(conn, n, unlisted_hits, scan_skipped, args) -> int:
    try:
        left = _plan(conn, collect_ready=False)
    except Exception as e:
        print(f"[011] 复核阶段数据库错误：{type(e).__name__}: {e}；请重跑完成复核",
              file=sys.stderr)
        return 2
    left_total = sum(s["total"] for s in left["sites"].values())
    left_undecodable = len(left["undecodable"])
    print(f"[011] 复核：剩余派生/dev 信封 {left_total} 条"
          f"（其中不可解 {left_undecodable} 条、重封失败 {len(left['rewrite_failed'])} 条）")
    if left_total > left_undecodable:
        print("[011] 警告：仍有可迁移的信封残留（并发写入？重跑本脚本）", file=sys.stderr)
        return 1
    if left_undecodable:
        print(f"[011] 已迁移 {n} 条（UPDATE 命中行数）；"
              f"残留不可解 {left_undecodable} 个（需重配凭据）")
        return _residue_exit(args.accept_undecodable)
    if unlisted_hits:
        print(f"[011] 自检通过（MANIFEST 范围）：无未迁移的派生/dev 信封；"
              f"未登记表列仍有 {unlisted_hits} 处疑似历史信封（--accept-unlisted 已接受）")
    elif scan_skipped:
        print("[011] MANIFEST 范围迁移完成：无未迁移的派生/dev 信封；未登记表列扫描已跳过"
              "（--no-scan-unlisted），覆盖未证明——不能据此认定与 JWT_SECRET 完全脱钩")
    else:
        print("[011] 自检通过：无未迁移的派生/dev 信封")
    return 0


def _run_noop_apply(plan, unlisted_hits, scan_skipped, args) -> int:
    if plan["undecodable"]:
        print(f"[011] 无需迁移（仍有不可解残留 {len(plan['undecodable'])} 个）；"
              f"残留不可解 {len(plan['undecodable'])} 个（需重配凭据），本次未改数据")
        return _residue_exit(args.accept_undecodable)
    if unlisted_hits:
        print(f"[011] MANIFEST 范围无需变更；未登记表列仍有 {unlisted_hits} 处疑似历史信封"
              "（--accept-unlisted 已接受）")
    elif scan_skipped:
        print("[011] MANIFEST 范围无需变更；未登记表列扫描已跳过（--no-scan-unlisted），"
              "覆盖未证明")
    else:
        print("[011] 无需变更")
    return 0


def main(argv=None) -> int:
    args = _build_arg_parser().parse_args(argv)
    err = _validate_cli_args(args)
    if err is not None:
        return err
    if getattr(args, "rollback", None):
        conn, err = _connect_for_rollback()
        if err is not None:
            return err
        try:
            stats = _rollback_from_backup(conn, args.rollback, args.batch_size)
        except Exception as e:
            print(f"[011] 回滚失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 2
        print(f"[011] 已按备份表 {args.rollback} 恢复 {stats['restored']} 条"
              f"（处理备份行 {stats['processed']}，批次数 {stats['batches']}）")
        return 0
    conn, _kid, err = _connect_and_validate_target(args)
    if err is not None:
        return err
    unlisted_hits, scan_skipped, err = _scan_unlisted_checked(conn, args)
    if err is not None:
        return err
    plan, values_n, n, backup_table, applied, err = _plan_or_apply(conn, args)
    if err is not None:
        return err
    _total, ready_n = _print_plan(plan, values_n)
    if plan["rewrite_failed"] and ready_n == 0:
        print("[011] 存在重封失败且无可迁移项，请先排查失败原因", file=sys.stderr)
        return 2
    if not args.apply:
        print("[011] dry-run 结束（未改数据）。加 --apply 执行。")
        return 0
    if ready_n == 0:
        return _run_noop_apply(plan, unlisted_hits, scan_skipped, args)
    if backup_table:
        print(f"[011] 已备份 {applied['backed']} 条旧/新值 → {backup_table}")
        print(f"[011] 备份表用于回滚，确认无需回滚后可手动 DROP TABLE {backup_table}")
    print(f"[011] 已重封 {n} 条（UPDATE 命中行数）")
    return _verify_after_apply(conn, n, unlisted_hits, scan_skipped, args)

if __name__ == "__main__":
    raise SystemExit(main())
