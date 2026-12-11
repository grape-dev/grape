"""性能/并发基准（2026-11-10 晚批保留的 5 条特性），探针库自建自删。

跑法：cd /root/grape-oss && .venv/bin/python scripts/perf_1110_tonight.py
"""
import json
import os
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

DB = os.path.join(ROOT, "data", "probe_tonight.db")
for _s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _s)
    except OSError:
        pass
os.environ["DEVOPS_DB_PATH"] = DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")

from src.api.db_setup import init_database  # noqa: E402

init_database()

from src.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:perf/repo"
ISSUE = "#1"


def _ts(sec_ago=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=sec_ago)).strftime("%Y-%m-%d %H:%M:%S")


def seed(n_completed=20, n_active=2):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        for i in range(n_completed):
            c.execute("INSERT INTO events (repo_key,event_type,issue_id,agent_type,status,"
                      "scene_id,payload,created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (REPO, "a2a_event", ISSUE, "coding", "completed", "default",
                       json.dumps({"context": f"c{i}"}), _ts(200 + i)))
        for i in range(n_active):
            c.execute("INSERT INTO events (repo_key,event_type,issue_id,agent_type,status,"
                      "scene_id,payload,created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (REPO, "a2a_event", ISSUE, "qa", "running", "default",
                       json.dumps({"context": f"q{i}"}), _ts(5)))
        db.commit()


def bench(fn, n=300, warm=20, **kw):
    for _ in range(warm):
        fn(**kw)
    lat = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn(**kw)
        lat.append((time.perf_counter() - t0) * 1000)
    lat.sort()
    return {"n": n, "mean_ms": round(statistics.mean(lat), 3),
            "p50_ms": round(lat[len(lat) // 2], 3),
            "p95_ms": round(lat[int(len(lat) * 0.95)], 3)}


def concurrency(fn, threads, per_thread=25, **kw):
    done = [0]
    err = [0]
    lock = threading.Lock()

    def worker():
        for _ in range(per_thread):
            try:
                fn(**kw)
            except Exception:
                with lock:
                    err[0] += 1
            with lock:
                done[0] += 1

    t0 = time.perf_counter()
    ts = [threading.Thread(target=worker) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    elapsed = time.perf_counter() - t0
    return {"threads": threads, "ops": done[0], "elapsed_s": round(elapsed, 3),
            "ops_per_s": round(done[0] / elapsed, 1)}


def main():
    from src.api.a2a_dispatch_guard import (find_active_duplicate, find_running_downstream,
                                            find_window_duplicate)
    from src.api.qa_gate import classify_qa_conclusion
    from src.prompt_builder import _resolve_service_base
    from src.runtime.skill_materialize import _normalize_rel_path

    seed()
    nodes = [{"id": "coding", "next": "qa"}, {"id": "qa", "next": ""}]
    out = {"db": DB, "rows": {"completed": 20, "active": 2}}

    out["guard_find_window_duplicate"] = bench(
        find_window_duplicate, repo_key=REPO, issue_number="1", target_agent="coding",
        scene_id="default")
    out["guard_find_active_duplicate"] = bench(
        find_active_duplicate, repo_key=REPO, issue_number="1", target_agent="qa",
        scene_id="default", context_key="ctx:different")
    out["guard_find_running_downstream"] = bench(
        find_running_downstream, repo_key=REPO, issue_number="1", target_agent="coding",
        scene_id="default", nodes=nodes)
    out["qa_classify"] = bench(
        classify_qa_conclusion, status="completed",
        text="QA 通过，无阻塞项，无 Critical 问题")
    out["service_base_resolve"] = bench(
        _resolve_service_base, service="a2a", business_url="https://h:8081",
        business_source="server_base_url", runtime_url="https://h:8083")
    out["normalize_rel_path"] = bench(_normalize_rel_path, rel="./.gitignore")

    out["concurrency_find_window_duplicate"] = [
        concurrency(find_window_duplicate, t, repo_key=REPO, issue_number="1",
                    target_agent="coding", scene_id="default")
        for t in (1, 2, 4, 8)]

    # 万人级折算：假设 10k 活跃用户，日均每用户 4 次 qa 结论判定 + 12 次 a2a 派发门禁查询
    day_events = 10_000 * 12
    day_qa = 10_000 * 4
    qa_ms = out["qa_classify"]["mean_ms"]
    win_ms = out["guard_find_window_duplicate"]["mean_ms"]
    total_ms = day_events * (win_ms * 2 + out["guard_find_active_duplicate"]["mean_ms"]) + day_qa * qa_ms
    out["projection_10k_cpu_core_seconds_per_day"] = round(total_ms / 1000, 1)
    out["projection_note"] = ("假设：10k 活跃用户/日；每用户 12 次 a2a 派发（每次 2×窗查询 + 1×活跃查询）、"
                              "4 次 qa 结论判定；单核折算，含 db_lock 串行放大（并发实测见上）")
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    finally:
        for _s in ("", "-wal", "-shm"):
            try:
                os.remove(DB + _s)
            except OSError:
                pass