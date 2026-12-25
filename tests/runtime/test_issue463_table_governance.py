import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))



def _align_db(*mod_names):
    import importlib
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_lock
    for name in mod_names:
        mod = importlib.import_module(name)
        if hasattr(mod, "db"):
            mod.db = _sm_db
        if hasattr(mod, "db_lock"):
            mod.db_lock = _sm_lock

_OLD = "2020-01-01 00:00:00"
_ALL_FIELDS = {
    "prompt": "old prompt",
    "result_text": "old result",
    "skill_files": '{"sk": {"SKILL.md": "x"}}',
    "project_info_files": '{"project-graph.md": "BIG"}',
    "project_info_meta": '{"last_commit_sha": "abc"}',
    "knowledge_files": '{"agent/tips.md": "K"}',
    "env_extra": '{"GRAPE_X": "1"}',
    "errors": "err",
    "stderr": "std",
    "usage_json": '{"session_id": "s"}',
}
_COLS = ",".join(_ALL_FIELDS)
_PH = ",".join("?" * len(_ALL_FIELDS))


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for tid in ("t463_old", "t463_recent", "t463_term_c", "t463_term_f", "t463_term_x",
                    "t463_running_old", "t463_recent_c"):
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        db.commit()


def _insert_task(tid, status, created_at, fields=None):
    from src.kernel.session_manager import db, db_lock
    vals = dict(_ALL_FIELDS)
    if fields is not None:
        vals.update(fields)
    with db_lock:
        c = db.cursor()
        c.execute(
            f"INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, created_at, {_COLS}) "
            f"VALUES (?,?,?,?,?,{_PH})",
            (tid, "sess-" + tid, 1, status, created_at, *[_ALL_FIELDS[k] for k in _ALL_FIELDS]),
        )
        db.commit()


def setup_function():
    _clean()


def teardown_function():
    _clean()



def test_p0_retention_is_7_days():
    from src.domains.runtime.engine.table_maintenance import _AGENT_TASKS_RETENTION_DAYS
    assert _AGENT_TASKS_RETENTION_DAYS == 7


def test_p0_cleanup_nullifies_all_10_fields_for_old_completed():
    from src.domains.runtime.engine.table_maintenance import cleanup_old_agent_tasks_fields
    _align_db("src.domains.runtime.engine.table_maintenance")
    _insert_task("t463_old", "completed", _OLD)
    from src.kernel.session_manager import db, db_lock
    updated = cleanup_old_agent_tasks_fields()
    assert updated >= 1
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT {_COLS} FROM agent_tasks WHERE id='t463_old'")
        row = dict(zip(_ALL_FIELDS, c.fetchone()))
    assert row["prompt"] == ""
    assert row["result_text"] == ""
    for k in ("skill_files", "project_info_files", "project_info_meta", "knowledge_files",
              "env_extra", "errors", "stderr", "usage_json"):
        assert row[k] is None, f"字段 {k} 应被置 NULL，实际 {row[k]!r}"


def test_p0_cleanup_keeps_recent_completed_and_running():
    from src.domains.runtime.engine.table_maintenance import cleanup_old_agent_tasks_fields
    _align_db("src.domains.runtime.engine.table_maintenance")
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    _insert_task("t463_recent", "completed", recent)
    _insert_task("t463_running_old", "running", _OLD)
    from src.kernel.session_manager import db, db_lock
    cleanup_old_agent_tasks_fields()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT result_text, skill_files FROM agent_tasks WHERE id='t463_recent'")
        assert c.fetchone() == ("old result", '{"sk": {"SKILL.md": "x"}}')
        c.execute("SELECT result_text FROM agent_tasks WHERE id='t463_running_old'")
        assert c.fetchone()[0] == "old result"



def test_p1_delete_old_terminal_tasks_and_messages():
    from src.domains.runtime.engine.table_maintenance import delete_old_agent_tasks
    from src.kernel.session_manager import db, db_lock
    _align_db("src.domains.runtime.engine.table_maintenance")
    for tid, st in (("t463_term_c", "completed"), ("t463_term_f", "failed"),
                    ("t463_term_x", "cancelled")):
        _insert_task(tid, st, _OLD)
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO task_messages (task_id, seq, type, content) VALUES (?,?,?,?)",
                      (tid, 1, "text", "m"))
            db.commit()
    recent = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    _insert_task("t463_recent_c", "completed", recent)
    _insert_task("t463_running_old", "running", _OLD)

    deleted = delete_old_agent_tasks()
    assert deleted >= 3
    with db_lock:
        c = db.cursor()
        for tid in ("t463_term_c", "t463_term_f", "t463_term_x"):
            c.execute("SELECT COUNT(*) FROM agent_tasks WHERE id=?", (tid,))
            assert c.fetchone()[0] == 0
            c.execute("SELECT COUNT(*) FROM task_messages WHERE task_id=?", (tid,))
            assert c.fetchone()[0] == 0, f"{tid} 的 task_messages 应连带删除"
        c.execute("SELECT COUNT(*) FROM agent_tasks WHERE id IN ('t463_recent_c','t463_running_old')")
        assert c.fetchone()[0] == 2



class _FakeStorage:
    def generate_file_urls(self, filtered_files):
        return {rel: {"url": "https://obs.example.com/" + rel, "storage_key": "knowledge/" + rel}
                for rel in filtered_files if rel == "project-graph.md"}


def test_p2_enqueue_url_wins_over_inline_content():
    from src.domains.runtime.engine.service import enqueue_task
    _align_db("src.domains.runtime.engine.service")
    collected = {
        "project_info": {"project-graph.md": {"content": "BIG"}, "member/extra.md": {"content": "M"}},
        "knowledge": {"agent/tips.md": {"content": "K"}},
        "meta": {"last_commit_sha": "abc"},
    }
    with patch("src.domains.runtime.storage.get_storage", return_value=_FakeStorage()), \
         patch("src.domains.runtime.engine.service.collect_knowledge_files", return_value=collected):
        tid = enqueue_task(
            agent_session_id="sess-463", runtime_id=1, prompt="p",
            repo_key="gitcode:org/repo463", agent_type="coding",
            project_info_files={"project-graph.md": "BIG", "member/extra.md": "M"},
            project_info_meta={"last_commit_sha": "abc"},
            knowledge_files={"agent/tips.md": "K"},
        )
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT project_info_files, knowledge_files, project_info_file_urls, "
                      "knowledge_file_urls FROM agent_tasks WHERE id=?", (tid,))
            pif, kf, pifu, kfu = c.fetchone()
        assert json.loads(pif)["project-graph.md"] == ""
        assert json.loads(pif)["member/extra.md"] == "M"
        assert json.loads(kf)["agent/tips.md"] == "K"
        assert "project-graph.md" in json.loads(pifu)
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            db.commit()



def test_p3_seed_rules_cover_agent_tasks_metrics():
    from src.domains.insight.observability import alerts as al
    from src.kernel.session_manager import db, db_lock
    al.seed_rules()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT metric, threshold, level FROM obs_alert_rules "
                  "WHERE metric IN ('agent_tasks_rows','agent_tasks_mb')")
        rules = {r[0]: (r[1], r[2]) for r in c.fetchall()}
    assert "agent_tasks_rows" in rules and rules["agent_tasks_rows"][1] == "platform"
    assert rules["agent_tasks_rows"][0] > 0
    assert "agent_tasks_mb" in rules and rules["agent_tasks_mb"][0] > 0


def test_p3_platform_metrics_expose_agent_tasks_rows():
    from src.domains.insight.observability import alerts as al
    vals = al._platform_metrics()
    assert "agent_tasks_rows" in vals
    assert vals["agent_tasks_rows"] >= 0
