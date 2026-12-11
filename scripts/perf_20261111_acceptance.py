"""性能基准（未跟踪）：本批 4 组的热路径函数，纯进程内 sqlite。

输出 mean/p50/p95、8 线程并发，并按「万人级」折算 CPU 占比。
用法：.venv/bin/python scripts/perf_20261111_acceptance.py
"""
import json
import os
import statistics
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB = os.path.join(ROOT, "data", "perf_1111.db")
os.environ["DEVOPS_DB_PATH"] = DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database                       # noqa: E402
from src.session_manager import db, db_lock                      # noqa: E402
from src.prompt_builder import (_split_leading_quote_block,      # noqa: E402
                                _clip_raw_text, _build_cross_pipeline_baseline,
                                _COMMENT_BODY_CHAR_LIMIT)
from src.api.event_pipeline import resolve_actor_account         # noqa: E402
from src.api.session_store import get_scene_work_branch          # noqa: E402

init_database()
REPO = "gitcode:org/perf-1111"

with db_lock:
    c = db.cursor()
    c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
    c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
    c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id, "
              "created_by, carried_context) VALUES (0,'',?,'900','processing','perf-scene','alice',?)",
              (REPO, json.dumps({"target_branch": "weekly-mys",
                                 "target_branch_source": "target_scene_work_branch"})))
    c.execute("INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, "
              "advanced_options) VALUES ('perf-scene','perf-scene',?,?,1,?)",
              (REPO, json.dumps([{"id": "issue"}]), json.dumps({"work_branch": "weekly-mys"})))
    db.commit()

NOTE_LONG = "\n".join("> bot 引用行 %d 这是一段比较长的被引用内容" % i for i in range(400)) + "\n用户正文在此"
EVT = {"type": "issue_comment", "actor": "alice", "repository": "org/perf-1111",
       "payload": {"issue_number": 900}}
EVT_BAD = {"type": "issue_comment", "actor": "org/perf-1111", "repository": "org/perf-1111",
           "payload": {"issue_number": 900}}


def bench(fn, rounds=200, warmup=10):
    for _ in range(warmup):
        fn()
    ts = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return (statistics.mean(ts), ts[len(ts) // 2], ts[int(len(ts) * 0.95) - 1])


CASES = {
    "split_leading_quote_block(10k 字)": lambda: _split_leading_quote_block(NOTE_LONG),
    "clip_raw_text(4000)": lambda: _clip_raw_text(NOTE_LONG, _COMMENT_BODY_CHAR_LIMIT),
    "resolve_actor_account(命中 actor)": lambda: resolve_actor_account(EVT, REPO),
    "resolve_actor_account(非法→查 issue 创建人)": lambda: resolve_actor_account(EVT_BAD, REPO),
    "get_scene_work_branch(DB 读+JSON)": lambda: get_scene_work_branch(REPO, "perf-scene"),
    "build_cross_pipeline_baseline(整段 prompt 块)": lambda: _build_cross_pipeline_baseline(REPO, "#900"),
}

print(f"{'函数':46s} {'mean':>8s} {'p50':>8s} {'p95':>8s}   单位 ms")
res = {}
for name, fn in CASES.items():
    mean, p50, p95 = bench(fn)
    res[name] = mean
    print(f"{name:46s} {mean:8.4f} {p50:8.4f} {p95:8.4f}")

# 并发：8 线程同函数，看 db_lock 是否把吞吐压成串行（既有设计）
def conc(fn, threads=8, per=100):
    out = []

    def run():
        for _ in range(per):
            fn()
        out.append(1)

    t0 = time.perf_counter()
    ths = [threading.Thread(target=run) for _ in range(threads)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    dur = time.perf_counter() - t0
    return threads * per / dur

for name in ("resolve_actor_account(命中 actor)", "split_leading_quote_block(10k 字)"):
    print(f"并发 8 线程 {name:40s} {conc(CASES[name]):9.1f} ops/s")

# 万人级折算：10k 活跃用户/日 × (20 评论事件 + 2 跨流水线交接)
per_event = (res["split_leading_quote_block(10k 字)"] + res["clip_raw_text(4000)"]
             + res["resolve_actor_account(命中 actor)"]) / 1000.0
per_handoff = res["build_cross_pipeline_baseline(整段 prompt 块)"] / 1000.0
daily = 10000 * 20 * per_event + 10000 * 2 * per_handoff
print(f"\n万人级折算（假设：10k 活跃用户/日 × 20 评论事件 + 2 跨流水线交接）")
print(f"  单事件 {per_event*1000:.4f} ms / 单交接 {per_handoff*1000:.4f} ms")
print(f"  日总量 {daily:.2f} core-second ≈ 单核占用 {daily/86400*100:.4f}%")

try:
    os.remove(DB)
    print("探针库已清理")
except Exception as e:
    print("库清理失败:", e)