import inspect
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.engine import sandbox_resource as sr
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_4888_sandbox"
REPO = "gitcode:test/issue4888"


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for table, where, params in (
            ("agent_tasks", "id=?", (TID,)),
            ("events", "repo_key=?", (REPO,)),
        ):
            try:
                c.execute(f"DELETE FROM {table} WHERE {where}", params)
            except Exception:
                pass
        try:
            c.execute("DELETE FROM agent_runtimes WHERE id IN (48881,48882)")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN (48881,48882)")
        except Exception:
            pass
        db.commit()


def _seed_event(status="running", failure_info=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
            "VALUES (?, ?, 'a2a_event', ?, ?)",
            (4888001, REPO, status, json.dumps(failure_info) if failure_info else None))
        db.commit()
    return 4888001


def _seed_task(status="running", *, event_seq=4888001, errors=None, runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, "
            "started_at, created_at, failure_category) "
            "VALUES (?, 'sess-4888', ?, ?, 'coding', 'a2a_event', ?, 'x', '', '{}', '{}', "
            "'#4888', 0, 1, 1, 'partial', ?, ?, NULL, "
            "'2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', '')",
            (TID, runtime_id, REPO, status, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, result_text, errors, failure_category "
            "FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, result FROM events WHERE seq=?", (4888001,)).fetchone()


def _errors():
    raw = _task_row()[3]
    try:
        return json.loads(raw) if raw else []
    except Exception:
        return []



@pytest.mark.parametrize("info,exit_code,infra,reason", [
    ({"error_type": "ProcessKilled", "phase": "terminated", "message": "throttled"},
     -1, True, sr.REASON_THROTTLED),
    ({"error_type": "ProcessKilled", "message": "CubeMaster 130597 no more resource"},
     -1, True, sr.REASON_PLATFORM_RESOURCE),
    ({"error_type": "ProcessExitError", "message": "no more resource"}, 1,
     True, sr.REASON_NO_MORE_RESOURCE),
    ({"error_type": "ProcessExitError", "message": "upstream throttled our quota"}, 1,
     False, ""),
])
def test_classify_structured_only(info, exit_code, infra, reason):
    cls = sr.classify_failure(info, exit_code=exit_code)
    assert cls["infra"] is infra
    if infra:
        assert cls["reason"] == reason


def test_classify_ignores_result_text_by_signature():
    import inspect
    params = inspect.signature(sr.classify_failure).parameters
    assert "result_text" not in params


def test_transient_patterns_cover_platform_resource_but_not_business_throttle():
    assert tr.classify_stream_failure(1, "sandbox process killed: throttled", False)["transient"]
    assert tr.classify_stream_failure(1, "CubeMaster 130597", False)["transient"]
    assert tr.classify_stream_failure(1, "no more resource", False)["transient"]
    assert not tr.classify_stream_failure(
        1, "the server was overloaded last week so we throttled the client", False)["transient"]



def test_fail_task_requeues_process_killed_throttled_without_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled (sandbox killed)",
                  exit_code=-1)
    row = _task_row()
    assert row[0] == "queued", f"限流任务不得判死，实际 {row[0]}"
    assert row[1] is None and row[2] == ""
    ev = _event_row()
    assert ev[0] == "pending" and "回队重试" in (ev[1] or "")
    st = next(e for e in _errors() if isinstance(e, dict) and e.get("error_code") == sr.STATS_CODE)
    assert st["requeue_count"] == 1 and st["throttled_count"] == 1


def test_fail_task_requeues_130597_without_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "engine exit_code=-1, errors: CubeMaster 130597 resource busy",
                  exit_code=-1)
    assert _task_row()[0] == "queued"


def test_queued_task_late_failed_not_overwritten():
    _seed_event(status="pending")
    _seed_task(status="queued")
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled", exit_code=-1)
    assert _task_row()[0] == "queued", "queued 收到迟到 failed 不得覆盖终态"
    assert _event_row()[0] == "pending"


def test_business_failure_with_throttled_text_still_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "业务任务输出含 throttled，但不是平台限流", exit_code=1)
    assert _task_row()[0] == "failed"


def test_transient_retry_queued_treated_as_already_requeued():
    _seed_task(status="queued")
    assert tr.retry_transient_task(TID, 1, "sandbox process killed: throttled") is True



def test_aggregate_excludes_sandbox_resource_failures():
    rows = [
        ("failed", "2026-01-01T00:00:00+00:00", -1, sr.FAILURE_CATEGORY),
        ("failed", "2026-01-01T00:00:00+00:00", -1, sr.FAILURE_CATEGORY),
        ("completed", "2026-01-01T00:00:00+00:00", 0, ""),
    ]
    agg = health_scorer._aggregate_task_rows(rows, "2020-01-01T00:00:00+00:00")
    assert agg["total"] == 1
    assert agg["failed"] == 0
    assert agg["completed"] == 1
    assert agg["consecutive_failures"] == 0


def test_historic_failed_corrected_and_filter_healthy_selects_engine():
    _seed_event(failure_info={"error_type": "ProcessKilled", "phase": "terminated",
                              "message": "throttled", "exit_code": -1})
    _seed_task(status="failed", runtime_id=48881)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
            "last_seen_at, probe_ok_streak, probe_last) "
            "VALUES (48881, 'sandbox-4888', 'online', 1, 1, ?, 0, '')",
            (datetime.now(timezone.utc).isoformat(),))
        db.commit()
    out = sr.correct_failed_tasks([48881])
    assert out["corrected"] == 1
    assert _task_row()[4] == sr.FAILURE_CATEGORY
    agg = health_scorer._fetch_task_stats(48881)
    assert agg["failed"] == 0 and agg["consecutive_failures"] == 0
    assert health_scorer.filter_healthy([48881]) == [48881]


def test_correct_failed_tasks_dry_run_does_not_write():
    _seed_event(failure_info={"error_type": "ProcessKilled", "message": "throttled"})
    _seed_task(status="failed")
    out = sr.correct_failed_tasks(dry_run=True)
    assert out["corrected"] == 1
    assert _task_row()[4] == ""



def test_cloud_probe_evidence_requires_fresh_template_probe():
    now = datetime.now(timezone.utc).isoformat()
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
                  "probe_ok_streak, probe_last) VALUES "
                  "(48881, 'cloud-fresh', 'online', 1, 1, 2, ?)", (now,))
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
                  "probe_ok_streak, probe_last) VALUES "
                  "(48882, 'cloud-stale', 'online', 1, 1, 2, ?)", (old,))
        db.commit()
    assert health_scorer._probe_evidence_streak(48881) == 2
    assert health_scorer._probe_evidence_streak(48882) == 0



def test_alerts_sandbox_resource_metrics_aggregates_counts():
    from src.domains.runtime import public as rt_public
    _seed_task(errors=[{
        "error_code": sr.STATS_CODE, "reason": sr.REASON_THROTTLED,
        "provider": "88-sandbox", "requeue_count": 3, "throttled_count": 2,
        "resource_count": 1, "last_seen_at": "2099-01-01T00:00:00+00:00",
    }])
    rows = rt_public.alerts_sandbox_resource_metrics("2000-01-01T00:00:00+00:00")
    hit = [r for r in rows if r[0] == REPO]
    assert hit and hit[0][1:] == (sr.REASON_THROTTLED, "88-sandbox", 3, 2, 1)


def test_cloud_worker_and_agent_use_structured_requeue_markers():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    cw = (root / "src/domains/runtime/engine/cloud_worker.py").read_text()
    ag = (root / "src/domains/runtime/engine/agent.py").read_text()
    assert '"_requeued": True' in cw and '"_infra": True' in cw
    assert '_result.get("_requeued")' in ag and '_result.get("_infra")' in ag



def test_probe_retry_wait_accelerates_when_evidence_expires():
    from src.domains.runtime.engine.cloud_worker import probe_retry_wait

    TTL = sr.PROBE_EVIDENCE_TTL_SECONDS
    REFRESH = sr.probe_evidence_refresh_seconds()
    MAX_BACKOFF = 1800

    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=10,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == MAX_BACKOFF
    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=TTL + 1,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == REFRESH
    assert probe_retry_wait(pending=0, backoff=MAX_BACKOFF, evidence_age=1e9,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == MAX_BACKOFF
    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=1e9,
                            evidence_ttl=TTL,
                            evidence_refresh=sr.probe_evidence_refresh_seconds()) <= 300

    timeline = [0.0]
    backoff = 120
    for _ in range(16):
        wait = probe_retry_wait(pending=1, backoff=backoff, evidence_age=timeline[-1],
                                evidence_ttl=TTL, evidence_refresh=REFRESH)
        timeline.append(timeline[-1] + wait)
        backoff = min(backoff * 2, MAX_BACKOFF)

    for recovery in (0.0, 90.0, 200.0, 480.0, 700.0, 1200.0, 2400.0):
        nxt = min(t for t in timeline if t >= recovery)
        assert nxt - recovery <= 600.0, (
            f"平台在 {recovery}s 恢复，下一次探测要等 {nxt - recovery}s——超出 10 分钟自愈 SLA")
    expired_gaps = [b - a for a, b in zip(timeline, timeline[1:]) if a >= TTL]
    assert expired_gaps and max(expired_gaps) <= REFRESH, expired_gaps


def test_probe_evidence_update_does_not_override_healthy():
    import inspect
    from src.domains.runtime.routes import runtime as rt
    _src = inspect.getsource(rt.sandbox_provider_report)
    _start = _src.index("probe_status='ok'")
    _stmt = _src[_start:_start + 240]
    _set_clause = _stmt.split("WHERE")[0]
    assert "healthy" not in _set_clause, (
        "probe 证据更新不得写 healthy（会覆盖 llm_provider/backend 的排除态）")
    assert "probe_last=?" in _set_clause and "probe_ok_streak=" in _set_clause


def test_probe_evidence_ttl_has_single_env_entry():
    from src.domains.runtime.engine import cloud_worker as cw
    assert health_scorer._PROBE_EVIDENCE_TTL_SECONDS == sr.PROBE_EVIDENCE_TTL_SECONDS
    assert "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS" not in inspect.getsource(cw)
    assert "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS" not in inspect.getsource(health_scorer)



def _seed_cloud_engine(rid: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
            "last_seen_at, probe_ok_streak, probe_last) "
            "VALUES (?, 'sandbox-4888', 'online', 1, 1, ?, 1, ?)",
            (rid, datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def _seed_persisted_score(rid: int, score: int, consecutive: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_health_scores "
            "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
            "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rid, score, 4, 3, 1, consecutive, 0.75, "failed", 7,
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def test_corrected_health_score_recomputed_from_persisted_row():
    _seed_event(failure_info={"error_type": "ProcessKilled", "phase": "terminated",
                              "message": "throttled", "exit_code": -1})
    _seed_task(status="failed", runtime_id=48881)
    _seed_cloud_engine(48881)
    _seed_persisted_score(48881, score=0, consecutive=4)
    assert health_scorer.filter_healthy([48881]) == [], "预置污染档下应被排除"

    out = sr.correct_failed_tasks([48881])
    assert out["corrected"] == 1 and out["runtimes"] == [48881]
    with db_lock:
        _row = db.cursor().execute(
            "SELECT health_score, consecutive_failures FROM runtime_health_scores "
            "WHERE runtime_id=?", (48881,)).fetchone()
    assert _row is not None
    assert _row[0] >= health_scorer._HEALTH_THRESHOLD, f"持久化健康分未重算：{_row}"
    assert _row[1] == 0
    assert health_scorer.filter_healthy([48881]) == [48881], "订正当轮就必须可被选中"


def test_full_correction_recomputes_every_touched_engine():
    _seed_event(failure_info={"error_type": "ProcessKilled", "message": "CubeMaster 130597"})
    _seed_task(status="failed", runtime_id=48881)
    _seed_cloud_engine(48881)
    _seed_persisted_score(48881, score=0, consecutive=4)
    out = sr.correct_failed_tasks()
    assert out["corrected"] == 1
    assert out["runtimes"] == [48881], "全量订正必须从订正行派生受影响引擎"
    with db_lock:
        _score = db.cursor().execute(
            "SELECT health_score FROM runtime_health_scores WHERE runtime_id=?",
            (48881,)).fetchone()[0]
    assert _score >= health_scorer._HEALTH_THRESHOLD



def test_append_stats_preserves_unrelated_error_entries():
    _seed_event()
    _seed_task(errors=[{"error_code": "ENGINE_OFFLINE", "note": "keep-me"},
                       {"error_code": "OTHER_AUDIT", "note": "keep-me-too"}])
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled", exit_code=-1)
    codes = [e.get("error_code") for e in _errors() if isinstance(e, dict)]
    assert "ENGINE_OFFLINE" in codes and "OTHER_AUDIT" in codes, codes
    assert sr.STATS_CODE in codes



def test_stats_write_failure_does_not_roll_back_requeue_writes(monkeypatch):
    _seed_event()
    _seed_task(status="running")
    _monkey_service_db(monkeypatch)
    monkeypatch.setattr(sr, "parse_errors", _raise_value_error)
    ok = sr._requeue_for_infra(TID, reason=sr.REASON_THROTTLED, provider="p1")
    assert ok is True, "回队主路径不受指标失败影响"
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "queued", "指标写失败不得回滚回队写入（C1：回队必须落库）"


def test_transaction_failure_reports_failure_not_success(monkeypatch):
    _seed_event()
    _seed_task(status="running")
    _monkey_service_db(monkeypatch)
    monkeypatch.setattr(sr, "_append_stats", _raise_runtime_error)
    ok = sr._requeue_for_infra(TID, reason=sr.REASON_THROTTLED, provider="p1")
    assert ok is False, "事务回滚时不得返回成功"
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "running", "返回 False 与写入回滚一致（无假成功）"


def test_append_stats_shares_outer_cursor_no_nested_transaction():
    import ast as _ast

    src = inspect.getsource(sr._append_stats)
    assert "cursor=None" in src, "_append_stats 必须支持外层游标透传"
    fn = _ast.parse(inspect.getsource(sr._append_stats)).body[0]
    tx_calls = [n for n in _ast.walk(fn)
                if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Name)
                and n.func.id == "transaction_for"]
    assert len(tx_calls) <= 1, "_append_stats 只允许独立路径一处自建事务"
    req = inspect.getsource(sr._requeue_for_infra)
    tree = _ast.parse(req)
    calls = [n for n in _ast.walk(tree)
             if isinstance(n, _ast.Call) and getattr(n.func, "id", "") == "_append_stats"]
    assert len(calls) == 2, f"_requeue_for_infra 应恰有 2 处 _append_stats 调用，实际 {len(calls)}"
    for call in calls:
        kw = {k.arg for k in call.keywords}
        assert "cursor" in kw, "_requeue_for_infra 内每个 _append_stats 调用点都必须透传 cursor"
        v = [k.value for k in call.keywords if k.arg == "cursor"][0]
        assert getattr(v, "id", None) == "c", "cursor 透传的必须是外层事务游标 c"


def test_correct_failed_tasks_reads_events_off_lock_and_chunked(monkeypatch):
    import math
    from src.kernel import db_registry as _dbreg
    from src.kernel.session_manager import db_lock as _proc_lock

    lock_states: list = []
    event_queries: list = []

    class _GuardCursor:
        def __init__(self):
            self._cur = db.cursor()

        def execute(self, sql, params=()):
            if "FROM events" in sql:
                event_queries.append(len(params) if isinstance(params, tuple) else 0)
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class _GuardCtx:
        def __init__(self):
            pass

        def __enter__(self):
            if _proc_lock.acquire(blocking=False):
                _proc_lock.release()
                lock_states.append("free")
            else:
                lock_states.append("HELD")
            return _GuardCursor()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(_dbreg, "cursor_for", lambda domain, write=False: _GuardCtx())
    assert _dbreg.cursor_for.__name__ != "cursor_for", "探针未生效（空跑绿风险）"

    _clean()
    _ids = [f"t_c2chk_{i}" for i in range(501, 521 + 500)]
    with db_lock:
        c = db.cursor()
        for i, tid in enumerate(_ids, start=501):
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
                "VALUES (?, ?, 'a2a_event', 'running', NULL)", (i, REPO))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
                "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
                "errors, exit_code, started_at, created_at, failure_category) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, "s", 0, REPO, "coding", "a2a_event", "failed",
                 "", "", "{}", "{}", "#c2", 0, 0, 0, "", i, "[]", None,
                 None, "2026-12-02T00:00:00+00:00", ""))
        db.commit()
    try:
        out = sr.correct_failed_tasks(dry_run=True, runtime_ids=None)
        assert out["scanned"] >= len(_ids), \
            f"分块边界未覆盖：scanned={out['scanned']} < 插入 {len(_ids)}"
        assert "HELD" not in lock_states, \
            "events/任务行读取发生在进程级 db_lock 临界区内（C2 回归）"
        assert len(lock_states) >= 1 + math.ceil(len(_ids) / 500), \
            f"探针命中次数 {len(lock_states)} 低于预期（任务行读+分块读），守卫空跑"
        assert len(event_queries) == math.ceil(len(_ids) / 500), \
            f"events 批次数 {len(event_queries)} != 预期分块数（按块批取被破坏）"
        assert event_queries and max(event_queries) <= 500, \
            f"单批绑定参数 {max(event_queries)} 超 500 上限"
    finally:
        with db_lock:
            c = db.cursor()
            c.executemany("DELETE FROM agent_tasks WHERE id=?", [(t,) for t in _ids])
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
            db.commit()


def _raise_value_error(*_a, **_k):
    raise ValueError("simulated stats parse failure (swallowed by _append_stats)")


def _raise_runtime_error(*_a, **_k):
    raise RuntimeError("simulated hard failure inside outer transaction")


def _monkey_service_db(monkeypatch):
    monkeypatch.setattr(svc, "db", db)


def test_correct_failed_tasks_tolerates_non_numeric_event_seq():
    import logging as _logging

    _clean()
    _dirty_id, _ok_id = "t_c2dirty_1", "t_c2ok_1"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
            "VALUES (?, ?, 'a2a_event', 'running', ?)",
            (4888101, REPO, json.dumps({"error_type": "ProcessKilled",
                                       "message": "CubeMaster 130597"})))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_ok_id, "s", 0, REPO, "coding", "a2a_event", "failed",
             "", "", "{}", "{}", "#c2", 0, 0, 0, "", 4888101, "[]", None,
             None, "2026-12-02T00:00:00+00:00", ""))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_dirty_id, "s", 0, REPO, "coding", "a2a_event", "failed",
             "", "", "{}", "{}", "#c2", 0, 0, 0, "", "abc-not-a-seq", "[]", None,
             None, "2026-12-02T00:00:00+00:00", ""))
        db.commit()
    try:
        with mock.patch.object(sr.log, "warning") as _warn:
            out = sr.correct_failed_tasks(dry_run=False)
        assert _ok_id in out["ids"], "正常行必须被订正（脏行不得拖垮全量）"
        assert _dirty_id not in out["ids"]
        _warns = " | ".join(str(_w.args) for _w in _warn.call_args_list)
        assert "non-numeric event_seq" in _warns, \
            "跳过计数必须落 warning，不得只在 debug 级（运维失明）"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id IN (?,?)", (_dirty_id, _ok_id))
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
            db.commit()



def test_release_capacity_pinned_scan_runs_under_process_lock(monkeypatch):
    from src.kernel.session_manager import db_lock as _plock
    from src.kernel import db_registry as _dbreg
    from src.domains.runtime.engine import sandbox_capacity as _sc

    scan_lock_owned: list = []

    class _ScanCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            if "FROM agent_tasks t JOIN agent_runtimes" in sql:
                scan_lock_owned.append(bool(_plock._lock._is_owned()))
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    import contextlib as _cl
    _orig_cursor_for = _dbreg.cursor_for

    @_cl.contextmanager
    def _probe_cursor_for(domain, write=False):
        with _orig_cursor_for(domain, write) as cur:
            yield _ScanCursor(cur)

    monkeypatch.setattr(_dbreg, "cursor_for", _probe_cursor_for)
    monkeypatch.setattr(_sc, "claim_capacity_block", lambda rid, rtype, rinfo: (True, "provider full"))
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=95061")
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
            "credential_id, provider, runtime_type, runtime_info) "
            "VALUES (95061, 'hermes:cube:p9:1', 'online', 1, 1, 63, 'cubesandbox', "
            "'cloud', '{\"provider_id\": \"p1\"}')")
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("t_pin_1", "s", 95061, REPO, "coding", "a2a_event", "queued",
             "", "", "{}", "{}", "#pin", 0, 0, 0, "", None, "[]", None,
             None, "2026-11-01T00:00:00+00:00", ""))
        db.commit()
    try:
        out = svc._release_capacity_pinned_tasks()
        assert out["scanned"] >= 1 and out["released"] == 1, \
            f"回池行为回归：{out}"
        assert scan_lock_owned and all(scan_lock_owned), \
            "批量 JOIN 扫描必须在 db_lock 临界区内执行（CS7-06：SQLite 单连接无锁读线程不安全）"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id='t_pin_1'")
            c.execute("DELETE FROM agent_runtimes WHERE id=95061")
            db.commit()


def test_append_stats_cas_retries_on_concurrent_write():
    _clean()
    _seed_event()
    _seed_task(status="queued",
               errors=[{"error_code": "OTHER_AUDIT", "note": "concurrent-writer"}])
    selects: list = []

    class _CASCursor:
        def __init__(self):
            self._cur = db.cursor()
            self._update_calls = 0

        def execute(self, sql, params=()):
            if sql.startswith("SELECT errors FROM agent_tasks"):
                selects.append(1)
                return self._cur.execute(sql, params)
            if sql.startswith("UPDATE agent_tasks SET errors="):
                self._update_calls += 1
                if self._update_calls == 1:
                    self._cur.execute(
                        "UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps([{"error_code": "OTHER_AUDIT",
                                      "note": "concurrent-writer-v2"}]), TID))
                return self._cur.execute(sql, params)
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    out = sr._append_stats(TID, reason=sr.REASON_THROTTLED, provider="p1",
                            cursor=_CASCursor())
    assert out["throttled_count"] == 1
    assert len(selects) == 2, "CAS 首次失配后必须重读（重试生效）"
    codes = [e.get("error_code") for e in _errors() if isinstance(e, dict)]
    assert "OTHER_AUDIT" in codes, "并发写者的条目不得被覆盖丢失（丢失更新窗口）"
    assert sr.STATS_CODE in codes, "重试后本方指标条目必须落库"



def test_reconcile_reads_provider_config_off_process_lock(monkeypatch):
    from src.kernel.session_manager import db_lock as _plock
    from src.domains.runtime.engine import sandbox_capacity as _sc

    owned: list = []

    def _max_spy(pid):
        owned.append(bool(_plock._lock._is_owned()))
        return 2

    monkeypatch.setattr(_sc, "provider_max_sandboxes", _max_spy)
    monkeypatch.setattr(_sc, "_last_reconcile_ts", 0.0)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=48881")
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
            "credential_id, provider, runtime_type, runtime_info, max_concurrent) "
            "VALUES (48881, 'hermes:cube:p9:1', 'online', 1, 1, 63, 'cubesandbox', "
            "'cloud', ?, 20)", ('{"provider_id": "p_cs702"}',))
        db.commit()
    try:
        out = _sc.reconcile_cloud_max_concurrent(force=True)
        assert out["scanned"] >= 1 and out["updated"] == 1, \
            f"锁域拆分不得破坏收敛行为: {out}"
        assert owned, "provider 配置读必须发生（否则收敛失去数据源）"
        assert not any(owned), \
            "provider 配置（mgmt 跨域读）不得在进程 db_lock 内执行（CS7-02）"
        with db_lock:
            row = db.execute(
                "SELECT max_concurrent FROM agent_runtimes WHERE id=48881").fetchone()
        assert row and row[0] == 2, f"收敛写回必须落库: {row}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id=48881")
            db.commit()


def test_release_capacity_pinned_dedupes_capacity_checks(monkeypatch):
    from src.domains.runtime.engine import sandbox_capacity as _sc

    calls: list = []

    def _spy(rid, rtype, rinfo):
        calls.append(rid)
        return (True, f"provider full engine={rid}")

    monkeypatch.setattr(_sc, "claim_capacity_block", _spy)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id IN (95061,95062,95063)")
        for rid in (95061, 95062, 95063):
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, provider, runtime_type, runtime_info) "
                "VALUES (?, ?, 'online', 1, 1, 63, 'cubesandbox', 'cloud', ?)",
                (rid, f"hermes:cube:p{rid}:1",
                 '{"provider_id": "p_dup"}' if rid != 95063
                 else '{"provider_id": "p_other"}'))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
                "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
                "errors, exit_code, started_at, created_at, failure_category) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"t_dedup_{rid}", "s", rid, REPO, "coding", "a2a_event", "queued",
                 "", "", "{}", "{}", "#pin", 0, 0, 0, "", None, "[]", None,
                 None, "2026-11-01T00:00:00+00:00", ""))
        db.commit()
    try:
        out = svc._release_capacity_pinned_tasks()
        assert out["released"] == 3, f"三个钉住任务都应回池: {out}"
        assert sorted(calls) == [95061, 95063], \
            f"同 provider 只判一次、不同 provider 各判一次（CS4-13）: {calls}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_dedup_%'")
            c.execute("DELETE FROM agent_runtimes WHERE id IN (95061,95062,95063)")
            db.commit()


def test_priority_gate_caches_capacity_per_provider(monkeypatch):
    from src.domains.runtime.engine import sandbox_capacity as _sc

    calls: list = []

    def _spy(rid, rtype, rinfo):
        calls.append(rid)
        return (True, f"provider full engine={rid}")

    monkeypatch.setattr(_sc, "claim_capacity_block", _spy)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id IN (95071,95072,95073)")
        for rid in (95071, 95072, 95073):
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, provider, runtime_type, runtime_info) "
                "VALUES (?, ?, 'online', 1, 1, 63, 'cubesandbox', 'cloud', ?)",
                (rid, f"hermes:cube:p{rid}:1",
                 '{"provider_id": "p_dup"}' if rid != 95073
                 else '{"provider_id": "p_other"}'))
        db.commit()
    try:
        cache: dict = {}
        with db_lock:
            c = db.cursor()
            s1 = svc._engine_claim_capacity_state(c, 95071, cache)
            s2 = svc._engine_claim_capacity_state(c, 95072, cache)
            s3 = svc._engine_claim_capacity_state(c, 95073, cache)
        assert s1 == s2, f"同 provider 缓存返回须与首判一致: {s1} vs {s2}"
        assert s1[0] is True and s3[0] is True
        assert sorted(calls) == [95071, 95073], \
            f"同 provider 只判一次、不同 provider 各判一次: {calls}"
        assert set(cache) == {"p_dup", "p_other"}
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id IN (95071,95072,95073)")
            db.commit()


def _import_with_env(env_extra: dict, probe: str) -> "object":
    import subprocess
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(env_extra)
    return subprocess.run([sys.executable, "-c", probe], capture_output=True,
                          text=True, cwd=root, env=env, timeout=300)


def test_bad_capacity_env_values_do_not_break_import():
    r = _import_with_env(
        {"GRAPE_SANDBOX_REJECT_WINDOW_S": "300s",
         "SANDBOX_CAPACITY_PIN_RELEASE_S": "300s"},
        "from src.domains.runtime.engine import sandbox_capacity as sc\n"
        "from src.domains.runtime.engine import service as svc\n"
        "assert sc._REJECT_WINDOW_S == 0.0, sc._REJECT_WINDOW_S\n"
        "assert svc._CAPACITY_PIN_RELEASE_S == 300.0, svc._CAPACITY_PIN_RELEASE_S\n"
        "print('OK')\n")
    assert r.returncode == 0, \
        f"坏 env 值不得炸模块 import（CS3-08）: rc={r.returncode}\n{r.stderr[-800:]}"


def test_good_capacity_env_values_still_parse():
    r = _import_with_env(
        {"GRAPE_SANDBOX_REJECT_WINDOW_S": "30",
         "SANDBOX_CAPACITY_PIN_RELEASE_S": "600"},
        "from src.domains.runtime.engine import sandbox_capacity as sc\n"
        "from src.domains.runtime.engine import service as svc\n"
        "assert sc._REJECT_WINDOW_S == 60.0, sc._REJECT_WINDOW_S\n"
        "assert svc._CAPACITY_PIN_RELEASE_S == 600.0, svc._CAPACITY_PIN_RELEASE_S\n"
        "print('OK')\n")
    assert r.returncode == 0, f"合法 env 不得被降级守卫误伤: {r.stderr[-800:]}"

def test_bad_env_values_do_not_break_resource_and_route_import():
    r = _import_with_env(
        {"SANDBOX_PROBE_EVIDENCE_TTL_SECONDS": "600s",
         "RUNTIME_ATTRIBUTION_FALLBACK_LIMIT": "500s"},
        "from src.domains.runtime.engine import sandbox_resource as sr\n"
        "from src.domains.runtime.routes import runtime as rt\n"
        "assert sr.PROBE_EVIDENCE_TTL_SECONDS == 600, sr.PROBE_EVIDENCE_TTL_SECONDS\n"
        "assert rt._FALLBACK_TASK_SCAN_LIMIT == 500, rt._FALLBACK_TASK_SCAN_LIMIT\n"
        "print('OK')\n")
    assert r.returncode == 0, \
        f"坏 env 值不得炸模块 import（CS3-08 round-21）: rc={r.returncode}\n{r.stderr[-800:]}"


def test_good_env_values_still_parse_resource_and_route():
    r = _import_with_env(
        {"SANDBOX_PROBE_EVIDENCE_TTL_SECONDS": "900",
         "RUNTIME_ATTRIBUTION_FALLBACK_LIMIT": "900"},
        "from src.domains.runtime.engine import sandbox_resource as sr\n"
        "from src.domains.runtime.routes import runtime as rt\n"
        "assert sr.PROBE_EVIDENCE_TTL_SECONDS == 900, sr.PROBE_EVIDENCE_TTL_SECONDS\n"
        "assert rt._FALLBACK_TASK_SCAN_LIMIT == 900, rt._FALLBACK_TASK_SCAN_LIMIT\n"
        "print('OK')\n")
    assert r.returncode == 0, f"合法 env 不得被降级守卫误伤: {r.stderr[-800:]}"
