"""MR !3108 Issue #5166: 同事务终态写锁冲突率基准（本地 sqlite 模拟）。

方法：单文件 sqlite（WAL off，模拟单写者锁语义）承载终态表；N 线程（8/16/32）
同相位并发执行同一条终态 UPDATE（不同任务 id 行 + 同一收敛哨兵行，BEGIN IMMEDIATE
事务，busy_timeout=0 使冲突显形），统计 SQLITE_BUSY 冲突率与冲突时刻分布。
再模拟退避（base/max/jitter）下的重试成功率，验证 3 次尝试是否覆盖冲突窗口。
环境如实标注：本地 sqlite 模拟，非生产 MySQL。
"""
import sqlite3
import threading
import time
import random
import json

DB = "/root/.hermes/cache/scratch/cascade_bench.sqlite"


def setup():
    import os
    if os.path.exists(DB):
        os.remove(DB)
    conn = sqlite3.connect(DB)
    conn.execute("CREATE TABLE task_final (task_id TEXT PRIMARY KEY, status TEXT)")
    conn.execute("CREATE TABLE converge_sentinel (k INTEGER PRIMARY KEY, v INTEGER)")
    conn.execute("INSERT INTO converge_sentinel VALUES (1, 0)")
    conn.commit()
    conn.close()


def one_attempt(task_id, retries=0, base=0.0, maxd=0.0, jitter=0.0):
    """模拟 cascade 同事务终态写入：改自己行+哨兵行，同事务提交。返回
    (ok, attempts_used)。busy_timeout=0 → 锁冲突立刻报错，由退避重试兜。"""
    delay = 0.0
    for attempt in range(1, retries + 1):
        try:
            conn = sqlite3.connect(DB, timeout=0.0)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO task_final VALUES (?, 'completed')", (task_id,))
            conn.execute("UPDATE converge_sentinel SET v = v + 1 WHERE k = 1")
            conn.commit()
            conn.close()
            return True, attempt, delay
        except sqlite3.OperationalError:
            try:
                conn.close()
            except Exception:
                pass
            # exponential backoff with jitter
            d = min(maxd, base * (2 ** (attempt - 1))) if attempt > 1 else base
            if maxd and d > maxd:
                d = maxd
            d = d * (1 + random.uniform(-jitter, jitter)) if jitter else d
            delay += max(d, 0)
            time.sleep(max(d, 0))
    return False, retries, delay


results = {}
for n_threads in (8, 16, 32):
    # Phase A: no retry, same-instant start (相拉齐 = 同相位锁风暴)
    setup()
    barrier = threading.Barrier(n_threads)
    conflicts = [0]

    def worker(i):
        barrier.wait()  # 同相位：终态回报同时到达
        ok, att, _ = one_attempt(f"t{i}", retries=1, base=0.0)
        if not ok:
            conflicts[0] += 1

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    t0 = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    dur = time.perf_counter() - t0

    # Phase B: with designed backoff (3 attempts, 0.05 base, 0.5 max, 0.25 jitter)
    setup()
    barrier = threading.Barrier(n_threads)
    fails = [0]
    total_delay = [0.0]

    def worker2(i):
        barrier.wait()
        ok, att, d = one_attempt(f"t{i}", retries=3, base=0.05, maxd=0.5, jitter=0.25)
        if not ok:
            fails[0] += 1
        total_delay[0] += d

    ts = [threading.Thread(target=worker2, args=(i,)) for i in range(n_threads)]
    t0 = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    dur2 = time.perf_counter() - t0

    results[f"threads_{n_threads}"] = {
        "conflict_rate_no_retry": round(conflicts[0] / n_threads, 4),
        "conflicted": conflicts[0],
        "total_threads": n_threads,
        "with_backoff_fail_rate": round(fails[0] / n_threads, 4),
        "with_backoff_fails": fails[0],
        "backoff_wall_seconds": round(dur2, 4),
        "mean_retry_delay_s": round(total_delay[0] / n_threads, 4),
    }

print(json.dumps(results, indent=2))
with open("/root/wt-mr3108/evidence-v2/cascade_retry_raw.json", "w") as f:
    json.dump(results, f, indent=2)
