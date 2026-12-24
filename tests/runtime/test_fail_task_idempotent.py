from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test/%'")
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) VALUES (?, ?, ?, ?)",
            (seq, "gitcode:test/repo", "issue_opened", status),
        )
        db.commit()


def _insert_task(task_id, event_seq, status="running", created_offset_s=0, repo_key="gitcode:test/repo"):
    ts = (datetime.now(timezone.utc) + timedelta(seconds=created_offset_s)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-1", 7, event_seq, "#3", repo_key, "vod", "p", status, ts),
        )
        db.commit()


def _event_status(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return row[0] if row else None


def _task_status(tid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
        row = c.fetchone()
    return row[0] if row else None


class TestFailTaskIdempotent:
    def test_already_failed_skips_and_leaves_event_running(self):
        _insert_event(590, status="running")
        _insert_task("t_old", 590, status="failed", created_offset_s=-120)

        service.fail_task("t_old", "engine errors: invalid completion (replayed)", exit_code=-1)

        assert _event_status(590) == "running", "已 failed 任务的重复上报不得覆盖事件状态"
        assert _task_status("t_old") == "failed"

    def test_stale_report_discarded_when_newer_sibling_exists(self):
        _insert_event(590, status="running")
        _insert_task("t_old", 590, status="running", created_offset_s=-120)
        _insert_task("t_new", 590, status="queued", created_offset_s=-1)

        service.fail_task("t_old", "engine errors: old report", exit_code=-1)

        assert _task_status("t_old") == "running", "过期上报不得把旧任务改成 failed"
        assert _event_status(590) == "running", "过期上报不得回写事件终态（重派后的 running 要保住）"

    def test_normal_fail_still_works(self):
        _insert_event(591, status="running")
        _insert_task("t_only", 591, status="running", created_offset_s=-5)

        service.fail_task("t_only", "engine crashed", exit_code=-1)

        assert _task_status("t_only") == "failed"
        assert _event_status(591) == "failed"

    def test_same_task_twice_is_idempotent(self):
        _insert_event(592, status="running")
        _insert_task("t_twice", 592, status="running", created_offset_s=-5)

        service.fail_task("t_twice", "first error", exit_code=-1)
        service.fail_task("t_twice", "second error (replay)", exit_code=-1)

        assert _task_status("t_twice") == "failed"
        assert _event_status(592) == "failed"

    def test_no_event_seq_does_not_crash(self):
        _insert_task("t_noevt", None, status="running", created_offset_s=-5)
        service.fail_task("t_noevt", "boom", exit_code=-1)
        assert _task_status("t_noevt") == "failed"


class TestTaskCreatedKey:

    def test_iso_with_tz_beats_local_space_format(self):
        iso = service._task_created_key("2026-10-19T09:42:07.122554+00:00")
        loc = service._task_created_key("2026-10-19 09:40:05")
        assert iso > loc

    def test_ordering_within_same_format(self):
        a = service._task_created_key("2026-10-19T09:40:05.576337+00:00")
        b = service._task_created_key("2026-10-19T09:42:07.122554+00:00")
        assert b > a

    def test_empty_and_garbage(self):
        assert service._task_created_key("") == (0, 0.0, "")
        assert service._task_created_key(None)[0] == 0
        assert service._task_created_key("garbage")[0] == 0
