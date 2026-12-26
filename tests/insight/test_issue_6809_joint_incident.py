import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al
from src.domains.insight.observability import alert_policy as policy
from src.domains.insight.observability import metric_rollup as mr
from src.kernel import db_lock_metrics as dlm

RULE = al.JOINT_RULE_NAME
LEDGER = al.JOINT_LEDGER_TABLE
UTC = timezone.utc


def _now_utc():
    return datetime.now(UTC)


def _ensure_tables():
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.schema_ddl import (
        _OBS_INCIDENT_ISSUES_DDL,
        _OBS_INCIDENT_WINDOWS_DDL,
    )
    with db_lock:
        c = db.cursor()
        c.execute(_OBS_INCIDENT_WINDOWS_DDL)
        c.execute(_OBS_INCIDENT_ISSUES_DDL)
        db.commit()


def _clean():
    from src.kernel.session_manager import db, db_lock
    _ensure_tables()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_obs_incident_windows")
        c.execute(f"DELETE FROM {LEDGER}")
        c.execute("DELETE FROM obs_alert_events WHERE rule_name=?", (RULE,))
        db.commit()
    mr.reset_incident_accumulators()
    al._joint_fallback_last_hour = ""


def _setup():
    _clean()
    al.seed_rules()
    _set_rule(for_sec=0)


def _set_rule(**fields):
    from src.kernel.session_manager import db, db_lock
    sets = ", ".join(f"{k}=?" for k in fields)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE obs_alert_rules SET {sets} WHERE name=?", (*fields.values(), RULE))
        db.commit()


def _events():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT * FROM obs_alert_events WHERE rule_name=?", (RULE,))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _ledger_rows():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT * FROM {LEDGER}")
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _fabricate_bucket(bucket_start, *, http_5xx=0, lock_samples=(), owner="bg:claim#0",
                      service="mgmt", upstream="mgmt"):
    for held in lock_samples:
        mr.record_lock_hold_sample({
            "owner": owner, "rid": "r-1", "held_s": held, "depth": 1,
            "service": service, "ts": (bucket_start + timedelta(seconds=5)).isoformat(),
        })
    if http_5xx:
        mr.observe_http_5xx_total(0, now=bucket_start + timedelta(seconds=1),
                                  upstream=upstream)
        mr.observe_http_5xx_total(http_5xx, now=bucket_start + timedelta(seconds=90),
                                  upstream=upstream)
    mr.flush_closed_windows(now=bucket_start + timedelta(minutes=15))


def _ten_min(dt):
    return mr.floor_ten_min(dt)


def _fabricate_multi(bucket_start, counts, lock_samples=()):
    for upstream, cnt in counts.items():
        mr.observe_http_5xx_total(0, now=bucket_start + timedelta(seconds=1), upstream=upstream)
        mr.observe_http_5xx_total(cnt, now=bucket_start + timedelta(seconds=90),
                                  upstream=upstream)
    for held in lock_samples:
        mr.record_lock_hold_sample({
            "owner": "bg:claim#0", "rid": "r-1", "held_s": held, "depth": 1,
            "service": "worker", "ts": (bucket_start + timedelta(seconds=5)).isoformat(),
        })
    mr.flush_closed_windows(now=bucket_start + timedelta(minutes=15))




def test_replay_incident_single_alert_and_ledger():
    _setup()
    now = _now_utc()
    bucket = _ten_min(now)
    bucket = bucket - timedelta(seconds=600)
    _fabricate_bucket(bucket, http_5xx=4755, lock_samples=[365.76, 121.0, 122.5, 130.0, 210.0])
    stats, new_events = al.evaluate_joint_incident(now=bucket + timedelta(minutes=15))
    assert stats["hit"] is True
    assert stats["http_5xx"] == 4755
    assert stats["lock_over"] == 5
    assert stats["alert_new"] == 1 and stats["ledger_new"] == 1
    evs = _events()
    assert len(evs) == 1 and evs[0]["status"] == "firing"
    detail = new_events[0]["detail"]
    assert "#6256" not in detail and "#6724" not in detail
    assert "已覆盖 issue" not in detail
    rows = _ledger_rows()
    assert len(rows) == 1
    assert rows[0]["http_5xx"] == 4755 and rows[0]["lock_over"] == 5
    assert rows[0]["dedup_key"] == policy.joint_dedup_key(
        mr._iso(bucket), rows[0]["first_upstream"])
    assert rows[0]["replay_count"] == 0
    assert rows[0]["linked_issue"] == ""


def test_replay_second_round_accumulates_only():
    _setup()
    now = _now_utc()
    bucket = _ten_min(now) - timedelta(seconds=600)
    _fabricate_bucket(bucket, http_5xx=7100, lock_samples=[365.0, 200.0, 150.0])
    evaluate_at = bucket + timedelta(minutes=15)
    stats1, _ = al.evaluate_joint_incident(now=evaluate_at)
    assert stats1["alert_new"] == 1
    stats2, _ = al.evaluate_joint_incident(now=evaluate_at)
    assert stats2["hit"] is True
    assert stats2["alert_new"] == 0 and stats2["ledger_new"] == 0
    assert stats2["replay"] == 1
    assert len(_events()) == 1
    rows = _ledger_rows()
    assert len(rows) == 1 and rows[0]["replay_count"] == 1


def test_and_semantics_no_joint_without_both_sides():
    _setup()
    now = _now_utc()
    base = _ten_min(now) - timedelta(seconds=600)
    evaluate_at = base + timedelta(minutes=15)
    _fabricate_bucket(base, http_5xx=2000, lock_samples=[])
    stats, new_events = al.evaluate_joint_incident(now=evaluate_at)
    assert stats["hit"] is False and not new_events
    _clean()
    _fabricate_bucket(base, http_5xx=500, lock_samples=[365.0, 200.0, 150.0])
    stats, new_events = al.evaluate_joint_incident(now=evaluate_at)
    assert stats["hit"] is False and not new_events
    assert _events() == [] and _ledger_rows() == []


def test_multi_upstream_rows_distinct_and_dedup_keeps_upstream():
    _setup()
    now = _now_utc()
    bucket = _ten_min(now) - timedelta(seconds=600)
    for upstream, cnt in (("worker", 3000), ("mgmt", 2000)):
        mr.observe_http_5xx_total(0, now=bucket + timedelta(seconds=1), upstream=upstream)
        mr.observe_http_5xx_total(cnt, now=bucket + timedelta(seconds=90), upstream=upstream)
    for held in (365.0, 200.0, 150.0):
        mr.record_lock_hold_sample({
            "owner": "bg:claim#0", "rid": "r-1", "held_s": held, "depth": 1,
            "service": "worker", "ts": (bucket + timedelta(seconds=5)).isoformat(),
        })
    mr.flush_closed_windows(now=bucket + timedelta(minutes=15))

    rows = mr.http_5xx_windows(bucket, bucket)
    by_upstream = {r["service"]: r["cnt"] for r in rows}
    assert by_upstream == {"worker": 3000, "mgmt": 2000}, by_upstream

    stats, _ = al.evaluate_joint_incident(now=bucket + timedelta(minutes=15))
    assert stats["http_5xx"] == 5000 and stats["hit"] is True
    row = _ledger_rows()[0]
    assert row["first_upstream"] == "worker"
    assert row["dedup_key"] == policy.joint_dedup_key(mr._iso(bucket), "worker")


def test_lock_hold_p95_p99_consistent_with_samples():
    _setup()
    now = _now_utc()
    bucket = _ten_min(now) - timedelta(seconds=600)
    samples = [121.0, 130.0, 150.0, 210.0, 365.76]
    _fabricate_bucket(bucket, http_5xx=0, lock_samples=samples)
    rows = mr.lock_hold_windows(bucket - timedelta(minutes=1), bucket + timedelta(minutes=1),
                                owner="bg:claim#0")
    assert len(rows) == 1
    row = rows[0]
    assert row["cnt"] == len(samples)
    assert row["lock_hold_p95"] == mr._pct(samples, 0.95)
    assert row["lock_hold_p99"] == mr._pct(samples, 0.99)
    assert row["holds_over_threshold"] == 5
    assert mr.lock_hold_windows(bucket, bucket, owner="no-such-owner") == []
    assert mr.lock_hold_windows(bucket, bucket, service="mgmt")[0]["cnt"] == len(samples)


def test_fallback_6h_creates_once_then_skips():
    _setup()
    now = _now_utc()
    past = _ten_min(now) - timedelta(hours=3)
    _fabricate_bucket(past, http_5xx=1500, lock_samples=[365.0, 200.0])
    stats = al.fallback_scan_6h(now=now)
    assert stats["hits"] == 1 and stats["created"] == 1 and stats["skipped"] == 0
    assert stats["peak_bucket"] == mr._iso(past)
    rows = _ledger_rows()
    assert len(rows) == 1 and rows[0]["source"] == "fallback"
    stats2 = al.fallback_scan_6h(now=now)
    assert stats2["created"] == 0 and stats2["skipped"] == 1
    assert len(_ledger_rows()) == 1


def test_fallback_6h_sums_upstreams_within_bucket():
    _setup()
    now = _now_utc()
    past = _ten_min(now) - timedelta(hours=3)
    _fabricate_multi(past, {"worker": 600, "mgmt": 500}, lock_samples=[365.0, 200.0, 150.0])
    stats = al.fallback_scan_6h(now=now)
    assert stats["hits"] == 1 and stats["created"] == 1, stats
    rows = _ledger_rows()
    assert len(rows) == 1
    assert rows[0]["http_5xx"] == 1100
    assert rows[0]["first_upstream"] == "worker"
    assert rows[0]["dedup_key"] == policy.joint_dedup_key(mr._iso(past), "worker")
    assert len(_events()) == 1 and _events()[0]["dim_key"] == al._joint_dim_key(
        mr._iso(past), "worker")


def test_fallback_6h_multi_upstream_over_threshold_single_ledger():
    _setup()
    now = _now_utc()
    past = _ten_min(now) - timedelta(hours=3)
    _fabricate_multi(past, {"worker": 1200, "mgmt": 1300}, lock_samples=[365.0, 200.0, 150.0])
    stats = al.fallback_scan_6h(now=now)
    assert stats["hits"] == 1 and stats["created"] == 1, stats
    rows = _ledger_rows()
    assert len(rows) == 1
    assert rows[0]["http_5xx"] == 2500 and rows[0]["first_upstream"] == "mgmt"
    assert len(_events()) == 1


def test_fallback_6h_tie_breaks_like_joint_and_dedups():
    _setup()
    now = _now_utc()
    past = _ten_min(now) - timedelta(hours=3)
    _fabricate_multi(past, {"worker": 700, "mgmt": 700}, lock_samples=[365.0, 200.0, 150.0])
    stats = al.fallback_scan_6h(now=now)
    assert stats["hits"] == 1 and stats["created"] == 1, stats
    rows = _ledger_rows()
    assert len(rows) == 1
    assert rows[0]["first_upstream"] == "mgmt"
    assert rows[0]["dedup_key"] == policy.joint_dedup_key(mr._iso(past), "mgmt")
    stats2, new_events = al.evaluate_joint_incident(now=past + timedelta(minutes=15))
    assert stats2["hit"] is True and stats2["replay"] == 1, stats2
    assert stats2["ledger_new"] == 0 and stats2["alert_new"] == 0 and not new_events
    assert len(_ledger_rows()) == 1 and len(_events()) == 1


def test_fallback_6h_skips_when_rule_disabled():
    _setup()
    _set_rule(enabled=0)
    try:
        now = _now_utc()
        past = _ten_min(now) - timedelta(hours=3)
        _fabricate_bucket(past, http_5xx=1500, lock_samples=[365.0, 200.0, 150.0])
        stats = al.fallback_scan_6h(now=now)
        assert stats["created"] == 0, stats
        assert _ledger_rows() == [] and _events() == []
    finally:
        _set_rule(enabled=1)


def test_watchdog_sample_sink_structure_and_isolation():
    from src.kernel.config import path_var, request_id_var
    _setup()
    path_var.set("")
    request_id_var.set("-")
    dlm._STATE.clear()
    collected = []
    dlm.register_sample_sink(lambda s: collected.append(s))
    try:
        with dlm.background_owner("claim", 0):
            lock = dlm.TrackedRLock()
            lock.acquire()
            try:
                import time as _t
                _t.sleep(0.06)
            finally:
                lock.release()
        dlm._STATE.clear()
        tid = dlm.threading.get_ident()
        with dlm._STATE_GUARD:
            dlm._STATE[tid] = {
                "owner": "bg:claim#0", "rid": "r-1", "tid": tid,
                "since": dlm.time.perf_counter() - 10.0, "depth": 2}
        dlm._WATCHDOG_REPORTED.clear()
        hits = dlm.watchdog_scan()
        assert hits, "watchdog 应命中注入的持有状态"
        assert collected, "采样 sink 应收到结构化样本"
        s = collected[-1]
        assert s["owner"] == "bg:claim#0" and s["rid"] == "r-1"
        assert s["depth"] == 2 and s["held_s"] >= 10.0
        assert s["service"] and "ts" in s
        def _boom(_s):
            raise RuntimeError("sink down")
        dlm.register_sample_sink(_boom)
        dlm._WATCHDOG_REPORTED.clear()
        dlm.watchdog_scan()
    finally:
        dlm.clear_sample_sinks()
        dlm._STATE.clear()
        with dlm._WATCHDOG_REPORTED_LOCK:
            dlm._WATCHDOG_REPORTED.clear()


def test_joint_policy_pure_functions():
    assert policy.joint_incident_hit(1001, 3) is True
    assert policy.joint_incident_hit(1000, 3) is False
    assert policy.joint_incident_hit(2000, 2) is False
    assert policy.joint_dedup_key("B", "up:8081") == "B|up:8081"



ISSUE_LINK = "https://gitcode.com/grape-dev/grape/issue/6809"


def test_covering_issue_backfilled_for_family_windows():
    _setup()
    now = _now_utc()
    base = _ten_min(now) - timedelta(seconds=600)
    _fabricate_bucket(base, http_5xx=4755, lock_samples=[365.0, 200.0, 150.0])
    stats, _ = al.evaluate_joint_incident(now=base + timedelta(minutes=15))
    assert stats["ledger_new"] == 1
    dedup = _ledger_rows()[0]["dedup_key"]
    assert al.register_incident_issue(dedup, ISSUE_LINK) == 1
    nxt = base + timedelta(seconds=600)
    _fabricate_bucket(nxt, http_5xx=1200, lock_samples=[365.0, 130.0, 122.0])
    stats2, new_events = al.evaluate_joint_incident(now=nxt + timedelta(minutes=15))
    assert stats2["ledger_new"] == 1 and stats2["alert_new"] == 1
    linked = {r["dedup_key"]: r["linked_issue"] for r in _ledger_rows()}
    assert set(linked.values()) == {ISSUE_LINK}
    detail = new_events[0]["detail"]
    assert "已覆盖 issue" in detail and ISSUE_LINK in detail


def test_replay_backfills_linked_issue_when_registered():
    _setup()
    now = _now_utc()
    bucket = _ten_min(now) - timedelta(seconds=600)
    _fabricate_bucket(bucket, http_5xx=7100, lock_samples=[365.0, 200.0, 150.0])
    evaluate_at = bucket + timedelta(minutes=15)
    stats1, _ = al.evaluate_joint_incident(now=evaluate_at)
    assert stats1["ledger_new"] == 1
    dedup = _ledger_rows()[0]["dedup_key"]
    assert al.register_incident_issue(dedup, ISSUE_LINK) == 1
    stats2, _ = al.evaluate_joint_incident(now=evaluate_at)
    assert stats2["replay"] == 1 and stats2["ledger_new"] == 0
    row = _ledger_rows()[0]
    assert row["replay_count"] == 1 and row["linked_issue"] == ISSUE_LINK


def test_fallback_backfills_family_issue_link():
    _setup()
    now = _now_utc()
    past = _ten_min(now) - timedelta(hours=3)
    _fabricate_bucket(past, http_5xx=1500, lock_samples=[365.0, 200.0])
    stats = al.fallback_scan_6h(now=now)
    assert stats["created"] == 1
    dedup = _ledger_rows()[0]["dedup_key"]
    assert al.register_incident_issue(dedup, ISSUE_LINK) == 1
    earlier = past - timedelta(seconds=600)
    _fabricate_bucket(earlier, http_5xx=1600, lock_samples=[365.0, 200.0])
    stats2 = al.fallback_scan_6h(now=now)
    assert stats2["created"] == 1 and stats2["skipped"] == 1
    linked = {r["dedup_key"]: r["linked_issue"] for r in _ledger_rows()}
    assert set(linked.values()) == {ISSUE_LINK}


def test_register_incident_issue_unknown_dedup():
    _setup()
    assert al.register_incident_issue("no-such-bucket|no-such-upstream", ISSUE_LINK) == 0
    assert al.register_incident_issue("", ISSUE_LINK) == 0


def test_register_incident_issue_route_writes_audit(monkeypatch):
    _setup()
    now = _now_utc()
    bucket = _ten_min(now) - timedelta(seconds=600)
    _fabricate_bucket(bucket, http_5xx=4755, lock_samples=[365.0, 200.0, 150.0])
    al.evaluate_joint_incident(now=bucket + timedelta(minutes=15))
    dedup = _ledger_rows()[0]["dedup_key"]

    from src.domains.insight.routes import observability as obs_routes
    from src.domains.mgmt import public as mgmt_public

    captured = []
    def _capture(event_type, **kwargs):
        captured.append((event_type, kwargs))

    monkeypatch.setattr(mgmt_public, "log_audit", _capture)
    resp = obs_routes.obs_incident_issue_register(
        obs_routes.IncidentIssueBody(dedup_key=dedup, issue_url=ISSUE_LINK),
        user={"id": "user-6809", "username": "oncall"},
    )
    assert resp["ok"] is True and resp["updated"] == 1
    assert len(captured) == 1
    event_type, kwargs = captured[0]
    assert event_type == "obs_incident_issue_register"
    assert kwargs["user_id"] == "user-6809"
    assert kwargs["operator_id"] == "user-6809"
    assert kwargs["detail"] == {
        "dedup_key": dedup,
        "issue_url": ISSUE_LINK,
        "updated_rows": 1,
    }



def test_mgmt_reporter_wires_lock_sink_and_flushes_hold_samples():
    import asyncio
    import types

    from src.api import server_tasks as st

    _clean()
    dlm.clear_sample_sinks()
    mr.reset_incident_accumulators()
    dlm._STATE.clear()
    app = types.SimpleNamespace(state=types.SimpleNamespace())

    async def _run():
        h = await st.start_mgmt_tasks(app)
        try:
            assert h.get("http_5xx_report_task") is not None, \
                "mgmt 任务组应挂上 5xx/锁采样上报循环"
        finally:
            await st.stop_mgmt_tasks(app, h)

    asyncio.run(_run())
    assert mr.record_lock_hold_sample in dlm._SAMPLE_SINKS, \
        "上报循环启动时应把看门狗采样接到窗口累加器"

    tid = dlm.threading.get_ident()
    try:
        with dlm._STATE_GUARD:
            dlm._STATE[tid] = {"owner": "bg:claim#0", "rid": "r-rep", "tid": tid,
                               "since": dlm.time.perf_counter() - 400.0, "depth": 1}
        dlm._WATCHDOG_REPORTED.clear()
        assert dlm.watchdog_scan(), "看门狗应命中注入的长持有状态"
        buckets = [v for k, v in mr._LOCK_BUCKETS.items() if k[1] == "bg:claim#0"]
        assert buckets and any(v >= 400.0 for v in buckets[0]), \
            "看门狗样本应经 sink 进入窗口累加器"
        later = _now_utc() + timedelta(minutes=15)
        mr.sample_and_flush_http_5xx(now=later)
        rows = mr.lock_hold_windows(later - timedelta(minutes=30), later)
        assert any(r["owner"] == "bg:claim#0" and r["holds_over_threshold"] >= 1
                   for r in rows), "锁长持有应作为 lock_hold 窗口桶落库"
    finally:
        dlm._STATE.clear()
        with dlm._WATCHDOG_REPORTED_LOCK:
            dlm._WATCHDOG_REPORTED.clear()
        dlm.clear_sample_sinks()
