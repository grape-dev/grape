"""Issue #4448：exit<0 信号终止强制留因（complete_task）+ 兜底摘要带语境（event_store）。

覆盖（对应 Spec 验收标准）：
① kill -15 无收尾：complete_task → agent_tasks.errors 非空含 cause；事件 result 同含
   cause 与 exit_code；failure_info 非纯 ProcessKilled；日志 WARNING 且文案
   Task ended (failed)、非 Task completed；
② 结构化收尾 + exit=-15：仍 override completed（不产生假失败），日志带
   cleanup_after_structured_output；errors 不写 cause 行；
③ 三路径 cause 可区分：user_cancel / task_timeout / unknown_termination 同一 exit=-15 落库
   各自 cause；
④ exit=0：日志保持 INFO Task completed（成功路径零回归）；
⑤ event_store #1503 兜底：exit<0 空 result → 摘要附 killed_by=SIGTERM / cause / agent，
   终态 ⇔ result 非空不变量与 #1503 兜底骨架保持。
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest


@pytest.fixture()
def svc_db(monkeypatch):
    """自内存库 fixture（#1503/#369 先例模式）：agent_tasks/events 全量 service 依赖。"""
    from src.domains.runtime.engine import service as svc
    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT, failure_info TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT '',
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '',
        runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.Lock())
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.Lock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.Lock())
    # 隔离：瞬时重试判定 / A2A auto-advance 外呼 / 事件回帖链不参与本测试
    import src.domains.runtime.engine.transient_retry as _tr
    monkeypatch.setattr(_tr, "retry_transient_task",
                        lambda *a, **k: False)
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: None)
    yield test_db
    test_db.close()


def _seed_task(conn, tid, seq, *, issue_id="", agent_type="coding"):
    from datetime import datetime, timezone
    conn.execute(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
        "repo_key, agent_type, skill, prompt, status, created_at) "
        "VALUES (?, 's', 7, ?, ?, 'gitcode:test/repo', ?, 'x', 'p', 'running', ?)",
        (tid, seq, issue_id, agent_type,
         datetime.now(timezone.utc).isoformat()))
    conn.execute(
        "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
        "actor, payload, agent_type, runtime, skill, status, created_at) "
        "VALUES (?, 'gitcode:test/repo', 'a2a_event', 'a2a', ?, 't', 's', '', '{}', "
        "?, 'eng-1', 'x', 'running', ?)",
        (seq, issue_id, agent_type, datetime.now(timezone.utc).isoformat()))
    conn.commit()


def _task_row(conn, tid):
    return conn.execute(
        "SELECT status, exit_code, errors, result_text FROM agent_tasks WHERE id=?",
        (tid,)).fetchone()


def _event_row(conn, seq):
    return conn.execute(
        "SELECT status, result, exit_code, failure_info FROM events WHERE seq=?",
        (seq,)).fetchone()


# ── ① kill -15 无收尾：errors / result / failure_info / 日志 四要素 ──────

class TestCompleteTaskForceCauseOnKill15:
    def test_kill15_no_output_writes_cause_everywhere(self, svc_db, caplog):
        """验收①：errors 含 cause；result 含 cause 与 exit_code；日志 WARNING 非 Task completed。"""
        import logging
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448a", 444801)
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            service.complete_task("t_4448a", "", exit_code=-15)
        t_status, t_exit, t_errors, t_result_text = _task_row(svc_db, "t_4448a")
        assert t_status == "failed"
        assert t_exit == -15
        # errors 非空且含可区分 cause（exit<0 无收尾 → 强制留因）
        assert t_errors, "#4448: kill -15 无收尾 → agent_tasks.errors 不得为空"
        assert "cause=" in t_errors, f"errors 含 cause: {t_errors}"
        assert "exit_code=-15" in t_errors
        # 事件 result 同时含 cause 与 exit_code
        e_status, e_result, e_exit, e_fi = _event_row(svc_db, 444801)
        assert e_status == "failed"
        assert "cause=" in e_result, f"result 含 cause: {e_result}"
        assert "-15" in e_result, f"result 含 exit_code: {e_result}"
        # failure_info 非纯 ProcessKilled（cause 细化）
        fi = json.loads(e_fi or "{}")
        assert fi, "#3433: failed 事件 failure_info 非空"
        assert fi["error_type"] != "ProcessKilled", "cause 细化后不再是纯 ProcessKilled"
        assert "cause=" in fi["message"]
        # 日志：WARNING 且文案 Task ended (failed)、非 Task completed
        _warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert _warns, "#4448: 失败收尾日志必须降 WARNING"
        _texts = " | ".join(r.getMessage() for r in caplog.records)
        assert "Task ended (failed)" in _texts
        assert "Task completed: t_4448a" not in _texts

    def test_kill15_cause_defaults_unknown_termination_when_unlabeled(self, svc_db, caplog):
        """Issue #5432（原验收③路径3修正）：worker 无登记上报 → 兜底 unknown_termination。

        无平台侧驱逐事件时不得断言 sandbox_evict（旧口径把未归因死亡记成沙箱驱逐）。
        """
        import logging
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448b", 444802)
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            service.complete_task("t_4448b", "engine partial stdout, no cause label", -15)
        _, _, t_errors, _ = _task_row(svc_db, "t_4448b")
        assert "cause=unknown_termination" in t_errors
        _, e_result, _, e_fi = _event_row(svc_db, 444802)
        assert "cause=unknown_termination" in e_result
        assert "sandbox_id=null" in e_result
        fi = json.loads(e_fi or "{}")
        assert fi["error_type"] == "UnknownTermination"
        assert fi["sandbox_id"] is None

    def test_kill15_with_worker_cause_label_kept_verbatim(self, svc_db):
        """验收③（路径1/2）：worker 上报文本带 cause 标签 → 服务端原样采信。"""
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448c", 444803)
        service.complete_task("t_4448c",
                               "SIGTERM(cause=user_cancel) exit_code=-15 | mid output", -15)
        _, _, t_errors, _ = _task_row(svc_db, "t_4448c")
        assert "cause=user_cancel" in t_errors
        _, e_result, _, e_fi = _event_row(svc_db, 444803)
        assert "cause=user_cancel" in e_result
        fi = json.loads(e_fi or "{}")
        assert fi["phase"] == "cancelled"
        assert fi["error_type"] == "CancelledByUser"

    def test_three_causes_distinguishable_same_exit_code(self, svc_db):
        """验收③：user_cancel / task_timeout / unknown_termination 同一 exit=-15 落库可区分。"""
        from src.domains.runtime.engine import service
        cases = [
            ("t_4448d1", 444804, "SIGTERM(cause=user_cancel) exit_code=-15 | x", "user_cancel"),
            ("t_4448d2", 444805, "SIGTERM(cause=task_timeout) exit_code=-15 | y", "task_timeout"),
            ("t_4448d3", 444806, "", "unknown_termination"),
        ]
        for tid, seq, text, expect in cases:
            _seed_task(svc_db, tid, seq)
            service.complete_task(tid, text, -15)
            _, _, t_errors, _ = _task_row(svc_db, tid)
            assert f"cause={expect}" in t_errors, f"{tid}: {t_errors}"
            _, e_result, _, _ = _event_row(svc_db, seq)
            assert f"cause={expect}" in e_result

    def test_kill15_without_event_seq_still_forces_task_errors(self, svc_db):
        """修正B覆盖：无 event_seq 的任务 exit<0 → agent_tasks.errors 同样强制留因。"""
        from datetime import datetime, timezone
        from src.domains.runtime.engine import service
        svc_db.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, skill, prompt, status, created_at) "
            "VALUES ('t_4448x', 's', 7, NULL, '', 'gitcode:test/repo', 'chat', 'x', 'p', "
            "'running', ?)",
            (datetime.now(timezone.utc).isoformat(),))
        svc_db.commit()
        service.complete_task("t_4448x", "", exit_code=-15)
        t_status, _, t_errors, _ = _task_row(svc_db, "t_4448x")
        assert t_status == "failed"
        assert "cause=unknown_termination" in t_errors, f"无 event_seq 任务也须留因: {t_errors}"

    def test_exit1_no_signal_prefix_not_forced(self, svc_db):
        """范围控制：exit=1（非信号）不强制终止语境，仅正常失败留因。"""
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448e", 444807)
        service.complete_task("t_4448e", "engine crashed with code 1", 1)
        _, _, t_errors, _ = _task_row(svc_db, "t_4448e")
        assert "cause=" not in (t_errors or "")


# ── ② 结构化收尾 + exit=-15：override completed 假失败保护 ─────────────

class TestStructuredOutputOverrideProtected:
    def test_kill15_with_structured_output_still_completed(self, svc_db, caplog):
        """验收②：完整结构化收尾 + exit=-15 → 仍 completed，日志带
        cleanup_after_structured_output；errors 不写 cause 行。"""
        import logging
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448f", 444810)
        structured = json.dumps({
            "actions": ["did the work"], "conclusion": "任务已完成，产出 PR",
            "artifacts": ["PR #9"], "next_step": "qa"}, ensure_ascii=False)
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            service.complete_task("t_4448f", structured, -15)
        t_status, t_exit, t_errors, _ = _task_row(svc_db, "t_4448f")
        assert t_status == "completed", "结构化收尾必须 override completed（假失败保护）"
        assert t_exit == 0
        # premature 未命中时 errors 不写；cause 强制留因也不写（有完整收尾）
        assert not (t_errors or "").strip() or "cause=" not in (t_errors or "")
        e_status, e_result, e_exit, e_fi = _event_row(svc_db, 444810)
        assert e_status == "completed"
        assert e_exit == 0
        _texts = " | ".join(r.getMessage() for r in caplog.records)
        assert "cleanup_after_structured_output" in _texts
        # override 后是成功语义：日志 INFO Task completed，非 WARNING Task ended (failed)
        _warns = [r for r in caplog.records if "Task ended (failed)" in r.getMessage()]
        assert not _warns

    def test_failed_task_with_structured_output_overriding_to_completed(self, svc_db, caplog):
        """幂等保护0 override（已 failed 的任务带结构化收尾迟到 complete）同样标注。"""
        import logging
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448g", 444811)
        svc_db.execute("UPDATE agent_tasks SET status='failed' WHERE id='t_4448g'")
        svc_db.commit()
        structured = json.dumps({
            "actions": ["late but done"], "conclusion": "迟到完整收尾"}, ensure_ascii=False)
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            service.complete_task("t_4448g", structured, -15)
        _texts = " | ".join(r.getMessage() for r in caplog.records)
        assert "overriding to completed" in _texts
        assert "cleanup_after_structured_output" in _texts


# ── ④ exit=0 成功路径零回归 ─────────────────────────────────────────────

class TestSuccessPathUnchanged:
    def test_exit0_keeps_info_task_completed(self, svc_db, caplog):
        import logging
        from src.domains.runtime.engine import service
        _seed_task(svc_db, "t_4448h", 444812)
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            service.complete_task("t_4448h", '{"conclusion": "done ok"}', 0)
        _texts = " | ".join(r.getMessage() for r in caplog.records)
        assert "Task completed: t_4448h" in _texts
        _warns = [r for r in caplog.records if "Task ended (failed)" in r.getMessage()]
        assert not _warns
        t_status, _, t_errors, _ = _task_row(svc_db, "t_4448h")
        assert t_status == "completed"
        assert not (t_errors or "").strip()


# ── ⑤ event_store #1503 兜底带语境 ─────────────────────────────────────

@pytest.fixture()
def ev_db(monkeypatch):
    _tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    _tmp.close()
    _conn = sqlite3.connect(_tmp.name, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("""
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT, issue_id TEXT, event_type TEXT, source TEXT,
            agent_type TEXT, title TEXT, actor TEXT, summary TEXT,
            payload TEXT, status TEXT, result TEXT,
            runtime TEXT, skill TEXT, exit_code INTEGER,
            duration REAL, agent_logs TEXT, failure_info TEXT,
            started_at TEXT, completed_at TEXT, created_at TEXT
        )
    """)
    _conn.commit()
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", _conn)
    monkeypatch.setattr(_sm, "db_lock", threading.Lock())
    monkeypatch.setattr(_es, "db", _conn)
    monkeypatch.setattr(_es, "db_lock", threading.Lock())
    yield _conn
    _conn.close()
    os.unlink(_tmp.name)


def _seed_running_event(conn, seq, agent_type="coding", runtime="eng-1"):
    conn.execute(
        "INSERT INTO events (seq, repo_key, issue_id, event_type, status, result, agent_type, "
        "runtime, created_at) VALUES (?, 'test/repo', '#4448', 'a2a_event', 'running', '', "
        "?, ?, '2026-11-26 10:00:00')",
        (seq, agent_type, runtime))
    conn.commit()


class TestEventStoreBackfillCauseContext:
    def test_empty_result_negative_exit_backfill_with_cause(self, ev_db):
        """验收⑤：exit<0 空 result → #1503 兜底骨架保持 + killed_by/cause/agent 语境。"""
        from src.domains.runtime.event_store import update_event_complete
        _seed_running_event(ev_db, 444820)
        update_event_complete(444820, "failed", exit_code=-15, result="")
        row = ev_db.execute("SELECT status, result, exit_code, completed_at "
                            "FROM events WHERE seq=?", (444820,)).fetchone()
        assert row["status"] == "failed"
        assert row["result"], "#1503 不变量：终态 result 非空"
        assert row["result"].startswith("failed (exit_code=-15"), \
            f"#1503 兜底骨架保持为前缀: {row['result']}"
        assert "killed_by=SIGTERM" in row["result"], f"kill 来源: {row['result']}"
        assert "cause=unknown_termination" in row["result"], f"cause 语境: {row['result']}"
        assert "agent=coding" in row["result"], f"agent 语境: {row['result']}"
        assert row["completed_at"], "#1105 不变量：completed_at 非空"

    def test_empty_result_zero_exit_backfill_unchanged(self, ev_db):
        """exit=0 空 result 兜底骨架不变（#1503 回归保护）。"""
        from src.domains.runtime.event_store import update_event_complete
        _seed_running_event(ev_db, 444821)
        update_event_complete(444821, "failed", exit_code=1, result="")
        row = ev_db.execute("SELECT result FROM events WHERE seq=?", (444821,)).fetchone()
        assert row["result"] == "failed (exit_code=1)"

    def test_explicit_result_not_overwritten_by_backfill(self, ev_db):
        from src.domains.runtime.event_store import update_event_complete
        _seed_running_event(ev_db, 444822)
        update_event_complete(444822, "failed", exit_code=-15,
                              result="SIGTERM(cause=user_cancel) exit_code=-15 | mid")
        row = ev_db.execute("SELECT result FROM events WHERE seq=?", (444822,)).fetchone()
        assert row["result"].startswith("SIGTERM(cause=user_cancel)")
