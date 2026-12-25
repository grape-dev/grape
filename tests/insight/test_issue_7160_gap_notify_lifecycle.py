"""Issue #7160：gap 事件接入通知/升级链与设备生命周期收敛。"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al          # noqa: E402
from src.domains.insight.observability import gap as gmod           # noqa: E402
from src.domains.runtime import public as rt_public                  # noqa: E402

NAME_PENDING = "__test_7160_pending"
NAME_RETIRED = "__test_7160_retired"
NAME_REVOKED = "__test_7160_revoked"
NAME_LONG = "__test_7160_long"


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql in ("DELETE FROM obs_alert_events",):
            try:
                c.execute(sql)
            except Exception:
                pass
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE '__test_7160_%'")
        db.commit()


def _set_rule(name, **fields):
    from src.kernel.session_manager import db, db_lock
    sets = ", ".join(f"{k}=?" for k in fields)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE obs_alert_rules SET {sets} WHERE name=?", (*fields.values(), name))
        db.commit()
    al._short_cache_clear("rules")


def _rule(name):
    al._short_cache_clear("rules")
    return {r["name"]: r for r in al.list_rules()}[name]


def _mk_runtime(name, last_seen, status="active"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope,"
                  " owner_name, status, last_seen_at, repo_key, org_id)"
                  " VALUES (?,?,?,?,?,?,?,?,?)",
                  ("hash-" + name, name, name, "global", "", status,
                   _iso(last_seen) if last_seen else None, "", 0))
        db.commit()
        return int(c.lastrowid)


def _events(rule_name=None, dim_key=None):
    from src.kernel.session_manager import db, db_lock
    sql = ("SELECT e.* FROM obs_alert_events e JOIN obs_alert_rules r ON r.id=e.rule_id WHERE 1=1")
    params = []
    if rule_name:
        sql += " AND r.name=?"
        params.append(rule_name)
    if dim_key:
        sql += " AND e.dim_key=?"
        params.append(dim_key)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _device_state(rid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT device_state FROM runtime_credentials WHERE id=?", (rid,))
        row = c.fetchone()
        return row[0] if row else None


def _fake_deliver(monkeypatch, ok=True):
    sent = []

    async def _fake_send(rule, ev, text, stats):
        if ok:
            stats["sent"] += 1
            sent.append(ev)
            return True
        stats["failed"] += 1
        return False

    monkeypatch.setattr(al, "_send_event_text", _fake_send)
    return sent


def _notify(events):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(al.notify_fired_events(events))
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    al.seed_rules()
    for n in ("runtime_silent", "repo_silent"):
        _set_rule(n, enabled=0, notify_channels="", escalate_json="", repeat_sec=0,
                  aggregate_mode="none", aggregate_window_sec=0, notify_window_json="")
    al._pending.clear()
    yield
    _set_rule("runtime_silent", enabled=0, notify_channels="feishu",
              escalate_json='{"after_sec": 86400, "severity": "critical", "channels": "feishu"}')
    _clean()


def test_seed_backfills_notify_and_escalation_without_overwriting_manual_config():
    _set_rule("runtime_silent", notify_channels="", escalate_json="")
    al.seed_rules()
    r = _rule("runtime_silent")
    assert "feishu" in (r["notify_channels"] or ""), r
    cfg = al._policy.parse_escalation(r["escalate_json"])
    assert cfg and cfg["after_sec"] == 86400 and cfg["severity"] == "critical", cfg

    _set_rule("runtime_silent", notify_channels="webhook", escalate_json="")
    al.seed_rules()
    r2 = _rule("runtime_silent")
    assert r2["notify_channels"] == "webhook"
    assert al._policy.parse_escalation(r2["escalate_json"]) is not None


def test_gap_fires_into_new_events_and_escalates_once(monkeypatch):
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(minutes=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    r1 = al.evaluate_rules()
    dim = f"runtime:{rid}"
    fired = [e for e in r1["new_events"] if e.get("dim_key") == dim
             and e.get("rule_name") == "runtime_silent"]
    assert fired, r1["new_events"]
    assert fired[0]["metric"] == "gap_runtime" and fired[0]["severity"] == "warning"

    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]
    assert esc[0]["severity"] == "critical"
    assert not (_events(rule_name="runtime_silent", dim_key=dim)[0]["escalated_at"] or "").strip()

    _fake_deliver(monkeypatch)
    s = _notify(esc)
    assert s["sent"] == 1, s
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["escalated_at"]

    r3 = al.evaluate_rules()
    assert not [e for e in r3["new_events"]
                if e.get("dim_key") == dim and e.get("escalated")]


def test_silent_over_24h_goes_offline_pending_resolves_and_does_not_reopen():
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900)
    stats = gmod.probe_all()
    assert stats["gap_fired"] == 1, stats
    assert _events(rule_name="runtime_silent", dim_key=f"runtime:{rid}")[0]["status"] == "firing"

    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    assert _device_state(rid) == "offline_pending"
    target = [x for x in gmod.silent_targets()["runtimes"] if x["id"] == rid][0]
    assert target["device_state"] == "offline_pending"

    stats2 = gmod.probe_all()
    assert stats2["gap_resolved"] >= 1, stats2
    assert _events(rule_name="runtime_silent", dim_key=f"runtime:{rid}")[0]["status"] == "resolved"

    stats3 = gmod.probe_all()
    assert stats3["gap_fired"] == 0, stats3
    assert _events(rule_name="runtime_silent", dim_key=f"runtime:{rid}")[0]["status"] == "resolved"

    rt_public.touch_device_credential_any(NAME_PENDING, _iso(_now()), "", 0, 0, 0, 0, 0, 0, "")
    assert _device_state(rid) == "active"


def test_silent_over_7d_retires_and_revoked_is_untouched():
    rid = _mk_runtime(NAME_RETIRED, _now() - timedelta(days=8))
    revoked = _mk_runtime(NAME_REVOKED, _now() - timedelta(days=8), status="revoked")
    out = rt_public.mark_silent_devices()
    assert out.get("retired", 0) >= 1, out
    assert _device_state(rid) == "retired"
    assert _device_state(revoked) != "retired", "revoked 设备不应被迁移"

    _set_rule("runtime_silent", enabled=1, threshold=900)
    stats = gmod.probe_all()
    assert stats["gap_fired"] == 0, stats
    assert not _events(rule_name="runtime_silent", dim_key=f"runtime:{rid}")

    rt_public.touch_device_credential_any(NAME_RETIRED, _iso(_now()), "", 0, 0, 0, 0, 0, 0, "")
    assert _device_state(rid) == "active"


def test_default_escalation_reachable_before_offline_pending_resolves(monkeypatch):
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(minutes=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 86400, "severity": "critical", "channels": "feishu"}')
    r1 = al.evaluate_rules()
    dim = f"runtime:{rid}"
    fired = [e for e in r1["new_events"]
             if e.get("dim_key") == dim and e.get("rule_name") == "runtime_silent"]
    assert fired and fired[0]["severity"] == "warning", r1["new_events"]

    from src.kernel.session_manager import db, db_lock
    now = _now()
    last_seen = now - timedelta(seconds=86520)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET last_seen_at=? WHERE id=?",
                  (_iso(last_seen), rid))
        c.execute("UPDATE obs_alert_events SET first_fired_at=? WHERE dim_key=?",
                  (_iso(last_seen + timedelta(seconds=900)), dim))
        db.commit()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    assert _device_state(rid) == "offline_pending"
    al.evaluate_rules()
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing", row
    assert not (row["escalated_at"] or "").strip()

    last_seen2 = now - timedelta(seconds=87360)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET last_seen_at=? WHERE id=?",
                  (_iso(last_seen2), rid))
        c.execute("UPDATE obs_alert_events SET first_fired_at=? WHERE dim_key=?",
                  (_iso(last_seen2 + timedelta(seconds=900)), dim))
        db.commit()
    r3 = al.evaluate_rules()
    esc = [e for e in r3["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc and esc[0]["severity"] == "critical", r3["new_events"]
    assert not (_events(rule_name="runtime_silent", dim_key=dim)[0]["escalated_at"] or "").strip()
    _fake_deliver(monkeypatch)
    assert _notify(esc)["sent"] == 1
    row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row2["status"] == "firing" and (row2["escalated_at"] or "").strip(), row2

    al.evaluate_rules()
    row3 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row3["status"] == "resolved", row3


def test_retired_open_event_holds_until_escalated_then_resolves(monkeypatch):
    rid = _mk_runtime(NAME_RETIRED, _now() - timedelta(days=8))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    out = rt_public.mark_silent_devices()
    assert _device_state(rid) == "retired", out
    rule = _rule("runtime_silent")
    dim = f"runtime:{rid}"
    now = _now()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
            " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
            " last_seen_at) VALUES (?,?,?,?,'firing','gap',?,?,?,?,?,?,?)",
            (rule["id"], rule["name"], rule["level"], rule["severity"], "gap_runtime",
             8 * 86400, 900, dim, "", _iso(now), _iso(now)))
        db.commit()

    stats = gmod.probe_all()
    assert stats["gap_resolved"] == 0, stats
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and not (row["escalated_at"] or "").strip(), row

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE obs_alert_events SET first_fired_at=? WHERE id=?",
                  (_iso(now - timedelta(seconds=120)), row["id"]))
        db.commit()
    res = al.evaluate_rules()
    esc = [e for e in res["new_events"] if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, res["new_events"]
    assert not (_events(rule_name="runtime_silent", dim_key=dim)[0]["escalated_at"] or "").strip()
    _fake_deliver(monkeypatch)
    assert _notify(esc)["sent"] == 1
    row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row2["status"] == "firing" and (row2["escalated_at"] or "").strip(), row2

    stats2 = gmod.probe_all()
    assert stats2["gap_resolved"] >= 1, stats2
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_escalation_after_sec_beyond_stale_window_holds_then_escalates(monkeypatch):
    rid = _mk_runtime(NAME_LONG, _now() - timedelta(days=6))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 691200, "severity": "critical", "channels": "feishu"}')
    stats = gmod.probe_all()
    dim = f"runtime:{rid}"
    assert stats["gap_fired"] == 1, stats
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing", row

    from src.kernel.session_manager import db, db_lock
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET last_seen_at=? WHERE id=?",
                  (_iso(now - timedelta(days=9)), rid))
        db.commit()
    out = rt_public.mark_silent_devices()
    assert _device_state(rid) == "retired", out
    stats2 = gmod.probe_all()
    assert stats2["gap_resolved"] == 0, stats2
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "firing"

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE obs_alert_events SET first_fired_at=? WHERE id=?",
                  (_iso(now - timedelta(seconds=734400)), row["id"]))
        db.commit()
    res = al.evaluate_rules()
    esc = [e for e in res["new_events"] if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, res["new_events"]
    assert not (_events(rule_name="runtime_silent", dim_key=dim)[0]["escalated_at"] or "").strip()
    _fake_deliver(monkeypatch)
    assert _notify(esc)["sent"] == 1
    row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row2["status"] == "firing" and (row2["escalated_at"] or "").strip(), row2

    stats3 = gmod.probe_all()
    assert stats3["gap_resolved"] >= 1, stats3
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_escalated_gap_event_bypasses_already_notified_and_delivers(monkeypatch):
    import asyncio

    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(minutes=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              repeat_sec=0,
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    r1 = al.evaluate_rules()
    fired = [e for e in r1["new_events"]
             if e.get("dim_key") == dim and e.get("rule_name") == "runtime_silent"]
    assert fired, r1["new_events"]

    sent = []

    async def _fake_send(rule, ev, text, stats):
        stats["sent"] += 1
        sent.append({"channels": rule.get("notify_channels"), "severity": ev.get("severity"),
                     "escalated": bool(ev.get("escalated")), "text": text})
        return True

    monkeypatch.setattr(al, "_send_event_text", _fake_send)
    loop = asyncio.new_event_loop()
    try:
        s1 = loop.run_until_complete(al.notify_fired_events(fired))
        assert s1["sent"] == 1, s1
        row = _events(rule_name="runtime_silent", dim_key=dim)[0]
        assert (row["last_notified_at"] or "").strip(), row
        assert int(row["notify_count"]) == 1, row

        r2 = al.evaluate_rules()
        esc = [e for e in r2["new_events"]
               if e.get("dim_key") == dim and e.get("escalated")]
        assert esc and esc[0]["severity"] == "critical", r2["new_events"]
        assert (esc[0].get("last_notified_at") or "").strip()

        s2 = loop.run_until_complete(al.notify_fired_events(esc))
        assert s2["sent"] == 1 and s2["skipped"] == 0, s2
        row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
        assert (row2["escalated_at"] or "").strip(), row2
    finally:
        loop.close()

    assert len(sent) == 2, sent
    assert sent[1]["channels"] == "feishu" and sent[1]["severity"] == "critical", sent
    assert sent[1]["escalated"] is True, sent
    assert "升级" in sent[1]["text"], sent[1]["text"]


def test_escalation_delivery_failure_retries_and_holds_until_escalated(monkeypatch):
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    al.evaluate_rules()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    assert _device_state(rid) == "offline_pending"
    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]

    _fake_deliver(monkeypatch, ok=False)
    s_fail = _notify(esc)
    assert s_fail["failed"] >= 1 and s_fail["sent"] == 0, s_fail
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and not (row["escalated_at"] or "").strip(), row
    assert gmod.probe_all()["gap_resolved"] == 0

    r3 = al.evaluate_rules()
    esc3 = [e for e in r3["new_events"]
            if e.get("dim_key") == dim and e.get("escalated")]
    assert esc3, r3["new_events"]
    _fake_deliver(monkeypatch, ok=True)
    s_ok = _notify(esc3)
    assert s_ok["sent"] == 1, s_ok
    row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert (row2["escalated_at"] or "").strip(), row2

    assert gmod.probe_all()["gap_resolved"] >= 1
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_invalid_first_fired_at_does_not_block_lifecycle_resolve():
    rid = _mk_runtime(NAME_RETIRED, _now() - timedelta(days=8))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    out = rt_public.mark_silent_devices()
    assert _device_state(rid) == "retired", out
    rule = _rule("runtime_silent")
    dim = f"runtime:{rid}"
    now = _now()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
            " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
            " last_seen_at) VALUES (?,?,?,?,'firing','gap',?,?,?,?,?,?,?)",
            (rule["id"], rule["name"], rule["level"], rule["severity"], "gap_runtime",
             8 * 86400, 900, dim, "", "not-a-timestamp", _iso(now)))
        db.commit()

    stats = gmod.probe_all()
    assert stats["gap_resolved"] >= 1, stats
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_revoked_credential_device_state_is_not_restored_by_heartbeat():
    rid = _mk_runtime(NAME_REVOKED, _now() - timedelta(minutes=5), status="revoked")
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET device_state='offline_pending' WHERE id=?",
                  (rid,))
        db.commit()
    rt_public.touch_device_credential_any(NAME_REVOKED, _iso(_now()), "", 0, 0, 0, 0, 0, 0, "")
    assert _device_state(rid) == "offline_pending"


def test_insight_alert_loop_wires_device_lifecycle_migration():
    import inspect
    from src.api import server_tasks
    src = inspect.getsource(server_tasks.start_insight_tasks)
    assert "mark_silent_devices" in src
    assert "_obs_alert_loop" in src


def test_escalation_undeliverable_marks_escalated_and_resolves(monkeypatch):
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    al.evaluate_rules()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]

    async def _no_recipient(rule, ev, text, stats):
        stats["no_recipient"] += 1
        return False

    monkeypatch.setattr(al, "_send_event_text", _no_recipient)
    s = _notify(esc)
    assert s["sent"] == 0 and s["no_recipient"] >= 1, s
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and (row["escalated_at"] or "").strip(), row
    assert gmod.probe_all()["gap_resolved"] >= 1
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_escalation_no_channel_marks_escalated_and_resolves():
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": ""}')
    dim = f"runtime:{rid}"
    al.evaluate_rules()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]

    s = _notify(esc)
    assert s["skipped"] >= 1 and s["sent"] == 0, s
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and (row["escalated_at"] or "").strip(), row
    assert gmod.probe_all()["gap_resolved"] >= 1
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_recipient_lookup_failure_keeps_escalation_pending_and_retries(monkeypatch):
    import types

    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    al.evaluate_rules()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]

    def _boom():
        raise RuntimeError("mgmt lookup down")

    monkeypatch.setattr(al._mgmt_alerts, "mapped_feishu_user_ids", _boom)
    s1 = _notify(esc)
    assert s1["failed"] >= 1 and s1["sent"] == 0, s1
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and not (row["escalated_at"] or "").strip(), row
    assert gmod.probe_all()["gap_resolved"] == 0

    monkeypatch.setattr(al._mgmt_alerts, "mapped_feishu_user_ids", lambda: [123])
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "_get_feishu_open_id_by_user_id", lambda uid: "ou_test")
    monkeypatch.setattr(ic, "_resolve_user_chat_bot",
                        lambda bm, uid: types.SimpleNamespace(app_id="app"))

    class _FakeApi:
        async def send_text_to_user(self, ctx, open_id, text):
            return "om_1"

    monkeypatch.setattr(rt_public, "feishu_api", lambda app_id: _FakeApi())
    r3 = al.evaluate_rules()
    esc3 = [e for e in r3["new_events"]
            if e.get("dim_key") == dim and e.get("escalated")]
    assert esc3, r3["new_events"]
    s2 = _notify(esc3)
    assert s2["sent"] == 1 and s2["failed"] == 0, s2
    row2 = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert (row2["escalated_at"] or "").strip(), row2
    assert gmod.probe_all()["gap_resolved"] >= 1
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_silenced_retired_event_does_not_hold_firing():
    rid = _mk_runtime(NAME_RETIRED, _now() - timedelta(days=8))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    out = rt_public.mark_silent_devices()
    assert _device_state(rid) == "retired", out
    rule = _rule("runtime_silent")
    dim = f"runtime:{rid}"
    now = _now()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
            " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
            " last_seen_at, silenced_until) VALUES (?,?,?,?,'firing','gap',?,?,?,?,?,?,?,?)",
            (rule["id"], rule["name"], rule["level"], rule["severity"], "gap_runtime",
             8 * 86400, 900, dim, "", _iso(now), _iso(now),
             _iso(now + timedelta(hours=1))))
        db.commit()

    stats = gmod.probe_all()
    assert stats["gap_resolved"] >= 1, stats
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_expired_silence_retired_event_holds_and_escalates(monkeypatch):
    rid = _mk_runtime(NAME_RETIRED, _now() - timedelta(days=8))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    out = rt_public.mark_silent_devices()
    assert _device_state(rid) == "retired", out
    rule = _rule("runtime_silent")
    dim = f"runtime:{rid}"
    now = _now()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
            " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
            " last_seen_at, silenced_until) VALUES (?,?,?,?,'firing','gap',?,?,?,?,?,?,?,?)",
            (rule["id"], rule["name"], rule["level"], rule["severity"], "gap_runtime",
             8 * 86400, 900, dim, "", _iso(now - timedelta(seconds=120)), _iso(now),
             _iso(now - timedelta(minutes=5))))
        db.commit()

    stats = gmod.probe_all()
    assert stats["gap_resolved"] == 0, stats
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "firing"
    res = al.evaluate_rules()
    esc = [e for e in res["new_events"] if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, res["new_events"]
    _fake_deliver(monkeypatch)
    assert _notify(esc)["sent"] == 1
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert row["status"] == "firing" and (row["escalated_at"] or "").strip(), row
    assert gmod.probe_all()["gap_resolved"] >= 1
    assert _events(rule_name="runtime_silent", dim_key=dim)[0]["status"] == "resolved"


def test_silenced_open_event_not_nominated_for_escalation():
    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(minutes=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="feishu",
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    r1 = al.evaluate_rules()
    fired = [e for e in r1["new_events"]
             if e.get("dim_key") == dim and e.get("rule_name") == "runtime_silent"]
    assert fired, r1["new_events"]

    now = _now()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE obs_alert_events SET first_fired_at=?, silenced_until=? WHERE dim_key=?",
                  (_iso(now - timedelta(seconds=120)), _iso(now + timedelta(hours=1)), dim))
        db.commit()

    r2 = al.evaluate_rules()
    assert not [e for e in r2["new_events"]
                if e.get("dim_key") == dim and e.get("escalated")], r2["new_events"]
    row = _events(rule_name="runtime_silent", dim_key=dim)[0]
    assert not (row["escalated_at"] or "").strip()


def test_aggregate_escalation_keeps_channel_severity_and_marks_escalated(monkeypatch):
    import asyncio

    rid = _mk_runtime(NAME_PENDING, _now() - timedelta(hours=30))
    _set_rule("runtime_silent", enabled=1, threshold=900, notify_channels="",
              aggregate_mode="rule", aggregate_window_sec=300,
              escalate_json='{"after_sec": 60, "severity": "critical", "channels": "feishu"}')
    dim = f"runtime:{rid}"
    al.evaluate_rules()
    out = rt_public.mark_silent_devices()
    assert out.get("offline_pending", 0) >= 1, out
    r2 = al.evaluate_rules()
    esc = [e for e in r2["new_events"]
           if e.get("dim_key") == dim and e.get("escalated")]
    assert esc, r2["new_events"]

    sent = []

    async def _fake_send(rule, ev, text, stats):
        stats["sent"] += 1
        sent.append({"channels": rule.get("notify_channels"), "text": text})
        return True

    monkeypatch.setattr(al, "_send_event_text", _fake_send)
    marks = []
    orig_mark_escalated = al._mark_escalated
    orig_mark_undeliverable = al._mark_escalation_undeliverable

    def _record_escalated(ids, now_iso):
        marks.append("escalated")
        return orig_mark_escalated(ids, now_iso)

    def _record_undeliverable(ids, rule_name, dim_key, now_iso):
        marks.append("undeliverable")
        return orig_mark_undeliverable(ids, rule_name, dim_key, now_iso)

    monkeypatch.setattr(al, "_mark_escalated", _record_escalated)
    monkeypatch.setattr(al, "_mark_escalation_undeliverable", _record_undeliverable)
    al._policy.AGGREGATOR.clear()
    try:
        s = _notify(esc)
        assert s["aggregated"] == 1 and s["sent"] == 0, s
        g = list(al._policy.AGGREGATOR._groups.values())[0]
        assert g["severity"] == "critical" and g["escalate_channels"] == "feishu", g
        g["window_end"] = _now() - timedelta(seconds=1)
        loop = asyncio.new_event_loop()
        try:
            f = loop.run_until_complete(al.flush_aggregates())
        finally:
            loop.close()
        assert f["summaries"] == 1 and f["sent"] == 1, f
        assert sent and sent[0]["channels"] == "feishu", sent
        assert "升级" in sent[0]["text"] and "critical" in sent[0]["text"], sent
        row = _events(rule_name="runtime_silent", dim_key=dim)[0]
        assert (row["escalated_at"] or "").strip(), row
        assert marks == ["escalated"], marks
    finally:
        al._policy.AGGREGATOR.clear()