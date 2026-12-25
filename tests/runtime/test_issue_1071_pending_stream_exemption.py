import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

RT_REMOTE = 9321
CRED_REMOTE = 9421
RK = "gitcode:longtask/test1071"

PENDING_TIMEOUT_DEFAULT = 5400
STREAM_ACTIVE_WINDOW = 600


def _iso(dt):
    return dt.isoformat()


def _utcnow():
    return datetime.now(timezone.utc)


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "agent_runtimes", "events", "runtime_credentials"):
            try:
                c.execute(f"DELETE FROM {t} WHERE runtime_id IN ({RT_REMOTE}) "
                          "OR id LIKE 't_i1071%' OR repo_key='longtask/test1071'")
            except Exception:
                pass
        try:
            c.execute("DELETE FROM autopilot_executions WHERE a2a_seq >= 10800 AND a2a_seq < 10900")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i1071%'")
        except Exception:
            pass
        db.commit()


def _seed_runtime(rid, cid, busy=1):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        if "busy_slots" not in cols:
            c.execute("ALTER TABLE agent_runtimes ADD COLUMN busy_slots INTEGER DEFAULT 0")
        if "max_concurrent" not in cols:
            c.execute("ALTER TABLE agent_runtimes ADD COLUMN max_concurrent INTEGER DEFAULT 4")
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at) VALUES (?,?,?,?,1,1,?,?,?)",
            (rid, f"rt-{rid}", cid, "online", busy, 4, _iso(_utcnow())))
        db.commit()


def _seed_task(tid, seq, status="pending_self_report", pending_since=None, issue_id="#1071"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, event_seq, "
            "skill, started_at, pending_since) VALUES (?,?,?,?,?, 'vod', 'a2a_event', ?, ?, '', '{}', ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, RT_REMOTE, RK, issue_id, status, "deploy long task",
             "{}", seq, "", _iso(_utcnow()), pending_since))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,?,?, 'running', 'A2A: → sre', '')",
            (seq, RK, issue_id, "a2a_event", "sre"))
        db.commit()


def _seed_exec(exec_id):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (exec_id,))
        c.execute(
            "INSERT INTO autopilot_executions (id, task_id, status, a2a_seq) VALUES (?,?,?,?)",
            (exec_id, 77, "dispatched", exec_id))
        db.commit()


def _seed_message(tid, age_seconds):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO task_messages (task_id, seq, type, tool, content, input_json, output, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (tid, 1, "text", "", "部署进行中", "", "",
             (_utcnow() - timedelta(seconds=age_seconds)).isoformat()))
        db.commit()


def _task_status(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]


def _busy(rid):
    with db_lock:
        r = db.cursor().execute(
            "SELECT busy_slots FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        return r[0] if r else None


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()



class TestActiveStreamExemption:
    def test_recent_task_message_blocks_timeout(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_a1", 10801,
                   pending_since=_iso(_utcnow() - timedelta(seconds=1900)))
        _seed_message("t_i1071_a1", age_seconds=60)
        _sweep_pending_self_report_timeouts()
        assert _task_status("t_i1071_a1") == "pending_self_report", \
            "执行流活跃（<600s 有写入）不得判 timeout_failed（Issue #1071 误杀场景）"
        assert _busy(RT_REMOTE) == 1, "豁免路径不得释放 busy 槽"

    def test_message_at_window_edge_599s_exempts(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_a2", 10802,
                   pending_since=_iso(_utcnow() - timedelta(seconds=5500)))
        _seed_message("t_i1071_a2", age_seconds=599)
        _sweep_pending_self_report_timeouts()
        assert _task_status("t_i1071_a2") == "pending_self_report"



class TestSilentTimeoutStillSwept:
    def test_stale_stream_over_timeout_swept_full_chain(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_s1", 10803,
                   pending_since=_iso(_utcnow() - timedelta(seconds=5500)))
        _seed_message("t_i1071_s1", age_seconds=700)
        _seed_exec(10803)
        n = _sweep_pending_self_report_timeouts()
        assert n >= 1
        assert _task_status("t_i1071_s1") == "timeout_failed"
        ev = db.cursor().execute(
            "SELECT status FROM events WHERE seq=10803").fetchone()
        with db_lock:
            ev = db.cursor().execute(
                "SELECT status FROM events WHERE seq=?", (10803,)).fetchone()
        assert ev[0] == "failed"
        assert _busy(RT_REMOTE) == 0

    def test_silent_stream_sweep_delayed_until_quiet_600s(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_s2", 10804,
                   pending_since=_iso(_utcnow() - timedelta(seconds=5500)))
        _seed_message("t_i1071_s2", age_seconds=100)
        _sweep_pending_self_report_timeouts()
        assert _task_status("t_i1071_s2") == "pending_self_report", \
            "沉默未满 600s 静默窗时先豁免一轮，避免扫描间隙误杀"



class TestNoMessagesFallback:
    def test_no_messages_expired_pending_still_swept(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_n1", 10805,
                   pending_since=_iso(_utcnow() - timedelta(seconds=5500)))
        _sweep_pending_self_report_timeouts()
        assert _task_status("t_i1071_n1") == "timeout_failed"



class TestTimeoutThresholdDefault:
    def test_default_is_5400(self):
        import importlib
        import src.domains.runtime.engine.scheduler as sched
        importlib.reload(sched)
        assert sched.PENDING_SELF_REPORT_TIMEOUT_SECONDS == 5400

    def test_pending_within_5400s_not_swept(self):
        from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_w1", 10806,
                   pending_since=_iso(_utcnow() - timedelta(seconds=5300)))
        _seed_message("t_i1071_w1", age_seconds=5900)
        _sweep_pending_self_report_timeouts()
        assert _task_status("t_i1071_w1") == "pending_self_report"



class TestLateSuccessWarning:
    def test_complete_after_timeout_failed_with_evidence_logs_warning(self, caplog):
        from src.domains.runtime.engine.service import complete_task
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=0)
        _seed_task("t_i1071_w1a", 10807, status="timeout_failed",
                   pending_since=_iso(_utcnow() - timedelta(seconds=5600)))
        _seed_message("t_i1071_w1a", age_seconds=120)
        import logging
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            complete_task("t_i1071_w1a", "plain late success text", exit_code=0)
        assert _task_status("t_i1071_w1a") == "timeout_failed", "终态不得被迟到上报翻转"
        assert any("skip complete_task" in r.message and "t_i1071_w1a" in r.message
                   for r in caplog.records), "迟到上报应走 skip 日志（终态语义由上游复活机制承担）"

    def test_complete_after_timeout_failed_without_evidence_no_warning(self, caplog):
        from src.domains.runtime.engine.service import complete_task
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=0)
        _seed_task("t_i1071_w2", 10808, status="timeout_failed",
                   pending_since=_iso(_utcnow() - timedelta(seconds=5600)))
        import logging
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            complete_task("t_i1071_w2", "plain late success text", exit_code=0)
        assert _task_status("t_i1071_w2") == "timeout_failed"
        assert not any("误杀对账" in r.message for r in caplog.records)
        assert any("skip complete_task" in r.message for r in caplog.records), "无证据迟到上报同样走 skip"



class TestRegressionNormalPaths:
    def test_pending_self_report_completes_normally(self):
        from src.domains.runtime.engine.service import complete_task
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=1)
        _seed_task("t_i1071_r1", 10809,
                   pending_since=_iso(_utcnow() - timedelta(seconds=1900)), issue_id="")
        _seed_message("t_i1071_r1", age_seconds=30)
        complete_task("t_i1071_r1", '{"actions":["x"],"conclusion":"done"}', exit_code=0)
        assert _task_status("t_i1071_r1") == "completed"

    def test_timeout_failed_still_rejects_late_update(self):
        from src.domains.runtime.engine.service import update_task_status
        _seed_runtime(RT_REMOTE, CRED_REMOTE, busy=0)
        _seed_task("t_i1071_r2", 10810, status="timeout_failed")
        update_task_status("t_i1071_r2", "completed", result_text="迟到完成")
        assert _task_status("t_i1071_r2") == "timeout_failed"
