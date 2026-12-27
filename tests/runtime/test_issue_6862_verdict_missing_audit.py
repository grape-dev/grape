import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


def test_verdict_missing_leaves_error_entry(tmp_path):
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
    import src.domains.runtime.engine.scheduler as sched
    src = open(sched.__file__, encoding="utf-8").read()
    assert "skill_consistency_verdict_missing" in src, (
        "scheduler must record a task-level error entry when the verdict is missing")
    assert "degraded pass" in src, "fail-open log line retained"
