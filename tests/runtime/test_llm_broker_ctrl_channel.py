from __future__ import annotations

import hashlib
import sqlite3
import threading
import time

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes import llm_broker_control as ctl


@pytest.fixture()
def secret(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "ctrl-channel-secret")
    ctl.reset_used_for_tests()
    yield "ctrl-channel-secret"
    ctl.reset_used_for_tests()


def _app():
    app = FastAPI()
    app.include_router(ctl.control_router)
    return app


def _ticket_with_exp(task_id: str, exp: int, nonce: str = "deadbeefdeadbeef") -> str:
    return f"ctr1.{task_id}.{exp}.{nonce}.{ctl._sign(task_id, exp, nonce)}"



def test_ticket_binds_task_object(secret):
    t = ctl.issue_ctrl_ticket("t_A")
    ok, reason = ctl.verify_ctrl_ticket(t, "t_A")
    assert ok and reason == ""
    ok, reason = ctl.verify_ctrl_ticket(t, "t_B")
    assert not ok and reason == "object_mismatch"


def test_ticket_single_use(secret):
    t = ctl.issue_ctrl_ticket("t_A")
    assert ctl.verify_ctrl_ticket(t, "t_A")[0] is True
    ok, reason = ctl.verify_ctrl_ticket(t, "t_A")
    assert not ok and reason == "used"


def test_ticket_expired(secret):
    t = _ticket_with_exp("t_A", int(time.time()) - 60)
    ok, reason = ctl.verify_ctrl_ticket(t, "t_A")
    assert not ok and reason == "expired"


def test_ticket_bad_signature_and_format(secret):
    assert ctl.verify_ctrl_ticket("ctr1.t_A.1.n.sig", "t_A")[1] == "invalid"
    assert ctl.verify_ctrl_ticket("garbage", "t_A")[1] == "invalid"
    assert ctl.verify_ctrl_ticket("ctr1.1796818010.abc", "t_A")[1] == "invalid"


def test_ticket_tampered_task(secret):
    t = ctl.issue_ctrl_ticket("t_A")
    parts = t.split(".")
    parts[1] = "t_B"
    ok, reason = ctl.verify_ctrl_ticket(".".join(parts), "t_B")
    assert not ok and reason == "invalid", "改票面 task 必须验签失败，不能落到 object 比对"


def test_nonce_makes_tickets_unique(secret):
    a = ctl.issue_ctrl_ticket("t_A")
    b = ctl.issue_ctrl_ticket("t_A")
    assert a != b
    assert ctl.verify_ctrl_ticket(a, "t_A")[0]
    assert ctl.verify_ctrl_ticket(b, "t_A")[0], "两张合法票都应可用（不是重放）"


def test_issue_requires_task(secret):
    with pytest.raises(ValueError):
        ctl.issue_ctrl_ticket("")



async def test_resolve_rejects_without_touching_db(secret, monkeypatch):
    import src.kernel.session_manager as sm

    class _Boom:
        def cursor(self):
            raise AssertionError("denied path must not touch DB")

    monkeypatch.setattr(sm, "db", _Boom(), raising=False)

    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_A"})
        assert r.status_code == 401 and "invalid" in r.json()["detail"]

        expired = _ticket_with_exp("t_A", int(time.time()) - 60)
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_A"},
                        headers={"Authorization": f"Bearer {expired}"})
        assert r.status_code == 401 and "expired" in r.json()["detail"]


async def test_resolve_object_mismatch_is_403(secret, monkeypatch):
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = ctl.issue_ctrl_ticket("t_A")
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_B"},
                        headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 403, "对象不符必须是 403，不能与 401 混淆"
        assert "object_mismatch" in r.json()["detail"]


@pytest.fixture()
def mem_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, user_id INTEGER, repo_key TEXT)")
    conn.execute(
        "CREATE TABLE grape_t_task_proxy_tokens ("
        "row_id TEXT, task_id TEXT, token_hash TEXT, backend_name TEXT, expires_at TEXT)")
    conn.commit()
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.Lock(), raising=False)
    return conn


async def test_resolve_ok_writes_audit_with_fingerprint(secret, mem_db, monkeypatch):
    import src.domains.runtime.routes.runtime as rt
    import src.domains.insight.public as insight_pub

    mem_db.execute("INSERT INTO agent_tasks VALUES ('t_ok', 7, 'repo-x')")
    import src.domains.runtime.llm_broker_revocations as rev
    revoked: set = set()
    monkeypatch.setattr(rev, "is_revoked", lambda t: t in revoked)
    monkeypatch.setattr(rev, "ensure_table", lambda conn=None: True)

    def _fake_assemble(env, task_id, user_id, repo_key):
        env["_LLM_API_KEY"] = "sk-real-secret-value"
        env["_LLM_BASE_URL"] = "https://api.deepseek.com/v1"
        return None

    monkeypatch.setattr(rt, "_assemble_llm_credentials", _fake_assemble)
    audited = []
    monkeypatch.setattr(insight_pub, "record_broker_ctrl",
                        lambda **kw: audited.append(kw) or True)

    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = ctl.issue_ctrl_ticket("t_ok")
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_ok"},
                        headers={"Authorization": f"Bearer {t}", "X-Broker-Node": "broker-7"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["_LLM_API_KEY"] == "sk-real-secret-value"

        assert len(audited) == 1
        a = audited[0]
        assert a["result"] == "ok" and a["node_id"] == "broker-7"
        assert a["key_fp"] == hashlib.sha256(b"sk-real-secret-value").hexdigest()[:8]
        assert "sk-real-secret-value" not in str(a), "审计不得落明文 key"
        assert a["ticket_fp"], "审计必须带整票指纹（一次性覆盖率指标依赖它）"

        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_ok"},
                        headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 401 and "used" in r.json()["detail"]


async def test_resolve_revoked_kept_in_stage1(secret, mem_db, monkeypatch):
    import src.domains.insight.public as insight_pub

    mem_db.execute("INSERT INTO agent_tasks VALUES ('t_v', 1, '')")
    mem_db.commit()
    import src.domains.runtime.llm_broker_revocations as rev
    monkeypatch.setattr(rev, "is_revoked", lambda t: True)
    monkeypatch.setattr(rev, "ensure_table", lambda conn=None: True)
    audited = []
    monkeypatch.setattr(insight_pub, "record_broker_ctrl",
                        lambda **kw: audited.append(kw) or True)

    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = ctl.issue_ctrl_ticket("t_v")
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_v"},
                        headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 200
        assert r.json()["revoked"] is True
        assert audited and audited[0]["result"] == "revoked"


async def test_denied_is_audited(secret, monkeypatch):
    import src.domains.insight.public as insight_pub

    audited = []
    monkeypatch.setattr(insight_pub, "record_broker_ctrl",
                        lambda **kw: audited.append(kw) or True)
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/runtime/llm-broker/resolve", params={"task_id": "t_x"})
        assert r.status_code == 401
    assert audited and audited[0]["result"] == "denied"
