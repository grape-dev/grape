from __future__ import annotations

import logging
log = logging.getLogger(__name__)

from contextlib import ExitStack, contextmanager
from typing import Any, Dict, List, Tuple

from src.kernel import db_registry

TABLE = "grape_t_plugin_call_logs"
REGISTRY_TABLE = "grape_t_plugin_registry"
FAILED_OUTCOMES = ("failed", "timeout")


@contextmanager
def _mgmt_table(write: bool = False):
    with ExitStack() as stack:
        try:
            c = stack.enter_context(db_registry.cursor_for("mgmt", write=write))
        except db_registry.DomainUnavailable:
            raise
        except RuntimeError as e:
            raise db_registry.DomainUnavailable("mgmt", str(e)) from e
        yield c


def _failed_sum_sql() -> Tuple[str, List[str]]:
    ph = ",".join("?" * len(FAILED_OUTCOMES))
    return f"SUM(CASE WHEN outcome IN ({ph}) THEN 1 ELSE 0 END)", list(FAILED_OUTCOMES)


def insert_call_logs(rows: List[Tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    from src.kernel.session_manager import _is_mysql_backend

    n = 0
    with _mgmt_table(write=True) as c:
        ins = (f"INSERT INTO {TABLE} (id, dedup_key, ts, plugin, command, adapter,"
               " duration_ms, exit_code, outcome, runtime_id, task_id, repo_key, error_json)"
               " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
        if _is_mysql_backend():
            ins = ins.replace("INSERT INTO", "INSERT IGNORE INTO")
        else:
            ins = ins.replace("INSERT INTO", "INSERT OR IGNORE INTO")
        try:
            cur = c.executemany(ins, rows)
            n = int(getattr(cur, "rowcount", 0) or len(rows))
        except Exception as _e:
            log.debug(f"plugin audit bulk insert failed: {_e}")
    return n


def page_call_logs(where_sql: str, params: List[Any],
                   limit: int, offset: int) -> Tuple[int, List[Dict[str, Any]]]:
    items: List[Dict[str, Any]] = []
    total = 0
    with _mgmt_table() as c:
        c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {where_sql}", tuple(params))
        total = int(c.fetchone()[0])
        c.execute(
            "SELECT id, ts, plugin, command, adapter, duration_ms, exit_code, outcome,"
            " runtime_id, task_id, repo_key, error_json"
            f" FROM {TABLE} WHERE {where_sql} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            tuple(params + [limit, offset]))
        cols = [d[0] for d in c.description]
        for r in c.fetchall():
            items.append(dict(zip(cols, r)))
    return total, items


def call_log_facets(where_sql: str, params: List[Any]) -> Dict[str, Any]:
    facets = {"plugins": [], "adapters": [], "outcomes": {}}
    with _mgmt_table() as c:
        c.execute(f"SELECT plugin, COUNT(*) FROM {TABLE} WHERE {where_sql}"
                  " GROUP BY plugin ORDER BY 2 DESC LIMIT 100", tuple(params))
        facets["plugins"] = [r[0] for r in c.fetchall() if r[0]]
        c.execute(f"SELECT DISTINCT adapter FROM {TABLE} WHERE {where_sql}"
                  " LIMIT 50", tuple(params))
        facets["adapters"] = sorted([r[0] for r in c.fetchall() if r[0]])
        c.execute(f"SELECT outcome, COUNT(*) FROM {TABLE} WHERE {where_sql}"
                  " GROUP BY outcome", tuple(params))
        facets["outcomes"] = {r[0]: int(r[1]) for r in c.fetchall()}
    return facets


def aggregate_call_logs(where_sql: str, params: List[Any],
                        want_last_called: bool) -> List[Tuple[Any, ...]]:
    fail_sql, fail_params = _failed_sum_sql()
    sql = ("SELECT plugin, COUNT(*), " + fail_sql + ", AVG(duration_ms)"
           + (", MAX(ts)" if want_last_called else "")
           + f" FROM {TABLE} WHERE {where_sql} GROUP BY plugin ORDER BY 2 DESC")
    with _mgmt_table() as c:
        c.execute(sql, tuple(fail_params + list(params)))
        return list(c.fetchall())


def call_log_series_rows(where_sql: str, params: List[Any]) -> List[Tuple[Any, ...]]:
    with _mgmt_table() as c:
        c.execute(f"SELECT plugin, ts, outcome FROM {TABLE} WHERE {where_sql}",
                  tuple(params))
        return list(c.fetchall())


def runtime_call_counts(runtime_id: int, start: str) -> Tuple[int, int]:
    fail_sql, fail_params = _failed_sum_sql()
    with _mgmt_table() as c:
        c.execute(f"SELECT COUNT(*), {fail_sql} FROM {TABLE}"
                  " WHERE runtime_id=? AND ts >= ?",
                  tuple(fail_params + [int(runtime_id), start]))
        row = c.fetchone()
    calls = int(row[0] or 0) if row else 0
    failed = int(row[1] or 0) if row else 0
    return calls, failed


def cleanup_call_logs(cutoff: str) -> int:
    with _mgmt_table(write=True) as c:
        c.execute(f"DELETE FROM {TABLE} WHERE ts < ?", (cutoff,))
        return int(c.rowcount or 0)


def plugin_registry_rows() -> List[Tuple[Any, ...]]:
    with _mgmt_table() as c:
        c.execute(f"SELECT name, version, display_name, status FROM {REGISTRY_TABLE}"
                  " ORDER BY name")
        return list(c.fetchall())
