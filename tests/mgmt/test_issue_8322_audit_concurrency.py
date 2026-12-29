"""Process-level audit concurrency checks for Issue #8322.

Spawns 4 independent OS processes writing 100 audit rows each (400 total) on
both SQLite and MySQL (when GRAPE_TEST_MYSQL_DSN is provided), then asserts the
chain has no duplicate seq, no gaps, and passes verify_chain.
"""
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import urllib.parse

import pytest

from src.domains.mgmt.audit.store import AuditStore, ensure_schema
from src.kernel.audit.chain import verify_chain

MYSQL_SCHEMA = """
CREATE TABLE audit_logs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    seq BIGINT NOT NULL UNIQUE,
    event_type VARCHAR(64) NOT NULL,
    user_id TEXT,
    operator_id VARCHAR(512) NOT NULL DEFAULT '0',
    ip VARCHAR(255) DEFAULT '',
    detail TEXT,
    prev_hash VARCHAR(64) DEFAULT '',
    curr_hash VARCHAR(64) DEFAULT '',
    created_at VARCHAR(32) DEFAULT '',
    hash_version SMALLINT DEFAULT 1,
    ts_utc CHAR(24) DEFAULT '',
    trace_id CHAR(32) DEFAULT '',
    span_id CHAR(16) DEFAULT '',
    request_id VARCHAR(64) DEFAULT '',
    method VARCHAR(8) DEFAULT '',
    route VARCHAR(255) DEFAULT '',
    operation_id VARCHAR(128) DEFAULT '',
    status SMALLINT DEFAULT 0,
    result VARCHAR(16) DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    actor_type VARCHAR(16) DEFAULT '',
    actor_id TEXT,
    subject_id TEXT,
    target_type VARCHAR(32) DEFAULT '',
    target_id VARCHAR(512) DEFAULT '',
    repo_key VARCHAR(191) DEFAULT '',
    error_code VARCHAR(64) DEFAULT '',
    source VARCHAR(32) DEFAULT '',
    event_uid CHAR(32) DEFAULT '',
    user_agent VARCHAR(191) DEFAULT '',
    domain VARCHAR(16) DEFAULT '',
    op_type VARCHAR(16) DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

WORKER = textwrap.dedent("""
    import base64, os, sqlite3, sys, uuid, urllib.parse
    os.environ.setdefault(
        "GRAPE_AUDIT_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode(),
    )
    from src.domains.mgmt.audit.store import AuditStore
    from src.kernel.audit.model import AuditEvent

    dialect, target, count, tag = sys.argv[1:5]
    count = int(count)
    if dialect == "mysql":
        import pymysql
        u = urllib.parse.urlparse(target)
        raw = pymysql.connect(
            host=u.hostname, port=u.port or 3306,
            user=urllib.parse.unquote(u.username or ""),
            password=urllib.parse.unquote(u.password or ""),
            database=u.path.lstrip("/"), charset="utf8mb4", autocommit=False,
        )

        class _Cur:
            def __init__(self, cur):
                self._cur = cur
            def execute(self, sql, params=None):
                sql = sql.replace("?", "%s")
                if params is None:
                    return self._cur.execute(sql)
                return self._cur.execute(sql, params)
            def __getattr__(self, name):
                return getattr(self._cur, name)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self._cur.close()

        class _Conn:
            def __init__(self, conn):
                self._conn = conn
            def cursor(self, *a, **k):
                return _Cur(self._conn.cursor(*a, **k))
            def __getattr__(self, name):
                return getattr(self._conn, name)

        conn = _Conn(raw)
    else:
        conn = sqlite3.connect(target, check_same_thread=False, timeout=30)
    store = AuditStore(conn, dialect=dialect)
    for i in range(count):
        store.write(AuditEvent(
            event_type="http_write", route="/api/concurrent-proc",
            method="POST", domain="mgmt", event_uid=uuid.uuid4().hex,
            detail={"tag": tag, "i": i, "pad": "x" * 64},
        ))
    conn.close()
""")


def _spawn_workers(dialect, target, count_per_worker=100):
    env = dict(os.environ)
    procs = []
    for idx in range(4):
        p = subprocess.Popen(
            [sys.executable, "-c", WORKER, dialect, target,
             str(count_per_worker), f"w{idx}"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
        )
        procs.append(p)
    failures = []
    for p in procs:
        out, err = p.communicate(timeout=180)
        if p.returncode != 0:
            failures.append(err.decode("utf-8", "replace")[-800:])
    assert not failures, failures


def _assert_chain(rows, expected=400):
    assert len(rows) == expected
    seqs = [int(r["seq"]) for r in rows]
    assert seqs == list(range(1, expected + 1))
    assert len(set(seqs)) == expected
    result = verify_chain(rows)
    assert result["ok"], result


def test_audit_four_processes_sqlite_400(tmp_path):
    db_path = str(tmp_path / "audit_proc.db")
    conn = sqlite3.connect(db_path)
    ensure_schema(conn, "sqlite")
    conn.close()
    _spawn_workers("sqlite", db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM audit_logs ORDER BY seq")]
    _assert_chain(rows)
    conn.close()


@pytest.mark.skipif(not os.environ.get("GRAPE_TEST_MYSQL_DSN"),
                    reason="GRAPE_TEST_MYSQL_DSN not configured")
def test_audit_four_processes_mysql_400():
    import pymysql
    dsn = os.environ["GRAPE_TEST_MYSQL_DSN"]
    u = urllib.parse.urlparse(dsn)
    conn = pymysql.connect(
        host=u.hostname, port=u.port or 3306,
        user=urllib.parse.unquote(u.username or ""),
        password=urllib.parse.unquote(u.password or ""),
        database=u.path.lstrip("/"), charset="utf8mb4", autocommit=False,
    )
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS audit_logs")
    conn.commit()
    cur.execute(MYSQL_SCHEMA)
    conn.commit()
    conn.close()
    _spawn_workers("mysql", dsn)
    conn = pymysql.connect(
        host=u.hostname, port=u.port or 3306,
        user=urllib.parse.unquote(u.username or ""),
        password=urllib.parse.unquote(u.password or ""),
        database=u.path.lstrip("/"), charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    cur = conn.cursor()
    cur.execute("SELECT * FROM audit_logs ORDER BY seq")
    rows = list(cur.fetchall())
    _assert_chain(rows)
    conn.close()