"""Issue #7793: keyword-search indexes (FTS on SQLite, FULLTEXT on MySQL).

SQLite uses FTS5 trigram tables kept in sync by triggers (external content),
serving literal substring matches from the index. MySQL uses FULLTEXT indexes
with the ``ngram`` parser; the migration requires that parser instead of
silently falling back to the default word tokenizer. Both dialects also get
``events(repo_key, agent_type, seq)`` to bound per-repo event searches.

New rows are indexed by triggers (SQLite); existing rows are rebuilt once by
the migration. Idempotent: existence checks skip already-created objects, and
post_check raises when anything is missing (no stamp, retried next startup).
"""
from __future__ import annotations

from src.domains.runtime.search_policy import mysql_backend
from src.domains.runtime.search_sql import (
    EVENTS_TEXT_COLUMNS,
    GLOBAL_EVENT_COLUMNS,
    ISSUE_HIT_COLUMNS,
)
from src.kernel.config import log

VERSION = "202612230009"
NAME = "issue7793-search-fts-indexes"

ISSUE_TABLE = "issue"
EVENTS_TABLE = "events"

ISSUE_FTS = "grape_t_issue_search_fts"
EVENTS_FTS = "grape_t_events_search_fts"

ISSUE_TRIGGERS = (
    "trg_grape_t_issue_search_fts_ai",
    "trg_grape_t_issue_search_fts_ad",
    "trg_grape_t_issue_search_fts_au",
)
EVENTS_TRIGGERS = (
    "trg_grape_t_events_search_fts_ai",
    "trg_grape_t_events_search_fts_ad",
    "trg_grape_t_events_search_fts_au",
)

EVENTS_REPO_INDEX_SQLITE = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_agent_seq "
    "ON events(repo_key, agent_type, seq)")
EVENTS_REPO_INDEX_MYSQL = (
    "CREATE INDEX idx_events_repo_agent_seq "
    "ON events(repo_key(191), agent_type(191), seq)")

ISSUE_FTS_DDL = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {ISSUE_FTS} USING fts5("
    "title, issue_number, content='issue', content_rowid='id', "
    "tokenize='trigram')"
)
EVENTS_FTS_DDL = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {EVENTS_FTS} USING fts5("
    "seq, title, summary, event_type, repo_key, issue_id, actor, "
    "content='events', content_rowid='seq', tokenize='trigram')"
)

ISSUE_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS trg_{ISSUE_FTS}_ai AFTER INSERT ON issue "
    "BEGIN "
    f"INSERT INTO {ISSUE_FTS}(rowid, title, issue_number) "
    "VALUES (new.id, new.title, CAST(new.issue_number AS TEXT)); "
    "END",
    f"CREATE TRIGGER IF NOT EXISTS trg_{ISSUE_FTS}_ad AFTER DELETE ON issue "
    "BEGIN "
    f"INSERT INTO {ISSUE_FTS}({ISSUE_FTS}, rowid, title, issue_number) "
    "VALUES ('delete', old.id, old.title, CAST(old.issue_number AS TEXT)); "
    "END",
    f"CREATE TRIGGER IF NOT EXISTS trg_{ISSUE_FTS}_au "
    "AFTER UPDATE OF title, issue_number ON issue "
    "BEGIN "
    f"INSERT INTO {ISSUE_FTS}({ISSUE_FTS}, rowid, title, issue_number) "
    "VALUES ('delete', old.id, old.title, CAST(old.issue_number AS TEXT)); "
    f"INSERT INTO {ISSUE_FTS}(rowid, title, issue_number) "
    "VALUES (new.id, new.title, CAST(new.issue_number AS TEXT)); "
    "END",
)

EVENTS_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS trg_{EVENTS_FTS}_ai AFTER INSERT ON events "
    "BEGIN "
    f"INSERT INTO {EVENTS_FTS}(rowid, seq, title, summary, event_type, "
    "repo_key, issue_id, actor) VALUES (new.seq, new.seq, new.title, "
    "new.summary, new.event_type, new.repo_key, new.issue_id, new.actor); "
    "END",
    f"CREATE TRIGGER IF NOT EXISTS trg_{EVENTS_FTS}_ad AFTER DELETE ON events "
    "BEGIN "
    f"INSERT INTO {EVENTS_FTS}({EVENTS_FTS}, rowid, seq, title, summary, "
    "event_type, repo_key, issue_id, actor) VALUES ('delete', old.seq, old.seq, "
    "old.title, old.summary, old.event_type, old.repo_key, old.issue_id, "
    "old.actor); "
    "END",
    f"CREATE TRIGGER IF NOT EXISTS trg_{EVENTS_FTS}_au "
    "AFTER UPDATE OF title, summary, event_type, repo_key, issue_id, actor "
    "ON events "
    "BEGIN "
    f"INSERT INTO {EVENTS_FTS}({EVENTS_FTS}, rowid, seq, title, summary, "
    "event_type, repo_key, issue_id, actor) VALUES ('delete', old.seq, old.seq, "
    "old.title, old.summary, old.event_type, old.repo_key, old.issue_id, "
    "old.actor); "
    f"INSERT INTO {EVENTS_FTS}(rowid, seq, title, summary, event_type, "
    "repo_key, issue_id, actor) VALUES (new.seq, new.seq, new.title, "
    "new.summary, new.event_type, new.repo_key, new.issue_id, new.actor); "
    "END",
)

# (table, index, columns, parser)
# MySQL FULLTEXT indexes only CHAR/VARCHAR/TEXT columns; events.seq stays matched
# via LIKE so the original seq hit field is preserved without a non-indexable column.
MYSQL_FULLTEXT_INDEXES = (
    ("issue", "ft_issue_search", ISSUE_HIT_COLUMNS, "ngram"),
    ("events", "ft_events_search", EVENTS_TEXT_COLUMNS, "ngram"),
    ("events", "ft_events_global", GLOBAL_EVENT_COLUMNS, "ngram"),
)
MYSQL_BTREE_INDEXES = (
    ("events", "idx_events_repo_agent_seq", "repo_key(191), agent_type(191), seq"),
)


def _db_setup():
    from src.api import db_setup

    return db_setup


def _is_mysql() -> bool:
    return mysql_backend()


def _sqlite_object_present(c, name: str) -> bool:
    row = c.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? AND type IN ('table','trigger')",
        (name,)).fetchone()
    return bool(row)


def _mysql_index_present(c, table: str, index_name: str) -> bool:
    row = c.execute(
        "SELECT 1 FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
        (table, index_name)).fetchone()
    return bool(row)


def _create_mysql_index(c, sql: str, index_name: str, *,
                        parser: str | None = None) -> None:
    try:
        c.execute(sql)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "already exists" in msg.lower() or "1061" in msg:
            return
        if parser is None:
            raise
        raise RuntimeError(
            f"{VERSION}: {index_name} requires MySQL FULLTEXT parser {parser!r}: {exc}") from exc


def _create_mysql_fulltext(c, table: str, index_name: str, columns, parser: str) -> None:
    cols = ", ".join(columns)
    sql = f"CREATE FULLTEXT INDEX {index_name} ON {table} ({cols}) WITH PARSER {parser}"
    _create_mysql_index(c, sql, index_name, parser=parser)


def ensure_search_fts_indexes(conn=None) -> dict:
    """Create search FTS/FULLTEXT indexes and sync existing rows (owner domain only)."""
    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    if not ds._table_present(c, ISSUE_TABLE) or not ds._table_present(c, EVENTS_TABLE) \
            or not ds._is_base_table(c, ISSUE_TABLE) or not ds._is_base_table(c, EVENTS_TABLE):
        raise ds._NonOwnerObject(
            f"{ISSUE_TABLE}/{EVENTS_TABLE} not in this library or are views; "
            "search indexes belong to the runtime owner database")

    backend = "mysql" if _is_mysql() else "sqlite"
    if backend == "sqlite":
        created_issue = not _sqlite_object_present(c, ISSUE_FTS)
        created_events = not _sqlite_object_present(c, EVENTS_FTS)
        try:
            if created_issue:
                c.execute(ISSUE_FTS_DDL)
            if created_events:
                c.execute(EVENTS_FTS_DDL)
            for stmt in ISSUE_TRIGGER_DDL:
                c.execute(stmt)
            for stmt in EVENTS_TRIGGER_DDL:
                c.execute(stmt)
            c.execute(EVENTS_REPO_INDEX_SQLITE)
            if created_issue:
                c.execute(f"INSERT INTO {ISSUE_FTS}({ISSUE_FTS}) VALUES('rebuild')")
            if created_events:
                c.execute(f"INSERT INTO {EVENTS_FTS}({EVENTS_FTS}) VALUES('rebuild')")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    else:
        for table, index_name, columns, parser in MYSQL_FULLTEXT_INDEXES:
            if not _mysql_index_present(c, table, index_name):
                _create_mysql_fulltext(c, table, index_name, columns, parser)
        if not _mysql_index_present(c, EVENTS_TABLE, "idx_events_repo_agent_seq"):
            _create_mysql_index(
                c, EVENTS_REPO_INDEX_MYSQL, "idx_events_repo_agent_seq")
        conn.commit()
    log.info(f"{VERSION} search indexes ready (backend={backend})")
    return {"backend": backend}


def verify_search_fts_indexes(conn=None) -> None:
    """Post-check: every FTS/FULLTEXT index and sync trigger must exist."""
    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    if not ds._table_present(c, ISSUE_TABLE) or not ds._table_present(c, EVENTS_TABLE) \
            or not ds._is_base_table(c, ISSUE_TABLE) or not ds._is_base_table(c, EVENTS_TABLE):
        raise ds._NonOwnerObject(
            f"{ISSUE_TABLE}/{EVENTS_TABLE} not in this library or are views; "
            "search indexes belong to the runtime owner database")
    if not _is_mysql():
        missing = []
        for name in (ISSUE_FTS, EVENTS_FTS, *ISSUE_TRIGGERS, *EVENTS_TRIGGERS):
            if not _sqlite_object_present(c, name):
                missing.append(name)
        indexes = {r[1] for r in c.execute(
            f"PRAGMA index_list('{EVENTS_TABLE}')").fetchall() or []}
        if "idx_events_repo_agent_seq" not in indexes:
            missing.append("idx_events_repo_agent_seq")
        if missing:
            raise RuntimeError(
                f"{VERSION} post_check 未收敛：missing {missing} "
                "（不盖章，下次启动重试）")
    else:
        missing = []
        for table, index_name, _columns, _parser in MYSQL_FULLTEXT_INDEXES:
            if not _mysql_index_present(c, table, index_name):
                missing.append(index_name)
        for table, index_name, _cols in MYSQL_BTREE_INDEXES:
            if not _mysql_index_present(c, table, index_name):
                missing.append(index_name)
        if missing:
            raise RuntimeError(
                f"{VERSION} post_check 未收敛：missing {missing} "
                "（不盖章，下次启动重试）")
    log.info(f"{VERSION} post_check 通过：search indexes in place")


MIGRATION = {
    "version": VERSION,
    "name": NAME,
    "kind": "safe",
    "fn": ensure_search_fts_indexes,
    "domains": ("runtime",),
    "post_check": verify_search_fts_indexes,
}
