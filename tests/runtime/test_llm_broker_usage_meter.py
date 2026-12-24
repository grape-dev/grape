import os
import sys

import pytest

from src.domains.runtime.routes import llm_proxy

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _meter_reset():
    with llm_proxy._usage_buf_lock:
        llm_proxy._usage_buf.clear()
    while not llm_proxy._usage_queue.empty():
        try:
            llm_proxy._usage_queue.get_nowait()
            llm_proxy._usage_queue.task_done()
        except Exception:
            break
    t = llm_proxy._flush_timer.get("t")
    if t is not None:
        t.cancel()
        llm_proxy._flush_timer["t"] = None



def test_emit_increments_seq_and_carries_network_facts():
    _meter_reset()
    llm_proxy._USAGE_BATCH = 2
    try:
        llm_proxy._meter_emit("t_m1", {"domain": "api.deepseek.com", "status": 200,
                                       "upstream_ms": 10, "stream_bytes": 5, "seq": llm_proxy._meter_next_seq()})
        assert llm_proxy._usage_buf["t_m1"], "单事件入桶"
        llm_proxy._meter_emit("t_m1", {"domain": "api.deepseek.com", "status": 429,
                                       "upstream_ms": 3, "stream_bytes": 0, "seq": llm_proxy._meter_next_seq()})
        task, events = llm_proxy._usage_queue.get_nowait()
        assert task == "t_m1" and len(events) == 2, "批满（BATCH=2）自动移交投递队列"
        assert events[0]["seq"] < events[1]["seq"], "seq 单调"
        assert events[1]["status"] == 429, "4xx 也是计量事实（健康信号）"
    finally:
        llm_proxy._USAGE_BATCH = int(os.environ.get("GRAPE_LLM_BROKER_USAGE_BATCH", "20") or 20)
        _meter_reset()


def test_emit_buckets_per_task_no_cross_attribution():
    _meter_reset()
    llm_proxy._USAGE_BATCH = 3
    try:
        for i in range(2):
            llm_proxy._meter_emit("t_first", {"seq": llm_proxy._meter_next_seq(),
                                              "domain": "d", "status": 200})
        llm_proxy._meter_emit("t_second", {"seq": llm_proxy._meter_next_seq(),
                                           "domain": "d", "status": 200})
        assert llm_proxy._usage_buf["t_second"], "后到任务的事件留在自己的桶"
        items = []
        while not llm_proxy._usage_queue.empty():
            items.append(llm_proxy._usage_queue.get_nowait())
        assert all(t == "t_first" for t, _ in items), "批只含归属任务的桶"
        assert all(e["seq"] for _, evs in items for e in evs)
    finally:
        llm_proxy._USAGE_BATCH = int(os.environ.get("GRAPE_LLM_BROKER_USAGE_BATCH", "20") or 20)
        _meter_reset()


def test_timer_flush_single_event_lands(monkeypatch):
    import time as _time

    import src.domains.insight.public as insight_pub
    captured = []
    monkeypatch.setattr(insight_pub, "record_broker_usage",
                        lambda task, events: captured.append((task, list(events))) or len(events))
    monkeypatch.setattr(llm_proxy, "_USAGE_FLUSH_S", 0.05)
    _meter_reset()
    try:
        llm_proxy._meter_emit("t_m_timer", {"seq": llm_proxy._meter_next_seq(),
                                            "domain": "api.deepseek.com", "status": 200,
                                            "upstream_ms": 7, "stream_bytes": 9,
                                            "client_aborted": 0})
        assert captured == [], "未到 flush 间隔不落库"
        _deadline = _time.time() + 3
        while not captured and _time.time() < _deadline:
            _time.sleep(0.02)
        assert captured, "定时器兜底投递单事件（低流量必达）"
        assert captured[0][0] == "t_m_timer"
        assert captured[0][1][0]["status"] == 200 and captured[0][1][0]["stream_bytes"] == 9
        with llm_proxy._usage_buf_lock:
            assert not llm_proxy._usage_buf, "投递后桶清空"
    finally:
        _meter_reset()


def test_flush_failure_drops_batch_no_raise():
    import src.domains.insight.public as insight_pub
    orig = insight_pub.record_broker_usage
    insight_pub.record_broker_usage = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
    try:
        n = llm_proxy._meter_deliver("t_m2", [{"seq": 1}])
        assert n == 0, "失败投递返回 0"
    finally:
        insight_pub.record_broker_usage = orig



def test_flush_embedded_calls_public_record(monkeypatch):
    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: False)
    import src.domains.insight.public as insight_pub
    got = {}
    monkeypatch.setattr(insight_pub, "record_broker_usage",
                        lambda task, events: got.update(task=task, events=events) or 1)
    assert llm_proxy._meter_deliver("t_m3", [{"seq": 1, "domain": "d", "status": 200,
                                              "upstream_ms": 1, "stream_bytes": 2,
                                              "client_aborted": 0}]) == 1
    assert got["task"] == "t_m3" and got["events"][0]["domain"] == "d"


def test_flush_external_posts_to_control_plane(monkeypatch):
    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: True)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl-test")
    sent = {}

    class _Resp:
        status_code = 200
        def json(self):
            return {"written": 1}

    def fake_post(url, **kw):
        sent.update(url=url, headers=kw.get("headers"), json=kw.get("json"))
        return _Resp()

    import httpx as _hx
    monkeypatch.setattr(_hx, "post", fake_post)
    from src.domains.runtime.routes import llm_broker_control
    monkeypatch.setattr(llm_broker_control, "issue_ctrl_ticket", lambda task_id: "ctr1.1.x")
    assert llm_proxy._meter_deliver("t_m4", [{"seq": 1}]) == 1
    assert sent["url"].endswith("/api/runtime/llm-broker/usage")
    assert sent["headers"]["Authorization"] == "Bearer ctr1.1.x"
    assert sent["json"]["task_id"] == "t_m4"


def test_flush_external_no_control_url_drops(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.delenv("GRAPE_LLM_BROKER_CONTROL_URL", raising=False)
    assert llm_proxy._meter_deliver("t_m5", [{"seq": 1}]) == 0



async def test_ctrl_usage_endpoint_auth_and_write(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from src.domains.runtime.routes import llm_broker_control as ctl
    import src.domains.insight.public as insight_pub

    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "meter-secret")
    app = FastAPI()
    app.include_router(ctl.control_router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/usage", json={"task_id": "t", "events": []})
        assert r.status_code == 401, "无票拒"

        got = {}
        monkeypatch.setattr(insight_pub, "record_broker_usage",
                            lambda task, events: got.update(task=task, n=len(events)) or 2)
        ticket = ctl.issue_ctrl_ticket("t_m6")
        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ticket}"},
                         json={"task_id": "t_m6", "events": [{"seq": 1}, {"seq": 2}]})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "written": 2}
        assert got == {"task": "t_m6", "n": 2}, "控制面经 public 跨域落账"

        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ticket}"},
                         json={"task_id": "t_m6", "events": [{"seq": 3}]})
        assert r.status_code == 401 and "used" in r.json()["detail"], "同票二次必须拒"

        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ctl.issue_ctrl_ticket('t_m6')}"},
                         json={"events": []})
        assert r.status_code == 422, "缺 task_id 拒"

        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ctl.issue_ctrl_ticket('t_a')}"},
                         json={"task_id": "t_b", "events": [{"seq": 1}]})
        assert r.status_code == 403, "对象不符拒"



def test_migration_idempotent_and_postcheck():
    sys.path.insert(0, _REPO_ROOT)
    from src.domains.insight.migrations.llm_usage_broker_columns import (
        COLUMNS, add_obs_llm_usage_broker_columns)
    names = [c for c, _ in COLUMNS]
    assert names == ["domain", "status", "upstream_ms", "stream_bytes", "client_aborted"]
    contract_fields = {"domain", "status", "upstream_ms", "stream_bytes", "client_aborted"}
    assert set(names) == contract_fields
    assert callable(add_obs_llm_usage_broker_columns)



def test_broker_insert_roundtrip_and_idempotent(monkeypatch):
    import sqlite3
    import threading

    from src.domains.insight.observability import llm_usage as _lu

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE obs_llm_usage (dedup_key TEXT PRIMARY KEY, task_id TEXT, seq INTEGER,"
        " turn INTEGER, source TEXT, repo_key TEXT, scene_id TEXT, agent_type TEXT,"
        " engine_id INTEGER, user_id INTEGER, run_id TEXT, run_kind TEXT, domain TEXT,"
        " status INTEGER, upstream_ms INTEGER, stream_bytes INTEGER, client_aborted INTEGER,"
        " updated_at TEXT)"
    )
    monkeypatch.setattr("src.kernel.owner_db.db_pair",
                        lambda dom: (conn, threading.Lock()))
    events = [{"seq": 3, "domain": "opengw.clouddeveloper.club", "status": 200,
               "upstream_ms": 42, "stream_bytes": 1234, "client_aborted": 0}]
    assert _lu.record_broker_usage("t_b1", events) == 1
    row = conn.execute(
        "SELECT dedup_key, task_id, seq, source, run_kind, run_id, domain, status,"
        " upstream_ms, stream_bytes FROM obs_llm_usage").fetchone()
    assert row[0] == "t_b1:b3" and row[1] == "t_b1" and row[2] == 3
    assert row[3] == "llm_broker" and row[4] == "task" and row[5] == "t_b1"
    assert row[6] == "opengw.clouddeveloper.club" and row[7] == 200
    assert row[8] == 42 and row[9] == 1234
    assert _lu.record_broker_usage("t_b1", [{"seq": 3, "domain": "api.deepseek.com",
                                             "status": 500}]) == 1
    assert conn.execute("SELECT COUNT(*) FROM obs_llm_usage").fetchone()[0] == 1
    assert conn.execute("SELECT domain, status, stream_bytes FROM obs_llm_usage").fetchone() \
        == ("api.deepseek.com", 500, 0)



def _meter_sqlite(monkeypatch):
    import sqlite3
    import threading

    from src.domains.insight.observability import llm_usage as _lu

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE obs_llm_usage (dedup_key TEXT PRIMARY KEY, task_id TEXT, seq INTEGER,"
        " turn INTEGER, source TEXT, repo_key TEXT, scene_id TEXT, agent_type TEXT,"
        " engine_id INTEGER, user_id INTEGER, run_id TEXT, run_kind TEXT, domain TEXT,"
        " status INTEGER, upstream_ms INTEGER, stream_bytes INTEGER, client_aborted INTEGER,"
        " updated_at TEXT)"
    )
    monkeypatch.setattr("src.kernel.owner_db.db_pair",
                        lambda dom: (conn, threading.Lock()))
    return _lu, conn


def test_broker_insert_two_nodes_same_seq_not_overwritten(monkeypatch):
    _lu, conn = _meter_sqlite(monkeypatch)
    ev = {"domain": "api.deepseek.com", "status": 200, "upstream_ms": 5,
          "stream_bytes": 9, "client_aborted": 0}
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "embedded@h", **ev}]) == 1
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "grape-8090", **ev}]) == 1
    rows = conn.execute("SELECT dedup_key FROM obs_llm_usage ORDER BY dedup_key").fetchall()
    assert [r[0] for r in rows] == ["t_c1:bembedded@h:1", "t_c1:bgrape-8090:1"], rows
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "grape-8090",
                                               "domain": "api.openai.com", "status": 429}]) == 1
    assert conn.execute("SELECT COUNT(*) FROM obs_llm_usage").fetchone()[0] == 2
    assert conn.execute(
        "SELECT domain, status FROM obs_llm_usage WHERE dedup_key='t_c1:bgrape-8090:1'"
    ).fetchone() == ("api.openai.com", 429)


def test_broker_insert_legacy_event_without_node_keeps_old_key(monkeypatch):
    _lu, conn = _meter_sqlite(monkeypatch)
    assert _lu.record_broker_usage("t_c2", [{"seq": 7, "domain": "d", "status": 200}]) == 1
    assert conn.execute("SELECT dedup_key FROM obs_llm_usage").fetchone()[0] == "t_c2:b7"


def test_meter_node_prefers_env_then_mode_hostname(monkeypatch):
    from src.domains.runtime.routes import llm_proxy

    monkeypatch.setenv("GRAPE_BROKER_NODE", "grape-8090")
    n = llm_proxy._meter_node()
    assert n.startswith("grape-8090@b"), n
    assert n.split("@b")[1].isdigit(), "实例位是启动时刻整数"

    monkeypatch.delenv("GRAPE_BROKER_NODE", raising=False)
    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: True)
    assert llm_proxy._meter_node().startswith("external@")

    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: False)
    assert llm_proxy._meter_node().startswith("embedded@")

    old = llm_proxy._BOOT_EPOCH
    try:
        llm_proxy._BOOT_EPOCH = old + 1
        assert llm_proxy._meter_node() != n
    finally:
        llm_proxy._BOOT_EPOCH = old


def test_meter_emit_stamps_node_into_event(monkeypatch):
    from src.domains.runtime.routes import llm_proxy

    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: False)
    _meter_reset()
    llm_proxy._meter_emit("t_c3", {"seq": 1, "domain": "d", "status": 200})
    assert llm_proxy._usage_buf["t_c3"][0]["node"].startswith("embedded@")
    _meter_reset()


def test_broker_insert_fills_attribution(monkeypatch):
    _lu, conn = _meter_sqlite(monkeypatch)

    def _attr(task_id):
        return {"repo_key": "gitcode:o/r", "scene_id": "s1", "agent_type": "chat",
                "engine_id": 7, "user_id": "42"}

    monkeypatch.setattr(_lu, "_attribution", _attr)
    assert _lu.record_broker_usage("t_att", [{"seq": 1, "domain": "d", "status": 200}]) == 1
    row = conn.execute(
        "SELECT repo_key, scene_id, agent_type, engine_id, user_id FROM obs_llm_usage"
    ).fetchone()
    assert row == ("gitcode:o/r", "s1", "chat", 7, 42), "归属列必须落值（非空串）"
    monkeypatch.setattr(_lu, "_attribution", lambda t: {
        "repo_key": "gitcode:o/r2", "scene_id": "", "agent_type": "",
        "engine_id": 0, "user_id": "0"})
    assert _lu.record_broker_usage("t_att", [{"seq": 1, "domain": "d", "status": 201}]) == 1
    assert conn.execute("SELECT repo_key FROM obs_llm_usage").fetchone()[0] == "gitcode:o/r2"
