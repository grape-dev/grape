"""Issue #7793 MySQL integration check for ngram FULLTEXT search clauses.

Skipped unless a disposable MySQL server is provided via
``GRAPE_TEST_MYSQL_SOCKET`` (or ``GRAPE_TEST_MYSQL_HOST``/``PORT``).
"""
from __future__ import annotations

import os
import uuid

import pytest


def _connect():
    pymysql = pytest.importorskip("pymysql")
    socket = os.environ.get("GRAPE_TEST_MYSQL_SOCKET")
    if not socket and not os.environ.get("GRAPE_TEST_MYSQL_HOST"):
        pytest.skip("GRAPE_TEST_MYSQL_SOCKET/HOST not configured")
    kwargs = {
        "user": os.environ.get("GRAPE_TEST_MYSQL_USER", "root"),
        "password": os.environ.get("GRAPE_TEST_MYSQL_PASSWORD", ""),
        "autocommit": True,
        "charset": "utf8mb4",
    }
    if socket:
        kwargs["unix_socket"] = socket
    else:
        kwargs["host"] = os.environ["GRAPE_TEST_MYSQL_HOST"]
        kwargs["port"] = int(os.environ.get("GRAPE_TEST_MYSQL_PORT", "3306"))
    return pymysql.connect(**kwargs)


@pytest.fixture
def mysql_db():
    conn = _connect()
    name = "grape_7793_mysql_" + uuid.uuid4().hex[:8]
    cur = conn.cursor()
    cur.execute(f"CREATE DATABASE `{name}` DEFAULT CHARACTER SET utf8mb4")
    cur.execute(f"USE `{name}`")
    try:
        yield conn, name
    finally:
        try:
            cur.execute(f"DROP DATABASE IF EXISTS `{name}`")
        finally:
            conn.close()


def test_mysql_search_clauses_match_literal_hit_fields(mysql_db):
    from src.domains.runtime import search_sql
    from src.domains.runtime.migrations import search_fts_indexes as mig
    from src.domains.runtime.public import _ANY_QUERIES_MYSQL
    from src.kernel.mysql_compat import translate_sql

    conn, _name = mysql_db
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE issue (id BIGINT PRIMARY KEY AUTO_INCREMENT, "
        "repo_key VARCHAR(255), title VARCHAR(255), issue_number VARCHAR(64))")
    cur.execute(
        "CREATE TABLE events (seq BIGINT PRIMARY KEY AUTO_INCREMENT, "
        "repo_key VARCHAR(255), agent_type VARCHAR(64), issue_id VARCHAR(64), "
        "event_type VARCHAR(64), title VARCHAR(255), summary TEXT, actor VARCHAR(128), "
        "status VARCHAR(32))")
    for table, index_name, columns, parser in mig.MYSQL_FULLTEXT_INDEXES:
        cur.execute(
            f"CREATE FULLTEXT INDEX {index_name} ON {table} "
            f"({', '.join(columns)}) WITH PARSER {parser}")

    cur.executemany(
        "INSERT INTO issue (repo_key, title, issue_number) VALUES (%s, %s, %s)",
        [("gitcode:o/r", "issuer timeout", "1"),
         ("gitcode:o/r", "unrelated issue", "2"),
         ("gitcode:o/r", "issuer second", "3")])
    cur.executemany(
        "INSERT INTO events (seq, repo_key, agent_type, issue_id, event_type, "
        "title, summary, actor) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        [(12345, "gitcode:o/r", "coding", "#1", "note", "issuer timeout", "opaque", "alice"),
         (12346, "gitcode:o/issuerrepo", "coding", "#2", "note", "plain", "plain", "bob"),
         (12347, "gitcode:o/r", "coding", "#3", "note", "plain",
          "contains issuer in summary", "carol"),
         (12348, "gitcode:o/r", "coding", "#4", "note", "plain", "plain", "dave")])

    clauses: list = []
    params: list = []
    search_sql.issue_search_clause("issuer", clauses, params, mysql=True)
    cur.execute(translate_sql(f"SELECT id FROM issue WHERE {clauses[0]} ORDER BY id"),
                tuple(params))
    assert [r[0] for r in cur.fetchall()] == [1, 3]

    ev_params: list = []
    ev_clause = search_sql.events_search_clause("issuer", ev_params, mysql=True)
    cur.execute(translate_sql(f"SELECT seq FROM events WHERE {ev_clause} ORDER BY seq"),
                tuple(ev_params))
    assert [r[0] for r in cur.fetchall()] == [12345, 12347]

    num_params: list = []
    num_clause = search_sql.events_search_clause("123", num_params, mysql=True)
    cur.execute(translate_sql(f"SELECT seq FROM events WHERE {num_clause} ORDER BY seq"),
                tuple(num_params))
    assert {r[0] for r in cur.fetchall()} == {12345, 12346, 12347, 12348}

    name, global_params = search_sql.global_event_query("issuer", 10, mysql=True)
    assert name == "events_search_global"
    cur.execute(translate_sql(_ANY_QUERIES_MYSQL[name]), global_params)
    assert {r[0] for r in cur.fetchall()} == {12345, 12346}