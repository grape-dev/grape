from __future__ import annotations

import os
from contextlib import contextmanager


def connect(db=None):
    import pymysql

    return pymysql.connect(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", "") or None,
        database=db, charset="utf8mb4", autocommit=True)


def compat_conn(conn):
    from src.kernel.mysql_compat import MySQLCompatDB

    with conn.cursor() as c:
        c.execute("SELECT DATABASE()")
        name = c.fetchone()[0]
    return MySQLCompatDB(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", "") or None,
        database=name)


@contextmanager
def scratch_db_connection(suffix: str, setup=None):
    name = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + suffix
    root = connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS `{name}`")
        c.execute(f"CREATE DATABASE `{name}`")
    root.close()
    conn = connect(name)
    try:
        if setup is not None:
            with conn.cursor() as c:
                setup(c)
        yield conn
    finally:
        conn.close()
        root = connect()
        with root.cursor() as c:
            c.execute(f"DROP DATABASE IF EXISTS `{name}`")
        root.close()
