"""性能微基准（2026-11-10 下午批验收用，未跟踪脚本）。

测量：reconcile_task_scene_env（#1745 执行前校正）、chat_session_env_extra（#1757）、
_cleanup_auto_transferred_attachments 判定（#1748 补充）、_merge_sort_items（#1816）。
DB 用测试库（sqlite，conftest 之外的独立探针库），网络全打桩。
"""
import os
import statistics
import sys
import time
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "probe_perf_1110pm.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database  # noqa: E402
init_database()
from src.session_manager import db, db_lock  # noqa: E402
import src.api.event_pipeline as ep  # noqa: E402


def bench(fn, n=1500):
    times = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000)  # ms
    times.sort()
    return {"n": n, "mean_ms": statistics.mean(times), "p50": times[len(times) // 2],
            "p95": times[int(len(times) * 0.95)], "max": times[-1], "total_s": sum(times) / 1000}


def main():
    repo = f"gitcode:perf-{uuid.uuid4().hex[:8]}/r"
    tid = f"t-perf-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,scene_id) "
                  "VALUES (1,'alice',?,1,'perf','scene-a')", (repo,))
        c.execute("INSERT INTO agent_tasks (id,agent_session_id,runtime_id,event_seq,issue_id,"
                  "repo_key,prompt,event_type) VALUES (?,?,?,?,?,?,?,?)",
                  (tid, "sess", 1, 0, "1", repo, "", "issue_opened"))
        db.commit()

    env = {"GRAPE_SCENE_ID": "scene-old"}

    r1 = bench(lambda: ep.reconcile_task_scene_env(tid, dict(env)))
    print("reconcile_task_scene_env:", r1)

    from src.api.chat_session_env import chat_session_env_extra
    r2 = bench(lambda: chat_session_env_extra(1, "conv-perf", repo, runtime_id=0, issue_number="1"), 800)
    print("chat_session_env_extra:", r2)

    from src.api.issues_center import _is_auto_transferred_attachment
    names = ["user-image-1.png", "c311ec5f5d4744448b0fc6bc77a59559.mp4", "设计评审.png"]
    r3 = bench(lambda: [_is_auto_transferred_attachment(n) for n in names], 5000)
    print("_is_auto_transferred_attachment×3:", r3)

    from src.api.routes.issues import _merge_sort_items
    items = [{"id": i, "created_at": f"2026-11-{10 - (i % 10)}T00:00:00",
              "status": ["active", "processing", "completed"][i % 3],
              "is_pr_event": i % 5 == 0} for i in range(200)]
    r4 = bench(lambda: _merge_sort_items(list(items), "default", "desc"), 500)
    print("_merge_sort_items(200 条):", r4)

    with db_lock:
        c = db.cursor()
        for t in ("issue", "agent_tasks"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (repo,))
        db.commit()


if __name__ == "__main__":
    main()