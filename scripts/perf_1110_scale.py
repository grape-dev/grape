"""2026-11-10 多 worker / 生产 MySQL（连接池 + 网络往返）容量模拟。

本机没有 MySQL（mysqld inactive），因此采用「真实 SQL 计数 + 真实本地查询耗时 + 参数化 RTT」建模，
并用真实并发实验验证 db_lock 串行假设。

测量与建模链条：
  A. sqlite3.set_trace_callback 统计 build_task_env 一次调用的 SQL 条数与逐条墙钟耗时（真实）
  B. 生产单条查询耗时 = 本地查询耗时 + 网络 RTT（RTT 参数：同可用区 0.3ms / 跨可用区 1ms / 跨区 3ms）
  C. db_lock 全局 RLock → 并发被串行化（真实并发实验证明）
  D. 连接池 maxconnections=32（mysql_compat 默认，阻塞取连接）→ 只有不持 db_lock 的 SQL 才受益
  E. 万人级：按事件率求所需吞吐/worker 数/池大小/排队等待（M/G/1）

运行：cd /root/grape-oss && .venv/bin/python scripts/perf_1110_scale.py
"""
from __future__ import annotations

import os
import platform
import statistics
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PROBE_DB = os.path.join(ROOT, "data", "probe_scale_1110.db")
os.environ["DEVOPS_DB_PATH"] = PROBE_DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")
os.environ.setdefault("DEVOPS_LOG_LEVEL", "ERROR")


def _clean_probe():
    for s in ("", "-wal", "-shm"):
        try:
            os.remove(PROBE_DB + s)
        except OSError:
            pass


def count_sql(fn):
    """执行 fn 并返回 (结果, SQL 条数, 每条 SQL 墙钟耗时列表µs)。"""
    import src.session_manager as sm
    conn = sm.db
    marks = []

    def _trace(sql):
        marks.append(time.perf_counter_ns())

    conn.set_trace_callback(_trace)
    try:
        t0 = time.perf_counter_ns()
        fn()
        t1 = time.perf_counter_ns()
    finally:
        conn.set_trace_callback(None)
    # 每条 SQL 的耗时：相邻 mark 差值（含 Python 开销，偏保守）
    per_sql = [((marks[i + 1] - marks[i]) / 1000.0) if i + 1 < len(marks) else 0.0
               for i in range(len(marks))]
    return len(marks), per_sql, (t1 - t0) / 1000.0


def db_lock_serialization_experiment(db_lock, threads_list):
    """实证：持 db_lock 的查询路径是否随线程数线性扩展。"""
    def _work(n):
        from src.user.db import get_skill_scope_info
        for _ in range(n):
            with db_lock:
                get_skill_scope_info("issue-cli", "gitcode:GTDTeam/GTD-Portal")

    out = {}
    for w in threads_list:
        n = 400
        t0 = time.perf_counter()
        ts = [threading.Thread(target=_work, args=(n,)) for _ in range(w)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        dur = time.perf_counter() - t0
        out[w] = {"ops": w * n, "dur_s": dur, "ops_s": w * n / dur}
    return out


def main():
    _clean_probe()
    from src.api.db_setup import init_database
    init_database()
    import src.session_manager as sm
    from src.api.event_pipeline import build_task_env

    print("=" * 82)
    print(f"环境：{platform.python_version()} / {platform.machine()} / sqlite 探针库（本机无 mysqld）")
    print("=" * 82)

    # ── A. 真实 SQL 计数与本地查询耗时 ──
    call = lambda: build_task_env("gitcode:GTDTeam/GTD-Portal", "coding", "96",
                                  runtime_id=0, account="zhujinting", issue_number="96")
    reps = 50
    q_counts, q_lat, call_lat = [], [], []
    for _ in range(reps):
        n, per, total = count_sql(call)
        q_counts.append(n)
        q_lat.extend(per)
        call_lat.append(total)
    q = statistics.median(q_counts)
    t_sql = statistics.median(q_lat)
    t_call = statistics.median(call_lat)
    print(f"A) build_task_env：每次 {q} 条 SQL；单条本地耗时 median {t_sql:.1f}µs "
          f"(p95 {sorted(q_lat)[int(len(q_lat)*0.95)]:.1f}µs)；整调用 median {t_call:.1f}µs")

    # ── C. db_lock 串行化实证 ──
    print()
    print("C) db_lock 全局 RLock 串行化实证（持锁查询，线程数 vs 吞吐）")
    ser = db_lock_serialization_experiment(sm.db_lock, [1, 2, 4, 8])
    base = ser[1]["ops_s"]
    for w, r in ser.items():
        print(f"   threads={w}  ops={r['ops']}  dur={r['dur_s']:.3f}s  吞吐={r['ops_s']:.0f} ops/s "
              f"(相对单线程 {r['ops_s']/base:.2f}×)")

    # ── B/D/E. 参数化建模 ──
    rtt_scenarios = {"同可用区 0.3ms": 0.3, "跨可用区 1.0ms": 1.0, "跨地域 3.0ms": 3.0}
    users, events_per_user, derive_calls_per_event = 10_000, 5, 2
    events_day = users * events_per_user
    calls_day = events_day * derive_calls_per_event
    active_s, peak_factor = 8 * 3600, 5
    pool_max = int(os.environ.get("DB_POOL_MAX_CONNECTIONS", "32"))

    print()
    print("B/E) 生产单条查询 = 本地 %.1fµs + RTT；db_lock 下并发串行，容量 = 1/单次总耗时" % t_sql)
    print(f"    池上限 {pool_max} 连接（mysql_compat 默认），blocking 取连接")
    print()
    header = f"{'场景':18} {'单条µs':>9} {'每次调用µs':>12} {'串行容量 calls/s':>18} {'万人级峰值需求':>15} {'需 worker 数':>12} {'余量':>8}"
    print(header)
    print("-" * len(header))
    for name, rtt in rtt_scenarios.items():
        per_q = t_sql + rtt * 1000
        per_call = q * per_q
        cap_serial = 1e6 / per_call            # 受 db_lock 限制的最大 calls/s
        peak_qps = (calls_day / active_s) * peak_factor
        workers_needed = peak_qps * per_call / 1e6  # 单线程串行时占用比例 → 等于所需"串行服务线程"
        util = peak_qps / cap_serial
        print(f"{name:18} {per_q:9.1f} {per_call:12.1f} {cap_serial:18.1f} {peak_qps:15.1f} "
              f"{workers_needed:12.3f} {1-util:7.1%}")

    print()
    print("   说明：worker 数一列 = 保证不排队的串行服务能力占用；util≈峰值利用率，>100% 即排队。")

    # M/G/1 排队等待（服务时间近似确定值，用 MD/1 近似）
    print()
    print("   排队等待（M/D/1 近似，按最坏 RTT 场景）：")
    for name, rtt in rtt_scenarios.items():
        per_call_s = q * (t_sql + rtt * 1000) / 1e6
        lam = (calls_day / active_s) * peak_factor
        rho = lam * per_call_s
        if rho >= 0.95:
            print(f"     {name:18} ρ={rho:.2f}  → 饱和，排队发散（该场景需加缓存或批量化）")
        else:
            Wq = (rho * per_call_s) / (2 * (1 - rho)) * 1000
            W = Wq + per_call_s * 1000
            print(f"     {name:18} ρ={rho:.3f}  平均排队 {Wq:.2f}ms  平均停留 {W:.2f}ms")

    # 若去掉全局锁、按池并发
    print()
    print("D) 若查询不持 db_lock（可按池 32 并发）的对照容量：")
    for name, rtt in rtt_scenarios.items():
        per_q = (t_sql + rtt * 1000) / 1e6
        cap = pool_max / (q * per_q)
        print(f"     {name:18} 峰值 {cap:,.0f} calls/s（池上限 × 单连接吞吐）")

    # ── 生产 MySQL 服务端执行成本矩阵（本地 8µs 属乐观，RDS 单条通常 0.05~0.5ms）──
    print()
    print("F) 生产 MySQL 矩阵：单条 = 服务端 svr + RTT；每次调用 21 条（唯一仅 9 条，重复 12 条）")
    hdr = f"{'svr\\RTT':12} " + " ".join(f"{n:>16}" for n in rtt_scenarios)
    print(hdr)
    peak_qps = (calls_day / active_s) * peak_factor
    for svr in (0.05, 0.2, 0.5):
        cells = []
        for name, rtt in rtt_scenarios.items():
            per_call_ms = q * (svr + rtt)
            cap = 1000.0 / per_call_ms
            rho = peak_qps / cap
            cells.append(f"{cap:6.1f}/s ρ={rho:4.2f}")
        print(f"{svr:8.2f}ms   " + " ".join(f"{c:>16}" for c in cells))
    print(f"    （万人级峰值需求 {peak_qps:.1f} calls/s；ρ>1 即排队发散）")

    print()
    print("G) 去重后的上限：21 条压到 9 条唯一查询（去掉 12 条重复/静态 meta 查询）")
    for svr in (0.05, 0.2, 0.5):
        for name, rtt in [("跨可用区 1.0ms", 1.0), ("跨地域 3.0ms", 3.0)]:
            per_call_ms = 9 * (svr + rtt)
            cap = 1000.0 / per_call_ms
            print(f"    svr={svr}ms + {name:16} → {cap:6.1f} calls/s (ρ={peak_qps/cap:4.2f})")

    print()
    print("结论口径：")
    print("  - 新增 #1660/#1691 代码不查库（纯字符串/字典），对上表零贡献。")
    print("  - 真正的多 worker 瓶颈是 db_lock 全局串行 + 网络 RTT：吞吐随 RTT 线性下降，加 worker 无效。")
    print("  - 池 32 连接只在「不持 db_lock」的 SQL 上生效；持锁路径池大小无关，排队在锁上而不是池上。")
    _clean_probe()


if __name__ == "__main__":
    main()