"""MR !3108 Issue #5166: 同事务终态写锁冲突率基准（本地 sqlite 模拟）。

方法：单文件 sqlite（WAL off，模拟单写者锁语义）承载终态表；N 线程（默认
8/16/32，CLI 可调）经 barrier 同相位并发执行同一条终态 UPDATE（不同任务 id 行 +
同一收敛哨兵行，BEGIN IMMEDIATE 事务，busy_timeout=0 使冲突显形），统计
SQLITE_BUSY 冲突率与冲突时刻分布；再按退避参数网格（attempts/base/max/jitter
全部 CLI 参数化）测残余失败率。网格组与轮数 CLI 可调，默认为 evidence-v2 文档
定案网格。

环境如实标注：本地 sqlite 模拟，非生产 MySQL；sqlite 单写者锁语义是冲突
下界偏严的近似。

用法示例：
    python cascade_retry_bench.py                 # 默认网格（见 GRID）
    python cascade_retry_bench.py --groups 5,0.05,1.0,0.5 --threads 8,16,32 --rounds 20
    python cascade_retry_bench.py --db /path/x.sqlite --out /path/raw.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import tempfile
import threading
import time

# 定案网格（attempts/base/max/jitter）：当前旧值 + 定案候选 + 邻近对照组。
GRID = [
    (3, 0.05, 0.5, 0.25),   # 当前线上值
    (3, 0.05, 0.5, 0.5),
    (4, 0.05, 0.5, 0.5),
    (5, 0.05, 1.0, 0.5),    # 定案候选
    (3, 0.1, 1.0, 0.5),
]
THREAD_COUNTS = (8, 16, 32)
ROUNDS = 20


def setup(db: str) -> None:
    if os.path.exists(db):
        os.remove(db)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE task_final (task_id TEXT PRIMARY KEY, status TEXT)")
    conn.execute("CREATE TABLE converge_sentinel (k INTEGER PRIMARY KEY, v INTEGER)")
    conn.execute("INSERT INTO converge_sentinel VALUES (1, 0)")
    conn.commit()
    conn.close()


def one_attempt(db: str, task_id: str, retries: int, base: float, maxd: float,
                jitter: float):
    """模拟 cascade 同事务终态写入：改自己行+哨兵行，同事务提交。返回
    (ok, attempts_used, total_backoff_s)。busy_timeout=0 → 锁冲突立刻报错，
    由指数退避+抖动重试兜。"""
    delay_total = 0.0
    for attempt in range(1, retries + 1):
        try:
            conn = sqlite3.connect(db, timeout=0.0)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO task_final VALUES (?, 'completed')",
                         (task_id,))
            conn.execute("UPDATE converge_sentinel SET v = v + 1 WHERE k = 1")
            conn.commit()
            conn.close()
            return True, attempt, delay_total
        except sqlite3.OperationalError:
            try:
                conn.close()
            except Exception:
                pass
            d = base * (2 ** (attempt - 1))
            if maxd:
                d = min(d, maxd)
            if jitter:
                d *= 1 + random.uniform(-jitter, jitter)
            d = max(d, 0)
            delay_total += d
            time.sleep(d)
    return False, retries, delay_total


def run_phase(db: str, n_threads: int, retries: int, base: float, maxd: float,
              jitter: float):
    """一组同相位并发：barrier 拉齐后同时终态写入。返回统计 dict。"""
    setup(db)
    barrier = threading.Barrier(n_threads)
    fails = [0]
    total_delay = [0.0]

    def worker(i: int):
        barrier.wait()  # 同相位：终态回报同时到达
        ok, _att, d = one_attempt(db, f"t{i}", retries, base, maxd, jitter)
        if not ok:
            fails[0] += 1
        total_delay[0] += d

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    t0 = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    dur = time.perf_counter() - t0
    return {
        "fail_rate": round(fails[0] / n_threads, 4),
        "fails": fails[0],
        "total_threads": n_threads,
        "wall_seconds": round(dur, 4),
        "mean_backoff_s": round(total_delay[0] / n_threads, 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--groups", default="",
                    help="分号组列表 'a,b,c,d;a,b,c,d'（attempts/base/max/jitter）；"
                         "缺省用内置定案网格")
    ap.add_argument("--threads", default=",".join(str(t) for t in THREAD_COUNTS))
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--db", default=os.path.join(tempfile.gettempdir(),
                                                 "cascade_bench.sqlite"))
    ap.add_argument("--out", default=os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "cascade_retry_raw.json"))
    args = ap.parse_args()

    groups = ([tuple(float(x) for x in g.split(",")) for g in args.groups.split(";")
               if g] if args.groups else GRID)
    groups = [(int(a), b, c, d) for a, b, c, d in groups]
    threads = [int(t) for t in args.threads.split(",") if t]

    result = {
        "meta": {
            "rounds_per_group": args.rounds,
            "groups": [list(g) for g in groups],
            "threads": threads,
            "env": "local sqlite, busy_timeout=0, barrier-synchronized same-phase",
            "db_path_policy": "tempfile.gettempdir() default; override via --db",
        },
        "no_retry_conflict": {},
        "grid": {},
    }
    for n in threads:
        rates = []
        for _ in range(args.rounds):
            r = run_phase(args.db, n, retries=1, base=0.0, maxd=0.0, jitter=0.0)
            rates.append(r["fails"])
        result["no_retry_conflict"][str(n)] = {
            "conflict_rate": round(sum(rates) / (args.rounds * n), 4),
            "conflicted_sum": sum(rates),
            "total_threads": n,
            "rounds": args.rounds,
        }
    for g in groups:
        key = "/".join(str(x) for x in g)
        result["grid"][key] = {}
        for n in threads:
            fails = []
            for _ in range(args.rounds):
                r = run_phase(args.db, n, retries=int(g[0]), base=g[1],
                              maxd=g[2], jitter=g[3])
                fails.append(r["fails"])
            result["grid"][key][str(n)] = {
                "fail_rate": round(sum(fails) / (args.rounds * n), 4),
                "fails_sum": sum(fails),
                "rounds": args.rounds,
            }
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
