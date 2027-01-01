#!/usr/bin/env python3
"""Report/benchmark entry for Issue #7924 loop-stats."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import math
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "data" / "bench_issue_7924_loop_stats.db"
DEFAULT_WORKSPACE = REPO_ROOT / "data" / "bench_workspaces_7924"
OWNER = "bench7924"
REPO = "repo"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
SCENE_COUNT = 50
DEFAULT_SCENE = "scene-default"
STATUSES = ("completed", "active", "cancelled", "failed", "processing")
FORBIDDEN_SQL = re.compile(
    r"(?i)\bevents\b|attachment|pr_failure_disposition|pr_intervention_ticket"
)


def configure_environment(db_path: Path, workspace: Path) -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    os.environ["DEVOPS_DB_PATH"] = str(db_path)
    os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
    for key in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
                "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME", "DEVOPS_DB_URL"):
        os.environ.pop(key, None)
    os.environ["DEVOPS_WORKSPACE_DIR"] = str(workspace)
    os.environ["OBS_LOG_DB"] = "0"
    os.environ["GRAPE_AUDIT_ENABLED"] = "0"


def remove_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(str(db_path) + suffix)
        except OSError:
            pass


def seed_database(rows: int) -> dict:
    from src.api.db_setup import init_database
    from src.kernel.session_manager import db, db_lock

    init_database()
    payload = []
    default_scene_issues = 0
    for i in range(rows):
        if i % 10 == 0:
            scene_id = ""
            default_scene_issues += 1
        else:
            scene_id = f"scene-{i % SCENE_COUNT}"
        payload.append((
            "ubech7924", "grape_bot", REPO_KEY, i + 1, f"issue-{i + 1}",
            STATUSES[i % len(STATUSES)], scene_id,
            1, None, "coding", "coding",
        ))
    pr_count = max(1, rows // 50)
    pr_payload = [
        (REPO_KEY, f"#pr_{pr}_scene-{pr % SCENE_COUNT}", "note_hook_pr", "qa",
         f"PR {pr}", "subscription", "completed", f"scene-{pr % SCENE_COUNT}")
        for pr in range(1, pr_count + 1)
    ]
    with db_lock:
        c = db.cursor()
        c.executemany(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, scene_id, vcs_exists, vcs_checked_at, stage, owner_agent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            payload,
        )
        c.executemany(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "summary, status, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            pr_payload,
        )
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, dev_scene) VALUES (?,?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}", DEFAULT_SCENE),
        )
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (DEFAULT_SCENE, DEFAULT_SCENE, REPO_KEY, "[]"),
        )
        db.commit()
    return {"pr_events": len(pr_payload), "default_scene_issues": default_scene_issues}


def issue_bench_token() -> str:
    from src.kernel.auth_sdk.auth_token import issue_session_token

    return issue_session_token(
        session_key="bench-issue-7924-loop-stats",
        repo_key=REPO_KEY,
        agent_type="coding",
        user_id="ubech7924",
    )


def _install_sql_trace(enabled: bool) -> list:
    statements: list = []
    if not enabled:
        return statements
    import sqlite3

    lock = threading.Lock()
    original_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        try:
            def _trace(sql):
                with lock:
                    statements.append(sql)
                    if len(statements) > 2000:
                        del statements[:1000]
            conn.set_trace_callback(_trace)
        except Exception:
            pass
        return conn

    sqlite3.connect = connect
    return statements


def _metric_value(reg, name: str, labels=None) -> float:
    try:
        return float(reg.get_sample_value(name, labels or {}) or 0.0)
    except Exception:
        return 0.0


def build_app(sql_statements: list):
    from fastapi import FastAPI
    from src.api.contracts_wiring import ensure_bound
    from src.domains.runtime.routes import issues

    ensure_bound()
    app = FastAPI()
    app.include_router(issues.router)

    @app.get("/__bench/sql-trace")
    def _sql_trace():
        return {"statements": list(sql_statements)}

    @app.post("/__bench/sql-trace/clear")
    def _sql_trace_clear():
        sql_statements.clear()
        return {"cleared": True}

    @app.get("/__bench/metrics")
    def _metrics():
        from src.domains.insight import public as insight_public
        reg = insight_public.prometheus_registry()
        return {
            "loop_stats_requests_ok": _metric_value(
                reg, "grape_runtime_issues_loop_stats_requests_total", {"result": "ok"}),
            "loop_stats_duration_count_ok": _metric_value(
                reg, "grape_runtime_issues_loop_stats_duration_seconds_count", {"result": "ok"}),
            "loop_stats_response_bytes_count": _metric_value(
                reg, "grape_runtime_issues_loop_stats_response_bytes_count"),
            "per_page_zero_blocked": _metric_value(
                reg, "grape_runtime_issues_per_page_zero_requests_total", {"outcome": "blocked"}),
            "per_page_zero_allowed": _metric_value(
                reg, "grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"}),
            "per_page_zero_error": _metric_value(
                reg, "grape_runtime_issues_per_page_zero_requests_total", {"outcome": "error"}),
        }

    return app


def run_worker(port: int, trace: bool) -> None:
    import uvicorn

    statements = _install_sql_trace(trace)
    app = build_app(statements)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


def start_worker(port: int, trace: bool, log_path: Path, db_path: str,
                 extra_env: dict | None = None) -> subprocess.Popen:
    env = os.environ.copy()
    env["BENCH_SQL_TRACE"] = "1" if trace else "0"
    if extra_env:
        env.update(extra_env)
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--worker-port", str(port),
         "--db", str(db_path), "--trace-sql" if trace else "--no-trace-sql"],
        env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    log_file.close()
    return proc


def stop_workers(processes: list) -> None:
    for proc in processes:
        if proc.poll() is None:
            proc.terminate()
    for proc in processes:
        try:
            proc.wait(timeout=10)
        except Exception:
            if proc.poll() is None:
                proc.kill()


def wait_ready(port: int, token: str, timeout: float = 60.0) -> None:
    import httpx

    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/api/issues/{OWNER}/{REPO}/loop-stats"
    headers = {"Authorization": f"Bearer {token}"}
    while time.time() < deadline:
        try:
            resp = httpx.get(url, headers=headers, timeout=2.0)
            if resp.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"worker on port {port} not ready within {timeout}s")


def _pct(values: list, p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))
    return ordered[idx]


def _http_get(client, url: str, headers: dict, timeout: float):
    started = time.perf_counter()
    try:
        resp = client.get(url, headers=headers, timeout=timeout)
        return (time.perf_counter() - started) * 1000.0, resp.status_code, len(resp.content), ""
    except Exception as exc:
        return (time.perf_counter() - started) * 1000.0, 0, 0, f"{type(exc).__name__}:{exc}"


def run_probe(probe_port: int, token: str, log_path: Path, db_path: str,
              max_rows: int | None = None) -> dict:
    import httpx

    extra_env = {"ISSUES_FULL_LIST_MAX_ROWS": str(int(max_rows))} if max_rows else None
    proc = start_worker(probe_port, True, log_path, db_path, extra_env=extra_env)
    try:
        wait_ready(probe_port, token)
        base = f"http://127.0.0.1:{probe_port}"
        headers = {"Authorization": f"Bearer {token}"}
        stats_url = f"{base}/api/issues/{OWNER}/{REPO}/loop-stats"
        list_url = f"{base}/api/issues/{OWNER}/{REPO}?per_page=0"
        with httpx.Client(timeout=30.0) as client:
            client.post(f"{base}/__bench/sql-trace/clear")
            metrics_before = client.get(f"{base}/__bench/metrics").json()
            stats_lat, stats_status, stats_bytes, stats_err = _http_get(
                client, stats_url, headers, 30.0)
            metrics_after_stats = client.get(f"{base}/__bench/metrics").json()
            statements = client.get(f"{base}/__bench/sql-trace").json().get("statements", [])
            list_lat, list_status, list_bytes, list_err = _http_get(
                client, list_url, headers, 30.0)
            metrics_after_block = client.get(f"{base}/__bench/metrics").json()
    finally:
        stop_workers([proc])

    forbidden = [sql for sql in statements if FORBIDDEN_SQL.search(sql)]
    metrics_delta = {
        key: metrics_after_stats.get(key, 0.0) - metrics_before.get(key, 0.0)
        for key in metrics_before
    }
    blocked_delta = (metrics_after_block.get("per_page_zero_blocked", 0.0)
                     - metrics_after_stats.get("per_page_zero_blocked", 0.0))
    return {
        "loop_stats_http_status": stats_status,
        "loop_stats_error": stats_err,
        "loop_stats_latency_ms": round(stats_lat, 2),
        "loop_stats_response_bytes": stats_bytes,
        "blocked_per_page_zero_status": list_status,
        "blocked_per_page_zero_error": list_err,
        "blocked_per_page_zero_latency_ms": round(list_lat, 2),
        "blocked_per_page_zero_bytes": list_bytes,
        "sql_statements_traced": len(statements),
        "sql_reads_events_attachments_or_pr_subscription": bool(forbidden),
        "forbidden_sql_samples": forbidden[:3],
        "metrics_delta_after_loop_stats": metrics_delta,
        "metrics_delta_blocked_per_page_zero": blocked_delta,
        "metrics_incremented": (
            metrics_delta.get("loop_stats_requests_ok", 0.0) >= 1
            and metrics_delta.get("loop_stats_duration_count_ok", 0.0) >= 1
            and metrics_delta.get("loop_stats_response_bytes_count", 0.0) >= 1
            and blocked_delta >= 1
        ),
        "no_events_attachment_pr_read": (
            not forbidden and any("from issue" in sql.lower() for sql in statements)
        ),
    }


def sample_sequential(ports: list, token: str, samples: int) -> dict:
    import httpx

    url = f"http://127.0.0.1:{ports[0]}/api/issues/{OWNER}/{REPO}/loop-stats"
    headers = {"Authorization": f"Bearer {token}"}
    latencies = []
    sizes = []
    errors = []
    with httpx.Client(timeout=30.0) as client:
        for _ in range(10):
            _http_get(client, url, headers, 30.0)
        for _ in range(samples):
            lat, status, size, err = _http_get(client, url, headers, 30.0)
            if status >= 500 or status == 0:
                errors.append(err or f"http_{status}")
                continue
            latencies.append(lat)
            sizes.append(size)
    return {
        "samples": len(latencies),
        "latency_ms": {
            "p50": round(_pct(latencies, 0.50), 2),
            "p95": round(_pct(latencies, 0.95), 2),
            "avg": round(statistics.mean(latencies), 2) if latencies else 0.0,
        },
        "response_bytes": {
            "max": max(sizes) if sizes else 0,
            "avg": round(statistics.mean(sizes), 1) if sizes else 0.0,
        },
        "errors": errors[:5],
    }


def _soak_client(ports: list, client_index: int, token: str, interval: float,
                 duration: float, offset: float, url_path: str,
                 vary_page: bool = False) -> tuple:
    import httpx

    port = ports[client_index % len(ports)]
    url = f"http://127.0.0.1:{port}{url_path}"
    headers = {"Authorization": f"Bearer {token}"}
    deadline = time.perf_counter() + max(0.0, duration)
    next_at = time.perf_counter() + offset
    latencies = []
    errors = []
    statuses = []
    iteration = 0
    with httpx.Client(timeout=60.0) as client:
        while True:
            now = time.perf_counter()
            if now >= deadline:
                break
            wait = next_at - now
            if wait > 0:
                time.sleep(min(wait, max(0.0, deadline - now)))
            if time.perf_counter() >= deadline:
                break
            request_url = url
            if vary_page:
                page = (client_index * 7 + iteration) % 50 + 1
                request_url = f"{url}&page={page}"
            lat, status, _size, err = _http_get(client, request_url, headers, 60.0)
            latencies.append(lat)
            statuses.append(status)
            if status >= 500 or status == 0:
                errors.append(err or f"http_{status}")
            iteration += 1
            next_at += interval
    return latencies, errors, statuses


def run_soak(ports: list, token: str, concurrency: int, other_concurrency: int,
             interval: float, duration: float) -> dict:
    stats_path = f"/api/issues/{OWNER}/{REPO}/loop-stats"
    other_path = "/api/issues/mine?per_page=20"
    stats_jobs = []
    other_jobs = []
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=concurrency + other_concurrency) as pool:
        for i in range(concurrency):
            offset = i * interval / max(1, concurrency)
            stats_jobs.append(pool.submit(
                _soak_client, ports, i, token, interval, duration, offset, stats_path))
        for i in range(other_concurrency):
            offset = i * interval / max(1, other_concurrency)
            other_jobs.append(pool.submit(
                _soak_client, ports, i, token, interval, duration, offset, other_path,
                True))
        stats_results = [job.result() for job in stats_jobs]
        other_results = [job.result() for job in other_jobs]

    stats_lat = [v for result in stats_results for v in result[0]]
    stats_err = [v for result in stats_results for v in result[1]]
    stats_status = [v for result in stats_results for v in result[2]]
    other_lat = [v for result in other_results for v in result[0]]
    other_err = [v for result in other_results for v in result[1]]
    other_status = [v for result in other_results for v in result[2]]
    return {
        "duration_s": duration,
        "concurrency": concurrency,
        "other_concurrency": other_concurrency,
        "think_time_s": interval,
        "stats": {
            "requests": len(stats_lat),
            "p50_ms": round(_pct(stats_lat, 0.50), 2),
            "p95_ms": round(_pct(stats_lat, 0.95), 2),
            "max_ms": round(max(stats_lat), 2) if stats_lat else 0.0,
            "errors": len(stats_err),
            "error_samples": stats_err[:5],
            "non_200": sum(1 for s in stats_status if s != 200),
        },
        "other_read": {
            "requests": len(other_lat),
            "p50_ms": round(_pct(other_lat, 0.50), 2),
            "p95_ms": round(_pct(other_lat, 0.95), 2),
            "max_ms": round(max(other_lat), 2) if other_lat else 0.0,
            "errors": len(other_err),
            "error_samples": other_err[:5],
            "non_200": sum(1 for s in other_status if s != 200),
        },
    }


def count_db_lock_timeouts(log_paths: list) -> int:
    total = 0
    needle = "db_lock acquire timeout"
    for path in log_paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        total += text.count(needle)
    return total


def build_summary(args, sequential: dict, soak: dict, probe: dict,
                  log_paths: list, seed_stats: dict,
                  soak_elapsed: float | None = None) -> dict:
    db_lock_timeouts = count_db_lock_timeouts(log_paths)
    _soak_elapsed = soak["duration_s"] if soak_elapsed is None else soak_elapsed
    gate = {
        "loop_stats_sequential_p95_lt_100ms": sequential["latency_ms"]["p95"] < 100.0,
        "loop_stats_soak_p95_lt_100ms": soak["stats"]["p95_ms"] < 100.0,
        "loop_stats_response_lt_10kb": sequential["response_bytes"]["max"] < 10 * 1024,
        "other_read_p95_lt_500ms": soak["other_read"]["p95_ms"] < 500.0,
        "no_5xx": (not sequential["errors"] and soak["stats"]["errors"] == 0
                   and soak["other_read"]["errors"] == 0),
        "no_db_lock_acquire_timeout": db_lock_timeouts == 0,
        "soak_duration_ge_1800s": _soak_elapsed >= 1800.0,
        "blocked_per_page_zero_returns_400": probe["blocked_per_page_zero_status"] == 400,
        "blocked_per_page_zero_latency_lt_200ms": (
            probe["blocked_per_page_zero_latency_ms"] < 200.0),
        "no_events_attachment_pr_read": probe["no_events_attachment_pr_read"],
        "metrics_incremented": probe["metrics_incremented"],
    }
    return {
        "rows": args.rows,
        "scenes": SCENE_COUNT,
        "pr_events": seed_stats["pr_events"],
        "default_scene_issues": seed_stats["default_scene_issues"],
        "workers": args.workers,
        "concurrency": args.concurrency,
        "other_concurrency": args.other_concurrency,
        "interval_s": args.interval,
        "sequential": sequential,
        "soak": soak,
        "probe": probe,
        "db_lock_timeouts": db_lock_timeouts,
        "gate": gate,
        "gate_passed": all(gate.values()),
    }


def write_report(path: Path, summary: dict) -> None:
    args = summary
    lines = [
        "# Issue #7924 loop-stats load benchmark report",
        "",
        f"- Command: `python3 scripts/bench_issue_7924_loop_stats.py "
        f"--rows {args['rows']} --workers {args['workers']} "
        f"--concurrency {args['concurrency']} --other-concurrency {args['other_concurrency']} "
        f"--interval {args['interval_s']} --duration {summary['soak']['duration_s']}`",
        f"- Result: `{json.dumps(summary, ensure_ascii=False)}`",
        "- Environment: real loopback HTTP (FastAPI + uvicorn, "
        f"{args['workers']} worker processes) with real session-token auth, SQLite WAL "
        f"database seeded with {args['rows']:,} issues across {args['scenes']} scenes, "
        f"{args['pr_events']} PR subscription events and "
        f"{args['default_scene_issues']} empty-scene issues mapped to the repo default scene; "
        "the soak runs "
        f"{args['concurrency']} concurrent Dashboard clients with {args['interval_s']}s "
        f"think time and {args['other_concurrency']} concurrent `/api/issues/mine` readers. "
        "The probe runs the real route with SQL tracing to prove no events/attachment/"
        "PR-subscription query is issued and that Prometheus counters advance.",
        f"- Gate: `{json.dumps(summary['gate'], ensure_ascii=False)}`",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Issue #7924 loop-stats HTTP load benchmark")
    parser.add_argument("--rows", type=int, default=7884)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--other-concurrency", type=int, default=5)
    parser.add_argument("--samples", type=int, default=200)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--duration", type=float, default=1800.0)
    parser.add_argument("--base-port", type=int, default=39401)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--report", default="")
    parser.add_argument("--worker-port", type=int, default=0)
    parser.add_argument("--trace-sql", action="store_true")
    parser.add_argument("--no-trace-sql", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.worker_port:
        configure_environment(Path(args.db), DEFAULT_WORKSPACE)
        run_worker(args.worker_port, args.trace_sql)
        return 0

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    configure_environment(Path(args.db), DEFAULT_WORKSPACE)
    remove_db(Path(args.db))
    seed_stats = seed_database(args.rows)
    token = issue_bench_token()

    log_dir = Path(args.db).parent / "bench_issue_7924_worker_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_paths = []
    probe_log = log_dir / "probe.log"
    probe_result = run_probe(args.base_port, token, probe_log, args.db,
                             max_rows=max(1, args.rows))
    log_paths.append(probe_log)

    worker_ports = [args.base_port + 1 + i for i in range(args.workers)]
    workers = []
    for i, port in enumerate(worker_ports):
        log_path = log_dir / f"worker_{port}.log"
        log_paths.append(log_path)
        workers.append(start_worker(port, False, log_path, args.db))
    try:
        for port in worker_ports:
            wait_ready(port, token)
        sequential = sample_sequential(worker_ports, token, args.samples)
        _soak_started = time.perf_counter()
        soak = run_soak(worker_ports, token, args.concurrency,
                        args.other_concurrency, args.interval, args.duration)
        _soak_elapsed = time.perf_counter() - _soak_started
    finally:
        stop_workers(workers)

    summary = build_summary(args, sequential, soak, probe_result, log_paths, seed_stats,
                            soak_elapsed=_soak_elapsed)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.report:
        write_report(Path(args.report), summary)
    return 0 if summary["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
