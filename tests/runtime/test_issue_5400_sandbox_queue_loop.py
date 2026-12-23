"""Issue #5400：沙箱容量预检排队的「回池 + 退避 + 唤醒」闭环回归用例。

覆盖验收：
1. 同一 task 连续 throttle ≥3 次 → 回池停放（``queue_parked_until``），认领候选
   枚举不再选中它 —— 容量不足期 claim 次数被压到 ≤3，不再 ≈3.7s/次空转；
2. 槽位释放 → ``wake_earliest_queued`` 按 ``created_at`` 唤醒最早排队任务
   （清停放/清零计数），最早任务先被认领（消除后建任务插队）；
3. 排队 >900s → ``sandbox_setup_queued_long`` 指标行 + WARNING，按 task 幂等
   （单条/轮次），任务仍在池中（status=queued、runtime_id=0，不判死）；
4. 容量预检排队回池**不写** ``RECENT_FORCE_REQUEUE``（写 ``RECENT_QUEUE_REQUEUE``，
   auto-fix 守卫两者都识别）；真实 force-requeue 仍写 FORCE 标记；
   排队回池保留 created_at（FIFO/唤醒序），真实 force 仍推队尾；
5. ``precheck_queued`` 指标带 attempt 维度（第几次排队尝试可区分）。
"""
import json
import os
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import sandbox_queue as sq


# ---------------------------------------------------------------- fixture
@pytest.fixture()
def queue_db(monkeypatch):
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
        issue_session_id TEXT DEFAULT '', project_info_files TEXT DEFAULT '{}',
        project_info_meta TEXT DEFAULT '{}', knowledge_files TEXT DEFAULT '{}',
        project_info_file_urls TEXT DEFAULT '{}', knowledge_file_urls TEXT DEFAULT '{}',
        attempts INTEGER DEFAULT 0, pool_agent_type TEXT DEFAULT '',
        affinity_runtime_id INTEGER DEFAULT 0, pool_tag TEXT DEFAULT '',
        pool_engine_ids TEXT DEFAULT '', pool_engine_uids TEXT DEFAULT '',
        pool_selector TEXT,
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0,
        self_reported INTEGER DEFAULT 0, exit_code INTEGER,
        result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT '', pool_engine_source TEXT DEFAULT '',
        serial_wait_since TEXT, no_session_redispatch_count INTEGER DEFAULT 0,
        queue_throttle_streak INTEGER DEFAULT 0, queue_parked_until TEXT DEFAULT NULL,
        queue_long_alerted_at TEXT DEFAULT NULL, skill_allow_user INTEGER DEFAULT 0
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', owner_id TEXT DEFAULT '',
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4,
        max_concurrent_source TEXT DEFAULT '', max_concurrent_base INTEGER DEFAULT 0,
        probe_status TEXT DEFAULT '', role_tags TEXT DEFAULT '', backend_status TEXT DEFAULT '',
        worker_version TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL,
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '', runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    CREATE TABLE grape_t_cloud_sandboxes (
        id TEXT PRIMARY KEY, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        sandbox_id TEXT DEFAULT '', provider TEXT DEFAULT '', provider_id TEXT DEFAULT '',
        state TEXT DEFAULT 'creating', sandbox_url TEXT DEFAULT '',
        created_at TEXT, last_refresh_at TEXT, agent_installed INTEGER DEFAULT 0,
        kill_attempts INTEGER DEFAULT 0, task_id TEXT DEFAULT '', stage TEXT DEFAULT '',
        expire_at TEXT DEFAULT '', attempt INTEGER DEFAULT 0, created_by INTEGER DEFAULT 0,
        template_id TEXT DEFAULT '', template_name TEXT DEFAULT '', engine_type TEXT DEFAULT '',
        last_error TEXT DEFAULT ''
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.RLock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.RLock())
    # 健康闸由 claim 侧既有用例覆盖（health_scorer 依赖运行库表），本文件聚焦排队闭环行为。
    monkeypatch.setattr(svc, "_claim_engine_healthy", lambda _rid: True)
    sq.reset_long_scan_cache()
    yield test_db
    test_db.close()


def _mk_engine(c, rid, tag="coding", runtime_type="cloud", provider_id="p1", max_concurrent=4):
    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
        "last_seen_at, probe_status, role_tags, worker_version, max_concurrent, "
        "provider, runtime_type, runtime_info) "
        "VALUES (?,?,'online',1,1,63,?,'ok','','v1',?,'cubesandbox',?,?)",
        (rid, f"hermes:cube:{provider_id}:{rid}", _now, max_concurrent, runtime_type,
         json.dumps({"provider_id": provider_id, "engine_type": "hermes"} if provider_id else {})))
    c.execute("INSERT OR IGNORE INTO runtime_credentials (id, scope, owner_id, owner_name, status) "
              "VALUES (63,'global','','','active')")
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
              (rid, tag))


def _mk_task(c, tid, created, status="queued", runtime_id=0, tag="coding"):
    c.execute(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, pool_tag, pool_agent_type, "
        "repo_key, user_id, status, attempts, created_at, event_seq, agent_type) "
        "VALUES (?,?,?,?,'', 'o/r', 0, ?, 0, ?, NULL, 'coding')",
        (tid, f"s_{tid}", runtime_id, tag, status, created))


def _set_capacity(monkeypatch, active, mx=1):
    from src.domains.runtime.engine import sandbox_capacity as sc
    monkeypatch.setattr(sc, "provider_max_sandboxes", lambda _pid: mx)
    monkeypatch.setattr(sc, "provider_active_count", lambda _pid: active)


class _LogRecorder:
    def __init__(self):
        self.warnings = []
        self.infos = []

    def warning(self, msg, *a, **kw):
        self.warnings.append(str(msg))

    def info(self, msg, *a, **kw):
        self.infos.append(str(msg))

    def debug(self, msg, *a, **kw):
        pass


# ---------------------------------------------------------------- 1. 退避/停放
class TestThrottleBackoff:
    def test_park_after_three_consecutive_throttles(self, queue_db, monkeypatch):
        """连续 3 次容量预检回池 → 停放；停放期内 claim 不再选中（不再密集空转）。"""
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_q5400", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        _set_capacity(monkeypatch, active=0)  # 容量本身空闲，验证停放是任务级而非容量级

        # 第 1、2 次回池：仍可认领（≤3 次）
        for _ in range(2):
            assert svc.requeue_task("t_q5400", force=True,
                                    queue_wait=sq.QUEUE_REASON) is True
            assert queue_db.execute(
                "SELECT COALESCE(queue_parked_until,'') FROM agent_tasks WHERE id='t_q5400'"
            ).fetchone()[0] == ""
            got = svc.claim(15)
            assert got and got["id"] == "t_q5400"
            queue_db.execute("UPDATE agent_tasks SET status='running' WHERE id='t_q5400'")
            queue_db.commit()

        # 第 3 次回池：进入停放
        assert svc.requeue_task("t_q5400", force=True, queue_wait=sq.QUEUE_REASON) is True
        row = queue_db.execute(
            "SELECT status, runtime_id, queue_throttle_streak, COALESCE(queue_parked_until,'') "
            "FROM agent_tasks WHERE id='t_q5400'").fetchone()
        assert row[0] == "queued"
        assert row[2] == 3, row
        assert row[3], "第 3 次 throttle 必须进入停放（queue_parked_until 非空）"

        # 停放期内反复 claim：一次都不应拿到（消除 ≈3.7s/次空转）
        for _ in range(5):
            assert svc.claim(15) is None
        # 任务仍在池中（不判死）
        assert queue_db.execute(
            "SELECT status FROM agent_tasks WHERE id='t_q5400'").fetchone()[0] == "queued"

    def test_park_expires_and_claim_allowed(self, queue_db, monkeypatch):
        """停放到期后任务重新可认领（退避有上限，不做永久沉寂）。"""
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_exp", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        _set_capacity(monkeypatch, active=0)
        for _ in range(3):
            queue_db.execute("UPDATE agent_tasks SET status='running' WHERE id='t_exp'")
            queue_db.commit()
            svc.requeue_task("t_exp", force=True, queue_wait=sq.QUEUE_REASON)
        assert svc.claim(15) is None
        queue_db.execute("UPDATE agent_tasks SET queue_parked_until=? WHERE id='t_exp'",
                         ("2020-01-01T00:00:00+00:00",))
        queue_db.commit()
        got = svc.claim(15)
        assert got and got["id"] == "t_exp"

    def test_streak_schema_missing_is_noop(self, monkeypatch):
        """缺列（旧库/精简 schema）→ 记账 no-op，不抛、不影响回队。"""
        from src.domains.runtime.engine import service as svc
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.executescript("""
        CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, status TEXT, errors TEXT DEFAULT '',
                                  queue_throttle_streak INTEGER DEFAULT 0);
        """)
        db.execute("INSERT INTO agent_tasks (id, status, errors) VALUES ('t_old','running','')")
        db.commit()
        monkeypatch.setattr(svc, "db", db)
        monkeypatch.setattr(svc, "db_lock", threading.RLock())
        import src.kernel.session_manager as _sm
        monkeypatch.setattr(_sm, "db", db)
        monkeypatch.setattr(_sm, "db_lock", threading.RLock())
        out = sq.record_capacity_throttle("t_old", cursor=db.cursor())
        assert out["streak"] == 1 and out["parked"] is False
        db.close()


# ---------------------------------------------------------------- 2. 槽位释放唤醒
class TestWakeOnSlotRelease:
    def test_wake_earliest_queued_by_created_at(self, queue_db, monkeypatch):
        """两条均停放 → 唤醒 created_at 最早者；之后它先被认领（消除后建插队）。"""
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_old", "2026-12-03T00:00:00+00:00")
        _mk_task(queue_db, "t_new", "2026-12-03T00:10:00+00:00")
        for tid in ("t_old", "t_new"):
            queue_db.execute(
                "UPDATE agent_tasks SET queue_throttle_streak=3, queue_parked_until=? WHERE id=?",
                ("2999-01-01T00:00:00+00:00", tid))
        queue_db.commit()

        woken = sq.wake_earliest_queued(queue_db.cursor(), 15)
        assert woken == "t_old"
        queue_db.commit()
        assert queue_db.execute(
            "SELECT COALESCE(queue_parked_until,'') FROM agent_tasks WHERE id='t_old'"
        ).fetchone()[0] == ""
        assert queue_db.execute(
            "SELECT queue_throttle_streak FROM agent_tasks WHERE id='t_old'").fetchone()[0] == 0
        # 后建任务仍停放（不被插队优先）
        assert queue_db.execute(
            "SELECT COALESCE(queue_parked_until,'') FROM agent_tasks WHERE id='t_new'"
        ).fetchone()[0] != ""

        # 唤醒后：下一次 claim 拿到最早任务（另一条仍停放，不占候选）
        _set_capacity(monkeypatch, active=0)
        got = svc.claim_by_tag("coding", 15)
        assert got and got["id"] == "t_old"

    def test_wake_resets_queue_state_entry_single_throttle_repark(self, queue_db, monkeypatch):
        """唤醒必须同源复位 errors 内队列状态条目：唤醒后仅 1 次 throttle 不得再停放。

        QA Required（PR #2885 F1）：唤醒只清列时，下一次 throttle 取
        ``max(列, errors 条目)+1`` → 3 → 唤醒 → 1 次 → 4、停放 300s，唤醒收益被吞掉。
        """
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_repark", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        _set_capacity(monkeypatch, active=0)

        # 连续 3 次回池 → 停放（列与 errors 条目同时落 streak=3/parked_until）
        for _ in range(3):
            assert svc.requeue_task("t_repark", force=True,
                                    queue_wait=sq.QUEUE_REASON) is True
            queue_db.execute("UPDATE agent_tasks SET status='running' WHERE id='t_repark'")
            queue_db.commit()
        # 停放中的任务留在池里（status=queued），由槽位释放唤醒
        queue_db.execute("UPDATE agent_tasks SET status='queued' WHERE id='t_repark'")
        queue_db.commit()
        assert queue_db.execute(
            "SELECT COALESCE(queue_parked_until,'') FROM agent_tasks WHERE id='t_repark'"
        ).fetchone()[0]

        # 槽位释放 → 唤醒：列与 errors 条目都必须清零
        assert sq.wake_earliest_queued(queue_db.cursor(), 15) == "t_repark"
        queue_db.commit()
        errors = json.loads(queue_db.execute(
            "SELECT COALESCE(errors,'') FROM agent_tasks WHERE id='t_repark'").fetchone()[0] or "[]")
        entry = next((e for e in errors
                      if isinstance(e, dict) and e.get("error_code") == sq.QUEUE_STATE_CODE), None)
        assert entry is not None, errors
        assert entry.get("throttle_streak") == 0, entry
        assert not str(entry.get("parked_until") or "").strip(), entry
        assert sq.queue_attempt_of({"errors": json.dumps(errors)}) == 1

        # 唤醒后只 throttle 1 次：不得再次停放，attempt 维度不得虚高
        got = svc.claim(15)
        assert got and got["id"] == "t_repark"
        queue_db.execute("UPDATE agent_tasks SET status='running' WHERE id='t_repark'")
        queue_db.commit()
        assert svc.requeue_task("t_repark", force=True, queue_wait=sq.QUEUE_REASON) is True
        row = queue_db.execute(
            "SELECT queue_throttle_streak, COALESCE(queue_parked_until,'') FROM agent_tasks "
            "WHERE id='t_repark'").fetchone()
        assert row[0] == 1, row
        assert row[1] == "", f"唤醒后第 1 次 throttle 不得停放（实际 {row}）"

    def test_wake_noop_for_local_engine(self, queue_db):
        _mk_engine(queue_db, 16, runtime_type="local", provider_id="")
        _mk_task(queue_db, "t_l", "2026-12-03T00:00:00+00:00")
        queue_db.execute("UPDATE agent_tasks SET queue_parked_until=? WHERE id='t_l'",
                         ("2999-01-01T00:00:00+00:00",))
        queue_db.commit()
        assert sq.wake_earliest_queued(queue_db.cursor(), 16) == ""

    def test_terminal_release_wires_wake(self):
        """update_task_status 终态释放槽位处必须接唤醒器（源码级接线守卫）。"""
        import inspect
        from src.domains.runtime.engine import service as svc
        # 终态写实现在重试包装内的 `_update_task_status_once`（Issue #6784）。
        terminal_impl = getattr(svc, "_update_task_status_once", svc.update_task_status)
        src = inspect.getsource(terminal_impl)
        idx_release = src.find("release_busy_slot(row[1], cursor=c)")
        idx_wake = src.find("wake_earliest_queued")
        assert idx_release > 0 and idx_wake > idx_release, \
            "槽位释放后必须调用 wake_earliest_queued（Issue #5400）"


# ---------------------------------------------------------------- 3. 长排队告警
class TestLongQueueSignal:
    def test_queued_long_metric_once_and_task_kept(self, queue_db, monkeypatch):
        """排队 >900s → 指标行 1 条/轮次；任务保持 queued（只告警不判死）。"""
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_long", "2026-12-01T00:00:00+00:00")  # 远超 900s
        queue_db.commit()
        _set_capacity(monkeypatch, active=1)  # 容量满 → 闸侧打点

        recorder = _LogRecorder()
        monkeypatch.setattr(sq, "log", recorder)

        assert svc.claim_by_tag("coding", 15) is None
        lines = [w for w in recorder.warnings if "sandbox_setup_queued_long" in w]
        assert len(lines) == 1, recorder.warnings
        assert "t_long" in lines[0]

        # 幂等：第二轮不再重复打点
        assert svc.claim_by_tag("coding", 15) is None
        lines2 = [w for w in recorder.warnings if "sandbox_setup_queued_long" in w]
        assert len(lines2) == 1, recorder.warnings

        row = queue_db.execute(
            "SELECT status, runtime_id FROM agent_tasks WHERE id='t_long'").fetchone()
        assert row == ("queued", 0), "长排队只告警，任务必须留在池中"

    def test_short_queue_no_signal(self, queue_db, monkeypatch):
        from src.domains.runtime.engine import service as svc
        import datetime as _dt
        _mk_engine(queue_db, 15)
        fresh = _dt.datetime.now(_dt.timezone.utc).isoformat()
        _mk_task(queue_db, "t_fresh", fresh)
        queue_db.commit()
        _set_capacity(monkeypatch, active=1)
        recorder = _LogRecorder()
        monkeypatch.setattr(sq, "log", recorder)
        assert svc.claim_by_tag("coding", 15) is None
        assert not [w for w in recorder.warnings if "sandbox_setup_queued_long" in w]

    def test_alert_rule_and_seed_aligned(self):
        """长排队告警：SEED_RULES / deploy/alerts.yml / Prometheus 指标名三方对齐。"""
        from src.domains.insight.observability import alerts as obs_alerts
        from src.kernel import sandbox_status_metrics as ssm
        with open(os.path.join(os.path.dirname(__file__), "..", "..",
                               "deploy", "alerts.yml"), encoding="utf-8") as _yml_f:
            yml = _yml_f.read()
        rule = next((r for r in obs_alerts.SEED_RULES
                     if r["name"] == "sandbox_setup_queued_long"), None)
        assert rule is not None and rule["severity"] == "warning"
        assert "- alert: GrapeSandboxSetupQueuedLong" in yml
        assert ssm.SETUP_QUEUED_LONG_TOTAL_METRIC in yml

    def test_threshold_env_override(self, monkeypatch):
        monkeypatch.setenv("GRAPE_SANDBOX_QUEUED_LONG_S", "120")
        assert sq.queued_long_threshold() == 120.0
        monkeypatch.setenv("GRAPE_SANDBOX_QUEUED_LONG_S", "bogus")
        assert sq.queued_long_threshold() == 900.0


# ---------------------------------------------------------------- 4. 标记语义
class TestRequeueMarkSemantics:
    def test_queue_wait_writes_queue_mark_not_force_mark(self, queue_db):
        from src.domains.runtime.engine import service as svc
        _mk_task(queue_db, "t_mark", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        assert svc.requeue_task("t_mark", force=True, queue_wait=sq.QUEUE_REASON) is True
        codes = [e.get("error_code") for e in json.loads(
            queue_db.execute("SELECT errors FROM agent_tasks WHERE id='t_mark'").fetchone()[0])]
        assert "RECENT_QUEUE_REQUEUE" in codes
        assert "RECENT_FORCE_REQUEUE" not in codes, codes
        # auto-fix 守卫仍生效（识别排队标记）
        assert svc.recently_force_requeued("t_mark") is True

    def test_queue_wait_keeps_created_at(self, queue_db):
        from src.domains.runtime.engine import service as svc
        _mk_task(queue_db, "t_fifo", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        assert svc.requeue_task("t_fifo", force=True, queue_wait=sq.QUEUE_REASON) is True
        created = queue_db.execute(
            "SELECT created_at FROM agent_tasks WHERE id='t_fifo'").fetchone()[0]
        assert created == "2026-12-03T00:00:00+00:00", \
            "排队回池不得改写 created_at（FIFO/唤醒序，Issue #5400）"

    def test_true_force_requeue_keeps_force_mark(self, queue_db):
        from src.domains.runtime.engine import service as svc
        _mk_task(queue_db, "t_force", "2026-12-03T00:00:00+00:00", status="running", runtime_id=15)
        queue_db.commit()
        assert svc.requeue_task("t_force", force=True) is True
        codes = [e.get("error_code") for e in json.loads(
            queue_db.execute("SELECT errors FROM agent_tasks WHERE id='t_force'").fetchone()[0])]
        assert "RECENT_FORCE_REQUEUE" in codes, codes
        created = queue_db.execute(
            "SELECT created_at FROM agent_tasks WHERE id='t_force'").fetchone()[0]
        assert created != "2026-12-03T00:00:00+00:00", \
            "真实 force-requeue 仍推队尾（既有热循环防护不变）"


# ---------------------------------------------------------------- 5. 指标 attempt 维度
class TestPrecheckMetricAttempt:
    def test_queue_attempt_of_from_column(self):
        assert sq.queue_attempt_of({}) == 1
        assert sq.queue_attempt_of({"queue_throttle_streak": 2}) == 3
        task = {"errors": json.dumps([{"error_code": sq.QUEUE_STATE_CODE, "throttle_streak": 4}])}
        assert sq.queue_attempt_of(task) == 5

    def test_worker_metric_carries_attempt(self):
        import inspect
        from src.domains.runtime.engine import cloud_worker
        src = inspect.getsource(cloud_worker._cloud_execute_task)
        idx_metric = src.find("sandbox_setup_precheck_queued")
        assert idx_metric > 0
        window = src[idx_metric:idx_metric + 400]
        assert "attempt=" in window, "precheck_queued 指标必须带 attempt 维度（Issue #5400）"
        assert "queue_wait=" in src, "容量预检回队必须带 queue_wait 原因码"

# ---------------------------------------------------------------- QA round-2 remediation
class TestQARound2Remediation:
    """PR #2998 QA 第 2 轮整改回归：C-3 方言探测顺序 / CS7-10 认领停放守卫 /
    CS3-08 唤醒窗口截断 / CS3-02 兜底静默。"""

    def test_wake_parked_beyond_scan_window(self, queue_db):
        """CS3-08/I-5：队首 6 条非停放 + 第 7 条停放，仍必须被唤醒（旧实现只扫前 5 条）。"""
        _mk_engine(queue_db, 15)
        for i in range(6):
            _mk_task(queue_db, f"t_plain{i}", f"2026-12-03T00:{i:02d}:00+00:00")
        _mk_task(queue_db, "t_parked", "2026-12-03T00:10:00+00:00")
        queue_db.execute(
            "UPDATE agent_tasks SET queue_throttle_streak=3, queue_parked_until=? WHERE id='t_parked'",
            ("2999-01-01T00:00:00+00:00",))
        queue_db.commit()
        # 旧实现的 LIMIT 5 窗口里没有任何停放任务 → 返回 ""；修复后 SQL 直取最早停放任务
        assert sq.wake_earliest_queued(queue_db.cursor(), 15) == "t_parked"

    def test_claim_update_park_guard(self, queue_db, monkeypatch):
        """CS7-10：候选在锁外枚举后才进入停放期的任务，锁内认领 UPDATE 不得认领。

        用「枚举侧 alias='t' 返回空片段、UPDATE 侧 alias='' 走真实判定」复现
        check-then-act 竞态窗口：枚举时刻未停放（片段为空）、UPDATE 时刻已停放。
        """
        from src.domains.runtime.engine import service as svc
        _mk_engine(queue_db, 15)
        _mk_task(queue_db, "t_race", "2026-12-03T00:00:00+00:00")
        queue_db.commit()
        _set_capacity(monkeypatch, active=0)
        _orig = sq.claim_park_filter

        def _enum_blind(cursor, alias="t", now_iso=""):
            if alias == "t":
                return "", ()  # 枚举时刻：尚未停放（模拟竞态窗口）
            return _orig(cursor, alias=alias, now_iso=now_iso)

        monkeypatch.setattr(sq, "claim_park_filter", _enum_blind)
        queue_db.execute(
            "UPDATE agent_tasks SET queue_throttle_streak=3, queue_parked_until=? WHERE id='t_race'",
            ("2999-01-01T00:00:00+00:00",))
        queue_db.commit()
        got = svc.claim_by_tag("coding", 15)
        assert got is None, f"停放期任务被认领（竞态修复失效）: {got}"
        assert queue_db.execute(
            "SELECT status FROM agent_tasks WHERE id='t_race'").fetchone()[0] == "queued"

    def test_queue_columns_mysql_never_issues_pragma_first(self, monkeypatch):
        """C-3：MySQL 后端不得先发 PRAGMA（原顺序每轮认领先付一条失败语句往返）。"""
        from src.kernel import session_manager as _sm
        monkeypatch.setattr(_sm, "_is_mysql_backend", lambda: True)
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(svc, "_table_columns", lambda t: {"id", "queue_parked_until"})

        class _BoomCursor:
            def execute(self, *a, **k):
                raise AssertionError("PRAGMA must not be issued on MySQL backend")

        cols = sq.queue_columns(_BoomCursor())
        assert "queue_parked_until" in cols

    def test_resolve_pool_explicit_fallback_logged(self, monkeypatch, caplog):
        """CS3-02：resolve_pool_explicit 兜底回填 pool_explicit=0 必须落 WARNING。"""
        import logging as _lg
        from src.domains.runtime.engine import engine_select
        from src.domains.runtime.routes import events as ev

        def _boom(*a, **k):
            raise RuntimeError("resolve boom")

        monkeypatch.setattr(engine_select, "resolve_pool_explicit", _boom)
        with caplog.at_level(_lg.WARNING):
            kw = ev._build_enqueue_kwargs(
                {"agent_session_id": "s1"}, runtime_id=1, cwd="/tmp", env_extra={},
                issue_session_id="", plugin=False, pool_engine_ids="1,2")
        assert kw.get("pool_explicit") == 0
        assert any("pool_explicit=0" in str(r.message) for r in caplog.records), \
            "兜底回填广播语义必须留 WARNING 痕迹（QA CS3-02）"
