"""本批性能基准 + 万人级折算（手工运行，非 pytest）。

用法：cd /root/grape-oss && .venv/bin/python tests/test_batch_20261117b_perf.py
"""
import os
import sqlite3
import statistics
import sys
import threading
import time

REPO = "/root/grape-oss"
sys.path.insert(0, REPO)

from src.domains.runtime.routes import pipeline as P
from src.domains.runtime.pipeline import event_pipeline as EP

REPO_KEY = "acme-org/demo-portal"
ROUNDS = 200


def db(n, cols=True):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    c = conn.cursor()
    ddl = ("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
           "issue_number INTEGER, title TEXT")
    ddl += ", title_fetched_at TEXT DEFAULT '')" if cols else ")"
    c.execute(ddl)
    for i in range(1, n + 1):
        c.execute("INSERT INTO issue (repo_key, issue_number, title, %s) VALUES (?,?,?,?)"
                  % ("title_fetched_at" if cols else "title"),
                  ((REPO_KEY, i, "push", str(int(time.time()))) if cols
                   else (REPO_KEY, i, "push")))
    conn.commit()
    return conn


EP._vcs_get_issue = lambda rk, num, client=None, timeout=None: (
    time.sleep(0.0001), ("exists", {"title": ""}))[1]
EP._resolve_issue_read_token = lambda rk: "tok"
EP._build_issue_read_client = lambda rk, t: object()


def stats(label, samples):
    samples = sorted(samples)
    mean = statistics.fmean(samples)
    p50 = samples[len(samples) // 2]
    p95 = samples[int(len(samples) * 0.95) - 1]
    print(f"  {label:38} mean={mean*1000:7.2f}ms p50={p50*1000:7.2f}ms "
          f"p95={p95*1000:7.2f}ms n={len(samples)}")
    return mean, p95


print("=== 1 热请求：96 条已标记新鲜（0 外呼）")
conn = db(97)
P._rt_db = conn
tm = {"#%d" % i: "push" for i in range(1, 98)}
ids = ["#%d" % i for i in range(1, 98)]
samples = []
for _ in range(ROUNDS):
    t0 = time.perf_counter()
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], tm, ids, {}, window_size=97)
    samples.append(time.perf_counter() - t0)
hot_mean, hot_p95 = stats("热请求（97 窗口 / 全新鲜标记）", samples)

print("=== 2 热请求：窗口 10（当前页典型值）")
samples = []
for _ in range(ROUNDS):
    t0 = time.perf_counter()
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], tm, ids, {}, window_size=10)
    samples.append(time.perf_counter() - t0)
hot10_mean, hot10_p95 = stats("热请求（窗口 10）", samples)

print("=== 3 冷请求本地成本（不含网络，桩立即返回空）")
P._TITLE_NEG_CACHE.clear()
c = conn.cursor()
c.execute("UPDATE issue SET title_fetched_at=''")
conn.commit()
samples = []
for i in range(30):
    c.execute("UPDATE issue SET title_fetched_at=''")
    conn.commit()
    t0 = time.perf_counter()
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], tm, ids, {}, window_size=97)
    samples.append(time.perf_counter() - t0)
cold_mean, cold_p95 = stats("冷请求本地部分（97 条，网络不计）", samples)

print("=== 4 8 线程并发吞吐（db_lock 串行效应）")
results = {}


def worker(k):
    local = []
    for _ in range(20):
        t0 = time.perf_counter()
        P._backfill_window_titles(REPO_KEY, [REPO_KEY], tm, ids, {}, window_size=10)
        local.append(time.perf_counter() - t0)
    results[k] = local


t0 = time.perf_counter()
ths = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
[t.start() for t in ths]
[t.join() for t in ths]
total = time.perf_counter() - t0
allv = [v for vs in results.values() for v in vs]
print(f"  8 线程 × 20 次 窗口10：总耗时={total:.2f}s 单次均值={statistics.fmean(allv)*1000:.2f}ms "
      f"吞吐={len(allv)/total:.1f} req/s")

print("=== 5 万人级折算（假设显式列出）")
USERS = 10000
OPENS_PER_USER_DAY = 8
PEAK_FACTOR = 10
req_day = USERS * OPENS_PER_USER_DAY
print(f"  假设：1 万用户 × 每天打开流水线 {OPENS_PER_USER_DAY} 次 = {req_day} 次/天")
print(f"  假设：峰值系数 ×{PEAK_FACTOR}（工作时间 8h 集中）")
print(f"  热请求 p95={hot_p95*1000:.2f}ms → 日 CPU 累计 {req_day*hot_p95:.1f}s "
      f"= {100*req_day*hot_p95/86400:.3f}% 单核")
print(f"  峰值 QPS={req_day*PEAK_FACTOR/86400:.2f} → 需 "
      f"{req_day*PEAK_FACTOR/86400*hot_p95/0.1:.2f} 核（按 10% 单核占用计）")
print(f"  冷请求（首屏）p95={cold_p95*1000:.2f}ms 本地 + 上游 ≤ deadline 4s")
print(f"  老实现对照：97 条串行 × 0.22~0.44s/条 = "
      f"{97*0.22:.1f}~{97*0.44:.1f}s/次（issue 实测 22~37s）")
print(f"  新实现：本地 {cold_p95*1000:.2f}ms + 上游封顶 4s（并发 8）→ 冷请求上限约 "
      f"{4 + cold_p95:.2f}s，热请求 {hot_p95*1000:.0f}ms")

print("=== 6 缓存上限（有界性）")
P._TITLE_NEG_CACHE.clear()
for i in range(P._TITLE_NEG_CACHE_MAX + 500):
    P._title_neg_cache_put(("r", i), time.time())
print(f"  写入 {P._TITLE_NEG_CACHE_MAX + 500} 条后缓存条目数={len(P._TITLE_NEG_CACHE)} "
      f"（上限 {P._TITLE_NEG_CACHE_MAX}）")
conn.close()