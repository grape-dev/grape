"""探针（未跟踪）：#1753 派发时基线取值是否真的走「校验后的生效分支」。

背景：#1841 组（validate scene work_branch before injection）已被回退，
其提供的 src.runtime.repogit.read_effective_scene_work_branch 一并消失；
src/prompt_builder.py 仍在 try 里 import 它 → ImportError 被 except 吞掉
→ 退回 get_scene_work_branch（只读配置，不校验分支是否存在）。

本探针：把场景 work_branch 配成一个仓库里不存在的分支，清掉 GRAPE_WORK_BRANCH，
打印 issue Agent prompt 里的 Cross-pipeline Baseline 段落。
期望（若生效分支口径成立）：出现权威基线但值应为回退后的默认分支；
实际（若静默降级）：把不存在的配置值当权威基线宣告。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "probe_1753.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)
os.environ.pop("GRAPE_WORK_BRANCH", None)

from src.api.db_setup import init_database          # noqa: E402
from src.session_manager import db, db_lock        # noqa: E402
from src.prompt_builder import _build_cross_pipeline_baseline  # noqa: E402

init_database()
REPO = "gitcode:org/probe-1753"

with db_lock:
    c = db.cursor()
    c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
    c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
    c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
              "VALUES (0,'',?,'211','processing','probe-scene')", (REPO,))
    c.execute("INSERT INTO devops_pipeline_scene "
              "(scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
              "VALUES ('probe-scene','probe-scene',?,?,1,?)",
              (REPO, json.dumps([{"id": "issue"}]), json.dumps({"work_branch": "weekly-does-not-exist"})))
    c.execute("UPDATE issue SET carried_context=? WHERE repo_key=? AND issue_number='211'",
              (json.dumps({"target_branch": "weekly-mys",
                           "target_branch_source": "target_scene_work_branch"}), REPO))
    db.commit()

out = _build_cross_pipeline_baseline(REPO, "#211")
print("---- prompt 段落 ----")
print(out or "(空)")
print("---- 判定（复审修复后口径）----")
from src.runtime.repogit import _read_scene_work_branch  # noqa: E402
env_value = _read_scene_work_branch(REPO, "#211")
print("任务 env 注入的 GRAPE_WORK_BRANCH =", repr(env_value))
print("prompt 里的运行时基线与之同源 ->", "是" if env_value and f"`{env_value}`" in out else "否")
try:
    from src.runtime.repogit import read_effective_scene_work_branch  # noqa: F401
    print("read_effective_scene_work_branch -> 可用（但已不被 prompt_builder import）")
except Exception as e:
    print(f"read_effective_scene_work_branch -> 不存在（{type(e).__name__}）；"
          "prompt_builder 已改成与 env 注入同一个 helper，不再走 except 吞异常")

for _f in ("data/probe_1753.db",):
    try:
        pass
    except Exception:
        pass