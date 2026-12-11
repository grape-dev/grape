"""S4 性能基准：本批增量热路径（#3584 选引擎 / #3564 认领优先级闸 / 轮转池 / SWR 占位）。
全部用内存 sqlite + 合成数据，不碰生产库、不发网络请求。
用法：cd /root/grape-oss && .venv/bin/python scripts/perf_batch_20261124.py
"""
import json, os, random, sqlite3, statistics, sys, threading, time

os.environ.setdefault("GRAPE_PIPELINE_MODE", "legacy")
sys.path.insert(0, "/root/grape-oss")

from src.domains.runtime.engine import engine_select as es


def pct(xs, p):
    xs = sorted(xs)
    k = min(len(xs) - 1, int(round((p / 100.0) * (len(xs) - 1))))
    return xs[k]


def bench(fn, n=200, warm=20):
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000.0)
    return dict(mean=round(statistics.fmean(ts), 3), p50=round(pct(ts, 50), 3),
                p95=round(pct(ts, 95), 3), max=round(max(ts), 3))


def make_db(engines, tasks):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    c = conn.cursor()
    c.execute("""CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, runtime_id INTEGER,
                 status TEXT, engine_priorities TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
                 created_at TEXT DEFAULT '', pool_tag TEXT DEFAULT '', repo_key TEXT DEFAULT '',
                 user_id INTEGER DEFAULT 0)""")
    c.execute("""CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, probe_status TEXT,
                 credential_id INTEGER, installed INTEGER, healthy INTEGER,
                 worker_version TEXT, max_concurrent INTEGER)""")
    c.execute("CREATE TABLE runtime_health_scores (runtime_id INTEGER, score REAL, updated_at TEXT)")
    c.execute("CREATE INDEX idx_agent_tasks_runtime_status ON agent_tasks(runtime_id, status)")
    for i in range(engines):
        c.execute("INSERT INTO agent_runtimes VALUES (?,?,?,?,?,?,?)",
                  (100 + i, "ok", 1, 1, 1, "1.0.0", 8))
    rows = []
    for k in range(tasks):
        rows.append((f"t{k}", 100 + random.randrange(engines), "queued", "", "", "", "", "", 0))
        if k % 2 == 0:
            rows[-1] = (rows[-1][0], rows[-1][1], "running", "", "", "", "", "", 0)
    c.executemany("INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return conn


def install_db(conn):
    lock = threading.Lock()
    es._db = lambda: (conn, lock)


def main():
    out = {}
    conn = make_db(engines=8, tasks=20000)
    install_db(conn)
    ids8 = [100 + i for i in range(8)]
    ids16 = [100 + i for i in range(16)]
    out["engine_loads_8eng_20k_tasks_ms"] = bench(lambda: es._engine_loads(ids8), n=300)
    conn16 = make_db(engines=16, tasks=20000)
    install_db(conn16)
    out["engine_loads_16eng_20k_tasks_ms"] = bench(lambda: es._engine_loads(ids16), n=300)

    # _pick_decision：order 规则（负载并列 → 走轮转分桶）
    cand2 = [{"runtime_id": 100, "priority": 1, "load": 0}, {"runtime_id": 101, "priority": 1, "load": 0}]
    cand8 = [{"runtime_id": 100 + i, "priority": 1, "load": 0} for i in range(8)]
    out["pick_decision_2cand_ms"] = bench(lambda: es._pick_decision(cand2, repo_key="o/r", agent_type="coding",
                                                                    scene_id="s1", scope="scene"), n=300)
    out["pick_decision_8cand_ms"] = bench(lambda: es._pick_decision(cand8, repo_key="o/r", agent_type="coding",
                                                                    scene_id="s1", scope="scene"), n=200)

    # 轮转池：单线程吞吐 + 8 线程争用 + 桶上限淘汰
    es._PICK_ROTATION_POOL.reset()
    t0 = time.perf_counter()
    for i in range(20000):
        es._PICK_ROTATION_POOL.advance(("o/r", "coding", "s1", (100, 101)))
    dt = time.perf_counter() - t0
    out["rotation_advance_ops_per_sec_1thread"] = int(20000 / dt)

    es._PICK_ROTATION_POOL.reset()
    def worker(n):
        for i in range(5000):
            es._PICK_ROTATION_POOL.advance(("o/r", "coding", f"s{i%32}", (100, 101, 102, 103)))
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    t0 = time.perf_counter()
    for t in ths: t.start()
    for t in ths: t.join()
    dt = time.perf_counter() - t0
    out["rotation_advance_ops_per_sec_8thread"] = int(40000 / dt)

    es._PICK_ROTATION_POOL.reset()
    t0 = time.perf_counter()
    for i in range(6000):
        es._PICK_ROTATION_POOL.advance(("o/r", "coding", f"bucket{i}", (i, i + 1)))
    dt = time.perf_counter() - t0
    out["rotation_pool_6000_buckets_ms"] = round(dt * 1000, 1)
    out["rotation_pool_bucket_cap"] = es._ROTATION_POOL_MAX_BUCKETS
    out["rotation_pool_retained_after_6000"] = len(es._PICK_ROTATION_POOL._seqs)

    # 认领优先级闸的单次判定查询量（静态计数：每候选 4 条 SQL 口径）
    out["claim_priority_guard_sql_per_task"] = {
        "baseline(no priorities)": 2,  # _table_columns + SELECT task row
        "with 2 lower-priority candidates": 2 + 2 * 4,
        "with 8 lower-priority candidates": 2 + 8 * 4,
        "note": "每候选 = agent_runtimes(1) + worker_version(1) + max_concurrent(1) + _real_active_count(1)；"
                "另含 _check_pool_engines_reachable 与 is_healthy(force_refresh=True) 两次现算",
    }

    # SWR 占位开销（#3356）：key 构造 + singleflight claim/release
    try:
        from src.domains.mgmt.routes import repos as rp
        key = rp._member_refresh_key(1, ["github", "gitcode"])
        def swr_cycle():
            ev = rp._claim_member_refresh(key)
            if ev is not None:
                rp._release_member_refresh(key, ev)
        out["swr_singleflight_claim_release_ms"] = bench(swr_cycle, n=500)
    except Exception as e:
        out["swr_singleflight_claim_release_ms"] = {"error": str(e)}

    print(json.dumps(out, ensure_ascii=False, indent=1))
    json.dump(out, open("/root/.hermes/state/perf-batch-20261124.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()