"""探针（未跟踪）：#1844 复制端点是否真的写审计（复审修复自证）。

直接调真实 copy_scene（不走 HTTP），只把仓库归属校验与审计落库两处换成记录桩：
- 断言 copy_scene 调用 auth_audit.log_audit，event_type=scene_copy，detail 含源/新 id 与 is_creator；
- 断言 detail 里没有任何变量值（只允许名字/计数）。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB = os.path.join(ROOT, "data", "probe_1844_audit.db")
os.environ["DEVOPS_DB_PATH"] = DB
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database            # noqa: E402
from src.session_manager import db, db_lock           # noqa: E402
import src.api.deps as deps                           # noqa: E402
import src.auth.audit as audit                        # noqa: E402

init_database()
REPO = "gitcode:org/probe-1844"

with db_lock:
    c = db.cursor()
    for _t in ("devops_pipeline_scene",):
        c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
    c.execute(
        "INSERT INTO devops_pipeline_scene (scene_id, name, display_name, repo_key, nodes_json, "
        "is_active, advanced_options, created_by, description, scene_type, "
        "pr_subscription_enabled, linked_repos) VALUES (?,?,?,?,?,1,?,?,?,?,0,?)",
        ("src-scene", "src-scene", "源场景", REPO,
         json.dumps([{"id": "coding", "skill": "x", "engine_runtime_ids": [1]}], ensure_ascii=False),
         json.dumps({"work_branch": "weekly-mys",
                     "custom_fields": [{"name": "API_KEY", "value": "super-secret", "is_secret": True},
                                       {"name": "REGION", "value": "cn-north"}]}, ensure_ascii=False),
         "alice", "被复制的场景", "standard", "[]"))
    db.commit()

captured = []
orig = audit.log_audit
audit.log_audit = lambda event_type, **kw: captured.append((event_type, kw))
deps.check_repo_access = lambda user, repo_key, *a, **k: True

from src.api.routes.scenes import copy_scene, CopySceneRequest  # noqa: E402

res = copy_scene(scene_id="src-scene", body=CopySceneRequest(name="副本A"),
                 user={"id": 7, "username": "bob", "auth_type": "api_key", "org_id": 0},
                 repo="org/probe-1844")

audit.log_audit = orig
print("复制结果:", {k: res[k] for k in ("name", "is_creator", "redacted_fields", "cleared_skills")})
print("审计调用数:", len(captured))
if captured:
    event, kw = captured[0]
    detail = kw.get("detail") or {}
    print("event_type:", event, "| operator_id:", kw.get("operator_id"))
    print("detail:", json.dumps(detail, ensure_ascii=False))
    leaked = [v for v in ("super-secret", "cn-north") if v in json.dumps(detail, ensure_ascii=False)]
    print("detail 里是否泄露变量值:", leaked or "否")
    print("命中 scene_copy 事件:", event == "scene_copy")
else:
    print("未写审计（修复未生效）")

try:
    os.remove(DB)
except Exception:
    pass