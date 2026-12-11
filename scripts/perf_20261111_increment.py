"""批级性能基准（2026-11-11 16:19 增量）：逐函数微基准 + 8 线程并发 + 万级折算。

跑法：cd /root/grape-oss && .venv/bin/python scripts/perf_20261111_increment.py
说明：DB 写操作用 sqlite（conftest 口径），生产 MySQL 的 commit/网络往返会放大写路径，
      报告里单独标注。所有数字是本机实测，非估算。
"""
from __future__ import annotations

import os
import statistics
import sys
import threading
import timeit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.qa_gate import classify_qa_conclusion  # noqa: E402
from src.api import a2a_dispatch_guard as guard  # noqa: E402
from src.api.time_utils import db_now_str  # noqa: E402
from src.api.event_store import append_event  # noqa: E402
from src.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:acme/perf-increment"
ISSUE = "77"
SCENE = "5001"
NODES = [{"id": "vod", "next": "issue"}, {"id": "issue", "next": "coding"},
         {"id": "coding", "next": "qa"}, {"id": "qa"}]

QA_PASS = "报告 QA 8/8 通过放行（13-20 全 PASS；LLM 叙事复核四项通过），报告指纹 3cae651dc48a"
QA_FAIL = "A1 FAIL 135 项（collect/原始案例.md 缺失）/ A2·A3·A4 PASS"


def bench(fn, number=20000, threads=None):
    if threads:
        barrier = threading.Barrier(threads)
        errs = []
        per = max(number // threads, 1)

        def _worker():
            try:
                barrier.wait()
                for _ in range(per):
                    fn()
            except Exception as e:  # pragma: no cover
                errs.append(e)

        ts = [threading.Thread(target=_worker) for _ in range(threads)]
        t0 = timeit.default_timer()
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        wall = timeit.default_timer() - t0
        if errs:
            raise errs[0]
        return wall, per * threads / wall

    samples = []
    rep = max(number // 100, 1)
    for _ in range(100):
        samples.append(timeit.timeit(fn, number=rep) / rep)
    samples.sort()
    return statistics.mean(samples), 1.0 / statistics.mean(samples)


def _seed_events(n=300):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO,))
        db.commit()
    ids = []
    for i in range(n):
        seq = append_event(
            repo_key=REPO, event_type="a2a_event", title=f"A2A {i}",
            issue_id=f"#{ISSUE}", source="a2a",
            agent_type="coding" if i % 2 else "qa",
            summary="seed", payload={"issue_number": ISSUE, "context": f"c{i}"},
            status="completed")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET created_at=?, scene_id=? WHERE seq=?",
                      (db_now_str(-(i * 30)), SCENE, seq))
            db.commit()
        ids.append(seq)
    return ids


def main():
    rows = []
    rows.append(("classify_qa_conclusion(pass 文本)",
                 *bench(lambda: classify_qa_conclusion("completed", QA_PASS), 20000)))
    rows.append(("classify_qa_conclusion(fail 文本)",
                 *bench(lambda: classify_qa_conclusion("completed", QA_FAIL), 20000)))
    rows.append(("guard._parse_ts(无时区墙钟)",
                 *bench(lambda: guard._parse_ts("2026-11-11 10:09:37"), 20000)))

    def _old_parse():
        from datetime import datetime
        return datetime.fromisoformat("2026-11-11 10:09:37")

    rows.append(("旧实现对照(裸 fromisoformat，无后端归一)",
                 *bench(_old_parse, 20000)))

    _seed_events(300)
    rows.append(("find_running_downstream(300 行活跃扫描)",
                 *bench(lambda: guard.find_running_downstream(
                     REPO, ISSUE, "coding", SCENE, NODES, exclude_seq=0), 2000)))
    rows.append(("find_window_duplicate(短窗去重)",
                 *bench(lambda: guard.find_window_duplicate(
                     REPO, ISSUE, "coding", SCENE), 2000)))
    rows.append(("detect_dispatch_storm(50 行 + 100 skip 行)",
                 *bench(lambda: guard.detect_dispatch_storm(
                     REPO, ISSUE, "coding", upcoming=1), 1000)))

    print(f"{'case':46s} {'mean(us)':>10s} {'ops/s':>10s}")
    for name, mean, ops in rows:
        print(f"{name:46s} {mean * 1e6:10.2f} {ops:10.0f}")

    print("\n-- 8 线程并发（db_lock 串行效应）--")
    for name, fn in (
        ("classify_qa_conclusion", lambda: classify_qa_conclusion("completed", QA_PASS)),
        ("_parse_ts", lambda: guard._parse_ts("2026-11-11 10:09:37")),
        ("find_running_downstream(DB)", lambda: guard.find_running_downstream(
            REPO, ISSUE, "coding", SCENE, NODES, exclude_seq=0)),
    ):
        w1, ops1 = bench(fn, 4000, threads=1)
        w8, ops8 = bench(fn, 4000, threads=8)
        print(f"{name:32s} 1 线程 {ops1:9.0f} ops/s | 8 线程 {ops8:9.0f} ops/s "
              f"| 加速比 {ops8 / ops1:5.2f}x")

    print("\n-- 写路径（DB commit 主导）--")
    def _one_write():
        guard.record_skip(REPO, ISSUE, "coding", "duplicate_key:1", detail="target=coding")

    mean, ops = bench(_one_write, 300)
    print(f"{'event_skipped 单行写入(含 db_lock)':46s} {mean * 1e6:10.2f} {ops:10.0f}")


if __name__ == "__main__":
    main()