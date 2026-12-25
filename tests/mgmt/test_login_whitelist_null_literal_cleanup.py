import sqlite3

import pytest

from src.api.db_setup import _normalize_whitelist_null_literals


DDL = """
CREATE TABLE login_whitelist (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    github_username TEXT DEFAULT '',
    gitcode_username TEXT DEFAULT NULL
)
"""


def _make_db(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute(DDL)
    conn.executemany(
        "INSERT INTO login_whitelist (id, username, github_username, gitcode_username) "
        "VALUES (?,?,?,?)",
        rows,
    )
    conn.commit()
    return conn


ROWS = [
    (1, "alice", "alice-gh", None),
    (2, "bob", "NULL", "NULL"),
    (3, "carol", "null", None),
    (4, "dave", " NULL ", "  NULL"),
    (5, "erin", "", ""),
    (6, "frank", None, "real-gitcode"),
]


def test_null_literals_normalized():
    conn = _make_db(ROWS)
    _normalize_whitelist_null_literals(conn.cursor())
    got = conn.execute(
        "SELECT id, github_username, gitcode_username FROM login_whitelist ORDER BY id"
    ).fetchall()
    assert got == [
        (1, "alice-gh", None),
        (2, "", ""),
        (3, "", None),
        (4, "", ""),
        (5, "", ""),
        (6, None, "real-gitcode"),
    ]


def test_unique_index_builds_after_cleanup_sqlite_form():
    conn = _make_db(ROWS)
    _normalize_whitelist_null_literals(conn.cursor())
    conn.commit()
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_login_whitelist_github_lower "
        "ON login_whitelist(LOWER(github_username)) WHERE github_username != ''"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_login_whitelist_gitcode_lower "
        "ON login_whitelist(LOWER(NULLIF(gitcode_username, '')))"
    )


def test_unique_index_fails_without_cleanup_reproduces_1062():
    conn = _make_db(ROWS)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "CREATE UNIQUE INDEX uq_login_whitelist_github_lower "
            "ON login_whitelist(LOWER(NULLIF(github_username, '')))"
        )


def test_cleanup_idempotent():
    conn = _make_db(ROWS)
    c = conn.cursor()
    _normalize_whitelist_null_literals(c)
    conn.commit()
    _normalize_whitelist_null_literals(c)
    conn.commit()
    got = conn.execute(
        "SELECT id, github_username, gitcode_username FROM login_whitelist ORDER BY id"
    ).fetchall()
    assert got[1] == (2, "", "")
    assert sum(1 for r in got if r[1] == "alice-gh") == 1
