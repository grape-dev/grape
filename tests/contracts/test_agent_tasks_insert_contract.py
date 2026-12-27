import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/test-agenttasks-insert"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _clean()


def teardown_function():
    _clean()


def _row(seq):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT id, event_seq, status, runtime_id, skill, pool_tag, pool_engine_ids, "
            "pool_engine_source "
            "FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, seq),
        ).fetchone()



from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST


def test_task_insert_row_fully_covers_columns():
    kw = {c: (0 if c in ("skill_id", "runtime_id", "user_id", "attempts",
                         "affinity_runtime_id", "event_seq") else "")
          for c in _TASK_COLUMNS_LIST}
    row = ep._task_insert_row(_TASK_COLUMNS_LIST, **kw)
    assert len(row) == len(_TASK_COLUMNS_LIST)
    for key in ("pool_tag", "pool_engine_ids", "id", "status"):
        assert key in kw and (kw[key] is not None), f"列 {key} 必须提供占位"


def test_task_insert_row_missing_column_raises():
    kw = {c: "" for c in _TASK_COLUMNS_LIST}
    kw.pop("pool_engine_ids")
    import pytest

    with pytest.raises(ValueError):
        ep._task_insert_row(_TASK_COLUMNS_LIST, **kw)


def test_task_insert_row_supplies_registered_nullable_default():
    kw = {c: "" for c in _TASK_COLUMNS_LIST}
    kw.pop("attachments")
    row = ep._task_insert_row(_TASK_COLUMNS_LIST, **kw)
    assert row[_TASK_COLUMNS_LIST.index("attachments")] == "[]"



def test_create_direct_task_inserts_row():
    seq = 9001
    tid = ep._create_direct_task(REPO, seq, "vod", "opencode", "vod",
                                 skill_path="skills/vod/SKILL.md", engine_id=0,
                                 evt={"issue_id": "#1"})
    assert tid, "create_direct_task 应返回 task_id（不允许 bindings 异常）"
    row = _row(seq)
    assert row, "agent_tasks 应有该事件行"
    assert row[1] == seq and row[2] == "queued"
    assert row[4] == "vod"
    assert row[5] == "" and row[6] == ""
    assert row[7] == ""


def test_create_failed_task_inserts_failed_snapshot():
    seq = 9002
    ep._create_failed_task(REPO, seq, "vod", "opencode", "vod", skill_path="",
                           skill_id=0, evt={"type": "issue_opened", "issue_id": "#2"},
                           issue_id="#2", runtime_id=0)
    row = _row(seq)
    assert row, "agent_tasks 应有 failed 快照行"
    assert row[1] == seq and row[2] == "failed"
    assert row[7] == ""
    with db_lock:
        c = db.cursor()
        errs = c.execute("SELECT errors FROM agent_tasks WHERE repo_key=? AND event_seq=?",
                         (REPO, seq)).fetchone()[0]
    assert "engine_unavailable" in (errs or "")


def test_create_direct_task_no_bindings_error_in_db():
    from datetime import datetime, timezone

    seq = 9003
    now = datetime.now(timezone.utc).isoformat()
    defaults = {"skill_id": 0, "runtime_id": 0, "user_id": 0, "attempts": 0,
                "affinity_runtime_id": 0, "event_seq": seq, "exit_code": None,
                "completed_at": None}
    kw = {c: defaults.get(c, "") for c in _TASK_COLUMNS_LIST}
    kw.update({
        "id": "t_ct_contract", "agent_session_id": "s_any",
        "issue_id": "#3", "repo_key": REPO,
        "agent_type": "vod", "skill": "vod",
        "event_type": "issue_opened",
        "account": "owner/test-agenttasks-insert",
        "env_extra": "{}", "skill_files": "{}",
        "project_info_files": "{}", "project_info_meta": "{}", "knowledge_files": "{}",
        "project_info_file_urls": "{}", "knowledge_file_urls": "{}",
        "pool_agent_type": "", "pool_tag": "", "pool_engine_ids": "", "pool_engine_source": "",
        "status": "queued", "result_text": "", "errors": "", "stderr": "",
        "usage_json": "{}", "started_at": now, "created_at": now,
    })
    row = ep._task_insert_row(_TASK_COLUMNS_LIST, **kw)
    assert len(row) == len(_TASK_COLUMNS_LIST), "列数必须一致"
    with db_lock:
        c = db.cursor()
        c.execute(
            f"INSERT INTO agent_tasks ({','.join(_TASK_COLUMNS_LIST)}) VALUES "
            f"({','.join(['?'] * len(_TASK_COLUMNS_LIST))})", row)
        db.commit()
    assert _row(seq) is not None


def test_insert_call_sites_cover_all_columns_statically():
    import inspect
    import re as _re

    def _missing(fn):
        src = inspect.getsource(fn)
        return [c for c in _TASK_COLUMNS_LIST
                if not _re.search(rf"(^|[\s,(]){_re.escape(c)}\s*=", src, _re.M)]

    assert not _missing(ep._create_direct_task), (
        f"_create_direct_task 未覆盖列: {_missing(ep._create_direct_task)}")
    assert not _missing(ep._create_failed_task), (
        f"_create_failed_task 未覆盖列: {_missing(ep._create_failed_task)}")


def test_failed_snapshot_records_pool_engine_source_column():
    seq = 9004
    ep._create_failed_task(REPO, seq, "sre", "opencode", "sre", skill_path="", skill_id=0,
                           evt={"type": "issue_opened", "issue_id": "#4"}, issue_id="#4", runtime_id=0)
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, pool_engine_source FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, seq)).fetchone()
    assert row, "失败快照应落库（缺列时会整条丢弃）"
    assert row[0] == "failed" and (row[1] or "") == ""


def test_direct_and_failed_rows_carry_engine_priorities_placeholder():
    seq_d, seq_f = 9101, 9102
    tid = ep._create_direct_task(REPO, seq_d, "vod", "opencode", "vod",
                                 skill_path="skills/vod/SKILL.md", engine_id=0,
                                 evt={"issue_id": "#101"})
    assert tid, "direct 任务行必须落库"
    ep._create_failed_task(REPO, seq_f, "vod", "opencode", "vod", skill_path="",
                           skill_id=0, evt={"type": "issue_opened", "issue_id": "#102"},
                           issue_id="#102", runtime_id=0)
    with db_lock:
        c = db.cursor()
        rows = dict(c.execute(
            "SELECT event_seq, engine_priorities FROM agent_tasks "
            "WHERE repo_key=? AND event_seq IN (?, ?)", (REPO, seq_d, seq_f)).fetchall())
    assert seq_d in rows and (rows[seq_d] or "") == "", "direct 行 engine_priorities 应为空串占位"
    assert seq_f in rows and (rows[seq_f] or "") == "", "failed 快照 engine_priorities 应为空串占位"
