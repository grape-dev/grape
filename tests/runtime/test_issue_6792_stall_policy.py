"""Issue #6792：引擎无关停摆策略——任务类型分档、reasoning 豁免、先重派后收口。

停摆判定按任务类型分档（推理型 600s / 长耗时 2400s），reasoning 仍在流式输出的合法
阶段进入豁免态而非判死；重派先换引擎、达上限才收口，重派成功率可统计。本用例锁定
公共层的契约：

1. 阈值按任务类型分档（推理型 600s / 长耗时 2400s / 未归类回落 600s）；
2. reasoning 在全部引擎命名下（reasoning / thinking / thought）都进入豁免态，
   任务侧经 task_messages 的三种命名同样豁免；
3. 停摆未达上限先重派并换引擎，达上限才收口；重派成功率只统计已达终态的任务。
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine import liveness as lv  # noqa: E402
from src.domains.runtime.engine import no_progress_policy as npp  # noqa: E402
from src.domains.runtime.engine import scheduler  # noqa: E402
from src.domains.runtime.engine import task_timeout as tt  # noqa: E402

_RK = "gitcode:issue6792/stall-policy"
_SEQ = 96792
_RT = 67921
_RT_ALT = _RT + 1


@pytest.fixture(autouse=True)
def _clean_6792(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED",
              "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i6792_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i6792_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (_SEQ, _SEQ + 100)),
            ("DELETE FROM agent_runtimes WHERE id IN (?,?)", (_RT, _RT_ALT)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(rid=_RT):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                         ("max_concurrent", "INTEGER DEFAULT 4")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?, 'online',1,1,1,4,?,'')",
            (rid, f"rt-{rid}", 0, _iso_ago(0)))
        db.commit()


def _seed_task(tid, seq, *, started_secs_ago=900, agent_type="coding",
               pool_engine_ids="", errors=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at, errors, pool_engine_ids) VALUES (?,?,?,?,?, 'autopilot_event',"
            "'running','x','','{}','{}',?,?,?,?,?)",
            (tid, "sess-" + tid, _RT, _RK, agent_type, seq, agent_type,
             _iso_ago(started_secs_ago), json.dumps(errors) if errors is not None else None,
             pool_engine_ids))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?, 'autopilot_event',?,'running','A2A: → coding','')", (seq, _RK, agent_type))
        db.commit()


def _seed_messages(tid, specs):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
                "VALUES (?,?,?,?,?,'x',?)",
                (tid, i, typ, "bash" if typ == "tool_use" else "", "{}", _iso_ago(ago)))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, runtime_id, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _codes(raw):
    try:
        return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]
    except Exception:
        return []


def _diag(raw, code):
    try:
        for e in json.loads(raw or "[]"):
            if isinstance(e, dict) and e.get("error_code") == code:
                return e
    except Exception:
        pass
    return None


# ── 1. 任务类型分档 ────────────────────────────────────────────────────────

class TestTaskTierThresholds:
    def test_reasoning_tier_uses_base_threshold(self):
        assert npp.task_tier({"agent_type": "coding"}) == npp.TASK_TIER_REASONING
        assert tt.no_progress_timeout_sec({"agent_type": "coding"}, cfg={}) == \
            (npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC, "tier:reasoning")

    def test_long_running_tier_widens_window(self):
        assert npp.task_tier({"agent_type": "sre"}) == npp.TASK_TIER_LONG_RUNNING
        assert tt.no_progress_timeout_sec({"agent_type": "sre"}, cfg={}) == \
            (2400.0, "tier:long_running")
        # skill 命中同样分档（iac-sre 场景）
        assert npp.task_tier({"skill": "iac-sre"}) == npp.TASK_TIER_LONG_RUNNING

    def test_unknown_tier_falls_back_to_default(self):
        assert npp.task_tier({"agent_type": "mystery"}) == npp.TASK_TIER_DEFAULT
        assert tt.no_progress_timeout_sec({"agent_type": "mystery"}, cfg={}) == \
            (npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC, "default")

    def test_explicit_config_beats_tier(self):
        cfg = {"agent_defaults": {"sre": {"no_progress_timeout_sec": 900}}}
        assert tt.no_progress_timeout_sec({"agent_type": "sre"}, cfg=cfg) == \
            (900.0, "agent-default:sre")

    def test_long_running_factor_not_double_applied(self):
        # 长耗时任务基础阈值已含放大 → 命中长命令关键字时不再二次 4x
        assert npp.long_running_factor({"agent_type": "sre"}) == 1.0
        assert npp.long_running_factor({"agent_type": "coding"}) == 4.0


# ── 2. reasoning 豁免覆盖全引擎命名 ────────────────────────────────────────

class TestReasoningExemptionAllEngines:
    @pytest.mark.parametrize("etype", ["reasoning", "thinking", "thought"])
    def test_engine_reasoning_alias_is_exempt(self, etype):
        assert lv.classify_event(etype) == "reasoning"
        now = 10_000.0
        prog = lv.classify_progress(
            now_epoch=now, since_epoch=now - 900, threshold=600,
            last_activity_at=now - 5, last_reasoning_at=now - 5,
            last_effective_progress_at=now - 900)
        assert prog["reasoning_active"] is True
        assert prog["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert npp.reasoning_active(prog) is True

    def test_progress_probe_feeds_engine_alias(self):
        probe = lv.ProgressProbe(label="[engine]")
        probe.feed("thought", now=100.0)
        snap = probe.snapshot(now=101.0)
        assert snap["reasoning_active"] is True


# ── 3. 先重派+换引擎，达上限才收口 ─────────────────────────────────────────

class TestRedispatchDisposition:
    def test_reasoning_active_holds(self):
        prog = {"reasoning_active": True}
        assert npp.stall_disposition(prog, requeues=5, limit=1) == npp.DISPOSITION_HOLD

    def test_stalled_below_limit_redispatches(self):
        assert npp.stall_disposition({"reasoning_active": False}, requeues=0, limit=1) == \
            npp.DISPOSITION_REDISPATCH

    def test_stalled_at_limit_finalizes(self):
        assert npp.stall_disposition({"reasoning_active": False}, requeues=1, limit=1) == \
            npp.DISPOSITION_FINALIZE

    def test_select_switch_engine_avoids_previous_engine(self):
        task = {"pool_engine_ids": json.dumps([_RT, _RT_ALT])}
        assert npp.select_switch_engine(task, _RT, attempt=1) == _RT_ALT
        assert npp.select_switch_engine(task, _RT_ALT, attempt=1) == _RT

    def test_select_switch_engine_without_explicit_set_returns_zero(self):
        assert npp.select_switch_engine({}, _RT) == 0
        assert npp.select_switch_engine({"pool_engine_ids": "[]"}, _RT) == 0


class TestSweepRedispatchSwitchesEngine:
    def test_stall_requeues_to_other_engine(self):
        _seed_runtime()
        _seed_runtime(_RT_ALT)
        tid, seq = "t_i6792_switch", _SEQ + 1
        _seed_task(tid, seq, started_secs_ago=900,
                   pool_engine_ids=json.dumps([_RT, _RT_ALT]))
        _seed_messages(tid, [("text", 900)])

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1

        status, runtime_id, errors = _task_row(tid)
        assert status == "queued"
        assert int(runtime_id) == _RT_ALT
        diag = _diag(errors, "NO_PROGRESS_REQUEUE")
        assert diag is not None
        assert diag["engine_switch_from"] == _RT
        assert diag["engine_switch_to"] == _RT_ALT
        assert diag["redispatch_count"] == 1
        assert diag["stall_tier"] == npp.TASK_TIER_REASONING

    def test_stall_requeues_to_pool_when_target_unreachable(self):
        _seed_runtime()
        _seed_runtime(_RT_ALT)
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_runtimes SET status='offline', healthy=0 WHERE id=?",
                (_RT_ALT,))
            db.commit()
        tid, seq = "t_i6792_offline", _SEQ + 7
        _seed_task(tid, seq, started_secs_ago=900,
                   pool_engine_ids=json.dumps([_RT, _RT_ALT]))
        _seed_messages(tid, [("text", 900)])

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        status, runtime_id, errors = _task_row(tid)
        assert status == "queued"
        assert int(runtime_id) == 0, "unreachable target must not pin; fall back to pool dispatch"
        diag = _diag(errors, "NO_PROGRESS_REQUEUE")
        assert diag is not None
        assert diag["engine_switch_to"] == 0

    def test_requeued_task_claimable_by_target_engine(self):
        from src.domains.runtime.engine import service as svc
        _seed_runtime()
        _seed_runtime(_RT_ALT)
        tid, seq = "t_i6792_claim", _SEQ + 3
        _seed_task(tid, seq, started_secs_ago=900,
                   pool_engine_ids=json.dumps([_RT, _RT_ALT]))
        _seed_messages(tid, [("text", 900)])

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        got = svc.claim(_RT_ALT)
        assert got and got["id"] == tid, "requeued task must be claimable by target engine"
        assert svc.claim(_RT) is None, "previous engine must no longer own the requeued task"

    def test_sweep_refreshes_success_metric(self, monkeypatch):
        import src.domains.insight.public as insight_public
        captured = {}
        monkeypatch.setattr(insight_public, "set_no_progress_redispatch_success_ratio",
                            lambda rate: captured.setdefault("rate", rate))
        monkeypatch.setattr(npp, "redispatch_success_stats",
                            lambda *a, **k: {"redispatched": 2, "succeeded": 1, "rate": 0.5})
        monkeypatch.setattr(npp, "_success_metric_refreshed_at", 0.0, raising=False)
        _seed_runtime()
        _seed_runtime(_RT_ALT)
        tid, seq = "t_i6792_refresh", _SEQ + 4
        _seed_task(tid, seq, started_secs_ago=900,
                   pool_engine_ids=json.dumps([_RT, _RT_ALT]))
        _seed_messages(tid, [("text", 900)])

        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        assert captured.get("rate") == 0.5, \
            "sweep must publish the redispatch success ratio to the Gauge"

    @pytest.mark.parametrize("etype,offset", [
        ("reasoning", 2), ("thinking", 5), ("thought", 6),
    ])
    def test_reasoning_streaming_not_requeued(self, etype, offset):
        _seed_runtime()
        tid, seq = f"t_i6792_reasoning_{etype}", _SEQ + offset
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900), (etype, 5)])

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        status, runtime_id, errors = _task_row(tid)
        assert status == "running"
        assert int(runtime_id) == _RT
        assert "NO_PROGRESS_REQUEUE" not in _codes(errors)


# ── 4. 重派成功率可观测 ────────────────────────────────────────────────────

class TestRedispatchObservability:
    def test_success_rate_counts_completed_after_redispatch(self):
        ok = "t_i6792_stats_ok"
        lost = "t_i6792_stats_lost"
        inflight = "t_i6792_stats_inflight"
        plain = "t_i6792_stats_plain"
        rq = json.dumps([{"error_code": "NO_PROGRESS_REQUEUE", "task_id": ok}])
        with db_lock:
            c = db.cursor()
            for tid, st, errs in (
                    (ok, "completed", rq),
                    (lost, "failed", rq),
                    (inflight, "running", rq),
                    (plain, "completed", None)):
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
                c.execute(
                    "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                    "agent_type, status, prompt, cwd, skill_files, env_extra, skill, "
                    "started_at, errors) VALUES (?,?,?,?, 'coding', ?, 'x','','{}','{}',"
                    "'coding',?,?)",
                    (tid, "sess-" + tid, _RT, _RK, st, _iso_ago(10), errs))
            db.commit()
        stats = npp.redispatch_success_stats(task_id_prefix="t_i6792_stats_")
        # 在飞（running）任务不计入分母：成功率衡量已终态任务是否恢复。
        assert stats["redispatched"] == 2
        assert stats["succeeded"] == 1
        assert stats["rate"] == 0.5

    def test_success_metric_refresh_publishes_rate(self, monkeypatch):
        import src.domains.insight.public as insight_public
        captured = {}
        monkeypatch.setattr(insight_public, "set_no_progress_redispatch_success_ratio",
                            lambda rate: captured.setdefault("rate", rate))
        monkeypatch.setattr(npp, "redispatch_success_stats",
                            lambda *a, **k: {"redispatched": 2, "succeeded": 1, "rate": 0.5})
        monkeypatch.setattr(npp, "_success_metric_refreshed_at", 0.0, raising=False)
        # 节流窗口过期后刷新，Gauge 必须拿到与统计一致的比率
        npp.refresh_redispatch_success_metric(now=time.time() + 3600)
        assert captured.get("rate") == 0.5

    def test_redispatch_counter_delegates_to_central_registry(self, monkeypatch):
        import src.domains.insight.public as insight_public
        calls = []
        monkeypatch.setattr(insight_public, "record_no_progress_redispatch",
                            lambda switched: calls.append(switched))
        npp.record_redispatch(engine_switched=True)
        npp.record_redispatch(engine_switched=False)
        assert calls == [True, False]
