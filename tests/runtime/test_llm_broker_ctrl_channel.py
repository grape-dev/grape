"""控制面通道鉴权护栏（节点凭据；ctr1 票退役后）。

spec §C2：控制面唯一鉴权 = `X-Broker-Node-Id` + Bearer node secret +
`X-Broker-Node-Fp`（首绑显式）。钉面：
- 旧 `/resolve` 过渡通道已删除（404）；
- `/resolve-token`、`/usage` 无/错节点凭据 → 401；指纹不符 → 403 + 待确认；
- 鉴权失败不触发凭据组装（不碰 DB 业务链）；
- 成功路径审计带 node_id / key 指纹 / 整票指纹，不含明文 key；
- `/usage` 吊销任务拒收；带节点凭据 + 吊销名单第二道。
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes import llm_broker_control as ctl

_FP = "a" * 64


def _app():
    app = FastAPI()
    app.include_router(ctl.control_router)
    return app


@pytest.fixture()
def nodes_db(monkeypatch):
    """进程内 SQLite 内存库（runtime 域语义），供 llm_broker_nodes 真查。"""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    monkeypatch.setattr(
        "src.kernel.owner_db.db_pair", lambda domain: (conn, lock),
        raising=False)
    from src.domains.runtime import llm_broker_nodes as nodes
    nodes.ensure_table()
    return nodes


@pytest.fixture()
def node_cred(nodes_db):
    node_id, secret = nodes_db.create_node("n_ok", fp_sha256=_FP)
    return node_id, secret


def _nh(node_id, secret, fp=_FP):
    return {"X-Broker-Node-Id": node_id, "Authorization": f"Bearer {secret}",
            "X-Broker-Node-Fp": fp, "X-Broker-Node": node_id}


@pytest.fixture()
def mem_db(monkeypatch):
    """内存库：agent_tasks + 任务票据映射表，足够走成功路径。"""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, user_id INTEGER, repo_key TEXT)")
    conn.commit()
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.Lock(), raising=False)
    return conn


# ===== 旧通道已删 =====

async def test_legacy_resolve_route_removed(node_cred):
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_A"})
        assert r.status_code == 404


# ===== /resolve-token 节点凭据鉴权 =====

async def test_resolve_token_requires_node_credentials(node_cred):
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/resolve-token", json={"token": "x"})
        assert r.status_code == 401
        r = await c.post("/api/runtime/llm-broker/resolve-token", json={"token": "x"},
                        headers=_nh("n_ok", "wrong-secret"))
        assert r.status_code == 401


async def test_resolve_token_fingerprint_mismatch_is_403(node_cred):
    node_id, secret = node_cred
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/resolve-token", json={"token": "x"},
                        headers=_nh(node_id, secret, fp="b" * 64))
        assert r.status_code == 403
        assert r.json().get("error_code") == "NODE_FINGERPRINT_MISMATCH"


async def test_resolve_token_ok_writes_audit_with_fingerprint(
        node_cred, mem_db, monkeypatch):
    node_id, secret = node_cred
    import src.domains.runtime.routes.runtime as rt
    import src.domains.insight.public as insight_pub
    from src.domains.runtime import llm_broker_tokens as tokens
    import src.domains.runtime.llm_broker_revocations as rev

    mem_db.execute("INSERT INTO agent_tasks VALUES ('t_ok', 7, 'repo-x')")
    monkeypatch.setattr(tokens, "lookup_token", lambda t: ("t_ok", "backend"))
    monkeypatch.setattr(rev, "is_revoked", lambda t: False)

    raw_key = "sk-" + "test-key-abcdef0123456789"

    def _fake_assemble(env, task_id, user_id, repo_key, meta=None):
        env["_LLM_API_KEY"] = raw_key
        env["_LLM_BASE_URL"] = "https://api.deepseek.com/v1"
        return None

    monkeypatch.setattr(rt, "_assemble_llm_credentials", _fake_assemble)
    audited = []
    monkeypatch.setattr(insight_pub, "record_broker_ctrl",
                        lambda **kw: audited.append(kw) or True)

    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/resolve-token",
                        json={"token": "rtok-abc"},
                        headers=_nh(node_id, secret))
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["_LLM_API_KEY"] == raw_key
        # 数据面 _resolve_token_via_control_plane 读 task_id 做路径一致性校验；
        # 漏字段 → ticket_task 空 → 每个请求都 403 task_mismatch（实测事故）。
        assert body.get("task_id") == "t_ok", "resolve-token 响应必须回带 task_id"

        assert len(audited) == 1
        a = audited[0]
        assert a["result"] == "ok" and a["node_id"] == node_id
        assert a["key_fp"] == hashlib.sha256(raw_key.encode()).hexdigest()[:8]
        assert raw_key not in str(a), "审计不得落明文 key"
        assert a["ticket_fp"], "审计必须带整票指纹"


# ===== /usage 节点凭据鉴权 =====

async def test_usage_requires_node_credentials(node_cred):
    app = _app()
    payload = {"task_id": "t_u", "events": [{"seq": 1}]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/usage", json=payload)
        assert r.status_code == 401
        node_id, secret = node_cred
        r = await c.post("/api/runtime/llm-broker/usage", json=payload,
                         headers=_nh(node_id, secret, fp="b" * 64))
        assert r.status_code == 403
        assert r.json().get("error_code") == "NODE_FINGERPRINT_MISMATCH"


async def test_usage_ok_and_revoked_task_rejected(node_cred, monkeypatch):
    node_id, secret = node_cred
    import src.domains.insight.public as insight_pub
    import src.domains.runtime.llm_broker_revocations as rev

    revoked = {"t_rev"}
    monkeypatch.setattr(rev, "is_revoked", lambda t: t in revoked)
    written = []
    monkeypatch.setattr(insight_pub, "record_broker_usage",
                        lambda task_id, events: written.append((task_id, events)) or len(events))

    app = _app()
    payload = {"task_id": "t_ok", "events": [{"seq": 1, "node": "n@b1"}]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/usage", json=payload,
                         headers=_nh(node_id, secret))
        assert r.status_code == 200 and r.json() == {"ok": True, "written": 1}
        assert written and written[0][0] == "t_ok"

        # 被吊销任务的用量上报拒收
        r = await c.post("/api/runtime/llm-broker/usage",
                         json={"task_id": "t_rev", "events": [{"seq": 1}]},
                         headers=_nh(node_id, secret))
        assert r.status_code == 200 and r.json()["ok"] is False


async def test_usage_bad_body_is_422(node_cred):
    node_id, secret = node_cred
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/usage",
                         json={"events": [{"seq": 1}]},
                         headers=_nh(node_id, secret))
        assert r.status_code == 422


async def test_node_presence_reports_candidate_and_status(nodes_db):
    """启动自报：未绑定指纹的节点调 /node/presence 即落候选（200 pending），
    不要求成功换票；管理员采纳后变 bound；之后指纹不符仍 403；错凭据 401。"""
    node_id, secret = nodes_db.create_node("n_pending")
    app = _app()
    fp = "c" * 64
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/runtime/llm-broker/node/presence", json={},
                         headers=_nh(node_id, secret, fp=fp))
        assert r.status_code == 200
        assert r.json().get("status") == "pending_fingerprint"
        conn, lock = nodes_db._pair()
        with lock:
            c2 = conn.cursor()
            c2.execute(f"SELECT fp_sha256, pending_fp_sha256 FROM {nodes_db.TABLE} "
                       f"WHERE node_id=?", (node_id,))
            assert c2.fetchone() == ("", fp)
        # 采纳后自报返回 bound
        nodes_db.bind_fingerprint(node_id, fp)
        r = await c.post("/api/runtime/llm-broker/node/presence", json={},
                         headers=_nh(node_id, secret, fp=fp))
        assert r.status_code == 200 and r.json().get("status") == "bound"
        # 绑定后异机指纹 = 403；错 secret = 401
        r = await c.post("/api/runtime/llm-broker/node/presence", json={},
                         headers=_nh(node_id, secret, fp="d" * 64))
        assert r.status_code == 403
        assert r.json().get("error_code") == "NODE_FINGERPRINT_MISMATCH"
        r = await c.post("/api/runtime/llm-broker/node/presence", json={},
                         headers=_nh(node_id, "wrong", fp=fp))
        assert r.status_code == 401


# ===== CS2-04：unknown/expired 回包语义区分（PR #4547 QA 整改）=====

async def test_resolve_token_distinguishes_expired_from_unknown(
        node_cred, mem_db, monkeypatch):
    """expired → revoked:False + reason 'token expired'；unknown → revoked:True。"""
    node_id, secret = node_cred
    from src.domains.runtime import llm_broker_tokens as tokens
    from src.domains.runtime import llm_broker_revocations as rev

    monkeypatch.setattr(rev, "is_revoked", lambda t: False)

    def _expired(t):
        raise tokens.TokenExpiredError("token expired")

    def _unknown(t):
        raise tokens.TokenInvalidError("unknown token")

    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        monkeypatch.setattr(tokens, "lookup_token", _expired)
        r = await c.post("/api/runtime/llm-broker/resolve-token",
                         json={"token": "tok-exp"}, headers=_nh(node_id, secret))
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False and body["revoked"] is False
        assert "expired" in body["reason"]
        assert body["error_code"] == "TOKEN_EXPIRED"

        monkeypatch.setattr(tokens, "lookup_token", _unknown)
        r = await c.post("/api/runtime/llm-broker/resolve-token",
                         json={"token": "tok-unknown"}, headers=_nh(node_id, secret))
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False and body["revoked"] is True
        assert "unknown" in body["reason"]
        assert body["error_code"] == "TOKEN_INVALID"
