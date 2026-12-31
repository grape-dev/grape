from __future__ import annotations

from src.kernel.config import log

from contextlib import contextmanager
from typing import Any

from src.kernel import db_registry
from src.kernel.ddl_safety import table_columns_probe as _table_columns_probe


_REPO_CRED_QUERIES: dict[str, str] = {
    "repo_cred_rows": (
        "SELECT id, repo_key, cred_type, value, updated_at FROM grape_t_repo_credentials"),
    "repo_cred_rows_by_key": (
        "SELECT id, repo_key, cred_type, value, updated_at FROM grape_t_repo_credentials "
        "WHERE repo_key=?"),
    "repo_cred_value_id": (
        "SELECT value, id FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_value": (
        "SELECT value FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_repos_by_value": (
        "SELECT repo_key FROM grape_t_repo_credentials WHERE cred_type=? "
        "AND (value=? OR value=?) AND substr(repo_key, 1, ?) = ? AND repo_key!=?"),
    "repo_cred_update": (
        "UPDATE grape_t_repo_credentials SET value=?, updated_at=? WHERE repo_key=? AND cred_type=?"),
    "repo_cred_insert": (
        "INSERT INTO grape_t_repo_credentials (id, repo_key, cred_type, value, updated_at) "
        "VALUES (?,?,?,?,?)"),
    "repo_cred_clear": (
        "UPDATE grape_t_repo_credentials SET value='', updated_at=? "
        "WHERE repo_key=? AND cred_type=?"),
    "repo_cred_delete": (
        "DELETE FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_nonempty_keys": (
        "SELECT repo_key FROM grape_t_repo_credentials WHERE cred_type=? "
        "AND value IS NOT NULL AND value!=''"),
    "repo_bot_credential_pairs": (
        "SELECT repo_key, value FROM grape_t_repo_credentials WHERE cred_type='bot'"),
    "repo_cred_nonempty_keys_all": (
        "SELECT repo_key FROM grape_t_repo_credentials WHERE value IS NOT NULL AND value!=''"),
    "repo_cred_nonempty_rows": (
        "SELECT repo_key, cred_type, value FROM grape_t_repo_credentials WHERE value != ''"),
    "repo_cred_value_only_update": (
        "UPDATE grape_t_repo_credentials SET value=? WHERE repo_key=? AND cred_type=?"),
    "repo_cred_empty_id_rows": (
        "SELECT repo_key, cred_type FROM grape_t_repo_credentials WHERE id IS NULL OR id=''"),
}

_ROLLUP_QUERIES: dict[str, str] = {
    "rollup_dim_keys": "SELECT DISTINCT dim_key FROM obs_metric_rollup WHERE dim_key != ?",
}


def available() -> bool:
    return db_registry.uses_own_dsn("insight")


def record_api_latency(request_id: str, method: str, path: str, status: int,
                       duration_ms: float, repo_key: str = "", user_id: str = "",
                       source: str = "", created_at: str = "") -> int:
    with db_registry.cursor("insight") as c:
        c.execute("INSERT INTO api_latency_log "
                  "(request_id, method, path, status, duration_ms, repo_key, user_id, "
                  "source, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (request_id, method, path, int(status), float(duration_ms), repo_key,
                   user_id, source, created_at or ""))
        return int(getattr(c, "lastrowid", 0) or 0)


def record_merge_gate_log(repo_key: str, pr_number: int, phase: str, decision: str,
                          hits_json: str = "", created_at: str = "") -> str:
    from src.kernel.id_gen import uuid7_str

    new_id = uuid7_str()
    with db_registry.cursor("insight") as c:
        c.execute("INSERT INTO grape_t_merge_gate_log "
                  "(id, repo_key, pr_number, phase, decision, hits_json, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (new_id, repo_key, int(pr_number), phase, decision, hits_json,
                   created_at or ""))
        return new_id


def record_metric(metric: str, value: float, dim_key: str = "global",
                  repo_key: str = "", cnt: int = 0,
                  resolution: str = "minute", bucket_start: str = "") -> None:
    from datetime import datetime, timezone

    from src.domains.insight.observability.metric_rollup import floor_bucket, write_bucket

    if bucket_start:
        try:
            dt = datetime.fromisoformat(bucket_start.replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.now(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    write_bucket(resolution, floor_bucket(dt, resolution),
                 {dim_key or "global": {metric: (float(value), int(cnt))}})


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("insight") as c:
            c.execute("SELECT COUNT(*) FROM api_latency_log")
            return {"ok": True, "api_latency_rows": int(c.fetchone()[0]),
                    "dsn_configured": bool(db_registry.dsn_of("insight"))}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160],
                "dsn_configured": bool(db_registry.dsn_of("insight"))}


__all__ = ["available", "record_api_latency", "record_merge_gate_log",
           "record_metric", "health"]



@contextmanager
def _any_cursor(write: bool = False):
    with db_registry.cursor_for("insight", write=write) as c:
        yield c


@contextmanager
def _any_tx():
    with db_registry.transaction_for("insight") as c:
        yield c


def _any_sql(name: str) -> str:
    sql = _REPO_CRED_QUERIES.get(name)
    if sql is None:
        sql = _ROLLUP_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown portable query: {name}")
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])


def exec_any(name: str, params: tuple = ()) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)



_RC_CONTRACT_COLUMNS = ("id", "repo_key", "cred_type", "value")
_rc_schema_state: "dict | None" = None


def reset_rc_schema_probe() -> None:
    """清空 rc 契约探测缓存（测试/运维复检用；无外部副作用）。"""
    global _rc_schema_state
    _rc_schema_state = None


def repo_credential_schema_ready() -> dict:
    """rc 表契约列是否在位：``{ready, missing, probe_ok}``（每进程缓存）。

    - ``ready=False, probe_ok=True`` → 关系缺失（列全缺）或视图快照缺列，调用方
      应跳过 rc 查询并一次性告警；
    - ``probe_ok=False`` → 探测自身失败（连接/方言异常），调用方不得据此拦截读路径
      （保持原行为），与 #3897「探测异常只 WARN 不伪装缺列」同口径。
    """
    global _rc_schema_state
    if _rc_schema_state is not None:
        return _rc_schema_state
    state: dict = {"ready": False, "missing": list(_RC_CONTRACT_COLUMNS), "probe_ok": False}
    try:
        with _any_cursor() as c:
            present, probe_error = _table_columns_probe(c, "grape_t_repo_credentials")
        if probe_error:
            state = {"ready": False, "missing": [], "probe_ok": False, "error": probe_error}
        else:
            missing = [col for col in _RC_CONTRACT_COLUMNS if col not in present]
            state = {"ready": not missing, "missing": missing, "probe_ok": True}
    except Exception as _e:
        state = {"ready": False, "missing": [], "probe_ok": False, "error": str(_e)}
        log.warning(f"insight: rc schema probe failed: {_e}")
    _rc_schema_state = state
    return state


def _invalidate_token_resolve_cache(repo_key: str) -> None:
    try:
        from src.kernel.token_resolver import invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache(repo_key)
    except Exception as e:
        log.debug(f"insight: repo bot token cache invalidate skipped {repo_key}: {e}")


def repo_credential_value(repo_key: str, cred_type: str) -> str:
    row = read_one_any("repo_cred_value", (repo_key, cred_type))
    return (row[0] or "") if row else ""


def repo_credential_meta(repo_key: str, cred_type: str) -> tuple | None:
    return read_one_any("repo_cred_value_id", (repo_key, cred_type))


_BULK_IN_LIMIT = 500


def repo_credential_values_map(repo_keys, cred_type: str) -> dict[str, str]:
    keys = [str(k) for k in dict.fromkeys(repo_keys or []) if k]
    if not keys:
        return {}
    out: dict[str, str] = {}
    for start in range(0, len(keys), _BULK_IN_LIMIT):
        chunk = keys[start:start + _BULK_IN_LIMIT]
        marks = ",".join("?" for _ in chunk)
        with _any_cursor() as c:
            rows = c.execute(
                "SELECT repo_key, value FROM grape_t_repo_credentials "
                f"WHERE cred_type=? AND repo_key IN ({marks})",
                (cred_type, *chunk),
            ).fetchall() or []
        for r in rows:
            out[str(r[0])] = str(r[1] or "")
    return out


def set_repo_credential_derived_from(cred_id: str, derived_from: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_repo_credentials SET derived_from=? WHERE id=?",
            (derived_from, cred_id),
        )
        return int(getattr(cur, "rowcount", 0) or 0)


def upsert_repo_credential_value(repo_key: str, cred_type: str, value: str,
                                 updated_at: str) -> dict:
    from src.kernel.id_gen import uuid7_str

    with _any_tx() as c:
        cur = c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
        if int(getattr(cur, "rowcount", 0) or 0) > 0:
            result = {"action": "updated", "id": 0}
        else:
            try:
                new_id = uuid7_str()
                c.execute(_any_sql("repo_cred_insert"),
                          (new_id, repo_key, cred_type, value, updated_at))
                result = {"action": "inserted", "id": new_id}
            except Exception:
                c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
                result = {"action": "updated_after_conflict", "id": 0}
    _invalidate_token_resolve_cache(repo_key)
    return result


def delete_repo_credential_value(repo_key: str, cred_type: str) -> int:
    with _any_tx() as c:
        cur = c.execute(_any_sql("repo_cred_delete"), (repo_key, cred_type))
        affected = int(getattr(cur, "rowcount", 0) or 0)
    _invalidate_token_resolve_cache(repo_key)
    return affected


def delete_repo_credentials(repo_key: str, cred_types: list[str] | tuple[str, ...]) -> int:
    total = 0
    with _any_tx() as c:
        for cred_type in cred_types:
            cur = c.execute(_any_sql("repo_cred_delete"), (repo_key, cred_type))
            total += int(getattr(cur, "rowcount", 0) or 0)
    return total


def upsert_repo_credentials(repo_key: str, items: list[tuple[str, str]],
                            updated_at: str) -> list[dict]:
    from src.kernel.id_gen import uuid7_str

    out: list[dict] = []
    with _any_tx() as c:
        for cred_type, value in items:
            cur = c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
            if int(getattr(cur, "rowcount", 0) or 0) > 0:
                out.append({"action": "updated", "id": 0})
                continue
            try:
                new_id = uuid7_str()
                c.execute(_any_sql("repo_cred_insert"),
                          (new_id, repo_key, cred_type, value, updated_at))
                out.append({"action": "inserted", "id": new_id})
            except Exception:
                c.execute(_any_sql("repo_cred_update"),
                          (value, updated_at, repo_key, cred_type))
                out.append({"action": "updated_after_conflict", "id": 0})
    _invalidate_token_resolve_cache(repo_key)
    return out


def list_repo_credential_rows(repo_key: str = "") -> list[tuple]:
    if repo_key:
        return [tuple(r) for r in read_all_any("repo_cred_rows_by_key", (repo_key,))]
    return [tuple(r) for r in read_all_any("repo_cred_rows")]


def clear_repo_credential_value(repo_key: str, updated_at: str, cred_type: str = "bot") -> int:
    affected = exec_any("repo_cred_clear", (updated_at, repo_key, cred_type))
    _invalidate_token_resolve_cache(repo_key)
    return affected


def any_repo_credential(repo_keys: list[str]) -> bool:
    keys = [k for k in (repo_keys or []) if k]
    if not keys:
        return False
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT 1 FROM grape_t_repo_credentials WHERE repo_key IN ({ph}) "
                  "AND value IS NOT NULL AND value != '' LIMIT 1", tuple(keys))
        return c.fetchone() is not None


def repo_keys_sharing_value(cred_type: str, values: tuple, prefix: str, exclude_repo: str) -> list[str]:
    return [r[0] for r in read_all_any(
        "repo_cred_repos_by_value",
        (cred_type, values[0], values[1], len(prefix or ""), prefix or "", exclude_repo))]


def repo_bot_credential_pairs() -> list[tuple]:
    return [tuple(r) for r in read_all_any("repo_bot_credential_pairs")]


def list_repo_keys_with_nonempty_credential(cred_type: str) -> list[str]:
    rows = read_all_any("repo_cred_nonempty_keys", (cred_type,))
    return [r[0] for r in rows if r[0]]


def repo_keys_with_nonempty_credential(cred_type: str = "") -> set[str]:
    if cred_type:
        rows = read_all_any("repo_cred_nonempty_keys", (cred_type,))
    else:
        rows = read_all_any("repo_cred_nonempty_keys_all")
    return {r[0] for r in rows if r[0]}




def list_repo_credentials_with_nonempty_value() -> list[tuple]:
    return [tuple(r) for r in read_all_any("repo_cred_nonempty_rows")]


def update_repo_credential_values(pairs: list[tuple]) -> int:
    items = [tuple(p) for p in (pairs or [])]
    if not items:
        return 0
    with _any_tx() as c:
        for repo_key, cred_type, value in items:
            c.execute(_any_sql("repo_cred_value_only_update"), (value, repo_key, cred_type))
    return len(items)


def list_repo_credentials_without_id() -> list[tuple]:
    return [tuple(r) for r in read_all_any("repo_cred_empty_id_rows")]



def rollup_dim_keys(exclude: str = "global") -> list[str]:
    return [r[0] for r in read_all_any("rollup_dim_keys", (exclude,))]


__all__ += ["repo_credential_schema_ready", "reset_rc_schema_probe",
            "list_repo_credential_rows", "aggregate_llm_usage", "read_one_any", "read_all_any", "exec_any",
            "rollup_dim_keys", "record_api_latency_any",
            "repo_credential_value", "repo_credential_meta", "upsert_repo_credential_value",
            "upsert_repo_credentials",
            "clear_repo_credential_value", "any_repo_credential", "repo_keys_sharing_value",
            "repo_keys_with_nonempty_credential",
            "list_repo_credentials_with_nonempty_value", "update_repo_credential_values",
            "list_repo_credentials_without_id", "list_usage_detail_window", "USAGE_DETAIL_COLS"]



def aggregate_llm_usage(engine_ids: list[int]) -> list[tuple]:
    ids = [int(x) for x in (engine_ids or []) if x]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(
            f"SELECT engine_id, model_key, model_raw, COUNT(*) AS cnt, MAX(created_at) AS last_used "
            f"FROM obs_llm_usage WHERE engine_id IN ({ph}) "
            f"GROUP BY engine_id, model_key, model_raw", tuple(ids))
        return list(c.fetchall() or [])



USAGE_DETAIL_COLS: tuple[str, ...] = (
    "id", "task_id", "agent_type", "engine_id", "repo_key", "run_kind", "run_id", "created_at",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "cost_usd")

_USAGE_DETAIL_SQL = ("SELECT " + ", ".join(USAGE_DETAIL_COLS) +
                     " FROM obs_llm_usage WHERE created_at >= ? AND created_at <= ?")


def list_usage_detail_window(start_lo: str, start_hi: str, repo_keys=None, engine_ids=None,
                             task_id: str = "", limit: int = 20000, after_id: int = 0) -> list[tuple]:
    """窗口内 LLM 用量明细（不含 issue_id，见本节头注释）。

    过滤口径与 `tokens._scope` 一致：
    - `repo_keys` / `engine_ids` 两组谓词**OR** 连接并整体加括号；两组皆空 → 不过滤（L2）；
    - `engine_ids` 里的假值（0/空串）丢弃，`repo_keys` 保留调用方给出的全部候选（不逐项过滤）；
    - `task_id` 非空 → 追加等值过滤；`after_id` 非零 → 键集游标 `id > ?`（AND，不并入
      repo/engine 的 OR 组），供调用方分页取尽窗口；
    - `limit` 恒附加（页大小）；末尾 `ORDER BY id ASC` 使截断面确定（无序截断会按存储顺序
      丢弃任意行）。
    """
    conds: list[str] = []
    args: list = [start_lo, start_hi]
    for col, values, drop_falsy in (("repo_key", repo_keys, False),
                                    ("engine_id", engine_ids, True)):
        vals = [v for v in (values or []) if v is not None]
        if drop_falsy:
            vals = [v for v in vals if v]
        if not vals:
            continue
        marks = ",".join(["?"] * len(vals))
        conds.append(f"{col} IN ({marks})")
        args.extend(vals)
    sql = _USAGE_DETAIL_SQL
    if conds:
        sql += " AND (" + " OR ".join(conds) + ")"
    if task_id:
        sql += " AND task_id = ?"
        args.append(str(task_id))
    if int(after_id) > 0:
        sql += " AND id > ?"
        args.append(int(after_id))
    sql += " ORDER BY id ASC LIMIT ?"
    args.append(max(1, int(limit)))
    with _any_cursor() as c:
        c.execute(sql, tuple(args))
        return list(c.fetchall() or [])




_LATENCY_INSERT_SQL = (
    "INSERT INTO api_latency_log (request_id, method, path, status, duration_ms, "
    "repo_key, user_id, source) VALUES (?,?,?,?,?,?,?,'backend')")


def record_api_latency_any(request_id: str, method: str, path: str, status,
                           duration_ms, repo_key: str = "", user_id: str = "") -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(_LATENCY_INSERT_SQL,
                        (request_id, method, path, status, duration_ms,
                         repo_key or "", user_id or ""))
        return int(getattr(cur, "rowcount", 0) or 0)


def merge_gate_log_insert(row_id: str, repo_key: str, pr_number: int, phase: str,
                          decision: str, hits_json: str, created_at: str) -> None:
    with _any_cursor(write=True) as c:
        c.execute(
            "INSERT INTO grape_t_merge_gate_log "
            "(id, repo_key, pr_number, phase, decision, hits_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row_id, repo_key, int(pr_number or 0), phase, decision, hits_json, created_at))




def redact_issue_text(text: str | None, max_len: int = 2000) -> str:
    from src.domains.insight.observability.redact_issue_body import redact_issue_text as _impl
    return _impl(text, max_len)


def normalize_tokens(raw: dict) -> dict:
    from src.domains.insight.observability.llm_usage import normalize_tokens as _impl
    return _impl(raw)


def pipeline_trace_id(repo_key: str, issue_id: str, task_id: str = "") -> str:
    from src.domains.insight.observability.trace import pipeline_trace_id as _impl
    return _impl(repo_key, issue_id, task_id)


def record_task_enqueued(task_id: str, source: str, runtime_id: int) -> None:
    from src.domains.insight.observability import record_task_enqueued as _impl
    return _impl(task_id, source, runtime_id)


def record_task_dispatched(task_id: str, source: str, runtime_id: int,
                           queue_wait_seconds: float = -1) -> None:
    from src.domains.insight.observability import record_task_dispatched as _impl
    return _impl(task_id, source, runtime_id, queue_wait_seconds)


def record_task_terminal(task_id: str, source: str, runtime_id: int, terminal_status: str,
                         run_seconds: float = -1, total_seconds: float = -1) -> None:
    from src.domains.insight.observability import record_task_terminal as _impl
    return _impl(task_id, source, runtime_id, terminal_status, run_seconds, total_seconds)


def record_task_failed(task_id: str, source: str, runtime_id: int,
                       failure_reason: str = "") -> None:
    from src.domains.insight.observability import record_task_failed as _impl
    return _impl(task_id, source, runtime_id, failure_reason)


def record_repo_dispatch_lease_wait(repo_key: str, seconds: float) -> None:
    from src.domains.insight.observability import record_repo_dispatch_lease_wait as _impl
    return _impl(repo_key, seconds)


def record_repo_dispatch_busy(repo_key: str) -> None:
    from src.domains.insight.observability import record_repo_dispatch_busy as _impl
    return _impl(repo_key)


def record_no_progress_scan_failure() -> None:
    from src.domains.insight.observability import record_no_progress_scan_failure as _impl
    return _impl()


def record_task_failure_layer(failure_layer: str = "other", anomaly: str = "none") -> None:
    from src.domains.insight.observability import (
        record_task_failure_layer as _impl)
    return _impl(failure_layer, anomaly)


def record_no_progress_redispatch(engine_switched: bool = False) -> None:
    from src.domains.insight.observability import (
        record_no_progress_redispatch as _impl,
    )
    return _impl(engine_switched)


def set_no_progress_redispatch_success_ratio(ratio) -> None:
    from src.domains.insight.observability import (
        set_no_progress_redispatch_success_ratio as _impl,
    )
    return _impl(ratio)


def record_llm_usage(provider: str, model: str, input_tokens: int, output_tokens: int,
                     cache_tokens: int = 0) -> None:
    from src.domains.insight.observability import record_llm_usage as _impl
    return _impl(provider, model, input_tokens, output_tokens, cache_tokens)


def record_usage(task_id: str, usages, source: str = "report", run_kind: str = "task",
                 run_id: str = "", attr: dict | None = None) -> int:
    from src.domains.insight.observability.llm_usage import record_usage as _impl
    return _impl(task_id, usages, source=source, run_kind=run_kind, run_id=run_id, attr=attr)

def record_broker_usage(task_id: str, events) -> int:
    from src.domains.insight.observability.llm_usage import record_broker_usage as _impl
    return _impl(task_id, events)


def record_broker_ctrl(task_id: str, result: str, node_id: str = "", ticket_fp: str = "",
                       key_fp: str = "", remote_ip: str = "", http_status: int = 0) -> bool:
    from src.domains.insight.observability.broker_ctrl_audit import safe_record
    return safe_record(task_id=task_id, result=result, node_id=node_id, ticket_fp=ticket_fp,
                       key_fp=key_fp, remote_ip=remote_ip, http_status=http_status)


def broker_node_alert_counts() -> dict:
    from src.domains.insight.observability.broker_ctrl_audit import node_alert_counts as _impl
    return _impl()


def task_model_summary(task_id: str, runtime_id: int = 0) -> dict:
    from src.domains.insight.observability.llm_usage import task_model_summary as _impl
    return _impl(task_id, runtime_id)


def effective_model(m_key: Any, m_raw: Any = "") -> str:
    from src.domains.insight.observability.llm_usage import effective_model as _impl
    return _impl(m_key, m_raw)


def model_unknown() -> str:
    from src.domains.insight.observability.llm_usage import MODEL_UNKNOWN as _impl
    return _impl


def master_usage_for_task(task_id: str, engine: str, cwd: str = "", session_id: str = "",
                          **kwargs) -> Any:
    from src.domains.insight.observability.master_usage import for_task as _impl
    return _impl(task_id, engine, cwd=cwd, session_id=session_id, **kwargs)


def master_run(*args, **kwargs) -> Any:
    from src.domains.insight.observability.master_usage import MasterRun as _impl
    return _impl(*args, **kwargs)


def new_run_id(prefix: str) -> str:
    from src.domains.insight.observability.master_usage import new_run_id as _impl
    return _impl(prefix)


__all__ += ["redact_issue_text", "normalize_tokens", "pipeline_trace_id",
            "record_task_enqueued", "record_task_dispatched", "record_task_terminal",
            "record_task_failed", "record_task_failure_layer",
            "record_no_progress_scan_failure",
            "record_no_progress_redispatch",
            "set_no_progress_redispatch_success_ratio",
            "record_llm_usage", "record_usage",
            "record_repo_dispatch_lease_wait", "record_repo_dispatch_busy",
            "task_model_summary", "effective_model", "model_unknown", "master_usage_for_task", "master_run", "new_run_id"]




def list_alert_rules(level: str = "") -> list:
    from src.domains.insight.observability import alerts as _impl
    return _impl.list_rules(level)


def set_alert_rule_policy(rule_id: int, payload: dict) -> dict:
    from src.domains.insight.observability import alerts as _impl
    return _impl.set_rule_policy(int(rule_id), dict(payload or {}))


def alert_severities() -> list:
    from src.domains.insight.observability import alert_policy as _impl
    return list(_impl.SEVERITIES)


def alert_aggregate_modes() -> list:
    from src.domains.insight.observability import alert_policy as _impl
    return list(_impl.AGG_MODES)


def obs_loop_snapshot() -> list:
    from src.domains.insight.observability import loops as _impl
    return _impl.snapshot()


def obs_loop_beat(name: str) -> None:
    from src.domains.insight.observability import loops as _impl
    _impl.beat(str(name))


def obs_loop_fail(name: str, err: Any = "") -> None:
    from src.domains.insight.observability import loops as _impl
    _impl.fail(str(name), err)


def obs_silent_targets(include_retired: bool = True) -> dict:
    from src.domains.insight.observability import gap as _impl
    return _impl.silent_targets(include_retired=bool(include_retired))


def unified_events(user: dict, sources=None, state: str = "", repo: str = "", limit: int = 100,
                   allow_audit: bool = False, global_scope: bool = False, q=None,
                   before=None) -> dict:
    from src.domains.insight.observability import events_view as _impl
    return _impl.unified_events(dict(user or {}), sources=sources, state=state, repo=repo,
                                limit=int(limit), allow_audit=bool(allow_audit),
                                global_scope=bool(global_scope), q=q, before=before)


def metric_series(metrics, dim_keys, start, end, resolution: str = "minute") -> dict:
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.series(list(metrics or []), list(dim_keys or []), start, end, resolution)


def metric_rollup_status() -> dict:
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.rollup_status()


def metric_resolutions() -> list:
    from src.domains.insight.observability import metric_rollup as _impl
    return [_impl.RES_MINUTE, _impl.RES_HOUR]


def all_metrics() -> list:
    from src.domains.insight.observability import metric_rollup as _impl
    return list(_impl.ALL_METRICS)


def metric_global_dim() -> str:
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.DIM_GLOBAL


def list_slo_summaries(global_scope: bool = False, repo: str = "", user=None, now=None) -> list:
    from src.domains.insight.observability import slo as _impl
    return _impl.list_summaries(user=user, global_scope=bool(global_scope), now=now, repo=repo)


def slo_detail(slo_id: int, global_scope: bool = False, repo: str = "", user=None,
               now=None):
    from src.domains.insight.observability import slo as _impl
    return _impl.detail(int(slo_id), user=user, global_scope=bool(global_scope), now=now,
                        repo=repo)


def create_slo(name: str, sli_type: str, scope_type: str = "global", scope_key: str = "",
               target: float = 0.99, window_days: int = 30, threshold_json: str = "{}",
               created_by: str = "") -> int:
    from src.domains.insight.observability import slo as _impl
    return _impl.create_slo(name, sli_type, scope_type=scope_type, scope_key=scope_key,
                            target=target, window_days=window_days,
                            threshold_json=threshold_json, created_by=created_by)


def update_slo(slo_id: int, target=None, window_days=None, threshold_json=None,
               enabled=None) -> bool:
    from src.domains.insight.observability import slo as _impl
    return _impl.update_slo(int(slo_id), target=target, window_days=window_days,
                            threshold_json=threshold_json, enabled=enabled)


def get_slo(slo_id: int):
    from src.domains.insight.observability import slo as _impl
    return _impl.get_slo(int(slo_id))


def ingest_logs(records: list, default_source: str = "master") -> int:
    from src.domains.insight.observability import logs as _impl
    return _impl.ingest(list(records or []), default_source=default_source)


def ingest_logs_result(records: list, default_source: str = "master") -> dict:
    from src.domains.insight.observability import logs as _impl
    return _impl.ingest_result(list(records or []), default_source=default_source)


def obs_logs_ingest_stats() -> dict:
    from src.domains.insight.observability import logs as _impl
    return _impl.ingest_stats()


def obs_logs_backfill(since: str, until: str = "") -> dict:
    from src.domains.insight.observability import logs as _impl
    return _impl.backfill_from_worker_files(since, until)


def prometheus_registry():
    from src.domains.insight.observability import registry as _reg
    return _reg


def emit_event(event_type: str, task_id: str = "", payload=None) -> None:
    from src.domains.insight.observability.events import Event as _Event
    from src.domains.insight.observability.events import bus as _bus
    _bus.publish(_Event(type=event_type, task_id=task_id, payload=payload))


def resolve_error_messages(errors: list, lang: str = "zh") -> list:
    from src.domains.insight.routes.dashboard import _resolve_error_messages as _impl
    return _impl(errors, lang)


def token_fingerprint(value: Any) -> str:
    from src.domains.insight.observability.webhook_rejects import token_fingerprint as _impl
    return _impl(value)


def reject_reason(token: Any) -> str:
    from src.domains.insight.observability.webhook_rejects import reject_reason as _impl
    return _impl(token)


def record_webhook_reject(repo_key: str, provider: str = "", event: str = "", ip: str = "",
                          token: str = "", expected: str = "") -> bool:
    from src.domains.insight.observability.webhook_rejects import record_reject as _impl
    return _impl(repo_key=repo_key, provider=provider, event=event, ip=ip,
                 token=token, expected=expected)


def webhook_reject_aggregates(since_iso: str, reasons) -> list:
    from src.domains.insight.observability.webhook_rejects import aggregate_recent as _impl
    return _impl(since_iso, reasons)


def audit_track_event(event_type: str, detail: dict | None = None) -> None:
    from src.domains.insight.track.store import audit as _impl
    return _impl(event_type, detail=detail)


def record_runtime_credential_reject(token: str = "", ip: str = "", method: str = "",
                                     path: str = "", reason: str = "not_found",
                                     credential_id: int = 0, credential_status: str = "") -> bool:
    from src.domains.insight.observability.runtime_credential_rejects import record_reject as _impl
    return _impl(token=token, ip=ip, method=method, path=path, reason=reason,
                 credential_id=credential_id, credential_status=credential_status)


def accept_runtime_credential_log_sample(token_fp: str, ip: str = "") -> bool:
    from src.domains.insight.observability.runtime_credential_rejects import accept_log_sample as _impl
    return _impl(token_fp=token_fp, ip=ip)


def clean_runtime_credential_ip(ip: str = "") -> str:
    from src.domains.insight.observability.runtime_credential_rejects import clean_ip as _impl
    return _impl(ip)


def clean_runtime_credential_path(path: str = "") -> str:
    from src.domains.insight.observability.runtime_credential_rejects import clean_path as _impl
    return _impl(path)




def write_tombstone(credential_id: int, token_hash: str, *, name: str = "",
                    device_name: str = "", owner_name: str = "", org_id=None,
                    scope: str = "", owner_id=None, repo_key: str = "") -> bool:
    """吊销删行后写墓碑（幂等 upsert，键=token_hash）。失败只告警，绝不阻断吊销。"""
    from src.domains.insight.observability.runtime_credential_tombstones import (
        write_tombstone as _impl,
    )
    return _impl(credential_id, token_hash, name=name, device_name=device_name,
                 owner_name=owner_name, org_id=org_id, scope=scope,
                 owner_id=owner_id, repo_key=repo_key)


def lookup_tombstone(token_hash: str) -> dict | None:
    """按 sha256(token) 全量 hex 反查墓碑；无命中/失败 → None（401 照常）。"""
    from src.domains.insight.observability.runtime_credential_tombstones import (
        lookup_tombstone as _impl,
    )
    return _impl(token_hash)


def burst_alarm_accept(token_hash: str, window_sec: float | None = None) -> bool:
    """同 hash 跨 master burst 聚合抑制（行内 CAS 单赢家）。失败按放行处理。"""
    from src.domains.insight.observability.runtime_credential_tombstones import (
        BURST_ALARM_WINDOW_SEC,
        burst_alarm_accept as _impl,
    )
    return _impl(token_hash, window_sec=BURST_ALARM_WINDOW_SEC if window_sec is None else window_sec)


def runtime_credential_reissue_todos(window_sec: float | None = None) -> list[dict]:
    """「需重新签发」待办：墓碑命中且近窗口拒绝台账仍有活动的凭据（失败 → 空表）。

    返回行含吊销时的可见性快照（org_id/scope/owner_id/repo_key），调用方须按当前
    登录身份收窄后才可下发。
    """
    from src.domains.insight.observability.runtime_credential_tombstones import (
        REISSUE_WINDOW_SEC,
        reissue_todos as _impl,
    )
    return _impl(window_sec=REISSUE_WINDOW_SEC if window_sec is None else window_sec)


def ensure_runtime_credential_tombstone_scope_columns(conn=None) -> None:
    """迁移 202612180001：存量墓碑补租户可见性快照列（幂等）。"""
    from src.domains.insight.observability.runtime_credential_tombstones import (
        ensure_scope_columns as _impl,
    )
    _impl(conn)


def verify_runtime_credential_tombstone_scope_columns(conn=None) -> None:
    """迁移 202612180001 post_check：快照列齐全才揭章。"""
    from src.domains.insight.observability.runtime_credential_tombstones import (
        verify_scope_columns as _impl,
    )
    _impl(conn)


def count_firing_alert_events(ids) -> int:
    """Still-firing alert event count among ids (migration post_check)."""
    from src.domains.insight.observability import alerts as _impl
    return _impl.count_firing_alert_events(ids)


__all__ += ["list_alert_rules", "set_alert_rule_policy", "alert_severities",
            "count_firing_alert_events",
            "alert_aggregate_modes", "obs_loop_snapshot", "obs_silent_targets",
            "unified_events", "metric_series", "metric_resolutions", "all_metrics",
            "metric_rollup_status",
            "metric_global_dim", "list_slo_summaries", "slo_detail", "create_slo",
            "update_slo", "get_slo", "ingest_logs", "ingest_logs_result",
            "obs_logs_ingest_stats", "obs_logs_backfill", "prometheus_registry", "emit_event",
            "resolve_error_messages", "token_fingerprint", "reject_reason",
            "record_webhook_reject", "webhook_reject_aggregates",
            "audit_track_event", "record_runtime_credential_reject",
            "accept_runtime_credential_log_sample", "clean_runtime_credential_ip",
            "clean_runtime_credential_path",
            "write_tombstone", "lookup_tombstone", "burst_alarm_accept",
            "runtime_credential_reissue_todos",
            "ensure_runtime_credential_tombstone_scope_columns",
            "verify_runtime_credential_tombstone_scope_columns"]


def mirror_grape_accounts(source_columns, source_rows, target_db, *,
                          dry_run: bool = False) -> dict:
    from src.domains.insight.account_mirror_store import mirror_from_source
    return mirror_from_source(source_columns, source_rows, target_db, dry_run=dry_run)


def apply_mirrored_grape_accounts(prepared_rows, target_db, *,
                                  dry_run: bool = False, read_count=None,
                                  pre_skipped: int = 0, pre_errors=None,
                                  emit_observability: bool = True) -> dict:
    from src.domains.insight.account_mirror_store import apply_account_rows
    return apply_account_rows(
        prepared_rows, target_db, dry_run=dry_run, read_count=read_count,
        pre_skipped=pre_skipped, pre_errors=pre_errors,
        emit_observability=emit_observability,
    )


def revert_grape_accounts_mirror(target_db, *, dry_run: bool = False,
                                 emit_observability: bool = True) -> dict:
    from src.domains.insight.account_mirror_store import revert_mirrored_accounts
    return revert_mirrored_accounts(
        target_db, dry_run=dry_run, emit_observability=emit_observability
    )


def grape_accounts_mirror_status(source_ids, target_db, *,
                                 emit_observability: bool = True) -> dict:
    from src.domains.insight.account_mirror_store import mirror_status
    return mirror_status(
        source_ids, target_db, emit_observability=emit_observability
    )


def read_mirrored_account_email(account_id: str, stored_email):
    from src.domains.insight.account_mirror_store import read_mirrored_account_email as _impl
    return _impl(account_id, stored_email)


__all__ += ["mirror_grape_accounts", "apply_mirrored_grape_accounts",
            "revert_grape_accounts_mirror", "grape_accounts_mirror_status",
            "read_mirrored_account_email"]
