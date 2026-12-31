"""Keyword-search predicates shared by issue and event searches (Issue #7793).

SQLite queries FTS5 trigram tables with explicit column filters. MySQL queries
ngram FULLTEXT indexes with BOOLEAN MODE phrase matches and an exact LIKE guard:
ngram tokenization/stopwords can produce matches beyond the literal substring,
so the LIKE guard restores substring result semantics for candidate rows. Short
keywords, numeric keywords on the events path (``seq`` is not a string column
MySQL can index) and non-alphanumeric keywords fall back to LIKE.
"""
from __future__ import annotations

from src.domains.runtime.search_policy import mysql_backend

# SQLite FTS5 trigram tokenizer: tokens are consecutive 3 unicode characters.
# Source: https://www.sqlite.org/fts5.html#the_trigram_tokenizer —
# "Substrings consisting of fewer than 3 unicode characters do not match any
# rows when used with a full-text query." MySQL ngram default token size is 2
# (MySQL 8.4 docs); short keywords fall back to LIKE in this codebase.
FTS_MIN_CHARS = 3
ISSUE_FTS_TABLE = "grape_t_issue_search_fts"
EVENTS_FTS_TABLE = "grape_t_events_search_fts"
ISSUE_HIT_COLUMNS = ("title", "issue_number")
EVENTS_HIT_COLUMNS = ("seq", "issue_id", "event_type", "title", "summary", "actor")
EVENTS_TEXT_COLUMNS = ("issue_id", "event_type", "title", "summary", "actor")
GLOBAL_EVENT_COLUMNS = ("title", "event_type", "repo_key")


def fts_phrase(keyword: str) -> str:
    return '"' + str(keyword or "").replace('"', '""') + '"'


def sqlite_match_query(columns, keyword: str) -> str:
    return "{" + " ".join(columns) + "} : " + fts_phrase(keyword)


def mysql_phrase(keyword: str) -> str:
    escaped = str(keyword or "").replace("\\", "\\\\").replace('"', '""')
    return '"' + escaped + '"'


def mysql_fulltext_ready(keyword: str, *, allow_digits: bool = True) -> bool:
    kw = str(keyword or "").strip()
    if len(kw) < FTS_MIN_CHARS or not kw.isalnum():
        return False
    return allow_digits or not kw.isdigit()


def _like_pattern(keyword: str) -> str:
    return f"%{str(keyword or '').lower()}%"


def issue_search_clause(q: str, clauses: list, params: list, *,
                        mysql: bool | None = None) -> None:
    """Append the issue keyword predicate to ``clauses``/``params``."""
    kw = str(q or "").strip()
    if not kw:
        return
    if mysql is None:
        mysql = mysql_backend()
    if len(kw) >= FTS_MIN_CHARS:
        if mysql:
            if mysql_fulltext_ready(kw):
                like = _like_pattern(kw)
                clauses.append(
                    "(MATCH(title, issue_number) AGAINST (? IN BOOLEAN MODE) "
                    "AND (LOWER(title) LIKE ? "
                    "OR LOWER(CAST(issue_number AS CHAR)) LIKE ?))")
                params.extend([mysql_phrase(kw), like, like])
                return
        else:
            clauses.append(
                f"id IN (SELECT rowid FROM {ISSUE_FTS_TABLE} "
                f"WHERE {ISSUE_FTS_TABLE} MATCH ?)")
            params.append(sqlite_match_query(ISSUE_HIT_COLUMNS, kw))
            return
    like = _like_pattern(kw)
    if mysql:
        clauses.append(
            "(LOWER(title) LIKE ? OR LOWER(CAST(issue_number AS CHAR)) LIKE ?)")
    else:
        clauses.append("(LOWER(title) LIKE ? OR CAST(issue_number AS TEXT) LIKE ?)")
    params.extend([like, like])


def events_search_clause(keyword: str, params: list, *,
                         mysql: bool | None = None) -> str:
    """Keyword predicate for events_search / event_seq_page hit fields.

    Returns an empty string for a blank keyword; callers must skip appending
    empty predicates to their WHERE clause.
    """
    kw = str(keyword or "").strip()
    if not kw:
        return ""
    if mysql is None:
        mysql = mysql_backend()
    if len(kw) >= FTS_MIN_CHARS:
        if mysql:
            if mysql_fulltext_ready(kw, allow_digits=False):
                like = _like_pattern(kw)
                params.append(mysql_phrase(kw))
                params.extend([like] * len(EVENTS_TEXT_COLUMNS))
                match_cols = ", ".join(EVENTS_TEXT_COLUMNS)
                like_preds = " OR ".join(
                    f"LOWER({col}) LIKE ?" for col in EVENTS_TEXT_COLUMNS)
                return (
                    f"(MATCH({match_cols}) AGAINST (? IN BOOLEAN MODE) "
                    f"AND ({like_preds}))")
        else:
            params.append(sqlite_match_query(EVENTS_HIT_COLUMNS, kw))
            return (f"seq IN (SELECT rowid FROM {EVENTS_FTS_TABLE} "
                    f"WHERE {EVENTS_FTS_TABLE} MATCH ?)")
    kw_like = f"%{keyword}%"
    params.extend([kw_like] * len(EVENTS_HIT_COLUMNS))
    like_preds = " OR ".join(
        f"CAST({col} AS CHAR) LIKE ?" if col == "seq" else f"{col} LIKE ?"
        for col in EVENTS_HIT_COLUMNS)
    return f"({like_preds})"


def global_event_query(keyword: str, limit: int, *,
                       mysql: bool | None = None) -> tuple[str, tuple]:
    """Named query + params for events_search_global hit fields."""
    kw = str(keyword or "").strip()
    if mysql is None:
        mysql = mysql_backend()
    if len(kw) >= FTS_MIN_CHARS and (not mysql or mysql_fulltext_ready(kw)):
        if mysql:
            like = _like_pattern(kw)
            return ("events_search_global",
                    (mysql_phrase(kw), like, like, like, limit))
        return ("events_search_global",
                (sqlite_match_query(GLOBAL_EVENT_COLUMNS, kw), limit))
    kw_like = f"%{str(keyword or '').lower()}%"
    return ("events_search_global_like", (kw_like, kw_like, kw_like, limit))