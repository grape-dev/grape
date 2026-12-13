# -*- coding: utf-8 -*-
"""Issue #4846 回归：no-progress 重派归零 runtime_id 后，sweeper 收口失败任务
不得从凭据/设备两聚合视图中消失。

覆盖（对齐 Spec）：
1. 写口：`_requeue_no_progress` 归零 runtime_id 前把原值保留到 errors 诊断槽
   （last_runtime_id 键）；原值为 0（重派后未被认领）时沿用前一轮旧值，多轮不丢。
2. 收口：`_finalize_no_progress` 收口 failed 后回填 last_runtime_id 到任务行，
   且 `record_task_failed` 上报的 runtime_id 非 0。
3. 端到端：重派 → 不再被认领 → sweeper 收口 failed，任务行 runtime_id 回填。
4. 读口：`/runtimes/{rid}/tasks` 与 `/credentials/{cid}/tasks` 对 runtime_id=0
   终态任务按事件侧引擎归属（events.runtime 实例名）兜底计入，
   `--status failed` 计数与事件口径一致；非终态/其它引擎不误入。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import scheduler

RK = "gitcode:issue4846/no-progress-agg"
SEQ_BASE = 48461
RT = 48461
RT_OTHER = 48469
CID = 48460
CID_OTHER = 48469


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "RUNTIME_NO_PROGRESS_REPEAT_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i4846_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i4846_%'", ()),
            ("DELETE FROM autopilot_executions WHERE id >= ? AND id < ?",
             (SEQ_BASE, SEQ_BASE + 200)),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 200)),
            ("DELETE FROM agent_runtimes WHERE id IN (?,?)", (RT, RT_OTHER)),
            ("DELETE FROM runtime_credentials WHERE id IN (?,?)", (CID, CID_OTHER)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(rid=RT, cid=CID, device="worker-4846", busy=1, name="opencode"):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                          ("max_concurrent", "INTEGER DEFAULT 4"),
                          ("worker_version", "TEXT DEFAULT ''")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute(
            "INSERT INTO runtime_credentials (id, name, device_name, status, scope, "
            "owner_name, token_hash) VALUES (?,? ,?, 'active','global','t',?)",
            (cid, f"cred-{cid}", device, f"th-{cid}"))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
            "installed, busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?,?,1,1,?,?,?,'')",
            (rid, name, cid, "online", busy, 4, _iso_ago(0)))
        db.commit()


def _seed_task(tid, seq, started_secs_ago=900, status="running", runtime_id=RT,
               errors=None, started_null=False):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "event_seq, skill, started_at, errors) "
            "VALUES (?,?,?,?,'coding','autopilot_event',?, 'x', '', '{}', '{}', ?, ?, ?, ?)",
            (tid, "sess-" + tid, runtime_id, RK, status, seq, "coding",
             (None if started_null else _iso_ago(started_secs_ago)),
             json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
            "summary, result, runtime) VALUES (?,?,?,'coding',?, 'A2A: → coding','',?)",
            (seq, RK, "autopilot_event", "running", ""))
        db.commit()


def _seed_messages(tid, n=8):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i in range(n):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, "
                "content, created_at) VALUES (?,?,?,?,?,'x',?)",
                (tid, i + 1, "tool_use", "bash",
                 '{"command": "sleep 115; tail -5 /tmp/x.log"}', _iso_ago(5)))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, started_at, errors, runtime_id FROM agent_tasks WHERE id=?",
            (tid,)).fetchone()


def _diag(raw, code):
    try:
        items = json.loads(raw or "[]")
    except Exception:
        return None
    for e in items:
        if isinstance(e, dict) and e.get("error_code") == code:
            return e
    return None


def _instance_name(rid):
    from src.domains.runtime.engine.instances import runtime_instance_name
    return runtime_instance_name(rid)


def _set_event_runtime(seq, runtime_name):
    with db_lock:
        db.cursor().execute(
            "UPDATE events SET runtime=?, status='failed' WHERE seq=?",
            (runtime_name, seq))
        db.commit()


# ── 写口：重派保留 last_runtime_id ────────────────────────────

class TestRequeuePreservesLastRuntimeId:
    def test_requeue_writes_last_runtime_id(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
        tid, seq = "t_i4846_rq1", SEQ_BASE + 1
        _seed_runtime()
        _seed_task(tid, seq)
        _seed_messages(tid)

        ok = scheduler._requeue_no_progress(
            tid, _task_row(tid)[1],
            {"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
             "reason": "repeated_step", "repeats": 8, "silent_sec": 900,
             "threshold": 60})
        assert ok is True
        row = _task_row(tid)
        assert row[0] == "queued"
        assert (row[3] or 0) == 0, "重派复位惯例：runtime_id 必须归零"
        entry = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert entry is not None
        assert entry["last_runtime_id"] == RT, "归零前原值应保留进 errors 诊断槽"

    def test_requeue_keeps_prior_last_runtime_id_when_unclaimed(self, monkeypatch):
        """第二轮重派时任务未被认领（runtime_id=0）→ 沿用前一轮保留值，不丢归属。"""
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
        tid, seq = "t_i4846_rq2", SEQ_BASE + 2
        _seed_runtime()
        _seed_task(tid, seq)
        _seed_messages(tid)

        assert scheduler._requeue_no_progress(
            tid, _task_row(tid)[1],
            {"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
             "reason": "repeated_step", "silent_sec": 900, "threshold": 60})
        # 重派后未被认领：置回 running 但 runtime_id 仍为 0（ghost 形态）
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='running', started_at=? WHERE id=?",
                (_iso_ago(900), tid))
            db.commit()

        assert scheduler._requeue_no_progress(
            tid, _task_row(tid)[1],
            {"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
             "reason": "repeated_step", "silent_sec": 900, "threshold": 60})
        entry = _diag(_task_row(tid)[2], "NO_PROGRESS_REQUEUE")
        assert entry["last_runtime_id"] == RT, "未认领轮次不得清掉 last_runtime_id"


# ── 收口：回填 + 失败指标归因 ─────────────────────────────────

class TestFinalizeBackfillsLastRuntimeId:
    def test_finalize_backfills_and_reports_nonzero_runtime(self, monkeypatch):
        import src.domains.insight.public as insight_public
        seen = []

        def _spy(task_id, source, runtime_id, failure_reason=""):
            seen.append((task_id, source, runtime_id, failure_reason))

        monkeypatch.setattr(insight_public, "record_task_failed", _spy)
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
        tid, seq = "t_i4846_fin", SEQ_BASE + 11
        _seed_runtime()
        _seed_task(tid, seq)
        _seed_messages(tid)

        # 第一轮：重派归零 runtime_id（保留 last_runtime_id）
        assert scheduler._requeue_no_progress(
            tid, _task_row(tid)[1],
            {"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
             "reason": "repeated_step", "silent_sec": 900, "threshold": 60})
        # 重派后未被认领 → ghost-running（started_at=NULL），sweeper 收口
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='running', started_at=NULL, "
                "runtime_id=0 WHERE id=?", (tid,))
            db.commit()

        ok = scheduler._finalize_no_progress(
            tid, None,
            {"error_code": "NO_PROGRESS_FAILED", "task_id": tid,
             "reason": "repeated_step", "silent_sec": 900, "threshold": 60})
        assert ok is True

        row = _task_row(tid)
        assert row[0] == "failed"
        assert (row[3] or 0) == RT, "收口后应回填最后执行引擎到任务行"
        assert _diag(row[2], "NO_PROGRESS_FAILED") is not None
        assert seen and seen[0][2] == RT, "失败指标上报的 runtime_id 必须非 0"

    def test_full_sweep_requeue_then_unclaimed_finalize(self, monkeypatch):
        """端到端：重派 → 不再被认领 → sweeper 收口 failed，runtime_id 回填可见。"""
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "60")
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
        tid, seq = "t_i4846_sweep", SEQ_BASE + 12
        _seed_runtime()
        _seed_task(tid, seq)
        _seed_messages(tid)

        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _task_row(tid)
        assert row[0] == "queued"
        assert _diag(row[2], "NO_PROGRESS_REQUEUE")["last_runtime_id"] == RT

        # 模拟重派后再次进入视野但仍未被任何引擎认领（runtime_id 保持 0）
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='running', started_at=? WHERE id=?",
                (_iso_ago(900), tid))
            db.commit()
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_runtimes SET busy_slots=1 WHERE id=?", (RT,))
            db.commit()

        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _task_row(tid)
        assert row[0] == "failed"
        assert (row[3] or 0) == RT, "sweeper 收口后任务行必须带回引擎归属"


# ── 读口：设备/凭据两视图按事件归属兜底 ───────────────────────

class TestAggregationViewsIncludeSweptTask:
    def _seed_swept_task(self, tid, seq, status="failed", runtime_name=None,
                         runtime_id=0, ev_status="failed"):
        """构造 sweeper 收口形态的任务：runtime_id=0 + 事件侧引擎归属。"""
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, status, exit_code, event_seq, created_at, completed_at, prompt, cwd) "
                "VALUES (?,?,?,?,'coding',?, -1, ?, ?, ?, 'x', '')",
                (tid, "sess-" + tid, runtime_id, RK, status, seq,
                 _iso_ago(1200), _iso_ago(600)))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result, runtime) VALUES (?,?,?,'coding',?,'s','',?)",
                (seq, RK, "a2a_event", ev_status, runtime_name or ""))
            db.commit()

    def test_device_view_includes_swept_failed_task(self):
        from src.domains.runtime.routes.runtime import list_runtime_tasks
        _seed_runtime()
        tid, seq = "t_i4846_view1", SEQ_BASE + 21
        # 事件侧保留真实执行引擎（claim 时回填的实例名）
        self._seed_swept_task(tid, seq, runtime_name=_instance_name(RT))

        res = list_runtime_tasks(RT, user={"username": "t"}, limit=50)
        ids = [t["id"] for t in res["tasks"]]
        assert tid in ids, "runtime_id=0 收口失败任务必须出现在设备任务视图"

    def test_device_view_status_filter_consistent(self):
        from src.domains.runtime.routes.runtime import list_runtime_tasks
        _seed_runtime()
        tid, seq = "t_i4846_view2", SEQ_BASE + 22
        self._seed_swept_task(tid, seq, runtime_name=_instance_name(RT))

        failed = list_runtime_tasks(RT, user={"username": "t"}, status="failed", limit=50)
        assert tid in [t["id"] for t in failed["tasks"]], "--status failed 计数不得漏计"
        done = list_runtime_tasks(RT, user={"username": "t"}, status="completed", limit=50)
        assert tid not in [t["id"] for t in done["tasks"]]

    def test_device_view_excludes_other_engine_and_active_task(self):
        from src.domains.runtime.routes.runtime import list_runtime_tasks
        _seed_runtime()
        _seed_runtime(rid=RT_OTHER, cid=CID_OTHER, device="other-host")
        # 事件归属指向另一台引擎
        self._seed_swept_task("t_i4846_other", SEQ_BASE + 23,
                              runtime_name=_instance_name(RT_OTHER))
        # 非终态（queued）的 runtime_id=0 任务不应兜底计入
        self._seed_swept_task("t_i4846_q", SEQ_BASE + 24,
                              status="queued", runtime_name=_instance_name(RT),
                              ev_status="pending")

        res = list_runtime_tasks(RT, user={"username": "t"}, limit=50)
        ids = [t["id"] for t in res["tasks"]]
        assert "t_i4846_other" not in ids, "其它引擎归属的任务不得误入"
        assert "t_i4846_q" not in ids, "非终态任务不走事件归属兜底"

    def test_credential_view_includes_swept_failed_task(self):
        from src.domains.runtime.routes.runtime import list_credential_tasks
        _seed_runtime()
        tid, seq = "t_i4846_cred1", SEQ_BASE + 25
        self._seed_swept_task(tid, seq, runtime_name=_instance_name(RT))

        res = list_credential_tasks(CID, user={"username": "t"}, limit=50)
        assert tid in [t["id"] for t in res["tasks"]], "凭据聚合视图不得漏计收口失败任务"

        failed = list_credential_tasks(CID, user={"username": "t"}, status="failed", limit=50)
        assert tid in [t["id"] for t in failed["tasks"]]
        done = list_credential_tasks(CID, user={"username": "t"}, status="completed", limit=50)
        assert tid not in [t["id"] for t in done["tasks"]]

    def test_credential_view_excludes_other_credential(self):
        from src.domains.runtime.routes.runtime import list_credential_tasks
        _seed_runtime()
        _seed_runtime(rid=RT_OTHER, cid=CID_OTHER, device="other-host")
        self._seed_swept_task("t_i4846_cred2", SEQ_BASE + 26,
                              runtime_name=_instance_name(RT_OTHER))

        res = list_credential_tasks(CID, user={"username": "t"}, limit=50)
        assert "t_i4846_cred2" not in [t["id"] for t in res["tasks"]], \
            "归属其它凭据引擎的任务不得误入本凭据聚合"


    def test_device_view_includes_swept_timeout_failed_task(self):
        """终态谓词复用 canonical 集合：timeout_failed 的 runtime_id=0 任务不得漏计。"""
        from src.domains.runtime.routes.runtime import list_runtime_tasks
        _seed_runtime()
        tid, seq = "t_i4846_view_tf", SEQ_BASE + 28
        self._seed_swept_task(tid, seq, status="timeout_failed",
                              runtime_name=_instance_name(RT))

        res = list_runtime_tasks(RT, user={"username": "t"}, limit=50)
        assert tid in [t["id"] for t in res["tasks"]], \
            "runtime_id=0 的 timeout_failed 任务必须出现在设备任务视图"

        tf = list_runtime_tasks(RT, user={"username": "t"}, status="timeout_failed", limit=50)
        assert tid in [t["id"] for t in tf["tasks"]], "--status timeout_failed 兜底不得恒为空"
        failed = list_runtime_tasks(RT, user={"username": "t"}, status="failed", limit=50)
        assert tid not in [t["id"] for t in failed["tasks"]]

    def test_credential_view_includes_swept_blocked_task(self):
        """终态谓词复用 canonical 集合：blocked 的 runtime_id=0 任务不得漏计。"""
        from src.domains.runtime.routes.runtime import list_credential_tasks
        _seed_runtime()
        tid, seq = "t_i4846_cred_blocked", SEQ_BASE + 29
        self._seed_swept_task(tid, seq, status="blocked",
                              runtime_name=_instance_name(RT))

        res = list_credential_tasks(CID, user={"username": "t"}, limit=50)
        assert tid in [t["id"] for t in res["tasks"]], \
            "runtime_id=0 的 blocked 任务必须出现在凭据聚合视图"

        blocked = list_credential_tasks(CID, user={"username": "t"}, status="blocked", limit=50)
        assert tid in [t["id"] for t in blocked["tasks"]], "--status blocked 兜底不得恒为空"

    def test_normal_runtime_id_task_still_listed(self):
        """正常 claim 路径语义不变：runtime_id>0 的任务照常可见。"""
        from src.domains.runtime.routes.runtime import list_runtime_tasks
        _seed_runtime()
        tid, seq = "t_i4846_norm", SEQ_BASE + 27
        self._seed_swept_task(tid, seq, runtime_id=RT)

        res = list_runtime_tasks(RT, user={"username": "t"}, limit=50)
        assert tid in [t["id"] for t in res["tasks"]]
