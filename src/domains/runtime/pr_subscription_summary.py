"""PR subscription card materialized summary (Issue #7799).

The issue-center list route used to scan every PR-subscription event row for a
repo (with the full ``payload`` column) on each cache miss and aggregate in
Python.  This module keeps one compact per-(repo scope, pr_number) summary row
containing only the data the list/detail card needs, maintained from event
writes via a small dirty queue.  Read requests flush pending dirty PRs and then
read O(page) summary rows without touching the events table or its payload
column.
"""
from __future__ import annotations

import json

from src.kernel.config import log
from src.domains.runtime.pr_event_helpers import (
    _pr_event_scene,
    _pr_json_dict,
    _pr_versions_from_event,
    normalize_event_time,
)

CARD_TABLE = "grape_t_pr_subscription_card"
RECENT_HISTORY_LIMIT = 50
DIRTY_TABLE = "grape_t_pr_subscription_dirty"
STATE_TABLE = "grape_t_pr_subscription_state"

CARD_DDL = f"""
CREATE TABLE IF NOT EXISTS {CARD_TABLE} (
    repo_key VARCHAR(255) NOT NULL,
    pr_number BIGINT NOT NULL,
    latest_seq BIGINT NOT NULL DEFAULT 0,
    latest_title TEXT DEFAULT '',
    latest_status VARCHAR(32) DEFAULT '',
    card_status VARCHAR(32) DEFAULT 'pending',
    latest_created_at VARCHAR(64) DEFAULT '',
    event_count BIGINT NOT NULL DEFAULT 0,
    payload_json MEDIUMTEXT DEFAULT '{{}}',
    PRIMARY KEY (repo_key, pr_number)
)
"""

DIRTY_DDL = f"""
CREATE TABLE IF NOT EXISTS {DIRTY_TABLE} (
    repo_key VARCHAR(255) NOT NULL,
    issue_id VARCHAR(255) NOT NULL,
    PRIMARY KEY (repo_key, issue_id)
)
"""

STATE_DDL = f"""
CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
    repo_key VARCHAR(255) NOT NULL PRIMARY KEY,
    initialized INTEGER NOT NULL DEFAULT 0,
    generation BIGINT NOT NULL DEFAULT 0
)
"""

INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_sub_card_repo_created "
    f"ON {CARD_TABLE}(repo_key, latest_created_at)",
    f"CREATE INDEX IF NOT EXISTS idx_pr_sub_card_repo_status "
    f"ON {CARD_TABLE}(repo_key, card_status)",
)

TRIGGER_NAMES = (
    "trg_pr_sub_card_events_ins",
    "trg_pr_sub_card_events_upd",
    "trg_pr_sub_card_events_del",
)

_SQLITE_TRIGGERS = (
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_ins
    AFTER INSERT ON events
    WHEN NEW.issue_id LIKE '#pr|_%' ESCAPE '|'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        VALUES (NEW.repo_key, NEW.issue_id);
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_upd
    AFTER UPDATE ON events
    WHEN NEW.issue_id LIKE '#pr|_%' ESCAPE '|' OR OLD.issue_id LIKE '#pr|_%' ESCAPE '|'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        SELECT NEW.repo_key, NEW.issue_id WHERE NEW.issue_id LIKE '#pr|_%' ESCAPE '|';
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        SELECT OLD.repo_key, OLD.issue_id WHERE OLD.issue_id LIKE '#pr|_%' ESCAPE '|';
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_del
    AFTER DELETE ON events
    WHEN OLD.issue_id LIKE '#pr|_%' ESCAPE '|'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        VALUES (OLD.repo_key, OLD.issue_id);
    END
    """,
)

# MySQL has no CREATE TRIGGER IF NOT EXISTS; each statement is recreated after
# DROP TRIGGER IF EXISTS during the migration, which runs once per startup.
_MYSQL_TRIGGERS = (
    ("trg_pr_sub_card_events_ins", f"""
    CREATE TRIGGER trg_pr_sub_card_events_ins
    AFTER INSERT ON events FOR EACH ROW
    BEGIN
        IF NEW.issue_id LIKE '#pr|_%' ESCAPE '|' THEN
            INSERT IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
            VALUES (NEW.repo_key, NEW.issue_id);
        END IF;
    END
    """),
    ("trg_pr_sub_card_events_upd", f"""
    CREATE TRIGGER trg_pr_sub_card_events_upd
    AFTER UPDATE ON events FOR EACH ROW
    BEGIN
        IF NEW.issue_id LIKE '#pr|_%' ESCAPE '|' THEN
            INSERT IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
            VALUES (NEW.repo_key, NEW.issue_id);
        END IF;
        IF OLD.issue_id LIKE '#pr|_%' ESCAPE '|' THEN
            INSERT IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
            VALUES (OLD.repo_key, OLD.issue_id);
        END IF;
    END
    """),
    ("trg_pr_sub_card_events_del", f"""
    CREATE TRIGGER trg_pr_sub_card_events_del
    AFTER DELETE ON events FOR EACH ROW
    BEGIN
        IF OLD.issue_id LIKE '#pr|_%' ESCAPE '|' THEN
            INSERT IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
            VALUES (OLD.repo_key, OLD.issue_id);
        END IF;
    END
    """),
)


def _is_sqlite_cursor(c) -> bool:
    from src.kernel.mysql_compat import get_db_backend
    try:
        backend = str(get_db_backend() or "").strip().lower()
    except Exception as exc:
        raise RuntimeError("pr_subscription_summary: cannot determine DB backend") from exc
    if backend == "mysql":
        return False
    if backend == "sqlite":
        return True
    raise RuntimeError(f"pr_subscription_summary: unknown DB backend {backend!r}")


def _is_mysql_cursor(c) -> bool:
    from src.kernel.mysql_compat import get_db_backend
    try:
        backend = str(get_db_backend() or "").strip().lower()
    except Exception as exc:
        raise RuntimeError("pr_subscription_summary: cannot determine DB backend") from exc
    if backend == "mysql":
        return True
    if backend == "sqlite":
        return False
    raise RuntimeError(f"pr_subscription_summary: unknown DB backend {backend!r}")


def _insert_ignore(c, table: str, columns: str, placeholders: str, params) -> None:
    verb = "INSERT IGNORE" if _is_mysql_cursor(c) else "INSERT OR IGNORE"
    c.execute(f"{verb} INTO {table} ({columns}) VALUES ({placeholders})", params)


def repo_scope(repo_key: str) -> str:
    """Canonical logical-repo scope shared by provider/case alias repo_keys."""
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    try:
        from src.kernel.repo_key import parse_repo_key
        _provider, owner, repo = parse_repo_key(raw)
        if owner and repo:
            return f"{owner}/{repo}".lower()
    except Exception as exc:
        log.debug(f"pr_subscription_summary: parse_repo_key failed for {raw!r}: {exc}")
    return raw.split(":", 1)[-1].lower()


def scope_alias_keys(scope: str) -> list[str]:
    scope = str(scope or "").strip().lower()
    if not scope:
        return []
    keys = [scope]
    try:
        from src.kernel.repo_key import provider_prefixes
        providers = sorted(str(p).lower() for p in provider_prefixes())
    except Exception:
        providers = ["gitcode", "github"]
    for provider in providers:
        key = f"{provider}:{scope}"
        if key not in keys:
            keys.append(key)
    return keys


def _aliases_by_scope(repo_keys) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rk in repo_keys or []:
        raw = str(rk or "").strip()
        scope = repo_scope(raw)
        if not scope:
            continue
        bucket = out.setdefault(scope, [])
        for cand in (*scope_alias_keys(scope), raw):
            if cand and cand not in bucket:
                bucket.append(cand)
    return out


def _scopes_of(repo_keys) -> list[str]:
    return list(_aliases_by_scope(repo_keys))


def _scope_predicate(scope: str, column: str = "repo_key",
                     aliases: list[str] | None = None) -> tuple[str, list]:
    keys = aliases or scope_alias_keys(scope)
    ph = ",".join("?" * len(keys))
    return f"{column} IN ({ph})", list(keys)


_MISSING_TABLE_MARKERS = (
    "no such table",
    "doesn't exist",
    "unknown table",
    "1146",
)


def _is_missing_table_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _MISSING_TABLE_MARKERS)


def _table_exists(c, table: str) -> bool:
    try:
        c.execute(f"SELECT 1 FROM {table} LIMIT 1")
        return True
    except Exception as exc:
        if _is_missing_table_error(exc):
            return False
        raise


def _install_triggers(c) -> None:
    if _is_mysql_cursor(c):
        for name, sql in _MYSQL_TRIGGERS:
            c.execute(f"DROP TRIGGER IF EXISTS {name}")
            c.execute(sql)
        return
    for sql in _SQLITE_TRIGGERS:
        c.execute(sql)


def ensure_schema(c, install_triggers: bool = True, always_ensure: bool = False) -> bool:
    """Create summary tables/indexes/triggers; idempotent.

    Returns True when the card table was absent before this call.  Exceptions
    propagate so the migration runner can retry instead of stamping a broken
    schema.
    """
    card_missing = not _table_exists(c, CARD_TABLE)
    dirty_missing = not _table_exists(c, DIRTY_TABLE)
    state_missing = not _table_exists(c, STATE_TABLE)
    if not always_ensure and not (card_missing or dirty_missing or state_missing):
        return False
    c.execute(CARD_DDL)
    c.execute(DIRTY_DDL)
    c.execute(STATE_DDL)
    for sql in INDEXES:
        c.execute(sql)
    if install_triggers:
        _install_triggers(c)
    return card_missing


def parse_pr_number_from_issue_id(issue_id) -> int:
    raw = str(issue_id or "")
    if not raw.startswith("#pr_"):
        return 0
    part = raw[4:].split("_", 1)[0]
    if not (part and part.isdigit()):
        return 0
    try:
        return int(part)
    except Exception:
        return 0


_CACHE_INVALIDATORS: list = []


def register_cache_invalidator(fn) -> None:
    """Register a callback invoked when summary data is mutated."""
    if fn not in _CACHE_INVALIDATORS:
        _CACHE_INVALIDATORS.append(fn)


def _notify_cache_invalidators() -> None:
    for fn in list(_CACHE_INVALIDATORS):
        try:
            fn()
        except Exception as exc:
            log.warning(f"pr_subscription_summary: cache invalidator failed: {exc}")


def _mark_repo_uninitialized(c, repo_key: str) -> None:
    scope = repo_scope(repo_key)
    if not scope:
        return
    try:
        c.execute(f"UPDATE {STATE_TABLE} SET initialized=0 WHERE repo_key=?", (scope,))
    except Exception as exc:
        log.warning(
            f"pr_subscription_summary: failed to mark repo uninitialized "
            f"repo={scope}: {exc}")


def mark_pr_subscription_dirty(c, repo_key: str, issue_id: str) -> None:
    """Queue one PR event id for summary rebuild.  A failed enqueue is logged
    and degrades the repo state to uninitialized so the next read backfills."""
    if not issue_id or not str(issue_id).startswith("#pr_"):
        return
    try:
        _insert_ignore(c, DIRTY_TABLE, "repo_key, issue_id", "?,?",
                       (repo_key, issue_id))
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"pr_subscription_summary: mark dirty failed "
            f"repo={repo_scope(repo_key)} issue={issue_id}: {exc}")
        _mark_repo_uninitialized(c, repo_key)
    _notify_cache_invalidators()


def mark_pr_subscription_dirty_by_seq(c, seq: int) -> None:
    """Resolve a seq's issue_id and queue it when it is a PR subscription row."""
    try:
        c.execute("SELECT repo_key, issue_id FROM events WHERE seq=?", (int(seq),))
        row = c.fetchone()
        if row and str(row[1] or "").startswith("#pr_"):
            mark_pr_subscription_dirty(c, row[0], row[1])
    except Exception as exc:  # noqa: BLE001
        log.warning(f"pr_subscription_summary: mark dirty by seq={seq} failed: {exc}")


def _compact_event(row, cascade_info: dict):
    seq, iid, event_type, agent_type, title, actor, summary, status, created_at, \
        result, scene_id, failure_info, exit_code, started_at, completed_at, payload = row
    ev = {
        "seq": seq, "issue_id": iid or "", "event_type": event_type,
        "agent_type": agent_type or "", "title": title or "",
        "actor": actor or "", "summary": summary or "",
        "status": status, "created_at": normalize_event_time(created_at),
        "result": result or "", "scene_id": scene_id or "",
        "failure_info": failure_info if isinstance(failure_info, str) else (failure_info or ""),
        "exit_code": exit_code,
        "started_at": normalize_event_time(started_at) if started_at else "",
        "completed_at": normalize_event_time(completed_at) if completed_at else "",
    }
    if isinstance(ev["failure_info"], str) and ev["failure_info"]:
        try:
            from src.domains.runtime.agents.failure_info import parse_failure_info
            ev["failure_info"] = parse_failure_info(ev["failure_info"])
        except Exception as exc:
            log.debug(f"pr_subscription_summary: parse_failure_info failed seq={seq}: {exc}")
            ev["failure_info"] = {}
    elif not isinstance(ev["failure_info"], dict):
        ev["failure_info"] = {}
    ev["_ver"] = _pr_versions_from_event(
        payload if isinstance(payload, str) else (json.dumps(payload) if payload else ""),
        ev.get("result"), ev.get("summary"))
    cm = cascade_info.get(seq) or {}
    ev["cascade"] = cm
    ev["result_kind"] = cm.get("result_kind", "agent")
    ev["is_agent_conclusion"] = cm.get("is_agent_conclusion", True)
    return ev


def _map_card_status(raw_status: str) -> str:
    if raw_status == "running":
        return "processing"
    if raw_status == "completed":
        return "completed"
    if raw_status == "failed":
        return "failed"
    return "pending"


def _event_version(ev: dict) -> str:
    ver = (ev or {}).get("_ver") or {}
    return str(ver.get("target_version") or ver.get("reviewed_version") or "").strip()


def _pr_state_from_types(types: set) -> str:
    if types & {"pull_request_merged", "merge_request_merged"}:
        return "merged"
    if types & {"pull_request_closed", "merge_request_closed"}:
        return "closed"
    if any(t.startswith(("pull_request", "merge_request")) for t in types):
        return "open"
    return ""


def rebuild_pr_summary(c, repo_key_or_scope: str, pr_number: int,
                       aliases: list[str] | None = None) -> None:
    """Recompute one PR summary across all alias keys of its logical repo scope."""
    pr_number = int(pr_number)
    if pr_number <= 0:
        return
    scope = repo_scope(repo_key_or_scope)
    if not scope:
        return
    alias_keys = aliases or _aliases_by_scope([repo_key_or_scope]).get(scope)
    from src.domains.runtime.event_store import _events_column_exists
    scope_sql, scope_params = _scope_predicate(scope, aliases=alias_keys)
    fi_select = ("failure_info" if _events_column_exists(c, "failure_info")
                 else "'' AS failure_info")
    c.execute(
        f"SELECT seq, issue_id, event_type, agent_type, title, actor, summary, status, "
        f"created_at, result, scene_id, {fi_select}, exit_code, started_at, completed_at, payload "
        f"FROM events WHERE {scope_sql} "
        f"AND (issue_id=? OR issue_id LIKE ? ESCAPE '|') "
        f"ORDER BY seq DESC",
        (*scope_params, f"#pr_{pr_number}", f"#pr|_{pr_number}|_%"))
    rows = c.fetchall()
    if not rows:
        c.execute(
            f"DELETE FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
            (scope, pr_number))
        return
    from src.domains.runtime.engine import cascade as _cascade
    cascade_map = _cascade.fetch_display_meta(
        c, [r[0] for r in rows], {r[0]: (r[9] or "") for r in rows})
    events = [_compact_event(r, cascade_map) for r in rows]
    latest = events[0]
    recent = events[:RECENT_HISTORY_LIMIT]
    failed = [e for e in events if str(e.get("status") or "") in ("failed", "timeout_failed")]
    failed.sort(key=lambda e: e.get("seq") or 0)
    types = {str(e.get("event_type") or "").lower() for e in events}
    pr_state = _pr_state_from_types(types)
    related = ""
    for e in events:
        iss = str(e.get("issue_id") or "")
        if iss and not iss.startswith("#pr_"):
            related = iss.lstrip("#")
            break
    current_version = ""
    for e in events:
        v = _event_version(e)
        if v:
            current_version = v
            break
    completed: dict = {}
    max_any = 0
    for e in events:
        if str(e.get("status") or "") == "completed":
            seq = int(e.get("seq") or 0)
            scene = _pr_event_scene(e)
            prev = int(completed.get(scene) or 0)
            if seq > prev:
                completed[scene] = seq
            if seq > max_any:
                max_any = seq
    completed[""] = max_any
    c.execute(
        f"SELECT event_seq FROM grape_t_pr_failure_disposition "
        f"WHERE {scope_sql} AND pr_number=?",
        (*scope_params, pr_number))
    disposed_seqs = {int(r[0] or 0) for r in c.fetchall()}
    raw_status = str(latest.get("status") or "")
    card_status = _map_card_status(raw_status)
    if card_status == "failed" and failed and all(
            int(e.get("seq") or 0) in disposed_seqs for e in failed):
        card_status = "disposed"
    payload = {
        "latest": latest,
        "recent": recent,
        "failures": failed,
        "completed": completed,
        "pr_state": pr_state,
        "related_issue": related,
        "current_version": current_version,
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    _vals = (latest.get("seq") or 0, latest.get("title") or "", raw_status,
             card_status, latest.get("created_at") or "", len(rows), payload_json)
    c.execute(
        f"SELECT 1 FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
        (scope, pr_number))
    _exists = c.fetchone() is not None
    if _exists:
        c.execute(
            f"UPDATE {CARD_TABLE} SET latest_seq=?, latest_title=?, latest_status=?, "
            f"card_status=?, latest_created_at=?, event_count=?, payload_json=? "
            f"WHERE repo_key=? AND pr_number=?",
            (*_vals, scope, pr_number))
    else:
        try:
            c.execute(
                f"INSERT INTO {CARD_TABLE} (repo_key, pr_number, latest_seq, latest_title, "
                f"latest_status, card_status, latest_created_at, event_count, payload_json) "
                f"VALUES (?,?,?,?,?,?,?,?,?)",
                (scope, pr_number, *_vals))
        except Exception as _ins_exc:
            c.execute(
                f"UPDATE {CARD_TABLE} SET latest_seq=?, latest_title=?, latest_status=?, "
                f"card_status=?, latest_created_at=?, event_count=?, payload_json=? "
                f"WHERE repo_key=? AND pr_number=?",
                (*_vals, scope, pr_number))
            c.execute(
                f"SELECT 1 FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
                (scope, pr_number))
            if c.fetchone() is None:
                raise _ins_exc


def backfill_repo_summaries(c, repo_key_or_scope: str,
                            aliases: list[str] | None = None) -> int:
    """Build all PR summaries for one repo scope once; returns number of PRs built."""
    scope = repo_scope(repo_key_or_scope)
    if not scope:
        return 0
    alias_keys = aliases or _aliases_by_scope([repo_key_or_scope]).get(scope)
    scope_sql, scope_params = _scope_predicate(scope, aliases=alias_keys)
    c.execute(
        f"SELECT DISTINCT issue_id FROM events WHERE {scope_sql} "
        f"AND issue_id LIKE ? ESCAPE '|'",
        (*scope_params, "#pr|_%"))
    pr_nums = set()
    for r in c.fetchall():
        n = parse_pr_number_from_issue_id(r[0])
        if n > 0:
            pr_nums.add(n)
    for n in sorted(pr_nums):
        rebuild_pr_summary(c, scope, n, aliases=alias_keys)
    c.execute(f"SELECT 1 FROM {STATE_TABLE} WHERE repo_key=?", (scope,))
    if c.fetchone() is not None:
        c.execute(
            f"UPDATE {STATE_TABLE} SET initialized=1, generation=generation+1 WHERE repo_key=?",
            (scope,))
    else:
        c.execute(
            f"INSERT INTO {STATE_TABLE} (repo_key, initialized, generation) VALUES (?,1,1)",
            (scope,))
    return len(pr_nums)


def flush_pr_subscription_summary(c, repo_keys: list[str], pr_number: int = 0) -> list[str]:
    """Flush dirty PR rows for repo_keys; also initializes a repo once if needed.
    Returns repo scopes that had any summary change (generation bumped)."""
    scopes = _scopes_of(repo_keys)
    if not scopes:
        return []
    aliases_by_scope = _aliases_by_scope(repo_keys)
    ensure_schema(c)
    changed: list[str] = []
    for scope in scopes:
        alias_keys = aliases_by_scope.get(scope)
        scope_sql, scope_params = _scope_predicate(scope, aliases=alias_keys)
        c.execute(
            f"SELECT repo_key, issue_id FROM {DIRTY_TABLE} WHERE {scope_sql}",
            scope_params)
        dirty_rows = c.fetchall() or []
        target_prs = set()
        for _raw_rk, iid in dirty_rows:
            n = parse_pr_number_from_issue_id(iid)
            if n > 0 and (not pr_number or n == int(pr_number)):
                target_prs.add(n)
        c.execute(f"SELECT initialized FROM {STATE_TABLE} WHERE repo_key=?", (scope,))
        st = c.fetchone()
        initialized = bool(st and int(st[0] or 0))
        did_change = False
        if not initialized:
            backfill_repo_summaries(c, scope, aliases=alias_keys)
            did_change = True
            # Backfill reflects current events; stale dirty rows add nothing.
            c.execute(f"DELETE FROM {DIRTY_TABLE} WHERE {scope_sql}", scope_params)
            target_prs = set()
        for n in sorted(target_prs):
            rebuild_pr_summary(c, scope, n, aliases=alias_keys)
            did_change = True
        if did_change:
            if target_prs:
                for raw_rk, iid in dirty_rows:
                    if parse_pr_number_from_issue_id(iid) in target_prs:
                        c.execute(
                            f"DELETE FROM {DIRTY_TABLE} WHERE repo_key=? AND issue_id=?",
                            (raw_rk, iid))
            c.execute(
                f"UPDATE {STATE_TABLE} SET generation=generation+1 WHERE repo_key=?",
                (scope,))
            changed.append(scope)
    return changed


_LIGHT_COLS = (
    "repo_key, pr_number, latest_seq, latest_title, latest_status, card_status, "
    "latest_created_at, event_count"
)


def _escape_like(value: str) -> str:
    return (str(value).replace("|", "||")
            .replace("%", "|%").replace("_", "|_"))


def _light_where(repo_keys: list[str], pr_number: int = 0,
                 statuses_set: set | None = None, q: str = "") -> tuple[str, list]:
    scopes = _scopes_of(repo_keys)
    if not scopes:
        return "", []
    clauses = [f"repo_key IN ({','.join('?' * len(scopes))})"]
    params: list = list(scopes)
    if pr_number:
        clauses.append("pr_number=?")
        params.append(int(pr_number))
    if q:
        like = f"%{_escape_like(str(q).lower())}%"
        clauses.append(
            "(LOWER(latest_title) LIKE ? ESCAPE '|' "
            "OR CAST(pr_number AS TEXT) LIKE ? ESCAPE '|')")
        params.extend([like, like])
    if statuses_set:
        _vals = sorted(statuses_set)
        clauses.append(f"card_status IN ({','.join('?' * len(_vals))})")
        params.extend(_vals)
    return " AND ".join(clauses), params


def fetch_light_rows(c, repo_keys: list[str], pr_number: int = 0,
                     statuses_set: set | None = None, q: str = "",
                     limit: int | None = None, offset: int = 0,
                     order_by: str = "latest_seq DESC") -> list[tuple]:
    where, params = _light_where(repo_keys, pr_number, statuses_set, q)
    if not where:
        return []
    sql = f"SELECT {_LIGHT_COLS} FROM {CARD_TABLE} WHERE {where} ORDER BY {order_by}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    c.execute(sql, params)
    return c.fetchall()


def count_light_rows(c, repo_keys: list[str], pr_number: int = 0,
                     statuses_set: set | None = None, q: str = "") -> int:
    where, params = _light_where(repo_keys, pr_number, statuses_set, q)
    if not where:
        return 0
    c.execute(f"SELECT COUNT(*) FROM {CARD_TABLE} WHERE {where}", params)
    row = c.fetchone()
    return int(row[0] or 0) if row else 0


def fetch_payload(c, repo_key: str, pr_number: int) -> dict:
    scope = repo_scope(repo_key)
    if not scope:
        return {}
    c.execute(
        f"SELECT payload_json, event_count, latest_seq, latest_title, latest_status, "
        f"card_status, latest_created_at FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
        (scope, int(pr_number)))
    row = c.fetchone()
    if not row:
        return {}
    try:
        meta = json.loads(row[0] or "{}")
    except Exception as exc:
        log.debug(f"pr_subscription_summary: payload json parse failed: {exc}")
        meta = {}
    meta["_event_count"] = int(row[1] or 0)
    meta["_latest_seq"] = int(row[2] or 0)
    meta["_card_status"] = row[5] or ""
    return meta


def migration_ensure(conn=None) -> None:
    """Registered migration entrypoint (idempotent schema/triggers + backfill).

    Failures propagate: the runner leaves the version unstamped and retries on
    the next startup.
    """
    _lock = None
    if conn is None:
        from src.kernel.owner_db import db_pair
        conn, _lock = db_pair("runtime")

    def _run():
        c = conn.cursor()
        ensure_schema(c, always_ensure=True)
        c.execute(
            "SELECT DISTINCT repo_key, issue_id FROM events "
            "WHERE issue_id LIKE ? ESCAPE '|'",
            ("#pr|_%",))
        scopes: dict[str, list[str]] = {}
        for raw_rk, iid in c.fetchall() or []:
            if parse_pr_number_from_issue_id(iid) > 0:
                scope = repo_scope(raw_rk)
                if scope:
                    bucket = scopes.setdefault(scope, [])
                    raw = str(raw_rk or "").strip()
                    for cand in (*_aliases_by_scope([scope]).get(scope, []), raw):
                        if cand and cand not in bucket:
                            bucket.append(cand)
        for scope in sorted(scopes):
            backfill_repo_summaries(c, scope, aliases=scopes[scope])
        conn.commit()
        log.info(
            f"202612230003: ensured PR subscription summary tables/triggers "
            f"for {len(scopes)} repo scopes")

    if _lock is not None:
        with _lock:
            _run()
    else:
        _run()


def migration_verify(conn=None) -> None:
    _lock = None
    if conn is None:
        from src.kernel.owner_db import db_pair
        conn, _lock = db_pair("runtime")

    def _run():
        c = conn.cursor()
        from src.kernel.ddl_safety import table_columns
        for tbl, needed in (
            (CARD_TABLE, {"repo_key", "pr_number", "latest_seq", "latest_title", "latest_status",
                          "card_status", "latest_created_at", "event_count", "payload_json"}),
            (DIRTY_TABLE, {"repo_key", "issue_id"}),
            (STATE_TABLE, {"repo_key", "initialized", "generation"}),
        ):
            cols = {str(col).lower() for col in (table_columns(c, tbl) or [])}
            missing = needed - cols
            if missing:
                raise RuntimeError(
                    f"202612230003 post_check: {tbl} missing columns {sorted(missing)}")
        if _is_mysql_cursor(c):
            c.execute(
                "SELECT TRIGGER_NAME FROM information_schema.triggers "
                "WHERE TRIGGER_SCHEMA=DATABASE() AND TRIGGER_NAME IN (?,?,?)",
                TRIGGER_NAMES)
        else:
            c.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND name IN (?,?,?)", TRIGGER_NAMES)
        found = {str(r[0]) for r in (c.fetchall() or [])}
        missing_triggers = sorted(set(TRIGGER_NAMES) - found)
        if missing_triggers:
            raise RuntimeError(
                f"202612230003 post_check: missing triggers {missing_triggers}")
        log.info("202612230003 post_check passed: PR subscription summary tables/triggers present")

    if _lock is not None:
        with _lock:
            _run()
    else:
        _run()


MIGRATION = {
    "version": "202612230003",
    "name": "issue7799-pr-subscription-summary",
    "kind": "safe",
    "domains": ("runtime",),
    "fn": migration_ensure,
    "post_check": migration_verify,
}


def fetch_full_rows(c, repo_keys: list[str], pr_number: int = 0) -> list[tuple]:
    """All card rows (with payload) for repo scopes, newest PR first."""
    scopes = _scopes_of(repo_keys)
    if not scopes:
        return []
    clauses = [f"repo_key IN ({','.join('?' * len(scopes))})"]
    params: list = list(scopes)
    if pr_number:
        clauses.append("pr_number=?")
        params.append(int(pr_number))
    c.execute(
        f"SELECT {_LIGHT_COLS}, payload_json FROM {CARD_TABLE} WHERE "
        + " AND ".join(clauses) + " ORDER BY latest_seq DESC", params)
    return c.fetchall()


def fetch_rows_by_pr_numbers(c, repo_keys: list[str], pr_numbers: list[int]) -> list[tuple]:
    scopes = _scopes_of(repo_keys)
    if not scopes or not pr_numbers:
        return []
    _prs = sorted({int(n) for n in pr_numbers})
    ph_r = ",".join("?" * len(scopes))
    ph_p = ",".join("?" * len(_prs))
    c.execute(
        f"SELECT {_LIGHT_COLS}, payload_json FROM {CARD_TABLE} WHERE "
        f"repo_key IN ({ph_r}) AND pr_number IN ({ph_p}) ORDER BY latest_seq DESC",
        (*scopes, *_prs))
    return c.fetchall()


def cache_state(c, repo_keys: list[str]) -> dict:
    """Return ``(dirty, generation, initialized)`` for the repo scopes in one query.

    A missing summary table reports ``initialized=False`` so the caller takes the
    write path that creates/migrates the schema; other failures propagate as
    warnings and fail-safe values.
    """
    scopes = _scopes_of(repo_keys)
    if not scopes:
        return {"dirty": False, "generation": 0, "initialized": True}
    aliases_by_scope = _aliases_by_scope(repo_keys)
    ph_state = ",".join("?" * len(scopes))
    clauses: list[str] = []
    dirty_params: list = []
    for scope in scopes:
        clause, scope_params = _scope_predicate(
            scope, aliases=aliases_by_scope.get(scope))
        clauses.append(clause)
        dirty_params.extend(scope_params)
    sql = (
        f"SELECT "
        f"(SELECT COALESCE(MAX(generation),0) FROM {STATE_TABLE} "
        f"WHERE repo_key IN ({ph_state})), "
        f"(SELECT COUNT(*) FROM {STATE_TABLE} "
        f"WHERE repo_key IN ({ph_state}) AND initialized=1), "
        f"(SELECT 1 FROM {DIRTY_TABLE} WHERE ("
        + " OR ".join(clauses) + ") LIMIT 1)"
    )
    try:
        c.execute(sql, (*scopes, *scopes, *dirty_params))
        row = c.fetchone()
    except Exception as exc:
        if _is_missing_table_error(exc):
            return {"dirty": False, "generation": 0, "initialized": False}
        log.warning(f"pr_subscription_summary: cache_state query failed: {exc}")
        return {"dirty": False, "generation": 0, "initialized": False}
    if not row:
        return {"dirty": False, "generation": 0, "initialized": False}
    return {
        "dirty": row[2] is not None,
        "generation": int(row[0] or 0),
        "initialized": int(row[1] or 0) >= len(scopes),
    }


def repo_generation(c, repo_keys: list[str]) -> int:
    return int(cache_state(c, repo_keys).get("generation") or 0)


def has_dirty(c, repo_keys: list[str]) -> bool:
    return bool(cache_state(c, repo_keys).get("dirty"))