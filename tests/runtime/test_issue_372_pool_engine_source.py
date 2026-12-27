import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.pipeline.event_pipeline import db, db_lock

REPO = "gitcode:owner/test-issue372-pool-engine-source"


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


def _get_task_row(seq):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT id, event_seq, status, pool_engine_source, errors "
            "FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, seq),
        ).fetchone()



def test_task_columns_list_contains_pool_engine_source():
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    assert "pool_engine_source" in _TASK_COLUMNS_LIST, (
        "pool_engine_source 必须在 _TASK_COLUMNS_LIST 中——"
        "若移除该列需同步更新 _create_direct_task / _create_failed_task 的 _task_insert_row 调用"
    )



def test_create_direct_task_inserts_row_with_pool_engine_source():
    from src.domains.runtime.pipeline import event_pipeline as ep

    seq = 9101
    tid = ep._create_direct_task(
        REPO, seq, "vod", "opencode", "vod",
        skill_path="skills/vod/SKILL.md", engine_id=0,
        evt={"issue_id": "#101"},
    )

    assert tid, (
        "_create_direct_task 应返回非空 task_id——"
        "空字符串说明 _task_insert_row 抛 ValueError 被内部 try/except 吞掉"
    )
    assert tid.startswith("t_"), f"task_id 应以 t_ 开头，实际: {tid}"

    row = _get_task_row(seq)
    assert row is not None, "agent_tasks 应有该事件行"
    assert row[0] == tid, f"DB 中 task_id 应与返回值一致: {row[0]} vs {tid}"
    assert row[3] == "", f"pool_engine_source 应为空字符串，实际: {row[3]!r}"

    assert row[1] == seq, f"event_seq 应为 {seq}，实际: {row[1]}"
    assert row[2] == "queued", f"status 应为 queued，实际: {row[2]}"



def test_create_failed_task_inserts_failed_snapshot_with_pool_engine_source():
    from src.domains.runtime.pipeline import event_pipeline as ep

    seq = 9102
    ep._create_failed_task(
        REPO, seq, "vod", "opencode", "vod",
        skill_path="", skill_id=0,
        evt={"type": "issue_opened", "issue_id": "#102"},
        issue_id="#102", runtime_id=0,
    )

    row = _get_task_row(seq)
    assert row is not None, "agent_tasks 应有 failed 快照行"
    assert row[3] == "", f"pool_engine_source 应为空字符串，实际: {row[3]!r}"

    assert row[1] == seq, f"event_seq 应为 {seq}，实际: {row[1]}"
    assert row[2] == "failed", f"status 应为 failed，实际: {row[2]}"
    assert row[4], "errors 应非空（含 engine_unavailable 原因）"
