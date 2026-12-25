from __future__ import annotations

import inspect



def test_node_write_endpoints_are_audited():
    from src.domains.mgmt.routes import llm_broker_admin as api
    src = inspect.getsource(api)
    for action in ("create", "rotate", "revoke", "enable",
                   "bind_fingerprint", "fp_exempt"):
        assert f'_node_op_audit(user, request, "{action}"' in src, \
            f"节点 {action} 操作未走 _node_op_audit（审计缺失）"
    assert '"llm_broker_node_{action}"' in inspect.getsource(api._node_op_audit), \
        "审计动作名模板缺失"
    audit_src = inspect.getsource(api._node_op_audit)
    log_lines = [l for l in audit_src.splitlines() if "log_audit(" in l or "detail=" in l]
    assert log_lines, "_node_op_audit 未调用 log_audit"
    assert not any("secret" in l for l in log_lines), "审计调用行出现 secret 字段"


def test_ctrl_audit_reads_node_id_header():
    from src.domains.runtime.routes import llm_broker_control as ctrl
    src = inspect.getsource(ctrl._audit)
    assert 'x-broker-node-id' in src, "审计 node 维度未读新头 x-broker-node-id"



def test_purge_expired_is_wired_into_obs_rollup():
    from src.api import main as api_main
    src = inspect.getsource(api_main)
    assert "purge_expired" in src, \
        "llm_broker_tokens.purge_expired 未接入 obs_rollup 巡检（A7：表会单调增长）"
    assert "llm_broker_tokens" in src



async def test_sanitize_upstream_body_redact_failure_drops_body(monkeypatch):
    from src.domains.runtime.routes import llm_proxy as lp
    from src.domains.runtime.engine import log_redaction as lr

    def _boom(text, engine):
        raise RuntimeError("redact engine broken")

    monkeypatch.setattr(lp, "redact_text", _boom)
    out = lp._sanitize_upstream_body(b"error: real key sk-live-abc123 here", "sk-live-abc123")
    assert out == "[redact-unavailable: body dropped]", \
        f"脱敏失败必须整段丢弃，实际输出: {out!r}"
    assert "sk-live-abc123" not in out



async def test_endpoint_snapshot_survives_stream_release_and_expires_ttl(monkeypatch):
    import time as _time
    from src.domains.runtime.routes import llm_proxy as lp

    monkeypatch.setattr(lp, "_TASK_ENDPOINTS", {})
    monkeypatch.setattr(lp, "_TASK_ENDPOINTS_EXP", {})
    monkeypatch.setattr(lp, "_TASK_STREAMS", {})
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: True)
    task = "t_race_test"
    assert lp._pin_task_endpoints(task, [("GET", "models/config")]) == [("GET", "models/config")]
    lp._TASK_STREAMS[task] = 2
    lp._TASK_STREAMS[task] = lp._TASK_STREAMS[task] - 1
    assert task in lp._TASK_ENDPOINTS, "流结束不得清任务快照"
    lp._release_task_endpoints(task)
    assert task not in lp._TASK_ENDPOINTS
    monkeypatch.setattr(lp, "_ENDPOINT_SNAPSHOT_TTL_S", 0.01)
    lp._pin_task_endpoints(task, [("GET", "models/config")])
    _time.sleep(0.02)
    assert await lp._task_endpoint_extra(task) == [], "TTL 过期后外部形态只回代码底座"
    assert task not in lp._TASK_ENDPOINTS



async def test_expired_ticket_maps_to_401_not_502(monkeypatch):
    import httpx as _hx
    from src.domains.runtime.routes import llm_proxy as lp

    lp._CTRL_CACHE.clear()
    monkeypatch.setattr(lp, "_NODE_RETIRED", False)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl-x")

    class _Resp:
        status_code = 200
        def __init__(self, body): self._body = body
        def json(self): return self._body
    bodies = iter([
        {"ok": False, "revoked": False, "reason": "token expired",
         "error_code": "TOKEN_EXPIRED"},
        {"ok": False, "revoked": True, "reason": "token unknown",
         "error_code": "TOKEN_INVALID"},
        {"ok": False, "revoked": False, "reason": "llm credential unavailable",
         "error_code": "CREDENTIAL_UNAVAILABLE"},
    ])

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k):
            return _Resp(next(bodies))

    monkeypatch.setattr(_hx, "AsyncClient", _Client)
    expired = await lp._resolve_token_via_control_plane("tok-exp")
    assert expired["status"] == 401 and expired["error_code"] == "TOKEN_EXPIRED"
    invalid = await lp._resolve_token_via_control_plane("tok-invalid")
    assert invalid["status"] == 401 and invalid["error_code"] == "TOKEN_INVALID"
    nocred = await lp._resolve_token_via_control_plane("tok-nocred")
    assert nocred["status"] == 502 and nocred["error_code"] == "CREDENTIAL_UNAVAILABLE"



def test_purge_expired_uses_select_then_delete(monkeypatch):
    import inspect
    import sqlite3
    import threading
    import time as _time
    from src.domains.runtime import llm_broker_tokens as tokens

    src = inspect.getsource(tokens.purge_expired)
    assert "IN (SELECT" not in src and "IN(" not in src, \
        "同表 IN 子查询会在 MySQL 触发 1093/1235"
    assert "SELECT token_hash" in src and "executemany" in src
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    monkeypatch.setattr("src.kernel.owner_db.db_pair",
                        lambda domain: (conn, lock), raising=False)
    tokens.ensure_table()
    old = int(_time.time()) - 48 * 3600
    new = int(_time.time())
    conn.execute(
        f"INSERT INTO {tokens.TABLE} (token_hash, task_id, backend, exp) VALUES (?,?,?,?)",
        ("h_old", "t_old", "worker", old))
    conn.execute(
        f"INSERT INTO {tokens.TABLE} (token_hash, task_id, backend, exp) VALUES (?,?,?,?)",
        ("h_new", "t_new", "worker", new))
    conn.commit()
    assert tokens.purge_expired(keep_hours=24, batch=1) == 1
    left = [r[0] for r in conn.execute(
        f"SELECT token_hash FROM {tokens.TABLE}").fetchall()]
    assert left == ["h_new"]



def test_pending_fp_migration_version_unique_and_ordered():
    from src.api import db_setup as ds
    by_name = {m.name: m for m in ds._MIGRATIONS}
    pend = by_name["llm-broker-nodes-pending-fingerprint-column"]
    nodes = by_name["llm-broker-nodes-table"]
    events = by_name["issue7715-events-pr-number-ledger"]
    assert pend.version == "202612250007"
    assert pend.version != events.version
    assert pend.version > nodes.version



async def test_lookup_token_error_types():
    from src.domains.runtime import llm_broker_tokens as tokens

    assert issubclass(tokens.TokenError, LookupError)
    assert issubclass(tokens.TokenInvalidError, tokens.TokenError)
    assert issubclass(tokens.TokenExpiredError, tokens.TokenError)
    assert issubclass(tokens.TokenStoreError, tokens.TokenError)


async def test_proxy_reject_does_not_leak_store_error_detail(monkeypatch):
    from src.domains.runtime import llm_broker_tokens as tokens
    from src.domains.runtime.routes import llm_proxy as lp

    def _store_error(t):
        raise tokens.TokenStoreError("token lookup failed: pymysql OperationalError (1045) secret detail")

    monkeypatch.setattr(tokens, "lookup_token", _store_error)
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: False)
    monkeypatch.setattr(lp, "_dataplane_process", lambda: True)
    import asyncio
    from fastapi import Request
    scope = {"type": "http", "method": "POST", "path": "/",
             "headers": [(b"authorization", b"Bearer tok-x")],
             "query_string": b""}
    req = Request(scope)
    resp = await asyncio.wait_for(
        lp.llm_proxy_forward("t_x", "chat/completions", req), timeout=10)
    assert resp.status_code == 503
    body = resp.body.decode()
    assert "OperationalError" not in body and "pymysql" not in body, \
        f"DB 异常细节泄漏给沙箱: {body!r}"


async def test_embedded_lookup_token_runs_off_event_loop(monkeypatch):
    import asyncio
    import threading
    from fastapi import Request
    from src.domains.runtime import llm_broker_tokens as tokens
    from src.domains.runtime.routes import llm_proxy as lp

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def _lookup(_token):
        seen.append(threading.get_ident())
        return ("t_ticket_other", "api.deepseek.com")

    monkeypatch.setattr(tokens, "lookup_token", _lookup)
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: False)
    monkeypatch.setattr(lp, "_dataplane_process", lambda: True)
    scope = {"type": "http", "method": "POST", "path": "/",
             "headers": [(b"authorization", b"Bearer tk_x")],
             "query_string": b""}
    resp = await asyncio.wait_for(
        lp.llm_proxy_forward("t_path", "chat/completions", Request(scope)),
        timeout=10)
    assert resp.status_code == 403
    assert seen and seen[0] != loop_thread, "lookup_token 在事件循环线程内同步执行"


async def test_wrong_door_settings_read_runs_off_event_loop(monkeypatch):
    import asyncio
    import threading
    from fastapi import Request
    from fastapi.responses import JSONResponse
    from src.domains.runtime import llm_broker_settings as lbs
    from src.domains.runtime.routes import llm_proxy as lp

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def _settings(*_a, **_k):
        seen.append(threading.get_ident())
        return {"mode": "external"}

    monkeypatch.setattr(lbs, "get_settings", _settings)
    monkeypatch.setattr(lp, "_dataplane_process", lambda: False)
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: False)
    monkeypatch.setattr(lp, "_wrong_door_response",
                        lambda _token, _request: JSONResponse(
                            status_code=410, content={"code": "wrong_door"}))
    scope = {"type": "http", "method": "POST", "path": "/",
             "headers": [(b"authorization", b"Bearer tk_x")],
             "query_string": b""}
    resp = await asyncio.wait_for(
        lp.llm_proxy_forward("t_path", "chat/completions", Request(scope)),
        timeout=10)
    assert resp.status_code == 410
    assert seen and seen[0] != loop_thread, "get_settings 在事件循环线程内同步执行"


def test_broker_node_alert_counts_aggregates_audit_rows(monkeypatch):
    import sqlite3
    import threading
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    conn.execute(
        "CREATE TABLE grape_t_obs_broker_ctrl (id TEXT, ts TEXT, task_id TEXT, "
        "node_id TEXT, result TEXT, ticket_fp TEXT, key_fp TEXT, remote_ip TEXT, "
        "http_status INTEGER)")
    conn.executemany(
        "INSERT INTO grape_t_obs_broker_ctrl VALUES (?,?,?,?,?,?,?,?,?)",
        [("1", "t", "", "n1", "denied", "", "", "", 401),
         ("2", "t", "", "n1", "pending", "", "", "", 200),
         ("3", "t", "", "n2", "denied", "", "", "", 403),
         ("4", "t", "", "n2", "ok", "", "", "", 200)])
    conn.commit()
    monkeypatch.setattr("src.kernel.owner_db.db_pair",
                        lambda domain: (conn, lock), raising=False)
    from src.domains.insight.public import broker_node_alert_counts
    counts = broker_node_alert_counts()
    assert counts["n1"]["total"] == 2 and counts["n1"]["by_result"]["denied"] == 1
    assert counts["n2"]["total"] == 1 and counts["n2"]["by_result"]["denied"] == 1


def test_node_retire_clears_ctrl_cache_and_blocks_requests(monkeypatch):
    import asyncio
    from src.domains.runtime.routes import llm_proxy as lp

    monkeypatch.setattr(lp, "_NODE_RETIRED", False)
    monkeypatch.setattr(lp, "_NODE_RETIRED_REASON", "")
    lp._CTRL_CACHE.clear()
    lp._cache_put("h1", {"_LLM_API_KEY": "sk-x", "task_id": "t-r"}, "fp")
    assert lp._CTRL_CACHE
    lp._retire_dataplane_node("presence rejected (unauthorized)")
    assert not lp._CTRL_CACHE, "节点退役必须清空已缓存凭据"
    out = asyncio.run(lp._resolve_token_via_control_plane("tok-any"))
    assert out["status"] == 401 and out.get("error_code") == "NODE_RETIRED"
    lp._reinstate_dataplane_node()
    out2 = asyncio.run(lp._resolve_token_via_control_plane("tok-any"))
    assert out2.get("error_code") != "NODE_RETIRED"
