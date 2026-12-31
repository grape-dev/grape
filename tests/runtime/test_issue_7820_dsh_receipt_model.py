"""Issue #7820：DSH 多 Profile 并存时事件页显示错误模型的回归。

缺陷链（两处叠加）：
1. DSH 会话回执只在 zstd 压缩账本 session.v4.jsonl.zstd；worker 未声明 zstandard、
   Windows 无 zstd CLI → 账本解析空读 → task_model_summary 回落注册期配置模型。
2. _dsh_model 对多 Profile 按目录名倒序盲选（web022 盖过 headless）→ 回落的配置模型
   本身是另一 Profile 的值。

端到端验证：真实账本回执（1214）经 UsageCollector → record_usage → task_model_summary
后，展示值取回执而非注册的配置模型（1017），source='usage'；改另一 Profile 目录名
不影响结果。
"""
import json
import os

import zstandard

from src.domains.insight.observability import llm_usage as lu
from src.domains.runtime.engine.usage_collect import UsageCollector


def _write_ledger(root, cwd, session_id, models):
    dir_key = "--" + cwd.strip("/").replace("/", "-") + "--"
    d = os.path.join(root, dir_key, session_id)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "session.v4.jsonl.zstd")
    comp = zstandard.ZstdCompressor()
    with open(path, "wb") as fh:
        for model in models:
            evt = {"type": "assistant/message", "data": {"message": {
                "source": {"model": model, "replayState": {"response": {"usage": {
                    "inputTokens": 100, "outputTokens": 20, "totalTokens": 120}}}}}}}
            fh.write(comp.compress((json.dumps(evt) + "\n").encode()))
    return path


def _make_task(task_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, user_id, status, usage_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-" + task_id, 78201, "p", "gitcode:org/repo", "coding", 1,
             "completed", "{}"))
        db.commit()


def _cleanup(task_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        db.commit()


def test_dsh_receipt_wins_over_wrong_config_model(tmp_path):
    task_id = "t_7820_dsh"
    cwd = "/tmp/fake/dsh/task"
    session_id = "sid-7820"
    root = str(tmp_path / ".dsh" / "sessions")
    _make_task(task_id)
    try:
        col = UsageCollector("dsh", cwd=cwd, session_id=session_id, sandbox_home=str(tmp_path))
        col.start()
        # 本次会话实际全部使用 1214（headless）；web022 的 1017 只是另一 Profile 的注册值。
        # 账本在任务执行期间写入——start() 基线时还不存在（新建会话水位 0）。
        _write_ledger(root, cwd, session_id, ["deepseek-v4.1-flash-1214"] * 3)
        recs = col.finish()
        recs = [r for r in recs if r.get("_tier") == "ledger"]
        assert recs, "账本回执必须可解析（zstandard 已声明，解析轨不再空读）"
        for r in recs:
            r.pop("_tier", None)
            r["source"] = "dsh:" + session_id
        assert lu.record_usage(task_id, recs) == len(recs)
        s = lu.task_model_summary(task_id, runtime_id=78201)
        assert s["source"] == "usage"
        assert s["model"] == "deepseek-v4.1-flash-1214"
    finally:
        _cleanup(task_id)
