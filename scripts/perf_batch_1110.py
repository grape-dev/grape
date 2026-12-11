"""2026-11-10 批性能基准（#1660 / #1691 未回退特性）。

测量项：
  1) src.repo_key.derive_repo_identity          —— 每次任务 env 组装都会走
  2) src.api.chat_session_env.chat_repo_env     —— chat / IM / VOD 每会话注入
  3) webhook._a2a_event_payload                 —— 每次 a2a 响应构造
  4) webhook._augment_a2a_dispatch_response      —— 每次 handoff 派发
  5) event_pipeline.build_task_env (含 DB 查询)   —— 对照组：真实成本在 DB 侧

隔离：独立 sqlite 探针库 data/probe_perf_1110.db，跑完删除。
运行：cd /root/grape-oss && .venv/bin/python scripts/perf_batch_1110.py
"""
from __future__ import annotations

import os
import statistics
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PROBE_DB = os.path.join(ROOT, "data", "probe_perf_1110.db")
os.environ["DEVOPS_DB_PATH"] = PROBE_DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")


def _clean_probe():
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(PROBE_DB + suffix)
        except OSError:
            pass


def _bench(fn, n: int, warmup: int = 1000):
    for _ in range(warmup):
        fn()
    samples = []
    t0 = time.perf_counter_ns()
    for _ in range(n):
        s = time.perf_counter_ns()
        fn()
        samples.append(time.perf_counter_ns() - s)
    total = time.perf_counter_ns() - t0
    samples.sort()
    return {
        "iterations": n,
        "mean_us": total / n / 1000.0,
        "p50_us": samples[len(samples) // 2] / 1000.0,
        "p95_us": samples[int(len(samples) * 0.95)] / 1000.0,
        "ops_per_s_single": n / (total / 1e9),
    }


def _concurrent(fn, threads: int, per_thread: int):
    def worker():
        for _ in range(per_thread):
            fn()
    t0 = time.perf_counter()
    ts = [threading.Thread(target=worker) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    dur = time.perf_counter() - t0
    return {"threads": threads, "total_ops": threads * per_thread,
            "duration_s": round(dur, 3), "throughput_ops_s": round(threads * per_thread / dur, 1)}


def main():
    _clean_probe()
    from src.api.db_setup import init_database
    init_database()

    from src.repo_key import derive_repo_identity
    from src.api.chat_session_env import chat_repo_env
    from src.api.routes.webhook import _a2a_event_payload, _augment_a2a_dispatch_response
    from src.api.event_pipeline import build_task_env

    cases = {
        "derive_repo_identity(repository+repo_key)":
            lambda: derive_repo_identity("GTDTeam/GTD-Portal", "gitcode:GTDTeam/GTD-Portal"),
        "derive_repo_identity(回退 repo_key)":
            lambda: derive_repo_identity("", "gitcode:GTDTeam/GTD-Portal"),
        "chat_repo_env(repo_key)":
            lambda: chat_repo_env("gitcode:GTDTeam/GTD-Portal"),
        "_a2a_event_payload":
            lambda: _a2a_event_payload(61889, "running", "coding", "#96"),
        "_augment_a2a_dispatch_response":
            lambda: _augment_a2a_dispatch_response({"status": "ok", "seq": 61889}, "coding", 96),
        "build_task_env(含 DB 查询, sqlite)":
            lambda: build_task_env("gitcode:GTDTeam/GTD-Portal", "coding", "96", runtime_id=0,
                                   account="zhujinting", issue_number="96"),
    }
    counts = {"build_task_env(含 DB 查询, sqlite)": 3000}

    print("=" * 78)
    print("单函数微基准（单线程，ns→µs）")
    print("=" * 78)
    print(f"{'case':46} {'mean':>9} {'p50':>9} {'p95':>9} {'ops/s':>11}")
    results = {}
    for name, fn in cases.items():
        n = counts.get(name, 200_000 if "derive" in name or "_a2a" in name or "_augment" in name else 100_000)
        r = _bench(fn, n, warmup=2000 if n > 50_000 else 200)
        results[name] = r
        print(f"{name:46} {r['mean_us']:9.3f} {r['p50_us']:9.3f} {r['p95_us']:9.3f} "
              f"{r['ops_per_s_single']:11.0f}")

    print()
    print("=" * 78)
    print("8 线程并发（纯 Python 函数受 GIL 约束，吞吐不代表多核扩展）")
    print("=" * 78)
    for name, fn in (("derive_repo_identity", cases["derive_repo_identity(repository+repo_key)"]),
                     ("_augment_a2a_dispatch_response", cases["_augment_a2a_dispatch_response"])):
        c = _concurrent(fn, 8, 50_000)
        print(f"{name:34} threads={c['threads']} ops={c['total_ops']} "
              f"dur={c['duration_s']}s throughput={c['throughput_ops_s']} ops/s")

    # ── 万人级容量折算 ──
    print()
    print("=" * 78)
    print("万人级容量折算")
    print("=" * 78)
    users = 10_000
    events_per_user_day = 5             # 假设：每人日均 5 个触发事件（issue/PR/评论）
    derive_calls_per_event = 2          # 入队 env + 失败快照/重派 各一次
    handoffs_per_day = 5_000            # 假设：每 10 个事件 1 次 a2a handoff
    active_seconds = 8 * 3600           # 业务时段 8h
    peak_factor = 5                     # 峰值/均值
    cpu_cores_assumed = 4

    events_day = users * events_per_user_day
    derive_calls_day = events_day * derive_calls_per_event
    derive_us = results["derive_repo_identity(repository+repo_key)"]["mean_us"]
    augment_us = results["_augment_a2a_dispatch_response"]["mean_us"]
    derive_cpu_s = derive_calls_day * derive_us / 1e6
    augment_cpu_s = handoffs_per_day * augment_us / 1e6
    avg_qps_derive = derive_calls_day / active_seconds
    peak_qps_derive = avg_qps_derive * peak_factor

    print(f"假设：{users} 活跃用户 × {events_per_user_day} 事件/天 = {events_day:,} 事件/天")
    print(f"      derive 调用 {derive_calls_per_event} 次/事件 → {derive_calls_day:,} 次/天")
    print(f"      a2a handoff {handoffs_per_day:,} 次/天；业务时段 {active_seconds//3600}h；峰值系数 {peak_factor}×")
    print(f"      CPU 核心假设 {cpu_cores_assumed} 核（单核占比换算）")
    print()
    print(f"derive_repo_identity: 日 CPU {derive_cpu_s:.3f} s  → 8h 均值占单核 "
          f"{derive_cpu_s/active_seconds*100:.5f}%，峰值 {derive_cpu_s*peak_factor/active_seconds*100:.5f}%")
    print(f"                       QPS：均值 {avg_qps_derive:.1f}/s，峰值 {peak_qps_derive:.1f}/s")
    print(f"_augment_a2a_dispatch_response: 日 CPU {augment_cpu_s:.4f} s → 峰值占单核 "
          f"{augment_cpu_s*peak_factor/active_seconds*100:.6f}%")
    print()
    bt = results["build_task_env(含 DB 查询, sqlite)"]
    bt_cpu_s = events_day * bt["mean_us"] / 1e6
    print(f"对照组 build_task_env（含 DB）：单次 {bt['mean_us']:.1f} µs → 日 CPU {bt_cpu_s:.1f} s "
          f"→ 8h 均值占单核 {bt_cpu_s/active_seconds*100:.2f}%，峰值 "
          f"{bt_cpu_s*peak_factor/active_seconds*100:.2f}%  （含 sqlite 查询，生产 MySQL 需另测）")
    print()
    print(f"结论口径：新增字符串派生的成本是 build_task_env 的约 "
          f"{bt['mean_us']/derive_us:.0f} 分之一，万人级可忽略；压力集中在 env 组装里的既有 DB 查询。")
    _clean_probe()


if __name__ == "__main__":
    main()