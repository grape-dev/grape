"""Issue #6583：派发链四段闭环（三态 / 回执 / 收尾断言 / 失败分层）。"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.pipeline import dispatch_closure as dc


def test_scene_check_maps_to_tri_state():
    ok = dc.decision_from_scene_check(
        {"ok": True, "prefix": "fix", "scene_found": True})
    assert ok["decision"] == dc.DECISION_PROCEED
    assert not dc.must_emit_failed(ok)

    missing = dc.decision_from_scene_check(
        {"ok": False, "prefix": "fix", "scene_found": True,
         "missing": ["coding"], "scene_id": "s1"})
    assert missing["decision"] == dc.DECISION_FAIL
    assert missing["phase"] == dc.PHASE_NODE_CHECK
    assert "coding" in missing["reason"]
    assert dc.must_emit_failed(missing)

    absent = dc.decision_from_scene_check(
        {"ok": False, "prefix": "deploy-verify", "scene_found": False,
         "scene_id": "s2", "missing": ["sre"]})
    assert absent["decision"] == dc.DECISION_FAIL
    assert absent["phase"] == dc.PHASE_SCENE_ROUTING


def test_skip_also_requires_failed_event():
    skip = dc.decision_skip("not_in_scene", dc.PHASE_NODE_CHECK)
    assert dc.is_blocking(skip)
    assert dc.must_emit_failed(skip), "skip 必须落显式失败事件，禁止静默返回"


def test_receipt_idempotency_key_is_issue_node_seq():
    key = dc.receipt_idempotency_key("#6583", "coding", 209883)
    assert key == "dispatch:#6583:coding:209883"
    receipt = dc.build_dispatch_receipt(
        dc.RECEIPT_STARTED, issue="#6583", target_node="coding", event_seq=209883)
    assert receipt["state"] == dc.RECEIPT_STARTED
    assert receipt["idempotency_key"] == key


def test_receipt_unknown_state_falls_back_to_failed():
    receipt = dc.build_dispatch_receipt("nonsense", issue="#1", target_node="qa")
    assert receipt["state"] == dc.RECEIPT_FAILED
    assert receipt["error_class"] == dc.FAILURE_LAYER_BUSINESS


def test_retry_bounded_backoff_and_active_event_guard():
    first = dc.plan_dispatch_retry(0)
    assert first["retry"] and first["attempt"] == 1 and first["delay_seconds"] == 30
    second = dc.plan_dispatch_retry(1)
    assert second["retry"] and second["delay_seconds"] == 120
    exhausted = dc.plan_dispatch_retry(2)
    assert not exhausted["retry"] and exhausted["reason"] == "exhausted"
    blocked = dc.plan_dispatch_retry(0, has_active_event=True)
    assert not blocked["retry"] and blocked["reason"] == "target_active_event"


def test_opening_only_ignores_work_evidence():
    for text in ("I'll start by reading the code.",
                 "Let me analyze the issue first.",
                 "我先看一下相关代码。",
                 "我会先检查仓库结构"):
        assert dc.is_opening_only(text), text
    assert not dc.is_opening_only(
        "已修复派发回执并推送 PR https://gitcode.com/x/y/pull/1")


def test_failure_layer_splits_infra_and_business():
    infra = dc.classify_dispatch_failure_layer(exit_code=-9)
    assert dc.is_infra_failure(infra)
    assert infra["redispatch"] and infra["alert"]

    for text, cause in (("sandbox_evict", "sandbox_evict"),
                        ("process OOM killed", ""),
                        ("executor_reachable=false 执行器不可达", "")):
        layer = dc.classify_dispatch_failure_layer(exit_code=1, error_text=text, cause=cause)
        assert dc.is_infra_failure(layer), text

    business = dc.classify_dispatch_failure_layer(exit_code=1, error_text="tests failed: assertion")
    assert not dc.is_infra_failure(business)
    assert not business["redispatch"]


def test_result_validity_rejects_opening_only_for_delivery_agents():
    from src.domains.runtime.engine import result_validity as rv

    opening = rv.assess_result_validity(
        "I'll start by reading the repository layout.", issue_id="#6583",
        agent_type="coding")
    assert rv.is_result_invalid(opening)
    assert opening["outcome"] == rv.OUTCOME_EMPTY

    router = rv.assess_result_validity(
        "I'll start by reading.", issue_id="#6583", agent_type="vod")
    assert not rv.is_result_invalid(router)


def test_transient_retry_classifies_infra_as_retryable():
    from src.domains.runtime.engine import transient_retry as tr

    killed = tr.classify_stream_failure(-9, "", has_output=False)
    assert killed["transient"] is True
    assert killed["error_class"] == tr.INFRA
    assert tr.is_retryable_error_class(tr.INFRA)

    evicted = tr.classify_stream_failure(1, "cause=sandbox_evict", has_output=False)
    assert evicted["transient"] is True
    assert evicted["error_class"] == tr.INFRA


def test_quota_and_permanent_causes_outrank_infra_features():
    from src.domains.runtime.engine import transient_retry as tr

    quota = tr.classify_stream_failure(
        1, "insufficient quota after sandbox_evict", has_output=False)
    assert quota["error_class"] == tr.QUOTA_EXHAUSTED
    assert quota["transient"] is False

    permanent = tr.classify_stream_failure(
        1, "sandbox_evict: validation error", has_output=False)
    assert permanent["error_class"] == tr.TASK_FAILURE
    assert permanent["transient"] is False

def test_event_store_receipt_helpers_are_payload_only():
    from src.domains.runtime import event_store as es

    payload = es._apply_dispatch_receipt(
        {}, dc.RECEIPT_ACCEPTED, issue="#6583", target_node="coding")
    receipt = payload[dc.DISPATCH_RECEIPT_PAYLOAD_KEY]
    assert receipt["state"] == dc.RECEIPT_ACCEPTED
    assert receipt["target_node"] == "coding"
    assert receipt["idempotency_key"] == dc.receipt_idempotency_key("#6583", "coding", 0)


def test_event_store_sync_receipt_on_a2a_started_and_failed():
    import json
    import sqlite3

    from src.domains.runtime import event_store as es

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, event_type TEXT, issue_id TEXT, "
        "agent_type TEXT, payload TEXT)")
    conn.execute(
        "INSERT INTO events VALUES (1, 'a2a_event', '#6583', 'coding', ?)",
        (json.dumps({"_a2a_queue": {}}),))
    conn.commit()
    es._sync_dispatch_receipt_cursor(conn.cursor(), 1, "running")
    payload = json.loads(conn.execute("SELECT payload FROM events WHERE seq=1").fetchone()[0])
    assert payload[dc.DISPATCH_RECEIPT_PAYLOAD_KEY]["state"] == dc.RECEIPT_STARTED

    es._sync_dispatch_receipt_cursor(
        conn.cursor(), 1, "failed", result="sandbox_evict",
        failure_info={"error_class": "infra"})
    payload = json.loads(conn.execute("SELECT payload FROM events WHERE seq=1").fetchone()[0])
    receipt = payload[dc.DISPATCH_RECEIPT_PAYLOAD_KEY]
    assert receipt["state"] == dc.RECEIPT_FAILED
    assert receipt["error_class"] == "infra_transient"


def test_dispatch_park_uses_bounded_retry_delays():
    from src.domains.runtime.engine import service as svc

    assert svc._dispatch_park_seconds(1)[1] == 30
    assert svc._dispatch_park_seconds(2)[1] == 120


def test_active_target_event_guard_excludes_own_event():
    import sqlite3

    from src.domains.runtime.engine import service as svc

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER, issue_id TEXT, agent_type TEXT, "
        "event_type TEXT, status TEXT)")
    conn.execute("INSERT INTO events VALUES (5, '#6583', 'coding', 'a2a_event', 'running')")
    conn.execute("INSERT INTO events VALUES (6, '#6583', 'qa', 'a2a_event', 'queued')")
    c = conn.cursor()
    assert svc._has_active_target_event(c, "#6583", "coding", 5) is False
    assert svc._has_active_target_event(c, "#6583", "coding", 6) is True
    assert svc._has_active_target_event(c, "#6583", "qa", 5) is True
    assert svc._has_active_target_event(c, "#6583", "qa", 6) is False
    assert svc._has_active_target_event(c, "#6583", "sre", 6) is False


def test_append_event_creation_writes_accepted_before_dispatched(monkeypatch):
    import json
    import sqlite3
    import threading

    from src.domains.runtime import event_store as es

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE events ("
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT NOT NULL, issue_id TEXT, "
        "event_type TEXT, source TEXT, agent_type TEXT, title TEXT, actor TEXT, "
        "summary TEXT, payload TEXT, status TEXT, result TEXT, "
        "scene_id TEXT DEFAULT '', org_id INTEGER DEFAULT 0, "
        "entity_type TEXT DEFAULT '', idempotency_key TEXT DEFAULT NULL, "
        "duration REAL, agent_logs TEXT, started_at TEXT, skill TEXT DEFAULT '', "
        "completed_at TEXT DEFAULT '', created_at TEXT DEFAULT (datetime('now')))")
    conn.commit()
    monkeypatch.setattr(es, "db", conn)
    monkeypatch.setattr(es, "db_lock", threading.RLock())
    try:
        import src.domains.mgmt.user.org_db as _org_db
        monkeypatch.setattr(_org_db, "get_org_id_by_repo_key", lambda _rk: 0)
    except Exception:
        pass

    seq = es.append_event(
        repo_key="r", event_type="a2a_event", title="t", issue_id="#6583",
        agent_type="coding", payload={}, status="running")
    es.record_dispatch_receipt(
        seq, [dc.RECEIPT_DISPATCHED, dc.RECEIPT_PICKED, dc.RECEIPT_STARTED])
    payload = json.loads(conn.execute(
        "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()[0])
    history = payload[dc.DISPATCH_RECEIPT_PAYLOAD_KEY]["history"]
    assert [h["state"] for h in history] == [
        dc.RECEIPT_ACCEPTED, dc.RECEIPT_DISPATCHED, dc.RECEIPT_PICKED,
        dc.RECEIPT_STARTED], "running 创建不得把回执写成 started 领先 dispatched"


def test_record_dispatch_receipt_advances_history(monkeypatch):
    import json
    import sqlite3
    import threading

    from src.domains.runtime import event_store as es

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, event_type TEXT, issue_id TEXT, "
        "agent_type TEXT, payload TEXT)")
    conn.execute("INSERT INTO events VALUES (7, 'a2a_event', '#6583', 'coding', ?)",
                 (json.dumps({}),))
    conn.commit()
    monkeypatch.setattr(es, "db", conn)
    monkeypatch.setattr(es, "db_lock", threading.Lock())

    es.record_dispatch_receipt(
        7, [dc.RECEIPT_DISPATCHED, dc.RECEIPT_PICKED, dc.RECEIPT_STARTED])
    payload = json.loads(conn.execute(
        "SELECT payload FROM events WHERE seq=7").fetchone()[0])
    receipt = payload[dc.DISPATCH_RECEIPT_PAYLOAD_KEY]
    assert receipt["event_seq"] == 7
    assert receipt["idempotency_key"] == dc.receipt_idempotency_key("#6583", "coding", 7)
    assert [h["state"] for h in receipt["history"]] == [
        dc.RECEIPT_DISPATCHED, dc.RECEIPT_PICKED, dc.RECEIPT_STARTED]
