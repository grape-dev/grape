"""Perf bench for 2026-11-17 increment (local micro-bench + 10k-user projection).

Run: .venv/bin/python tests/test_batch_20261117_perf.py
"""
import json
import os
import statistics
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import a2a_terminal_guard as tg
from src.kernel import category as C
from src.kernel import tags as T

TAGS_JSON = json.dumps([{"name": "自动化", "source": "auto"},
                        {"name": "部署", "source": "auto"},
                        {"name": "我的标签", "source": "manual"}], ensure_ascii=False)
DICT = {"it-rd": {"id": 11, "level": 1},
        "ai-app": {"id": 112, "level": 2, "parent_id": 11}}
STATE_INPUT = (["needs-human"], ["载体 PR #917"],
               {917: ["needs-human-terminal: qa-r3\nCONFLICT_SCOPE=intersect\n"]}, 0, {})


def bench(fn, n=300, warmup=20):
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1e6)  # µs
    samples.sort()
    return {"mean": statistics.fmean(samples), "p50": samples[len(samples) // 2],
            "p95": samples[int(len(samples) * 0.95)]}


def bench_threads(fn, threads=8, per_thread=200):
    errors = []
    def worker():
        try:
            for _ in range(per_thread):
                fn()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=worker) for _ in range(threads)]
    t0 = time.perf_counter()
    for t in ts: t.start()
    for t in ts: t.join()
    elapsed = time.perf_counter() - t0
    return threads * per_thread / elapsed, errors


def main():
    print("== 微基准（µs，n=300）")
    cases = {
        "#2761 parse_tags(JSON 3 项)": lambda: T.parse_tags(TAGS_JSON),
        "#2761 parse_tags(旧逗号串)": lambda: T.parse_tags("通用开发,Iac开发"),
        "#2761 encode_tags(3 项)": lambda: T.encode_tags(T.parse_tags(TAGS_JSON)),
        "#2761 merge_tags(manual+auto)": lambda: T.merge_tags(TAGS_JSON, [{"name": "x", "source": "auto"}]),
        "#2761 lookup_slug 一级": lambda: C.lookup_slug(DICT, "it-rd"),
        "#2761 resolve_category(未命中)": lambda: C.resolve_category_slugs({"category_l1": "nope"}, DICT),
        "#2816 evaluate_terminal_state(命中)": lambda: tg.evaluate_terminal_state(*STATE_INPUT),
        "#2816 evaluate_terminal_state(干净单)": lambda: tg.evaluate_terminal_state(["bug"], ["载体 PR #930"], {930: []}),
    }
    results = {}
    for name, fn in cases.items():
        r = bench(fn)
        results[name] = r
        print(f"   {name:38s} mean={r['mean']:8.1f} p50={r['p50']:8.1f} p95={r['p95']:8.1f}")

    print("\n== 派发链路守卫开销（VCS 打桩，60s 缓存生效）")
    tg.clear_cache()
    tg._fetch_vcs_state = lambda *a, **k: {           # 打桩：不发网络
        "available": True, "labels": ["needs-human"], "issue_texts": ["载体 PR #917"],
        "carrier_comments": {917: ["needs-human-terminal: x\n"]}, "effective_pr": 0,
        "manual_override": {}}
    tg.mark_issue_manual = lambda *a, **k: "awaiting_input"
    tg._record_skip = lambda *a, **k: "detail"
    r_cached = bench(lambda: tg.guard_terminal_dispatch("acme-org/demo-portal", 1, "coding"), n=200)
    print(f"   守卫命中(cache hit)          mean={r_cached['mean']:8.1f} p95={r_cached['p95']:8.1f}")
    r_miss = []
    for _ in range(50):
        tg.clear_cache()
        t0 = time.perf_counter()
        tg.guard_terminal_dispatch("acme-org/demo-portal", 1, "coding")
        r_miss.append((time.perf_counter() - t0) * 1e6)
    r_miss.sort()
    print(f"   守卫命中(cache miss,桩取数)   mean={statistics.fmean(r_miss):8.1f} "
          f"p95={r_miss[int(len(r_miss)*0.95)]:8.1f}")

    print("\n== 8 线程并发（吞吐 ops/s）")
    for name, fn in (("#2761 parse_tags", lambda: T.parse_tags(TAGS_JSON)),
                     ("#2816 evaluate_terminal_state", lambda: tg.evaluate_terminal_state(*STATE_INPUT))):
        thr, errs = bench_threads(fn)
        print(f"   {name:32s} {thr:9.0f} ops/s  errors={len(errs)}")

    print("\n== 万级折算（假设显式列出）")
    # 假设：1 万用户；日均活跃 30%；每用户每天 6 次场景/技能页面浏览（列表 20 条）+ 1.5 次派发
    users = 10000
    daily_active = 0.30
    list_views = 6 * daily_active * users          # 次/天
    rows_per_view = 20
    parses_per_day = list_views * rows_per_view
    per_parse = results["#2761 parse_tags(JSON 3 项)"]["mean"] / 1e6
    tag_cpu = parses_per_day * per_parse
    print(f"   列表读路径：{list_views:,.0f} 次/天 × {rows_per_view} 行 = {parses_per_day:,.0f} 次 parse_tags")
    print(f"              CPU = {tag_cpu:,.1f} s/天 = {tag_cpu/86400*100:.4f}% 单核占用")

    dispatches = 1.5 * daily_active * users
    guard_cpu = dispatches * results["#2816 evaluate_terminal_state(命中)"]["mean"] / 1e6
    print(f"   派发入口：{dispatches:,.0f} 次/天，守卫判定(命中) CPU = {guard_cpu:,.1f} s/天 "
          f"= {guard_cpu/86400*100:.4f}% 单核")
    # VCS 取数成本：桩取数不含网络，按真实假设（每请求 RTT 80ms，一次 miss 查 issue+PR ≈ 2 请求）
    rtt_ms, reqs = 80, 2
    miss_ratio = 0.10
    miss_days = dispatches * miss_ratio * (rtt_ms * reqs / 1000)
    print(f"   假设 RTT={rtt_ms}ms × {reqs} 请求/次 miss，{miss_ratio:.0%} 派发 miss："
          f"网络等待合计 {miss_days:,.0f} s/天（单次有 5s/请求、20s 总预算上限）")
    peak = 10
    print(f"   峰值折算(×{peak})：标签解析单核 {tag_cpu/86400*100*peak:.3f}%、守卫判定 {guard_cpu/86400*100*peak:.3f}%")

    print("\n== 结论")
    print("   纯 CPU 成本可忽略（<0.01% 单核）；真实成本在 VCS 取数（网络）与 event_skipped 写放大。")


if __name__ == "__main__":
    main()