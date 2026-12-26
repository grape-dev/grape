import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alert_policy as p

CST = timezone(timedelta(hours=8))
UTC = timezone.utc


def _cst(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=CST)



def test_severity_normalization_and_ranking():
    assert p.normalize_severity("CRITICAL") == "critical"
    assert p.normalize_severity("severe") == "severe"
    assert p.normalize_severity("") == "warning"
    assert p.normalize_severity("nonsense") == "warning"
    assert p.severity_rank("critical") < p.severity_rank("warning") < p.severity_rank("info")
    assert p.more_severe("warning", "critical") == "critical"
    assert p.more_severe("info", "warning") == "warning"
    assert len(p.SEVERITIES) == 5



def test_parse_notify_window():
    assert p.parse_notify_window("") is None
    assert p.parse_notify_window(None) is None
    assert p.parse_notify_window("{not json") is None
    w = p.parse_notify_window('{"days":[1,2,3,4,5],"start":"09:00","end":"19:00"}')
    assert w is not None
    assert w == {"days": [1, 2, 3, 4, 5], "start": 540, "end": 1140}
    w2 = p.parse_notify_window({"start": "22:00", "end": "06:00"})
    assert w2 is not None
    assert w2["days"] == [1, 2, 3, 4, 5, 6, 7]
    assert w2["start"] == 1320 and w2["end"] == 360


def test_in_notify_window_weekday_and_hours():
    w = p.parse_notify_window('{"days":[1,2,3,4,5],"start":"09:00","end":"19:00"}')
    assert p.in_notify_window(w, _cst(2026, 10, 19, 10, 0)) is True
    assert p.in_notify_window(w, _cst(2026, 10, 19, 8, 59)) is False
    assert p.in_notify_window(w, _cst(2026, 10, 19, 19, 1)) is False
    assert p.in_notify_window(w, _cst(2026, 10, 18, 10, 0)) is False
    assert p.in_notify_window(None, _cst(2026, 10, 18, 3, 0)) is True
    assert p.in_notify_window(w, datetime(2026, 10, 19, 1, 0)) is True


def test_in_notify_window_cross_midnight():
    w = p.parse_notify_window('{"start":"22:00","end":"06:00"}')
    assert p.in_notify_window(w, _cst(2026, 10, 19, 23, 30)) is True
    assert p.in_notify_window(w, _cst(2026, 10, 20, 5, 0)) is True
    assert p.in_notify_window(w, _cst(2026, 10, 20, 12, 0)) is False



def test_parse_escalation():
    assert p.parse_escalation("") is None
    assert p.parse_escalation('{"after_sec":0}') is None
    assert p.parse_escalation("garbage") is None
    cfg = p.parse_escalation('{"after_sec":1800,"severity":"critical","channels":"feishu"}')
    assert cfg == {"after_sec": 1800, "severity": "critical", "channels": "feishu"}


def test_escalation_due_only_after_threshold_and_once():
    rule = {"escalate_json": json.dumps({"after_sec": 1800, "severity": "critical"})}
    now = datetime.now(UTC)
    young = {"first_fired_at": (now - timedelta(seconds=600)).isoformat(), "escalated_at": ""}
    old = {"first_fired_at": (now - timedelta(seconds=2000)).isoformat(), "escalated_at": ""}
    done = {"first_fired_at": (now - timedelta(seconds=2000)).isoformat(),
            "escalated_at": now.isoformat()}
    assert p.escalation_due(rule, young, now) is None
    assert p.escalation_due(rule, old, now) is not None
    assert p.escalation_due(rule, done, now) is None
    assert p.escalation_due({}, old, now) is None



def test_sanitize_policy_accepts_valid_and_normalizes_window():
    clean, errors = p.sanitize_policy({
        "severity": "severe", "repeat_sec": 600, "aggregate_mode": "rule",
        "aggregate_window_sec": 0, "notify_window_json": '{"days":[1],"start":"09:00","end":"10:00"}',
        "escalate_json": '{"after_sec":900}', "notify_channels": "feishu", "enabled": True,
    })
    assert errors == []
    assert clean["severity"] == "severe" and clean["repeat_sec"] == 600
    assert clean["enabled"] == 1
    assert clean["aggregate_window_sec"] == 300
    assert json.loads(clean["notify_window_json"])["days"] == [1]
    assert json.loads(clean["escalate_json"])["after_sec"] == 900


def test_sanitize_policy_rejects_invalid():
    clean, errors = p.sanitize_policy({"severity": "super-critical", "repeat_sec": -5,
                                       "aggregate_mode": "hourly",
                                       "notify_window_json": "{bad",
                                       "escalate_json": '{"after_sec":0}'})
    assert errors and len(errors) == 5
    assert clean == {}


def test_sanitize_policy_clears_window_and_escalation():
    clean, errors = p.sanitize_policy({"notify_window_json": "", "escalate_json": ""})
    assert errors == [] and clean["notify_window_json"] == "" and clean["escalate_json"] == ""



def _rule(**kw):
    base = {"notify_channels": "feishu", "severity": "warning", "aggregate_mode": "none",
            "repeat_sec": 0, "notify_window_json": ""}
    base.update(kw)
    return base


def test_decide_notify_basic_paths():
    now = datetime.now(UTC)
    assert p.decide_notify(_rule(notify_channels=""), {}, now) == ("skip", "no_channel")
    fut = (now + timedelta(minutes=30)).isoformat()
    assert p.decide_notify(_rule(), {"silenced_until": fut}, now)[1] == "silenced"
    assert p.decide_notify(_rule(), {"silenced_until": ""}, now) == ("send", "ok")


def test_decide_notify_silence_expires():
    now = datetime.now(UTC)
    past = (now - timedelta(minutes=5)).isoformat()
    fut = (now + timedelta(minutes=5)).isoformat()
    assert p.decide_notify(_rule(), {"silenced_until": past}, now) == ("send", "ok")
    assert p.decide_notify(_rule(), {"silenced_until": fut}, now) == ("skip", "silenced")
    assert p.silenced_active({"silenced_until": fut}, now) is True
    assert p.silenced_active({"silenced_until": past}, now) is False
    assert p.silenced_active({"silenced_until": "garbage"}, now) is True


def test_decide_notify_repeat_semantics():
    now = datetime.now(UTC)
    ev = {"silenced_until": "", "last_notified_at": (now - timedelta(hours=1)).isoformat()}
    assert p.decide_notify(_rule(repeat_sec=0), ev, now) == ("skip", "already_notified")
    ev2 = {"silenced_until": "", "last_notified_at": (now - timedelta(seconds=60)).isoformat()}
    assert p.decide_notify(_rule(repeat_sec=3600), ev2, now) == ("skip", "repeat_suppressed")
    assert p.decide_notify(_rule(repeat_sec=30), ev2, now) == ("send", "ok")


def test_repeat_due_semantics():
    now = datetime.now(UTC)
    assert p.repeat_due(_rule(repeat_sec=0), {}, now) is False
    r = _rule(repeat_sec=600)
    assert p.repeat_due(r, {"last_notified_at": ""}, now) is True
    assert p.repeat_due(r, {"last_notified_at": (now - timedelta(seconds=100)).isoformat()},
                        now) is False
    assert p.repeat_due(r, {"last_notified_at": (now - timedelta(seconds=700)).isoformat()},
                        now) is True
    assert p.repeat_due(r, {"last_notified_at": "garbage"}, now) is False


def test_decide_notify_window_and_aggregate():
    now = _cst(2026, 10, 19, 3, 0)
    win = '{"days":[1,2,3,4,5],"start":"09:00","end":"19:00"}'
    assert p.decide_notify(_rule(notify_window_json=win),
                           {"silenced_until": ""}, now) == ("defer", "out_of_notify_window")
    inside = _cst(2026, 10, 19, 10, 0)
    assert p.decide_notify(_rule(notify_window_json=win),
                           {"silenced_until": ""}, inside)[0] == "send"
    assert p.decide_notify(_rule(aggregate_mode="rule", aggregate_window_sec=300),
                           {"silenced_until": ""}, now)[0] == "aggregate"



def test_aggregator_rule_mode_window_from_first_event_and_dedupe():
    agg = p.Aggregator()
    t0 = datetime.now(UTC)
    rule = {"id": 7, "name": "task_stuck", "level": "user", "severity": "warning",
            "aggregate_mode": "rule", "aggregate_window_sec": 300}
    agg.add(rule, {"id": 1, "dim_key": "repo:a/b", "repo_key": "repo:a/b", "value": 2,
                   "metric": "task_stuck", "threshold": 0}, t0)
    agg.add(rule, {"id": 2, "dim_key": "repo:c/d", "repo_key": "repo:c/d", "value": 5,
                   "metric": "task_stuck", "threshold": 0}, t0 + timedelta(seconds=60))
    assert agg.pending() == 1
    assert agg.due(t0 + timedelta(seconds=100)) == []
    due = agg.due(t0 + timedelta(seconds=301))
    assert len(due) == 1
    g = due[0]
    assert g["dims"] == ["repo:a/b", "repo:c/d"] and g["event_ids"] == [1, 2]
    assert g["repos"] == ["repo:a/b", "repo:c/d"] and g["max_value"] == 5
    assert agg.pending() == 0


def test_aggregator_period_mode_is_clock_aligned():
    agg = p.Aggregator()
    rule = {"id": 9, "name": "task_failure_rate", "aggregate_mode": "period",
            "aggregate_window_sec": 300}
    base = datetime(2026, 10, 19, 10, 7, 10, tzinfo=UTC)
    agg.add(rule, {"id": 1, "dim_key": "repo:a/b"}, base)
    g = agg._groups[list(agg._groups)[0]]
    assert g["window_end"] == datetime(2026, 10, 19, 10, 10, 0, tzinfo=UTC)
    assert agg.due(datetime(2026, 10, 19, 10, 9, 59, tzinfo=UTC)) == []
    assert len(agg.due(datetime(2026, 10, 19, 10, 10, 1, tzinfo=UTC))) == 1


def test_aggregator_keeps_rules_separate_and_picks_up_escalation():
    agg = p.Aggregator()
    t0 = datetime.now(UTC)
    r1 = {"id": 1, "name": "r1", "aggregate_mode": "rule", "aggregate_window_sec": 300}
    r2 = {"id": 2, "name": "r2", "aggregate_mode": "rule", "aggregate_window_sec": 300}
    agg.add(r1, {"id": 1, "dim_key": "d1"}, t0)
    agg.add(r2, {"id": 2, "dim_key": "d2"}, t0)
    agg.add(r1, {"id": 3, "dim_key": "d3", "escalated": True}, t0 + timedelta(seconds=1))
    assert agg.pending() == 2
    due = {g["rule_name"]: g for g in agg.due(t0 + timedelta(seconds=400))}
    assert due["r1"]["escalated"] is True and len(due["r1"]["event_ids"]) == 2
    assert due["r2"]["escalated"] is False
