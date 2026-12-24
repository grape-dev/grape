from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

import src.domains.runtime.engine.pipeline_reconcile as pr
import src.domains.runtime.engine.service as engine_service
import src.domains.runtime.public as runtime_public


def _task(agent="coding", completed_at=None, issue_id="#9"):
    return {
        "id": "t_reconcile",
        "repo_key": "gitcode:acme/svc",
        "issue_id": issue_id,
        "agent_type": agent,
        "event_seq": 321,
        "completed_at": completed_at or datetime.now(timezone.utc).isoformat(),
    }


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(pr, "_last_attempt", {})
    monkeypatch.setattr(pr, "_all_error_rounds", 0)


def _patch(monkeypatch, *, task, state, inflight=False, result=None):
    calls = []
    monkeypatch.setattr(pr, "_candidate_tasks", lambda limit: [task])
    monkeypatch.setattr(pr, "_issue_state", lambda repo, num: dict(state))
    monkeypatch.setattr(runtime_public, "has_inflight",
                        lambda repo, issue: inflight)
    monkeypatch.setattr(
        engine_service, "run_auto_advance_hook",
        lambda *a, **kw: calls.append((a, kw)) or (result or {"action": "none"}))
    return calls


def _wire_real_db(monkeypatch, issue_number_ddl="INTEGER"):
    import sqlite3
    import threading
    from contextlib import contextmanager

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript(f"""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, repo_key TEXT, issue_id TEXT, agent_type TEXT,
        event_seq INTEGER, status TEXT, completed_at TEXT
    );
    CREATE TABLE issue (
        id INTEGER PRIMARY KEY, repo_key TEXT, issue_number {issue_number_ddl},
        status TEXT, stage TEXT
    );
    """)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)

    import src.kernel.bulk_read as bulk_read

    @contextmanager
    def _reader(domain=""):
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    monkeypatch.setattr(bulk_read, "reader", _reader)
    return conn


def test_advances_completed_task_whose_stage_did_not_move(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("coding"),
        state={"status": "processing", "stage": "coding"},
        result={"action": "a2a", "next_role": "qa", "seq": 9001})
    audits = []
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda *a, **kw: audits.append((a, kw)))

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 1
    assert stats["actions"][0]["next"] == "qa"
    assert len(calls) == 1
    args = calls[0][0]
    assert args[:5] == ("t_reconcile", "gitcode:acme/svc", "#9", "coding", 321)
    assert audits and audits[0][0][0] == "issue_pipeline_advanced"
    assert audits[0][1]["detail"]["source"] == "pipeline_advance"
    assert audits[0][1]["detail"]["to"] == "qa"
    assert audits[0][1]["detail"]["seq"] == 9001


def test_skips_when_stage_already_advanced(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("coding"),
        state={"status": "processing", "stage": "qa"})

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 0
    assert calls == []


def test_skips_when_downstream_inflight(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("coding"),
        state={"status": "processing", "stage": "coding"}, inflight=True)

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 0
    assert calls == []


def test_skips_issue_already_pending_review(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("qa"),
        state={"status": "pending_review", "stage": "qa"})

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 0
    assert calls == []


def test_skips_stale_completed_task(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
    calls = _patch(
        monkeypatch, task=_task("coding", completed_at=old),
        state={"status": "processing", "stage": "coding"})

    stats = pr.reconcile_pipeline_progress(lookback_hours=6)

    assert stats["advanced"] == 0
    assert calls == []


def test_skips_non_issue_and_unparseable_timestamp(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("coding", completed_at="not-a-time"),
        state={"status": "processing", "stage": "coding"})

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 0
    assert calls == []


def test_reconcile_reads_real_db_rows(monkeypatch):
    conn = _wire_real_db(monkeypatch, issue_number_ddl="INTEGER")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT INTO issue (repo_key, issue_number, status, stage) "
                 "VALUES ('gitcode:acme/svc', 9, 'processing', 'coding')")
    conn.execute("INSERT INTO agent_tasks VALUES "
                 "('t_db', 'gitcode:acme/svc', '#9', 'coding', 7, 'completed', ?)",
                 (now,))
    conn.commit()

    calls = []
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)
    monkeypatch.setattr(engine_service, "run_auto_advance_hook",
                        lambda *a, **kw: calls.append(a) or {"action": "a2a",
                                                             "next_role": "qa", "seq": 901})

    stats = pr.reconcile_pipeline_progress()

    assert stats["scanned"] == 1
    assert stats["advanced"] == 1
    assert calls[0][:4] == ("t_db", "gitcode:acme/svc", "#9", "coding")


def test_string_ident_real_db_row_advances(monkeypatch):
    conn = _wire_real_db(monkeypatch, issue_number_ddl="TEXT")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT INTO issue (repo_key, issue_number, status, stage) "
                 "VALUES ('gitee:acme/svc', 'IKXR3C', 'processing', 'coding')")
    conn.execute("INSERT INTO agent_tasks VALUES "
                 "('t_ident', 'gitee:acme/svc', '#IKXR3C', 'coding', 11, "
                 "'completed', ?)", (now,))
    conn.commit()

    calls = []
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)
    monkeypatch.setattr(engine_service, "run_auto_advance_hook",
                        lambda *a, **kw: calls.append(a) or {"action": "a2a",
                                                             "next_role": "qa", "seq": 902})

    stats = pr.reconcile_pipeline_progress()

    assert stats["scanned"] == 1
    assert stats["advanced"] == 1
    assert stats["skipped"] == 0
    assert stats["errored"] == 0
    assert [c[0] for c in calls] == ["t_ident"]
    assert calls[0][:4] == ("t_ident", "gitee:acme/svc", "#IKXR3C", "coding")


def test_retry_gate_limits_attempt_frequency(monkeypatch):
    calls = _patch(
        monkeypatch, task=_task("coding"),
        state={"status": "processing", "stage": "coding"},
        result={"action": "none"})

    pr.reconcile_pipeline_progress()
    pr.reconcile_pipeline_progress()

    assert len(calls) == 1



def test_string_ident_candidate_skips_without_int_crash(monkeypatch):
    seen = []
    monkeypatch.setattr(pr, "_candidate_tasks",
                        lambda limit: [_task("coding", issue_id="#IKXR3C")])
    monkeypatch.setattr(pr, "_issue_state",
                        lambda repo, num: seen.append(num) or {})
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)

    stats = pr.reconcile_pipeline_progress()

    assert seen == ["IKXR3C"]
    assert stats["scanned"] == 1
    assert stats["skipped"] == 1
    assert stats["errored"] == 0
    assert stats["advanced"] == 0


def test_dirty_task_error_isolated_normal_task_still_advances(monkeypatch):
    dirty = _task("coding", issue_id="#IKXR3C")
    dirty["id"] = "t_dirty"
    normal = _task("coding", issue_id="#43")
    normal["id"] = "t_normal"

    def _state(repo, num):
        if num == "IKXR3C":
            raise ValueError("simulated dirty ident row")
        return {"status": "processing", "stage": "coding"}

    calls = []
    monkeypatch.setattr(pr, "_candidate_tasks", lambda limit: [dirty, normal])
    monkeypatch.setattr(pr, "_issue_state", _state)
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)
    monkeypatch.setattr(
        engine_service, "run_auto_advance_hook",
        lambda *a, **kw: calls.append(a) or {"action": "a2a",
                                             "next_role": "qa", "seq": 9002})

    stats = pr.reconcile_pipeline_progress()

    assert stats["scanned"] == 2
    assert stats["errored"] == 1
    assert stats["advanced"] == 1
    assert [c[0] for c in calls] == ["t_normal"]


def test_hook_exception_counted_as_errored_and_round_continues(monkeypatch):
    first = _task("coding", issue_id="#41")
    first["id"] = "t_hookfail"
    second = _task("coding", issue_id="#42")
    second["id"] = "t_ok"

    def _hook(task_id, *a, **kw):
        if task_id == "t_hookfail":
            raise RuntimeError("simulated hook failure")
        return {"action": "a2a", "next_role": "qa", "seq": 9003}

    monkeypatch.setattr(pr, "_candidate_tasks", lambda limit: [first, second])
    monkeypatch.setattr(pr, "_issue_state",
                        lambda repo, num: {"status": "processing",
                                           "stage": "coding"})
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)
    monkeypatch.setattr(engine_service, "run_auto_advance_hook", _hook)

    stats = pr.reconcile_pipeline_progress()

    assert stats["errored"] == 1
    assert stats["advanced"] == 1
    assert stats["actions"][0]["task_id"] == "t_ok"


def test_consecutive_all_error_rounds_escalate(monkeypatch, caplog):
    monkeypatch.setattr(pr, "_candidate_tasks",
                        lambda limit: [_task("coding", issue_id="#IKXR3C")])

    def _boom(repo, num):
        raise ValueError("dirty")

    monkeypatch.setattr(pr, "_issue_state", _boom)
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)

    with caplog.at_level("ERROR"):
        for _ in range(pr._ALL_ERROR_ROUNDS_ALERT):
            pr.reconcile_pipeline_progress()

    assert pr._all_error_rounds == pr._ALL_ERROR_ROUNDS_ALERT
    assert any("consecutive rounds" in r.message for r in caplog.records)


def test_consecutive_all_error_rounds_escalate_once_per_window(monkeypatch, caplog):
    monkeypatch.setattr(pr, "_candidate_tasks",
                        lambda limit: [_task("coding", issue_id="#IKXR3C")])

    def _boom(repo, num):
        raise ValueError("dirty")

    monkeypatch.setattr(pr, "_issue_state", _boom)
    monkeypatch.setattr(runtime_public, "has_inflight", lambda *a: False)

    def _escalations():
        return [r for r in caplog.records if "consecutive rounds" in r.message]

    with caplog.at_level("ERROR"):
        for _ in range(pr._ALL_ERROR_ROUNDS_ALERT + 2):
            pr.reconcile_pipeline_progress()
    assert len(_escalations()) == 1

    caplog.clear()
    with caplog.at_level("ERROR"):
        for _ in range(pr._ALL_ERROR_ROUNDS_REPEAT - (pr._ALL_ERROR_ROUNDS_ALERT + 2)):
            pr.reconcile_pipeline_progress()
    assert pr._all_error_rounds == pr._ALL_ERROR_ROUNDS_REPEAT
    assert len(_escalations()) == 1


def test_observe_pipeline_advance_counts_errored(monkeypatch):
    import src.kernel.org_metrics as org_metrics

    class _FakeCounter:
        def __init__(self):
            self.samples = []

        def labels(self, **kw):
            self.samples.append(kw)
            return self

        def inc(self, value=1):
            return None

    items, runs = _FakeCounter(), _FakeCounter()
    monkeypatch.setattr(org_metrics, "_PIPELINE_ITEMS", items)
    monkeypatch.setattr(org_metrics, "_PIPELINE_RUNS", runs)

    org_metrics.observe_pipeline_advance(
        {"scanned": 3, "advanced": 0, "skipped": 2, "errored": 1})

    assert {"result": "errored"} in items.samples
    assert runs.samples == [{"result": "errored"}]


def test_no_bare_int_issue_number_cast_in_reconcile_sites():
    import re

    offenders = []
    for path in ("src/domains/runtime/engine/pipeline_reconcile.py",
                 "src/domains/runtime/routes/tasks.py"):
        src = open(path, encoding="utf-8").read()
        for m in re.finditer(r"int\(issue_number\)", src):
            offenders.append(f"{path}: {m.group(0)}")
    assert not offenders, f"bare int(issue_number) crash sites remain: {offenders}"

def test_skips_completed_with_errors_task(monkeypatch):
    task = _task("coding")
    task.update({
        "exit_code": 0,
        "failure_category": "completed_with_errors",
        "result_text": "正常产出已恢复",
    })
    calls = _patch(
        monkeypatch, task=task,
        state={"status": "processing", "stage": "coding"},
        result={"action": "a2a", "next_role": "qa", "seq": 9001})

    stats = pr.reconcile_pipeline_progress()

    assert stats["advanced"] == 0
    assert calls == []
