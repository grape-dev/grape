"""Issue #2261 性能基准与万人级压力估算（2026-11-13）。

测什么：
  §1 微基准：enqueue / get_row / claim_for_sending / mark_sent / counts /
     recent_undelivered / list_rows / claim_batch(50)
  §2 容量曲线：1k → 200k 行时各查询耗时 + EXPLAIN QUERY PLAN（看索引命中）
  §3 消费者吞吐：一次 run_once 处理 50 行的耗时、SQL 条数
  §4 并发入队：8 线程并发 enqueue 的吞吐（sqlite 写锁口径）
  §5 万人级折算：显式假设 + 容量占用 + 长期增长风险

跑法：
    cd /root/grape-oss && .venv/bin/python scripts/perf_20261113_2261.py

隔离：临时 sqlite 库（scratch 目录），渠道全部打桩，不碰生产库/网络。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import statistics
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
OUT_JSON = "/root/.hermes/cache/scratch/perf_2261.json"
DB = "/root/.hermes/cache/scratch/perf_2261.db"

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["GRAPE_MODE"] = "single"
os.environ["DEVOPS_DB_PATH"] = DB
for suf in ("", "-wal", "-shm"):
    if os.path.exists(DB + suf):
        os.remove(DB + suf)

from src.domains.runtime.im import engine_wiring, outbox as OB  # noqa: E402
from src.domains.runtime.im.channel.capability import Capability  # noqa: E402
from src.domains.runtime.im.channel.message import SendResult  # noqa: E402

engine_wiring._reset_backend_cache()
engine_wiring.run_startup_migration(DB)

RESULT = {"meta": {"db": DB, "backend": "sqlite", "date": "2026-11-13"}}


# ---------------------------------------------------------------- helpers

def conn():
    return sqlite3.connect(DB)


def seed_installs(n_inst=4, per=1):
    c = conn()
    for i in range(n_inst):
        inst = f"inst-{i}"
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_installation "
            "(id, channel_type, scope, owner_user_id, status, config, updated_at) "
            "VALUES (?,'feishu','user',?, 'active','{}', datetime('now'))",
            (inst, str(1000 + i)))
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_chat_session_binding "
            "(installation_id, channel_type, channel_chat_id, chat_type, updated_at) "
            "VALUES (?,'feishu',?,'p2p', datetime('now'))", (inst, f"chat-{i}"))
        c.execute(
            "INSERT OR REPLACE INTO grape_t_channel_lease "
            "(lease_key, installation_id, channel_type, lease_owner, lease_token, updated_at) "
            "VALUES (?,'feishu',?,'node-A','tok', datetime('now'))",
            (f"feishu:{inst}", inst))
    c.commit()
    c.close()


class _CountingConn:
    """统计 execute 次数（等价于 SQL 往返数），chmod 不影响真实连接。"""

    __slots__ = ("_c", "counter")

    def __init__(self, real, counter):
        self._c = real
        self.counter = counter

    def execute(self, *a, **kw):
        self.counter[0] += 1
        return self._c.execute(*a, **kw)

    def executemany(self, *a, **kw):
        self.counter[0] += 1
        return self._c.executemany(*a, **kw)

    def commit(self):
        return self._c.commit()

    def close(self):
        return self._c.close()

    def cursor(self):
        return self._c.cursor()

    def __getattr__(self, item):
        return getattr(self._c, item)


def count_sql(fn, *args, **kwargs):
    """跑 fn，返回 (结果, execute 次数)。"""
    counter = [0]
    real = engine_wiring._connect

    def patched(db_path):
        return _CountingConn(real(db_path), counter)

    engine_wiring._connect = patched
    try:
        out = fn(*args, **kwargs)
    finally:
        engine_wiring._connect = real
    return out, counter[0]


def pct(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return s[k]


def bench(fn, n=200, warmup=20):
    for _ in range(warmup):
        fn()
    vals = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        vals.append((time.perf_counter() - t0) * 1000.0)
    return {"n": n, "mean_ms": round(statistics.mean(vals), 3),
            "p50_ms": round(pct(vals, 50), 3), "p95_ms": round(pct(vals, 95), 3),
            "max_ms": round(max(vals), 3)}


class FakeChannel:
    def __init__(self):
        self.calls = 0

    def capabilities(self):
        return Capability.TEXT

    async def send(self, out):
        self.calls += 1
        return SendResult(ok=True, message_id=f"m{self.calls}")


class FakeSup:
    def __init__(self, mapping):
        self._channels = {k: (v, None) for k, v in mapping.items()}


class FakeEngine:
    def __init__(self, channel, instance_id="node-A"):
        self.supervisor = FakeSup({f"inst-{i}": channel for i in range(8)})
        self.instance_id = instance_id


def fill_rows(total, status="sent"):
    """批量灌行（单事务 executemany，测查询侧的规模效应）。"""
    c = conn()
    have = c.execute("SELECT COUNT(*) FROM grape_t_channel_outbound_card").fetchone()[0]
    need = max(0, total - have)
    if need:
        now = OB._now_str()
        payload = json.dumps({"kind": "task", "text": "seed", "repo_key": "acme/demo",
                              "issue_number": 1, "user_id": 1}, ensure_ascii=False)
        rows = [(f"seed{i:08d}", f"inst-{i % 4}", "feishu", f"chat-{i % 4}", status,
                 0, "", OB._future_str(600), "", payload, now, now)
                for i in range(have, total)]
        c.executemany(
            "INSERT OR IGNORE INTO grape_t_channel_outbound_card "
            "(out_track_id, installation_id, channel_type, channel_chat_id, status, "
            " attempt_count, next_retry_at, expires_at, last_error, payload, "
            " updated_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        c.commit()
    c.close()
    return total


def explain(sql, params=()):
    c = conn()
    plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
    c.close()
    return plan


# ---------------------------------------------------------------- §1 微基准

def main():
    print("=" * 78)
    print("Issue #2261 outbox 性能基准（sqlite 隔离库）")
    print("=" * 78)
    seed_installs()
    fill_rows(1000, status="sent")

    t = OB.out_track_id(1, "task", "acme/demo", 1, "feishu", "inst-0")
    OB.enqueue(out_track_id=t, installation_id="inst-0", channel_type="feishu",
               channel_chat_id="chat-0", payload={"kind": "task", "text": "t"},
               expires_at=OB.new_expiry())
    micro = {
        "enqueue_ignore_hit": bench(
            lambda: OB.enqueue(out_track_id=t, installation_id="inst-0",
                               channel_type="feishu", channel_chat_id="chat-0",
                               payload={"kind": "task", "text": "t"},
                               expires_at=OB.new_expiry())),
        "enqueue_new_row": bench(
            lambda: OB.enqueue(out_track_id=OB.out_track_id(
                time.time_ns(), "task", "acme/demo", 1, "feishu", "inst-0"),
                installation_id="inst-0", channel_type="feishu",
                channel_chat_id="chat-0", payload={"kind": "task", "text": "t"},
                expires_at=OB.new_expiry()), n=100),
        "get_row": bench(lambda: OB.get_row(t)),
        "claim_for_sending_miss": bench(lambda: OB.claim_for_sending("nope")),
        "mark_sent_miss": bench(lambda: OB.mark_sent("nope")),
        "lease_owner_of": bench(lambda: OB.lease_owner_of("inst-0", "feishu")),
        "counts": bench(lambda: OB.counts()),
        "recent_undelivered": bench(lambda: OB.recent_undelivered(20)),
        "list_rows": bench(lambda: OB.list_rows("", 50)),
        "claim_batch_empty": bench(lambda: OB.claim_batch("node-A")),
    }
    RESULT["micro_1k_rows"] = micro
    for k, v in micro.items():
        print(f"  {k:<24} mean {v['mean_ms']:>7.3f}ms  p50 {v['p50_ms']:>7.3f}  "
              f"p95 {v['p95_ms']:>7.3f}  max {v['max_ms']:>7.3f}")

    # ---------------------------------------------------------------- §2 规模曲线
    curve = {}
    for total in (1_000, 10_000, 50_000, 200_000):
        fill_rows(total)
        curve[total] = {
            "counts": bench(lambda: OB.counts(), n=20, warmup=3),
            "recent_undelivered": bench(lambda: OB.recent_undelivered(20), n=20, warmup=3),
            "list_rows": bench(lambda: OB.list_rows("", 50), n=20, warmup=3),
            "_pending_rows": bench(lambda: OB._pending_rows(OB._now_str(), 50), n=20, warmup=3),
            "claim_batch(50)_no_pending": bench(lambda: OB.claim_batch("node-A"), n=20, warmup=3),
            "expire_overdue": bench(lambda: OB.expire_overdue(), n=20, warmup=3),
        }
    RESULT["curve"] = curve
    print("\n§2 规模曲线（ms，mean）")
    print(f"  {'rows':>8} {'counts':>9} {'recent':>9} {'list':>9} {'pending':>9} {'claim':>9} {'expire':>9}")
    for total, m in curve.items():
        print(f"  {total:>8} {m['counts']['mean_ms']:>9.2f} {m['recent_undelivered']['mean_ms']:>9.2f} "
              f"{m['list_rows']['mean_ms']:>9.2f} {m['_pending_rows']['mean_ms']:>9.2f} "
              f"{m['claim_batch(50)_no_pending']['mean_ms']:>9.2f} "
              f"{m['expire_overdue']['mean_ms']:>9.2f}")

    plans = {
        "counts": explain("SELECT status, COUNT(*) FROM grape_t_channel_outbound_card GROUP BY status"),
        "recent_undelivered": explain(
            "SELECT out_track_id FROM grape_t_channel_outbound_card WHERE status IN "
            "('pending','sending','failed','expired') "
            "ORDER BY updated_at DESC, created_at DESC LIMIT 20"),
        "purge_scan": explain(
            "SELECT out_track_id FROM grape_t_channel_outbound_card WHERE status IN "
            "('sent','failed','expired') AND updated_at<>'' AND updated_at<? "
            "ORDER BY updated_at LIMIT 500", (OB._now_str(),)),
        "pending_rows": explain(
            "SELECT out_track_id FROM grape_t_channel_outbound_card WHERE status='pending' "
            "AND (next_retry_at='' OR next_retry_at<=?) ORDER BY created_at LIMIT 50",
            (OB._now_str(),)),
        "lease_owner": explain(
            "SELECT lease_owner FROM grape_t_channel_lease WHERE lease_key=?", ("feishu:inst-0",)),
    }
    RESULT["explain"] = plans
    print("\n§2 EXPLAIN QUERY PLAN")
    for k, v in plans.items():
        print(f"  {k}: {v}")

    # ---------------------------------------------------------------- §2b 保留期清理
    # 把 200k 行都标成「10 天前的终态」，模拟开启保留期后的存量清理能力
    c = conn()
    c.execute("UPDATE grape_t_channel_outbound_card SET updated_at=?",
              (OB._future_str(-10 * 86400),))
    c.commit()
    c.close()
    t0 = time.perf_counter()
    rounds = 0
    deleted_total = 0
    while True:
        n = OB.purge_old_rows(retention_days=7, limit=500)
        rounds += 1
        deleted_total += n
        if n == 0 or rounds > 600:
            break
    dt = time.perf_counter() - t0
    RESULT["purge"] = {
        "rows_deleted": deleted_total,
        "rounds": rounds,
        "seconds": round(dt, 2),
        "rows_per_round": round(deleted_total / max(rounds, 1), 1),
        "rows_per_sec": round(deleted_total / max(dt, 0.001), 1),
        "per_call_ms_500": round(dt / max(rounds, 1) * 1000.0, 2),
    }
    print(f"\n§2b 保留期清理：删 {deleted_total} 行 / {rounds} 轮 / {dt:.2f}s"
          f"（≈{RESULT['purge']['rows_per_sec']} 行/秒，单轮 500 行 "
          f"{RESULT['purge']['per_call_ms_500']}ms）")
    # 消费者按 PURGE_EVERY_ROUNDS=60（≈1 分钟）跑一次 → 每小时上限
    per_hour = 500 * (3600 / (OB.POLL_INTERVAL * OB.PURGE_EVERY_ROUNDS))
    RESULT["purge"]["capacity_rows_per_hour"] = int(per_hour)
    print(f"   消费者口径（每 {OB.PURGE_EVERY_ROUNDS} 轮清理一次）上限 "
          f"{int(per_hour):,} 行/小时")

    # ---------------------------------------------------------------- §3 消费者吞吐
    def seed_pending(n=200):
        c = conn()
        c.execute("DELETE FROM grape_t_channel_outbound_card")
        c.commit()
        c.close()
        for i in range(n):
            OB.enqueue(out_track_id=OB.out_track_id(
                i, "task", "acme/demo", i, "feishu", f"inst-{i % 4}"),
                installation_id=f"inst-{i % 4}", channel_type="feishu",
                channel_chat_id=f"chat-{i % 4}",
                payload={"kind": "task", "text": "hot path", "repo_key": "acme/demo",
                         "issue_number": i, "conv_id": f"c{i}", "user_id": i + 1},
                expires_at=OB.new_expiry())

    seed_pending(200)
    ch = FakeChannel()
    eng = FakeEngine(ch)

    async def drain():
        consumer = OB.OutboxConsumer(eng, poll_interval=0)
        rounds, done = [], 0
        while True:
            t0 = time.perf_counter()
            n = await consumer.run_once()
            rounds.append((time.perf_counter() - t0) * 1000.0)
            done += n
            if n == 0:
                break
        return rounds, done

    rounds, done = asyncio.run(drain())
    per_row = [r / 50.0 for r in rounds[:-1]]
    seed_pending(50)                      # 重新造 50 行，单独数一轮的 SQL 条数
    _, sql_per_round = count_sql(asyncio.run, drain())

    # 分阶段耗时（50 行）：认领(claim_batch) / 序列化(build_cards) / 投递(_deliver) / 收尾(mark_sent)
    seed_pending(50)
    consumer = OB.OutboxConsumer(eng, poll_interval=0)
    t0 = time.perf_counter()
    rows = OB.claim_batch("node-A")
    t_claim = (time.perf_counter() - t0) * 1000.0

    from src.domains.runtime.im.notify import _deliver, build_cards_from_payload
    t0 = time.perf_counter()
    cards = [build_cards_from_payload(r["payload"]) for r in rows]
    t_build = (time.perf_counter() - t0) * 1000.0

    async def phase_deliver():
        t_total = time.perf_counter()
        t_del = 0.0
        for r, (card, text_card) in zip(rows, cards):
            target = {"installation_id": r["installation_id"],
                      "channel_type": r["channel_type"]}
            s0 = time.perf_counter()
            ok, degraded, reason = await _deliver(eng, target, r["channel_chat_id"],
                                                  card, text_card)
            t_del += (time.perf_counter() - s0) * 1000.0
        s0 = time.perf_counter()
        await asyncio.to_thread(OB.mark_sent_many, [r["out_track_id"] for r in rows])
        t_mark = (time.perf_counter() - s0) * 1000.0
        return (time.perf_counter() - t_total) * 1000.0, t_del, t_mark

    t_phase, t_del, t_mark = asyncio.run(phase_deliver())
    RESULT["consumer"] = {
        "rows_drained": done,
        "rounds": len(rounds) - 1,
        "round_ms": [round(x, 2) for x in rounds[:-1]],
        "ms_per_row": round(statistics.mean(per_row), 3) if per_row else 0,
        "rows_per_sec": round(1000.0 / statistics.mean(per_row), 1) if per_row else 0,
        "sql_exec_per_50_rows": sql_per_round,
        "channel_sends": ch.calls,
    }
    # 逐行 commit 的写入放大对照：把 50 行 mark_sent 合并到一个事务里写
    seed_pending(50)
    rows2 = OB.claim_batch("node-A")
    t0 = time.perf_counter()
    for r in rows2:
        OB.mark_sent(r["out_track_id"])
    t_per_row_commit = (time.perf_counter() - t0) * 1000.0

    seed_pending(50)
    rows3 = OB.claim_batch("node-A")
    t0 = time.perf_counter()
    _raw = sqlite3.connect(DB)
    for r in rows3:
        _raw.execute(
            "UPDATE grape_t_channel_outbound_card SET status='sent', last_error='', "
            "updated_at=? WHERE out_track_id=? AND status='sending'",
            (OB._now_str(), r["out_track_id"]))
    _raw.commit()
    _raw.close()
    t_batch_commit = (time.perf_counter() - t0) * 1000.0

    RESULT["write_amplification"] = {
        "claim_50_rows_ms": round(t_claim, 2),
        "mark_sent_50_bulk_ms": round(t_mark, 2),
        "mark_sent_50_per_row_commit_ms": round(t_per_row_commit, 2),
        "mark_sent_50_single_transaction_ms": round(t_batch_commit, 2),
        "speedup": round(t_per_row_commit / max(t_batch_commit, 0.001), 2),
    }
    print("  写放大对照（50 行）：逐行 commit %.2fms vs 单事务 %.2fms（%.1fx）"
          % (t_per_row_commit, t_batch_commit,
             t_per_row_commit / max(t_batch_commit, 0.001)))

    # /api/im/status 端到端（含 outbox 段）在 200k 行规模下的耗时
    fill_rows(200_000)
    from src.domains.mgmt.routes import im as _imroute
    _imroute._engine = lambda: None

    def status_call():
        return _imroute.im_engine_status(user={"id": 1, "org_id": 0})

    st = bench(status_call, n=10, warmup=2)
    RESULT["status_endpoint_200k"] = st
    print(f"  /api/im/status（200k 行）mean {st['mean_ms']}ms p95 {st['p95_ms']}ms")

    RESULT["consumer"]["phase_50rows_ms"] = {
        "claim_batch": round(t_claim, 2),
        "build_cards": round(t_build, 2),
        "deliver_loop_total": round(t_phase, 2),
        "deliver_only": round(t_del, 2),
        "mark_sent_many_bulk": round(t_mark, 2),
    }
    print("  50 行分阶段：claim %.2fms / build_cards %.2fms / deliver %.2fms / mark_sent_many %.2fms"
          % (t_claim, t_build, t_del, t_mark))
    print(f"\n§3 消费者吞吐：{done} 行 / {len(rounds)-1} 轮，"
          f"每行 {RESULT['consumer']['ms_per_row']}ms，"
          f"≈{RESULT['consumer']['rows_per_sec']} 行/秒；"
          f"50 行一批执行 {sql_per_round} 条 SQL；实际发送 {ch.calls} 次")

    # ---------------------------------------------------------------- §4 并发入队
    def concurrent_enqueue(threads=8, per=100):
        errors, locks = [], threading.Lock()

        def worker(tid):
            try:
                for i in range(per):
                    OB.enqueue(out_track_id=OB.out_track_id(
                        90000 + tid, "task", "acme/demo", i, "feishu", f"inst-{tid % 4}"),
                        installation_id=f"inst-{tid % 4}", channel_type="feishu",
                        channel_chat_id="c", payload={"kind": "task", "text": "x"},
                        expires_at=OB.new_expiry())
            except Exception as e:                      # sqlite 写锁是高发点
                with locks:
                    errors.append(repr(e)[:120])

        t0 = time.perf_counter()
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        dt = time.perf_counter() - t0
        return {"threads": threads, "attempted": threads * per,
                "seconds": round(dt, 3), "ops_per_sec": round(threads * per / dt, 1),
                "errors": errors[:5], "error_count": len(errors)}

    RESULT["concurrency"] = concurrent_enqueue()
    print(f"\n§4 并发入队（8 线程 × 100）：{RESULT['concurrency']['ops_per_sec']} ops/s，"
          f"失败 {RESULT['concurrency']['error_count']} 条")

    # ---------------------------------------------------------------- §5 万人级折算
    daily = {
        "users": 10_000,
        "installs_per_user": 1.5,          # 一个渠道为主，部分双渠道
        "notify_per_user_day": 4,          # 任务分配/待澄清/待审核/完成
        "rows_per_day": int(10_000 * 1.5 * 4),
        "peak_factor": 10,                 # 早高峰 10 倍均值
    }
    daily["avg_enqueue_per_sec"] = round(daily["rows_per_day"] / 86400.0, 3)
    daily["peak_enqueue_per_sec"] = round(daily["avg_enqueue_per_sec"] * daily["peak_factor"], 2)
    consumer_rps = RESULT["consumer"]["rows_per_sec"]
    daily["consumer_capacity_rows_per_day"] = int(consumer_rps * 86400 * 0.2)  # 20% 时间片占用
    daily["consumer_utilization_at_peak"] = round(
        daily["peak_enqueue_per_sec"] / consumer_rps * 100, 2)
    daily["table_rows_after_days"] = {d: daily["rows_per_day"] * d for d in (7, 30, 90, 365)}
    RESULT["ten_thousand_users"] = daily
    print(f"\n§5 万人级折算：{daily['rows_per_day']} 行/天（{daily['users']} 用户 × "
          f"{daily['installs_per_user']} 安装 × {daily['notify_per_user_day']} 通知）")
    print(f"   均值 {daily['avg_enqueue_per_sec']} 行/秒，峰值 ×{daily['peak_factor']} = "
          f"{daily['peak_enqueue_per_sec']} 行/秒")
    print(f"   消费者单实例 ≈{consumer_rps} 行/秒 → 峰值占用 {daily['consumer_utilization_at_peak']}%")
    # 按 200k 行实测线性外推（counts/recent 是 covering-index scan / 全表 scan）
    per_row_ms = curve[200_000]["counts"]["mean_ms"] / 200_000
    daily["extrapolated"] = {
        f"{d}d": {
            "rows": daily["table_rows_after_days"][d],
            "counts_ms": round(per_row_ms * daily["table_rows_after_days"][d], 1),
            "recent_undelivered_ms": round(
                curve[200_000]["recent_undelivered"]["mean_ms"] / 200_000
                * daily["table_rows_after_days"][d], 1),
        } for d in (30, 90, 365)
    }
    print(f"   表增长：7 天 {daily['table_rows_after_days'][7]:,} / 30 天 "
          f"{daily['table_rows_after_days'][30]:,} / 90 天 {daily['table_rows_after_days'][90]:,} 行"
          f"（保留期 7 天 → 稳态约 {daily['rows_per_day']*7:,} 行）")
    for d, v in daily["extrapolated"].items():
        print(f"   {d} 后（若关闭保留期）{v['rows']:,} 行 → counts ≈{v['counts_ms']}ms，"
              f"recent_undelivered ≈{v['recent_undelivered_ms']}ms（每次刷 IM 页都跑）")
    steady = daily["rows_per_day"] * 7
    steady_counts = curve[200_000]["counts"]["mean_ms"] / 200_000 * steady
    steady_recent = curve[200_000]["recent_undelivered"]["mean_ms"] / 200_000 * steady
    daily["steady_state_7d"] = {"rows": steady, "counts_ms": round(steady_counts, 1),
                                "recent_undelivered_ms": round(steady_recent, 1)}
    print(f"   保留期生效稳态 {steady:,} 行 → /api/im/status ≈"
          f"{round(steady_counts + steady_recent, 1)}ms（counts {round(steady_counts,1)} + recent {round(steady_recent,1)}）")

    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(RESULT, f, ensure_ascii=False, indent=2)
    print(f"\n结果已落盘：{OUT_JSON}")


if __name__ == "__main__":
    main()