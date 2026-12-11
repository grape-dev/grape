"""万人级性能压测（2026-11-10 下午批，未跟踪脚本）。

造数：单仓 2 万 Issue + 2 千 PR 订阅事件；单仓 5 千场景（100 个置顶）；2 千技能。
测量本轮改动直接影响的热路径，并折算万人规模下的资源占用：
  #1816 list_repo_issues（非分页全量 = 本轮改动分支；分页基线）
  #1735 get_scenes（置顶排序）
  #1758 scene_skill_scope.evaluate（保存预检逐节点）
  #1757 chat_session_env_extra（每次 chat 建任务）
  #1745 reconcile_task_scene_env（每次任务执行前）
  #1748 附件名判定（每次关闭 issue 逐文件）
"""
import os
import statistics
import sys
import time
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DB = os.path.join(ROOT, "data", "probe_scale_1110pm.db")
os.environ["DEVOPS_DB_PATH"] = DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database  # noqa: E402
init_database()
from src.session_manager import db, db_lock  # noqa: E402

OWNER = "scale-org"
REPO = "portal"
RK = f"gitcode:{OWNER}/{REPO}"
N_ISSUES = 20000
N_PR = 2000
N_SCENES = 5000
N_PINNED = 100
N_SKILLS = 2000


def seed():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key,repo_owner,repo_name,full_name,dev_scene) "
                  "VALUES (?,?,?,?,?)", (RK, OWNER, REPO, f"{OWNER}/{REPO}", "default"))
        c.execute("SELECT COUNT(*) FROM issue WHERE repo_key=?", (RK,))
        if c.fetchone()[0] >= N_ISSUES:
            return
        statuses = ("active", "processing", "awaiting_input", "pending_review",
                    "completed", "cancelled")
        rows = []
        for i in range(1, N_ISSUES + 1):
            rows.append((1, "alice", RK, i, f"issue-{i}",
                         statuses[i % len(statuses)], f"2026-10-{1 + i % 28:02d} {i % 24:02d}:00:00"))
        c.executemany("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,status,created_at) "
                      "VALUES (?,?,?,?,?,?,?)", rows)
        ev = []
        for i in range(1, N_PR + 1):
            ev.append((RK, f"#pr_{i}_default", "pr_review", "qa", f"PR {i}", "completed",
                       f"2026-10-{1 + i % 28:02d} 12:00:00", "ok"))
        c.executemany("INSERT INTO events (repo_key,issue_id,event_type,agent_type,title,status,"
                      "created_at,summary) VALUES (?,?,?,?,?,?,?,?)", ev)
        sc = []
        for i in range(N_SCENES):
            pinned, pat = (1, f"2026-11-10 1{i % 9}:00:00") if i < N_PINNED else (0, None)
            sc.append((f"scene-{i}", f"scene-{i}", RK, "[]", 1, pinned, pat))
        c.executemany("INSERT OR REPLACE INTO devops_pipeline_scene "
                      "(scene_id,name,repo_key,nodes_json,is_active,is_pinned,pinned_at) "
                      "VALUES (?,?,?,?,?,?,?)", sc)
        sk = []
        for i in range(N_SKILLS):
            sk.append((f"skill-{i}", f"skill-{i}", "d", "issue", f"skill-{i}", "", "official", ""))
        c.executemany("INSERT INTO skill (skill_name,display_name,description,agent_type,"
                      "skill_path,file_path,scope,owner_id,is_active) VALUES (?,?,?,?,?,?,?,?,1)", sk)
        db.commit()


def bench(fn, n=30, warm=3):
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return statistics.mean(ts), ts[len(ts) // 2], ts[int(len(ts) * 0.95)], ts[-1]


def main():
    seed()
    from src.api.routes.issues import list_repo_issues
    from src.api.pipeline_config import get_scenes
    from src.api.scene_skill_scope import evaluate
    from src.api.chat_session_env import chat_session_env_extra
    from src.api.event_pipeline import reconcile_task_scene_env
    from src.api.issues_center import _is_auto_transferred_attachment

    base_kw = dict(owner=OWNER, repo=REPO, status="", sort_order="desc",
                   assignees="", creators="", q="", statuses="", include_deleted=False,
                   user={"org_id": 0, "id": 1})
    from src.api.routes.issues import _merge_sort_items
    big = [{"id": i, "issue_id": str(i), "created_at": f"2026-10-{1 + i % 28:02d} 10:00:00",
            "status": ("active", "processing", "completed")[i % 3], "is_pr_event": i % 11 == 0}
           for i in range(N_ISSUES + N_PR)]
    mm = bench(lambda: _merge_sort_items(list(big), "time", "desc"), n=10)
    print(f"#1816 _merge_sort_items({len(big)} 条) 纯排序: mean={mm[0]:.2f}ms p95={mm[2]:.2f}")

    m = bench(lambda: list_repo_issues(mode="time", page=1, per_page=0,
                                       recent_terminal=30, **base_kw), n=10)
    print(f"#1816 issues 非分页(mode=time, {N_ISSUES} 条 + {N_PR} PR 卡): "
          f"mean={m[0]:.1f}ms p50={m[1]:.1f} p95={m[2]:.1f} max={m[3]:.1f}")
    m2 = bench(lambda: list_repo_issues(mode="default", page=1, per_page=0,
                                        recent_terminal=30, **base_kw), n=10)
    print(f"#1816 issues 非分页(mode=default): mean={m2[0]:.1f}ms p95={m2[2]:.1f}")
    m3 = bench(lambda: list_repo_issues(mode="time", page=1, per_page=50,
                                       recent_terminal=30, **base_kw), n=20)
    print(f"#926/#1816 issues 服务端分页(50/页): mean={m3[0]:.1f}ms p95={m3[2]:.1f}")

    m4 = bench(lambda: get_scenes(repo_key=RK), n=20)
    print(f"#1735 场景列表({N_SCENES} 场景/{N_PINNED} 置顶，全量): mean={m4[0]:.1f}ms p95={m4[2]:.1f}")
    m5 = bench(lambda: get_scenes(repo_key=RK, limit=20), n=20)
    print(f"#1735 场景列表(分页 20): mean={m5[0]:.1f}ms p95={m5[2]:.1f}")

    node = {"id": "issue", "tag": "issue", "skill": "skill-7"}
    m6 = bench(lambda: evaluate(node, RK), n=200)
    print(f"#1758 evaluate 单节点(2000 技能库): mean={m6[0]:.3f}ms p95={m6[2]:.3f}")
    m7 = bench(lambda: [evaluate({**node, "id": f"n{i}", "tag": f"n{i}"}, RK) for i in range(20)], n=50)
    print(f"#1758 保存预检 20 节点(逐节点判官): mean={m7[0]:.2f}ms p95={m7[2]:.2f}")

    m8 = bench(lambda: chat_session_env_extra(1, "conv-scale", RK, runtime_id=0, issue_number="42"), n=200)
    print(f"#1757 chat_session_env_extra: mean={m8[0]:.3f}ms p95={m8[2]:.3f}")

    tid = f"t-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,scene_id) "
                  "VALUES (1,'alice',?,99998,'t','default')", (RK,))
        c.execute("INSERT INTO agent_tasks (id,agent_session_id,runtime_id,event_seq,issue_id,"
                  "repo_key,prompt,event_type) VALUES (?,?,?,?,?,?,?,?)",
                  (tid, "s", 1, 0, "1", RK, "", "issue_opened"))
        db.commit()
    m9 = bench(lambda: reconcile_task_scene_env(tid, {"GRAPE_SCENE_ID": "old"}), n=300)
    print(f"#1745 reconcile_task_scene_env: mean={m9[0]:.3f}ms p95={m9[2]:.3f}")

    names = [f"user-image-{i}.png" for i in range(10)] + [f"{'a'*32}.mp4"]
    m10 = bench(lambda: [_is_auto_transferred_attachment(n) for n in names], n=2000)
    print(f"#1748 附件名判定 11 个: mean={m10[0]:.3f}ms")

    # ---- 万人级折算 ----
    print("\n=== 万人级折算（10000 用户，假设每人日均 20 次列表刷新 + 5 次 chat + 2 个任务）===")
    daily_list = 10000 * 20          # 20 万次/天
    daily_chat = 10000 * 5           # 5 万次/天
    daily_task = 10000 * 2           # 2 万次/天
    peak_mult = 10                   # 峰值 = 日均 QPS 的 10 倍
    sec_per_day = 86400
    for label, cnt, ms in (("列表(非分页 full)", daily_list, m[0]),
                           ("列表(分页 50)", daily_list, m3[0]),
                           ("场景列表全量", daily_list, m4[0]),
                           ("chat env", daily_chat, m8[0]),
                           ("reconcile", daily_task, m9[0])):
        cpu_day = cnt * ms / 1000.0
        qps = cnt / sec_per_day
        print(f"{label:20s} 日调用 {cnt:>7d}  CPU/天 {cpu_day:7.1f}s ({cpu_day / sec_per_day * 100:.3f}% 单核)  "
              f"日均 {qps:5.1f} QPS  峰值按 {peak_mult}x = {qps * peak_mult:6.1f} QPS")


if __name__ == "__main__":
    main()