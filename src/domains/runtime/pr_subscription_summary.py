"""PR subscription card materialized summary (Issue #7799).

The issue-center list route used to scan every PR-subscription event row for a
repo (with the full ``payload`` column) on each cache miss and aggregate in
Python.  This module keeps one compact per-(repo_key, pr_number) summary row
containing only the data the list/detail card needs, maintained from event
writes via a small dirty queue.  Read requests flush pending dirty PRs and then
read O(page) summary rows without touching the events table or its payload
column.
"""
from __future__ import annotations

import json

from src.kernel.config import log

CARD_TABLE = "grape_t_pr_subscription_card"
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

_SQLITE_TRIGGERS = (
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_ins
    AFTER INSERT ON events
    WHEN NEW.issue_id LIKE '#pr_%'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        VALUES (NEW.repo_key, NEW.issue_id);
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_upd
    AFTER UPDATE ON events
    WHEN NEW.issue_id LIKE '#pr_%' OR OLD.issue_id LIKE '#pr_%'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        SELECT NEW.repo_key, NEW.issue_id WHERE NEW.issue_id LIKE '#pr_%';
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        SELECT OLD.repo_key, OLD.issue_id WHERE OLD.issue_id LIKE '#pr_%';
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS trg_pr_sub_card_events_del
    AFTER DELETE ON events
    WHEN OLD.issue_id LIKE '#pr_%'
    BEGIN
        INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id)
        VALUES (OLD.repo_key, OLD.issue_id);
    END
    """,
)


def _is_sqlite_cursor(c) -> bool:
    try:
        from src.kernel.db_health import is_sqlite_conn
        conn = getattr(c, "connection", None)
        return bool(conn is not None and is_sqlite_conn(conn))
    except Exception:
        return False


def _table_exists(c, table: str) -> bool:
    try:
        c.execute(f"SELECT 1 FROM {table} LIMIT 1")
        return True
    except Exception:
        return False


def ensure_schema(c, install_triggers: bool = True) -> bool:
    """Create summary tables/indexes; idempotent.  SQLite also installs
    change-capture triggers so raw SQL test/system writers stay consistent.
    Returns True when the card table was absent before this call."""
    created = not _table_exists(c, CARD_TABLE)
    c.execute(CARD_DDL)
    c.execute(DIRTY_DDL)
    c.execute(STATE_DDL)
    for sql in INDEXES:
        try:
            c.execute(sql)
        except Exception as exc:  # noqa: BLE001 - index name collisions are non-fatal
            log.warning(f"pr_subscription_summary: index create skipped: {exc}")
    if install_triggers and _is_sqlite_cursor(c):
        for sql in _SQLITE_TRIGGERS:
            try:
                c.execute(sql)
            except Exception as exc:  # noqa: BLE001
                log.warning(f"pr_subscription_summary: trigger create skipped: {exc}")
    return created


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


def _repo_key(conn_or_cursor):
    return None


def mark_pr_subscription_dirty(c, repo_key: str, issue_id: str) -> None:
    """Queue one PR event id for summary rebuild.  Best effort: a missing table
    (e.g. an old test DB before schema init) must never break the write path."""
    if not issue_id or not str(issue_id).startswith("#pr_"):
        return
    try:
        c.execute(
            f"INSERT INTO {DIRTY_TABLE} (repo_key, issue_id) VALUES (?,?) "
            "ON CONFLICT(repo_key, issue_id) DO NOTHING",
            (repo_key, issue_id))
    except Exception:
        try:
            c.execute(
                f"INSERT OR IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id) VALUES (?,?)",
                (repo_key, issue_id))
        except Exception:
            try:
                c.execute(
                    f"INSERT IGNORE INTO {DIRTY_TABLE} (repo_key, issue_id) VALUES (?,?)",
                    (repo_key, issue_id))
            except Exception as exc:  # noqa: BLE001
                log.debug(f"pr_subscription_summary: mark dirty skipped: {exc}")
    try:
        from src.domains.runtime.routes import issues as _issues_mod
        _issues_mod._pr_sub_cache_clear()
    except Exception:
        pass


def mark_pr_subscription_dirty_by_seq(c, seq: int) -> None:
    """Resolve a seq's issue_id and queue it when it is a PR subscription row."""
    try:
        c.execute("SELECT repo_key, issue_id FROM events WHERE seq=?", (int(seq),))
        row = c.fetchone()
        if row and str(row[1] or "").startswith("#pr_"):
            mark_pr_subscription_dirty(c, row[0], row[1])
    except Exception:
        pass


def _compact_event(row, cascade_info: dict, issue_helpers):
    seq, iid, event_type, agent_type, title, actor, summary, status, created_at, \
        result, scene_id, failure_info, exit_code, started_at, completed_at, payload = row
    _pr_json_dict = issue_helpers["_pr_json_dict"]
    _pr_versions_from_event = issue_helpers["_pr_versions_from_event"]
    _normalize_event_time = issue_helpers["normalize_event_time"]
    ev = {
        "seq": seq, "issue_id": iid or "", "event_type": event_type,
        "agent_type": agent_type or "", "title": title or "",
        "actor": actor or "", "summary": summary or "",
        "status": status, "created_at": _normalize_event_time(created_at),
        "result": result or "", "scene_id": scene_id or "",
        "failure_info": failure_info if isinstance(failure_info, str) else (failure_info or ""),
        "exit_code": exit_code,
        "started_at": _normalize_event_time(started_at) if started_at else "",
        "completed_at": _normalize_event_time(completed_at) if completed_at else "",
    }
    if isinstance(ev["failure_info"], str) and ev["failure_info"]:
        try:
            from src.domains.runtime.agents.failure_info import parse_failure_info
            ev["failure_info"] = parse_failure_info(ev["failure_info"])
        except Exception:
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


def rebuild_pr_summary(c, repo_key: str, pr_number: int) -> None:
    """Recompute one PR summary from its own events only (O(PR rounds))."""
    pr_number = int(pr_number)
    if pr_number <= 0:
        return
    from src.domains.runtime.event_store import _events_column_exists
    from src.domains.runtime.routes import issues as _im
    helpers = {
        "_pr_json_dict": _im._pr_json_dict,
        "_pr_versions_from_event": _im._pr_versions_from_event,
        "normalize_event_time": _im.normalize_event_time,
    }
    fi_select = ("failure_info" if _events_column_exists(c, "failure_info")
                 else "'' AS failure_info")
    c.execute(
        f"SELECT seq, issue_id, event_type, agent_type, title, actor, summary, status, "
        f"created_at, result, scene_id, {fi_select}, exit_code, started_at, completed_at, payload "
        f"FROM events WHERE repo_key=? AND (issue_id=? OR issue_id LIKE ? ESCAPE '|') "
        f"ORDER BY seq DESC",
        (repo_key, f"#pr_{pr_number}", f"#pr|_{pr_number}|_%"))
    rows = c.fetchall()
    if not rows:
        try:
            c.execute(
                f"DELETE FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
                (repo_key, pr_number))
        except Exception:
            pass
        return
    from src.domains.runtime.engine import cascade as _cascade
    try:
        cascade_map = _cascade.fetch_display_meta(
            c, [r[0] for r in rows], {r[0]: (r[9] or "") for r in rows})
    except Exception:
        cascade_map = {}
    events = [_compact_event(r, cascade_map, helpers) for r in rows]
    latest = events[0]
    recent = events[:50]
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
            scene = _im._pr_event_scene(e)
            prev = int(completed.get(scene) or 0)
            if seq > prev:
                completed[scene] = seq
            if seq > max_any:
                max_any = seq
    completed[""] = max_any
    # Disposition affects only the derived disposed card status.
    disposed_seqs = set()
    try:
        c.execute(
            "SELECT event_seq FROM grape_t_pr_failure_disposition "
            "WHERE repo_key=? AND pr_number=?",
            (repo_key, pr_number))
        disposed_seqs = {int(r[0] or 0) for r in c.fetchall()}
    except Exception:
        disposed_seqs = set()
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
    try:
        c.execute(
            f"UPDATE {CARD_TABLE} SET latest_seq=?, latest_title=?, latest_status=?, "
            f"card_status=?, latest_created_at=?, event_count=?, payload_json=? "
            f"WHERE repo_key=? AND pr_number=?",
            (latest.get("seq") or 0, latest.get("title") or "", raw_status,
             card_status, latest.get("created_at") or "", len(rows), payload_json,
             repo_key, pr_number))
        if not c.rowcount:
            c.execute(
                f"INSERT INTO {CARD_TABLE} (repo_key, pr_number, latest_seq, latest_title, "
                f"latest_status, card_status, latest_created_at, event_count, payload_json) "
                f"VALUES (?,?,?,?,?,?,?,?,?)",
                (repo_key, pr_number, latest.get("seq") or 0, latest.get("title") or "",
                 raw_status, card_status, latest.get("created_at") or "", len(rows),
                 payload_json))
    except Exception:
        c.execute(
            f"DELETE FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
            (repo_key, pr_number))
        c.execute(
            f"INSERT INTO {CARD_TABLE} (repo_key, pr_number, latest_seq, latest_title, "
            f"latest_status, card_status, latest_created_at, event_count, payload_json) "
            f"VALUES (?,?,?,?,?,?,?,?,?)",
            (repo_key, pr_number, latest.get("seq") or 0, latest.get("title") or "",
             raw_status, card_status, latest.get("created_at") or "", len(rows),
             payload_json))


def backfill_repo_summaries(c, repo_key: str) -> int:
    """Build all PR summaries for one repo once; returns number of PRs built."""
    c.execute("SELECT DISTINCT issue_id FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (repo_key,))
    pr_nums = set()
    for r in c.fetchall():
        n = parse_pr_number_from_issue_id(r[0])
        if n > 0:
            pr_nums.add(n)
    for n in sorted(pr_nums):
        rebuild_pr_summary(c, repo_key, n)
    try:
        c.execute(
            f"UPDATE {STATE_TABLE} SET initialized=1, generation=generation+1 WHERE repo_key=?",
            (repo_key,))
        if not c.rowcount:
            c.execute(
                f"INSERT INTO {STATE_TABLE} (repo_key, initialized, generation) VALUES (?,?,?)",
                (repo_key, 1, 1))
    except Exception:
        pass
    return len(pr_nums)


def flush_pr_subscription_summary(c, repo_keys: list[str], pr_number: int = 0) -> list[str]:
    """Flush dirty PR rows for repo_keys; also initializes a repo once if needed.
    Returns repo_keys that had any summary change (generation bumped)."""
    if not repo_keys:
        return []
    schema_created = ensure_schema(c)
    changed: list[str] = []
    placeholders = ",".join("?" * len(repo_keys))
    for rk in repo_keys:
        target_prs = set()
        try:
            c.execute(f"SELECT issue_id FROM {DIRTY_TABLE} WHERE repo_key=?", (rk,))
            for r in c.fetchall():
                n = parse_pr_number_from_issue_id(r[0])
                if n > 0 and (not pr_number or n == int(pr_number)):
                    target_prs.add(n)
        except Exception:
            target_prs = set()
        try:
            c.execute(f"SELECT initialized FROM {STATE_TABLE} WHERE repo_key=?", (rk,))
            st = c.fetchone()
            initialized = bool(st and int(st[0] or 0))
        except Exception:
            initialized = False
        did_change = False
        if not initialized:
            if schema_created:
                backfill_repo_summaries(c, rk)
                did_change = True
                # Remove all dirty rows for this repo; backfill reflects current data.
                try:
                    c.execute(f"DELETE FROM {DIRTY_TABLE} WHERE repo_key=?", (rk,))
                    target_prs = set()
                except Exception:
                    pass
            else:
                # Migration created the schema/triggers before these writes; the
                # dirty queue already covers every post-migration PR event.
                try:
                    c.execute(
                        f"INSERT INTO {STATE_TABLE} (repo_key, initialized, generation) "
                        f"VALUES (?,1,0)", (rk,))
                except Exception:
                    try:
                        c.execute(
                            f"INSERT OR IGNORE INTO {STATE_TABLE} (repo_key, initialized, generation) "
                            f"VALUES (?,1,0)", (rk,))
                    except Exception:
                        try:
                            c.execute(
                                f"INSERT IGNORE INTO {STATE_TABLE} (repo_key, initialized, generation) "
                                f"VALUES (?,1,0)", (rk,))
                        except Exception:
                            pass
        for n in sorted(target_prs):
            rebuild_pr_summary(c, rk, n)
            did_change = True
        if target_prs or did_change:
            try:
                if target_prs:
                    rows = c.execute(f"SELECT issue_id FROM {DIRTY_TABLE} WHERE repo_key=?", (rk,)).fetchall()
                    for rr in rows:
                        if parse_pr_number_from_issue_id(rr[0]) in target_prs:
                            c.execute(
                                f"DELETE FROM {DIRTY_TABLE} WHERE repo_key=? AND issue_id=?",
                                (rk, rr[0]))
                if did_change:
                    c.execute(
                        f"UPDATE {STATE_TABLE} SET generation=generation+1 WHERE repo_key=?",
                        (rk,))
                    changed.append(rk)
            except Exception as exc:  # noqa: BLE001
                log.debug(f"pr_subscription_summary: flush bookkeeping failed: {exc}")
    return changed


_LIGHT_COLS = (
    "repo_key, pr_number, latest_seq, latest_title, latest_status, card_status, "
    "latest_created_at, event_count"
)


def fetch_light_rows(c, repo_keys: list[str], pr_number: int = 0,
                     statuses_set: set | None = None, q: str = "",
                     limit: int | None = None, offset: int = 0,
                     order_by: str = "latest_seq DESC") -> list[tuple]:
    if not repo_keys:
        return []
    placeholders = ",".join("?" * len(repo_keys))
    clauses = [f"repo_key IN ({placeholders})"]
    params: list = list(repo_keys)
    if pr_number:
        clauses.append("pr_number=?")
        params.append(int(pr_number))
    if q:
        clauses.append("(LOWER(latest_title) LIKE ? OR CAST(pr_number AS TEXT) LIKE ?)")
        like = f"%{str(q).lower()}%"
        params.extend([like, like])
    if statuses_set:
        clauses.append(f"card_status IN ({','.join('?' * len(statuses_set))})")
        params.extend(sorted(statuses_set))
    sql = f"SELECT {_LIGHT_COLS} FROM {CARD_TABLE} WHERE " + " AND ".join(clauses)
    sql += f" ORDER BY {order_by}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    c.execute(sql, params)
    return c.fetchall()


def count_light_rows(c, repo_keys: list[str], pr_number: int = 0,
                     statuses_set: set | None = None, q: str = "") -> int:
    if not repo_keys:
        return 0
    placeholders = ",".join("?" * len(repo_keys))
    clauses = [f"repo_key IN ({placeholders})"]
    params: list = list(repo_keys)
    if pr_number:
        clauses.append("pr_number=?")
        params.append(int(pr_number))
    if q:
        clauses.append("(LOWER(latest_title) LIKE ? OR CAST(pr_number AS TEXT) LIKE ?)")
        like = f"%{str(q).lower()}%"
        params.extend([like, like])
    if statuses_set:
        clauses.append(f"card_status IN ({','.join('?' * len(statuses_set))})")
        params.extend(sorted(statuses_set))
    c.execute(f"SELECT COUNT(*) FROM {CARD_TABLE} WHERE " + " AND ".join(clauses), params)
    row = c.fetchone()
    return int(row[0] or 0) if row else 0


def fetch_payload(c, repo_key: str, pr_number: int) -> dict:
    c.execute(
        f"SELECT payload_json, event_count, latest_seq, latest_title, latest_status, "
        f"card_status, latest_created_at FROM {CARD_TABLE} WHERE repo_key=? AND pr_number=?",
        (repo_key, int(pr_number)))
    row = c.fetchone()
    if not row:
        return {}
    try:
        meta = json.loads(row[0] or "{}")
    except Exception:
        meta = {}
    meta["_event_count"] = int(row[1] or 0)
    meta["_latest_seq"] = int(row[2] or 0)
    meta["_card_status"] = row[5] or ""
    return meta


def migration_ensure(conn=None) -> None:
    """Registered migration entrypoint (idempotent table/index create + backfill)."""
    if conn is None:
        from src.kernel.session_manager import db as conn
    c = conn.cursor()
    ensure_schema(c)
    try:
        c.execute("SELECT DISTINCT repo_key FROM events WHERE issue_id LIKE '#pr_%'")
        repos = [r[0] for r in c.fetchall()]
    except Exception:
        repos = []
    for rk in repos:
        try:
            c.execute(
                f"INSERT INTO {STATE_TABLE} (repo_key, initialized, generation) "
                f"VALUES (?,0,0) ON CONFLICT(repo_key) DO NOTHING", (rk,))
        except Exception:
            try:
                c.execute(
                    f"INSERT OR IGNORE INTO {STATE_TABLE} (repo_key, initialized, generation) "
                    f"VALUES (?,0,0)", (rk,))
            except Exception:
                try:
                    c.execute(
                        f"INSERT IGNORE INTO {STATE_TABLE} (repo_key, initialized, generation) "
                        f"VALUES (?,0,0)", (rk,))
                except Exception:
                    pass
        # Existing databases must not rebuild on first read either: backfill now.
        try:
            backfill_repo_summaries(c, rk)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"202612230002 pr summary backfill failed repo={rk}: {exc}")
    conn.commit()
    log.info(f"202612230002: ensured PR subscription summary tables for {len(repos)} repos")


def migration_verify(conn=None) -> None:
    if conn is None:
        from src.kernel.session_manager import db as conn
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
                f"202612230002 post_check: {tbl} missing columns {sorted(missing)}")
    log.info("202612230002 post_check passed: PR subscription summary tables present")


MIGRATION = {
    "version": "202612230002",
    "name": "issue7799-pr-subscription-summary",
    "kind": "safe",
    "domains": ("runtime",),
    "fn": migration_ensure,
    "post_check": migration_verify,
}


def fetch_full_rows(c, repo_keys: list[str], pr_number: int = 0) -> list[tuple]:
    """All card rows (with payload) for repo_keys, newest PR first."""
    if not repo_keys:
        return []
    placeholders = ",".join("?" * len(repo_keys))
    clauses = [f"repo_key IN ({placeholders})"]
    params: list = list(repo_keys)
    if pr_number:
        clauses.append("pr_number=?")
        params.append(int(pr_number))
    c.execute(
        f"SELECT {_LIGHT_COLS}, payload_json FROM {CARD_TABLE} WHERE "
        + " AND ".join(clauses) + " ORDER BY latest_seq DESC", params)
    return c.fetchall()


def fetch_rows_by_pr_numbers(c, repo_keys: list[str], pr_numbers: list[int]) -> list[tuple]:
    if not repo_keys or not pr_numbers:
        return []
    ph_r = ",".join("?" * len(repo_keys))
    ph_p = ",".join("?" * len(pr_numbers))
    c.execute(
        f"SELECT {_LIGHT_COLS}, payload_json FROM {CARD_TABLE} WHERE "
        f"repo_key IN ({ph_r}) AND pr_number IN ({ph_p}) ORDER BY latest_seq DESC",
        (*repo_keys, *[int(n) for n in pr_numbers]))
    return c.fetchall()


def repo_generation(c, repo_keys: list[str]) -> int:
    if not repo_keys:
        return 0
    try:
        ph = ",".join("?" * len(repo_keys))
        c.execute(f"SELECT COALESCE(MAX(generation),0) FROM {STATE_TABLE} WHERE repo_key IN ({ph})",
                  repo_keys)
        row = c.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def has_dirty(c, repo_keys: list[str]) -> bool:
    if not repo_keys:
        return False
    try:
        ph = ",".join("?" * len(repo_keys))
        c.execute(f"SELECT 1 FROM {DIRTY_TABLE} WHERE repo_key IN ({ph}) LIMIT 1", repo_keys)
        return c.fetchone() is not None
    except Exception:
        return False
