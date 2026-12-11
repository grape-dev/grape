"""探针 C：#1745 DIRECT 与 WORKER 两条路径对「未绑定场景 / 幽灵场景」的口径是否一致。"""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "probe_c_1110pm.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database  # noqa: E402
init_database()
from src.session_manager import db, db_lock  # noqa: E402
import src.api.event_pipeline as ep  # noqa: E402


def scenario(label, issue_scene, dev_scene, snapshot):
    repo = f"gitcode:pc-{uuid.uuid4().hex[:6]}/r"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, dev_scene) "
                  "VALUES (?,?,?,?,?)", (repo, "pc", "r", "pc/r", dev_scene))
        c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,scene_id) "
                  "VALUES (1,'alice',?,7,'p',?)", (repo, issue_scene))
        c.execute("INSERT INTO agent_tasks (id,agent_session_id,runtime_id,event_seq,issue_id,"
                  "repo_key,prompt,event_type) VALUES (?,?,?,?,?,?,?,?)",
                  (f"t-{label}", "s", 1, 0, "7", repo, "", "issue_opened"))
        db.commit()
    direct = {"GRAPE_SCENE_ID": ""}
    ep._inject_scene_env(direct, repo, "7", "issue")          # DIRECT：执行时重解析
    worker = {"GRAPE_SCENE_ID": snapshot}
    ep.reconcile_task_scene_env(f"t-{label}", worker)          # WORKER：快照 + reconcile
    print(f"[{label}] issue.scene={issue_scene!r} dev_scene={dev_scene!r} "
          f"快照={snapshot!r} → DIRECT={direct.get('GRAPE_SCENE_ID')!r} "
          f"WORKER={worker.get('GRAPE_SCENE_ID')!r}")


scenario("未绑定+有默认场景", "", "default", "default")
scenario("未绑定+无默认场景", "", "", "old-scene")
scenario("绑定真实场景", "scene-a", "default", "old-scene")
scenario("绑定幽灵场景", "ghost-scene", "default", "old-scene")