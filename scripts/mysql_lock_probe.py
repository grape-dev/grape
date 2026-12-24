#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import statistics
import sys
import threading
import time

try:
    import pymysql
except ImportError:
    print("pymysql is required (pip install pymysql)", file=sys.stderr)
    raise SystemExit(2)


def _connect(cfg: dict):
    return pymysql.connect(connect_timeout=8, autocommit=True, charset="utf8mb4", **cfg)


def _lock_cycle(conn, name: str, timeout: int = 2) -> float:
    t0 = time.perf_counter()
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, %s)", (name, timeout))
        cur.fetchone()
        cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
        cur.fetchone()
    return (time.perf_counter() - t0) * 1000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")))
    ap.add_argument("--user", default=os.environ.get("GRAPE_MYSQL_USER", "root"))
    ap.add_argument("--password", default=os.environ.get("GRAPE_MYSQL_PASSWORD", ""))
    ap.add_argument("--iterations", type=int, default=50)
    ap.add_argument("--contenders", type=int, default=8)
    ap.add_argument("--hold-ms", type=int, default=50)
    args = ap.parse_args()

    cfg = dict(host=args.host, port=args.port, user=args.user,
               password=args.password or os.environ.get("GRAPE_MYSQL_PASSWORD", ""))
    probe = f"grape_probe_{os.getpid()}"

    t0 = time.perf_counter()
    conn = _connect(cfg)
    connect_ms = (time.perf_counter() - t0) * 1000
    with conn.cursor() as cur:
        cur.execute("SELECT VERSION(), @@max_connections")
        version, max_conn = cur.fetchone()
    print(f"INFO version={version} max_connections={max_conn} connect_ms={connect_ms:.1f}")

    fresh_lat = []
    for i in range(args.iterations):
        t0 = time.perf_counter()
        c = _connect(cfg)
        with c.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 2)", (f"{probe}_fresh_{i}",))
            cur.fetchone()
            cur.execute("SELECT RELEASE_LOCK(%s)", (f"{probe}_fresh_{i}",))
            cur.fetchone()
        c.close()
        fresh_lat.append((time.perf_counter() - t0) * 1000)

    reused = _connect(cfg)
    reuse_lat = []
    for i in range(args.iterations):
        reuse_lat.append(_lock_cycle(reused, f"{probe}_reuse_{i}"))
    reused.close()

    def _stats(v):
        return (statistics.median(v), sorted(v)[int(len(v) * 0.95)], sum(v))

    f_p50, f_p95, f_total = _stats(fresh_lat)
    r_p50, r_p95, r_total = _stats(reuse_lat)
    print(f"LOAD new_conn_per_cycle n={args.iterations} p50={f_p50:.2f}ms p95={f_p95:.2f}ms total={f_total:.0f}ms")
    print(f"LOAD reused_conn       n={args.iterations} p50={r_p50:.2f}ms p95={r_p95:.2f}ms total={r_total:.0f}ms")
    saving = (1 - r_total / f_total) * 100 if f_total else 0
    print(f"RESULT reuse_saves={f_total - r_total:.0f}ms ({saving:.0f}%)")

    name = f"{probe}_contend"
    spans = []
    spans_lock = threading.Lock()

    def contender(wid: int) -> None:
        c = _connect(cfg)
        with c.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 30)", (name,))
            got = cur.fetchone()[0]
            start = time.perf_counter()
            if got == 1:
                time.sleep(args.hold_ms / 1000)
            end = time.perf_counter()
            with spans_lock:
                spans.append((wid, got, start, end))
            if got == 1:
                cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
                cur.fetchone()
        c.close()

    ts = [threading.Thread(target=contender, args=(i,)) for i in range(args.contenders)]
    t0 = time.perf_counter()
    [t.start() for t in ts]
    [t.join() for t in ts]
    wall = (time.perf_counter() - t0) * 1000
    ok = [s for s in spans if s[1] == 1]
    ordered = sorted(ok, key=lambda s: s[2])
    overlap = any(ordered[i][3] > ordered[i + 1][2] for i in range(len(ordered) - 1))
    expected = args.contenders * args.hold_ms
    print(f"LOAD same_name n={args.contenders} hold={args.hold_ms}ms wall={wall:.0f}ms "
          f"expected_serial>={expected}ms overlap={overlap} acquired={len(ok)}")
    if overlap or len(ok) != args.contenders:
        print("RESULT mutual_exclusion=FAIL")

    holder, waiter = _connect(cfg), _connect(cfg)
    with holder.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 2)", (f"{probe}_to",))
        cur.fetchone()
    t0 = time.perf_counter()
    with waiter.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 1)", (f"{probe}_to",))
        got = cur.fetchone()[0]
    wait_ms = (time.perf_counter() - t0) * 1000
    with holder.cursor() as cur:
        cur.execute("SELECT RELEASE_LOCK(%s)", (f"{probe}_to",))
        cur.fetchone()
    holder.close()
    waiter.close()
    print(f"LOAD timeout got={got} wait_ms={wait_ms:.0f} (0 = fail-closed path)")

    d1 = _connect(cfg)
    with d1.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 2)", (f"{probe}_crash",))
        cur.fetchone()
    d1.close()
    d2 = _connect(cfg)
    with d2.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 2)", (f"{probe}_crash",))
        reacquired = cur.fetchone()[0]
        cur.execute("SELECT RELEASE_LOCK(%s)", (f"{probe}_crash",))
        cur.fetchone()
    d2.close()
    print(f"INFO crash_release reacquired={reacquired} (1 = 断链已释放)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
