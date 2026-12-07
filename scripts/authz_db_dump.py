"""authz 库只读备份（SQLite / MySQL 双形态；默认 dry-run）。

用法：
  python scripts/authz_db_dump.py --db <path.sqlite> --apply --out /var/backups/authz.json
  python scripts/authz_db_dump.py --dsn mysql://... --apply --out /var/backups/authz.json

语义：
- **只读**：仅 SHOW TABLES / SHOW CREATE TABLE / SELECT；
- 默认 dry-run（只打印表与行数），--apply 才写文件；
- 单表默认最多 1000 行（decision_log 可能很大）；--limit 0 表示全量；
- 输出 JSON：{target, dialect, tables:{name:{schema, rows}}}

注意：MySQL 分支在 ECS 上未实测（本机无 mysql 客户端/实例）；SQLite 分支有单测。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from urllib.parse import unquote, urlparse


def _connect(target: str):
    if target.startswith("mysql://"):
        import pymysql

        u = urlparse(target)
        conn = pymysql.connect(
            host=u.hostname, port=u.port or 3306,
            user=unquote(u.username or ""), password=unquote(u.password or ""),
            database=(u.path or "").lstrip("/"), charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
        )
        return conn, "mysql"
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    return conn, "sqlite"


def _tables(conn, dialect: str) -> list[str]:
    if dialect == "mysql":
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            return sorted(list(r.values())[0] for r in cur.fetchall())
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_auth_%'"
    ).fetchall()
    return sorted(r["name"] for r in rows)


def _schema(conn, dialect: str, table: str) -> str:
    if dialect == "mysql":
        with conn.cursor() as cur:
            cur.execute(f"SHOW CREATE TABLE `{table}`")
            row = cur.fetchone()
            return list(row.values())[1] if row else ""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()
    return row["sql"] if row else ""


def _rows(conn, dialect: str, table: str, limit: int) -> list[dict]:
    sql = f"SELECT * FROM `{table}`" if dialect == "mysql" else f'SELECT * FROM "{table}"'
    if limit:
        sql += f" LIMIT {int(limit)}"
    if dialect == "mysql":
        with conn.cursor() as cur:
            cur.execute(sql)
            return list(cur.fetchall())
    return [dict(r) for r in conn.execute(sql).fetchall()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="", help="sqlite 路径")
    parser.add_argument("--dsn", default="", help="mysql:// 连接串")
    parser.add_argument("--out", default="", help="输出 JSON 路径（--apply 时必填）")
    parser.add_argument("--limit", type=int, default=1000, help="单表行数上限；0=全量")
    parser.add_argument("--apply", action="store_true", help="真写文件；缺省只统计")
    args = parser.parse_args()

    target = args.dsn or args.db
    if not target:
        print("需要 --db 或 --dsn", file=sys.stderr)
        return 2
    if args.apply and not args.out:
        print("--apply 必须给 --out", file=sys.stderr)
        return 2

    conn, dialect = _connect(target)
    tables = _tables(conn, dialect)
    payload = {"target": target, "dialect": dialect, "tables": {}}
    counts: dict[str, int] = {}
    for table in tables:
        rows = _rows(conn, dialect, table, args.limit)
        counts[table] = len(rows)
        payload["tables"][table] = {"schema": _schema(conn, dialect, table), "rows": rows}

    if args.apply:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, default=str)
        print(f"WROTE {args.out} tables={len(tables)}")
    else:
        print(f"DRY-RUN dialect={dialect} tables={len(tables)}")
    for table, count in sorted(counts.items()):
        print(f"  {table}: {count}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())