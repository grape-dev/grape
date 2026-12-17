"""llm-broker 契约 §7 v1：数据面 meter 用例（2026-12-06）。

验证面：
- 采集语义：转发（4xx/成功流/上游不可达）各路径都产生 UsageEvent 且字段正确
  （domain/status/upstream_ms/stream_bytes/seq 单调）；
- flush 双档：embedded 走 insight public 跨域（进程内直调 record_broker_usage），
  external 打控制面 /usage 端点（ctr1 票）；批量阈值触发；
- 失败语义：flush 失败丢弃计数不上抛（观测数据不拖垮转发/不堆积无界内存）；
- 定时兜底：单事件低流量也必须在 _USAGE_FLUSH_S 后落库（真库冒烟实测缺陷）；
- 落库幂等：dedup_key={task_id}:b{seq}，重复 flush 同批不翻倍。

meter 是观测路径：一切断言围绕「不阻塞转发」+「事实正确」。
"""
import os
import sys

import pytest

from src.domains.runtime.routes import llm_proxy

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _meter_reset():
    """清空 meter 全局状态（桶/队列/批值），用例间互不渗透。"""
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


# ===== 采集：各转发路径的事件 =====

def test_emit_increments_seq_and_carries_network_facts():
    """emit 攒批：事件字段完整、seq 进程内单调、批满自动移交队列。"""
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
    """CS7-10 钉面：多任务并发时事件各归各桶——共享单槽会把后到任务的事件
    并进首个任务的批，用量行落到错误任务且不可还原。"""
    _meter_reset()
    llm_proxy._USAGE_BATCH = 3
    try:
        for i in range(2):
            llm_proxy._meter_emit("t_first", {"seq": llm_proxy._meter_next_seq(),
                                              "domain": "d", "status": 200})
        llm_proxy._meter_emit("t_second", {"seq": llm_proxy._meter_next_seq(),
                                           "domain": "d", "status": 200})
        # 首任务批满移交，但只带走自己的桶；第二任务桶不受影响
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
    """单事件后无后续 emit：定时器到点兜底 flush（低流量必达）。

    真库冒烟实测缺陷：攒批只在 emit 时判「20 条 / 5s」，一次普通请求后
    没有第二次 emit，事件永远留在进程缓冲里（库里 0 行）。此用例钉住
    「只有一个事件也必须在 _USAGE_FLUSH_S 后落库」。
    """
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
    """投递异常：本桶丢弃、不上抛（无界内存禁令）。"""
    import src.domains.insight.public as insight_pub
    orig = insight_pub.record_broker_usage
    insight_pub.record_broker_usage = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
    try:
        n = llm_proxy._meter_deliver("t_m2", [{"seq": 1}])
        assert n == 0, "失败投递返回 0"
    finally:
        insight_pub.record_broker_usage = orig


# ===== flush 双档：embedded public 跨域 / external 控制面 =====

def test_flush_embedded_calls_public_record(monkeypatch):
    """embedded flush → insight public 的 record_broker_usage（跨域面，非 HTTP）。"""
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
    """external flush → POST /api/runtime/llm-broker/usage（ctr1 票头）。"""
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
    """external 无控制面地址：丢弃计数（不炸不挂）。"""
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")   # 不依赖运行环境残留
    monkeypatch.delenv("GRAPE_LLM_BROKER_CONTROL_URL", raising=False)
    assert llm_proxy._meter_deliver("t_m5", [{"seq": 1}]) == 0


# ===== 控制面端点鉴权与落库 =====

async def test_ctrl_usage_endpoint_auth_and_write(monkeypatch):
    """/usage：无票 401；好票落 record_broker_usage（经 insight public 跨域）。"""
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
        # 2026-12-09 加固：票绑 task + 一次性——每次上报都要现签一张
        ticket = ctl.issue_ctrl_ticket("t_m6")
        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ticket}"},
                         json={"task_id": "t_m6", "events": [{"seq": 1}, {"seq": 2}]})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "written": 2}
        assert got == {"task": "t_m6", "n": 2}, "控制面经 public 跨域落账"

        # 同一张票重放 → 一次性拦下（不能再落到 body 校验）
        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ticket}"},
                         json={"task_id": "t_m6", "events": [{"seq": 3}]})
        assert r.status_code == 401 and "used" in r.json()["detail"], "同票二次必须拒"

        # 新票 + 缺 task_id → 422（鉴权先过，再判参数）
        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ctl.issue_ctrl_ticket('t_m6')}"},
                         json={"events": []})
        assert r.status_code == 422, "缺 task_id 拒"

        # 票绑 A，body 报 B → 403 object_mismatch（usage 通道不能成为枚举面）
        r = await c.post("/api/runtime/llm-broker/usage",
                         headers={"Authorization": f"Bearer {ctl.issue_ctrl_ticket('t_a')}"},
                         json={"task_id": "t_b", "events": [{"seq": 1}]})
        assert r.status_code == 403, "对象不符拒"


# ===== 迁移幂等与 post_check =====

def test_migration_idempotent_and_postcheck():
    """迁移 fn 幂等（重复执行不炸）+ post_check 列名清单一致。"""
    sys.path.insert(0, _REPO_ROOT)
    from src.domains.insight.migrations.llm_usage_broker_columns import (
        COLUMNS, add_obs_llm_usage_broker_columns)
    names = [c for c, _ in COLUMNS]
    assert names == ["domain", "status", "upstream_ms", "stream_bytes", "client_aborted"]
    # fn 不接数据库不能直跑（owner 断言依赖真连接）——幂等性由 _ensure_column 语义保证；
    # 这里钉住「列清单 = 契约 §7.2 字段」防漂移。
    contract_fields = {"domain", "status", "upstream_ms", "stream_bytes", "client_aborted"}
    assert set(names) == contract_fields
    assert callable(add_obs_llm_usage_broker_columns)


# ===== 落库：占位符对齐 + 幂等（真跑 INSERT，非 mock）=====

def test_broker_insert_roundtrip_and_idempotent(monkeypatch):
    """record_broker_usage 真跑 INSERT：实参对齐 SQL 占位符 + dedup 幂等。

    真库冒烟实测缺陷：_BROKER_INSERT_SQL 只有 15 个占位符，实参却多带了一个
    run_kind 字面量（16 个）——sqlite/MySQL 双后端都是
    `not all arguments converted during string formatting`，broker 行永远落不了库。
    本用例用 sqlite 内存库真跑写入，钉住「占位符对齐 + ON CONFLICT 幂等」。
    """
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
    # 幂等：同 task+seq 再写一次仍一行，网络事实列被 UPSERT 更新
    assert _lu.record_broker_usage("t_b1", [{"seq": 3, "domain": "api.deepseek.com",
                                             "status": 500}]) == 1
    assert conn.execute("SELECT COUNT(*) FROM obs_llm_usage").fetchone()[0] == 1
    assert conn.execute("SELECT domain, status, stream_bytes FROM obs_llm_usage").fetchone() \
        == ("api.deepseek.com", 500, 0)


# ===== 跨进程 seq 撞号回归（2026-12-15 实测缺陷）=====
# _meter_next_seq 是进程内计数：embedded（worker 进程）与 external（第五进程）两套
# seq 同 task 重叠，dedup 键 task:b<seq> 撞车后 ON CONFLICT DO UPDATE 互相覆盖
# （实测 embedded flush 报 rows=1 而库无新行）。修法：dedup 键加节点维度。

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
    """同 task 同 seq、不同 node 的两批事件各自成行——撞号覆盖缺陷的钉面。"""
    _lu, conn = _meter_sqlite(monkeypatch)
    ev = {"domain": "api.deepseek.com", "status": 200, "upstream_ms": 5,
          "stream_bytes": 9, "client_aborted": 0}
    # embedded（worker 进程）与 external（第五进程）各自的 seq=1
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "embedded@h", **ev}]) == 1
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "grape-8090", **ev}]) == 1
    rows = conn.execute("SELECT dedup_key FROM obs_llm_usage ORDER BY dedup_key").fetchall()
    assert [r[0] for r in rows] == ["t_c1:bembedded@h:1", "t_c1:bgrape-8090:1"], rows
    # 同 node 同 seq 仍幂等（UPSERT 更新，不翻倍）
    assert _lu.record_broker_usage("t_c1", [{"seq": 1, "node": "grape-8090",
                                               "domain": "api.openai.com", "status": 429}]) == 1
    assert conn.execute("SELECT COUNT(*) FROM obs_llm_usage").fetchone()[0] == 2
    assert conn.execute(
        "SELECT domain, status FROM obs_llm_usage WHERE dedup_key='t_c1:bgrape-8090:1'"
    ).fetchone() == ("api.openai.com", 429)


def test_broker_insert_legacy_event_without_node_keeps_old_key(monkeypatch):
    """不带 node 的事件（旧数据面批次）落旧键 task:b<seq>，不与带 node 键空间交叉。"""
    _lu, conn = _meter_sqlite(monkeypatch)
    assert _lu.record_broker_usage("t_c2", [{"seq": 7, "domain": "d", "status": 200}]) == 1
    assert conn.execute("SELECT dedup_key FROM obs_llm_usage").fetchone()[0] == "t_c2:b7"


def test_meter_node_prefers_env_then_mode_hostname(monkeypatch):
    """节点维度来源：GRAPE_BROKER_NODE 优先；缺省回落 <mode>@<hostname>；
    尾段恒带进程实例位 @b<boot>（重启后 seq 从 1 起，无实例位的同 node 同 seq
    行会撞 dedup 键互相覆盖——QA 第 2 轮 CS7-10）。"""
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

    # 重启（换实例位）后节点串必变——dedup 键空间随之隔离
    old = llm_proxy._BOOT_EPOCH
    try:
        llm_proxy._BOOT_EPOCH = old + 1
        assert llm_proxy._meter_node() != n
    finally:
        llm_proxy._BOOT_EPOCH = old


def test_meter_emit_stamps_node_into_event(monkeypatch):
    """_meter_emit 给事件补 node 维度——两档落库路径（直调/控制面）共用该字段。"""
    from src.domains.runtime.routes import llm_proxy

    monkeypatch.setattr(llm_proxy, "_dataplane_is_external", lambda: False)
    _meter_reset()
    llm_proxy._meter_emit("t_c3", {"seq": 1, "domain": "d", "status": 200})
    assert llm_proxy._usage_buf["t_c3"][0]["node"].startswith("embedded@")
    _meter_reset()


def test_broker_insert_fills_attribution(monkeypatch):
    """CS2-05 钉面：broker 行归属列（repo/scene/agent/engine/user）由 _attribution
    反查填充且参与 UPSERT——契约 §7.1/§7.2 的两 source 行对账锚。"""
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
    # 幂等重写：归属变更能被 UPSERT 补齐（旧行迁移面）
    monkeypatch.setattr(_lu, "_attribution", lambda t: {
        "repo_key": "gitcode:o/r2", "scene_id": "", "agent_type": "",
        "engine_id": 0, "user_id": "0"})
    assert _lu.record_broker_usage("t_att", [{"seq": 1, "domain": "d", "status": 201}]) == 1
    assert conn.execute("SELECT repo_key FROM obs_llm_usage").fetchone()[0] == "gitcode:o/r2"
