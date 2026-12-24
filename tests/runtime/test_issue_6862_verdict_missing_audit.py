# -*- coding: utf-8 -*-
"""设备域闸 F2：requeue 预检 skill 一致性 verdict 缺失时的任务级留痕。

旧口径（就地 verify）不存在「结论缺失」形态；#6862 改为直接消费物化入口写回的
结论后，物化异常未写结论时 requeue 会静默放行。本套件钉住：留痕原语把
skill_consistency_verdict_missing 落进 agent_tasks.errors（静默放行可审计），
scheduler 分支存在该 code 的留痕与 fail-open 日志。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


def test_verdict_missing_leaves_error_entry(tmp_path):
    # 留痕原语语义：_append_task_error 把 entry 落进 agent_tasks.errors 且可解析回读
    from src.domains.runtime.engine.transient_retry import (
        parse_task_errors, _append_task_error, db_lock, db)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", ("f2-probe-task",))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, "
            "agent_type, skill, prompt, env_extra, cwd, event_seq, repo_key, "
            "issue_id, user_id, account, skill_files, created_at) "
            "VALUES ('f2-probe-task', 'f2-ses', 0, 'pending', 'qa', 'pr', '', "
            "'{}', '/tmp/f2', 1, 'r', '#7', 1, '', '{}', '')")
        db.commit()
    try:
        _append_task_error("f2-probe-task", {
            "code": "skill_consistency_verdict_missing",
            "message": "requeue preflight passed without a skill "
                       "consistency verdict"})
        with db_lock:
            c = db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                      ("f2-probe-task",))
            row = c.fetchone()
        errs = parse_task_errors(row[0] if row else None)
        assert any(e.get("code") == "skill_consistency_verdict_missing"
                   for e in errs), f"entry not persisted: {errs}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", ("f2-probe-task",))
            db.commit()


def test_scheduler_branch_writes_entry():
    """钉 scheduler 真实分支: verdict 缺失时调用 _append_task_error 留痕。

    分支在 no_progress preflight 深层内联，最小驱动不可行，以源码静态断言钉住
    code 存在 + fail-open 日志保留；行号漂移由字面量断言弹性吸收。
    """
    import src.domains.runtime.engine.scheduler as sched
    src = open(sched.__file__, encoding="utf-8").read()
    assert "skill_consistency_verdict_missing" in src, (
        "scheduler must record a task-level error entry when the verdict is missing")
    assert "degraded pass" in src, "fail-open log line retained"
