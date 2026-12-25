"""每节点通道凭据回归（random-token spec §C2/C3）。

真链路直测：真建表 + 真函数 + 真游标（架构守护 B1：禁 monkeypatch 掉
require_node_auth——替身会藏 SQL 方言缺陷）。钉面：
- 签发 show-once：库里只有 sha256，明文 secret 无法二次获取；
- 凭据错/节点禁用 → 拒（不区分原因，anti-enumeration）；
- 指纹不符 → 独立原因（fingerprint_mismatch，管理员待确认信号）；
- fp_exempt 免检节点凭据仍鉴权；
- last_seen_at 随真实鉴权顺带更新（不新建心跳）。
"""

from __future__ import annotations

import threading

import pytest

from src.kernel import db_registry
from src.kernel import session_manager as sm


@pytest.fixture()
def nodes_db(monkeypatch):
    """进程内 SQLite 内存库（runtime 域语义），供 llm_broker_nodes 真查。"""
    import sqlite3
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    monkeypatch.setattr(
        "src.kernel.owner_db.db_pair", lambda domain: (conn, lock),
        raising=False)
    from src.domains.runtime import llm_broker_nodes as nodes
    nodes.ensure_table()
    return nodes


def test_create_show_once_secret_not_stored_plaintext(nodes_db):
    node_id, secret = nodes_db.create_node("n1", fp_sha256="f" * 64)
    assert secret and len(secret) >= 40
    from src.domains.runtime import llm_broker_tokens
    conn, lock = nodes_db._pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT secret_sha256, enabled FROM {nodes_db.TABLE} WHERE node_id=?", ("n1",))
        row = c.fetchone()
    assert row and row[1] == 1
    # 库里只有 hash：明文 secret 与 hash 不同
    assert row[0] != secret
    import hashlib
    assert row[0] == hashlib.sha256(secret.encode()).hexdigest()
    # 重复创建拒绝（轮换替代）
    with pytest.raises(ValueError):
        nodes_db.create_node("n1", fp_sha256="f" * 64)


def test_require_node_auth_good_and_fingerprint(nodes_db):
    _, secret = nodes_db.create_node("n2", fp_sha256="a" * 64)
    # 凭据对 + 指纹对 → ok，last_seen 更新
    ok, reason = nodes_db.require_node_auth("n2", secret, "a" * 64)
    assert ok is True and reason == ""
    conn, lock = nodes_db._pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT last_seen_at FROM {nodes_db.TABLE} WHERE node_id=?", ("n2",))
        assert c.fetchone()[0]  # 真实请求即活性，顺带写


def test_require_node_auth_wrong_secret_and_disabled(nodes_db):
    _, secret = nodes_db.create_node("n3", fp_sha256="b" * 64)
    # 凭据错 → 拒；节点不存在 → 同因（anti-enumeration）
    ok, reason = nodes_db.require_node_auth("n3", "wrong", "b" * 64)
    assert ok is False and reason == "unknown_or_disabled"
    ok, reason = nodes_db.require_node_auth("nX", secret, "b" * 64)
    assert ok is False and reason == "unknown_or_disabled"
    # 禁用后好凭据也拒
    nodes_db.set_enabled("n3", False)
    ok, reason = nodes_db.require_node_auth("n3", secret, "b" * 64)
    assert ok is False and reason == "unknown_or_disabled"


def test_require_node_auth_fingerprint_mismatch_is_distinct(nodes_db):
    """指纹不符 = 独立原因（管理台待确认信号），不与凭据错混报。"""
    _, secret = nodes_db.create_node("n4", fp_sha256="c" * 64)
    ok, reason = nodes_db.require_node_auth("n4", secret, "d" * 64)
    assert ok is False and reason == "fingerprint_mismatch"
    # 缺指纹头 = 不符（首绑显式的反面：没带不算通过）
    ok, reason = nodes_db.require_node_auth("n4", secret, "")
    assert ok is False and reason == "fingerprint_mismatch"
    # 管理员确认绑新指纹后放行
    assert nodes_db.bind_fingerprint("n4", "d" * 64) is True
    ok, reason = nodes_db.require_node_auth("n4", secret, "d" * 64)
    assert ok is True


def test_fp_exempt_skips_fingerprint_but_keeps_credential(nodes_db):
    """容器无稳定指纹：免检跳过指纹校验，凭据仍必须对。"""
    _, secret = nodes_db.create_node("n5", fp_exempt=True)
    ok, _ = nodes_db.require_node_auth("n5", secret, "")
    assert ok is True
    ok, reason = nodes_db.require_node_auth("n5", "wrong", "")
    assert ok is False and reason == "unknown_or_disabled"


def test_auto_candidate_fp_pending_then_adopt(nodes_db):
    """留空指纹=首次来访自动采集候选（SSH first-use 式）：
    候选只记录不信任（仍 403），管理台采纳后才绑定生效；免指纹除外。"""
    _, secret = nodes_db.create_node("n7")
    conn, lock = nodes_db._pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT fp_sha256, pending_fp_sha256 FROM {nodes_db.TABLE} "
                  f"WHERE node_id=?", ("n7",))
        assert c.fetchone() == ("", ""), "初始=待首次采集"
    fp = "9" * 64
    ok, reason = nodes_db.require_node_auth("n7", secret, fp)
    assert ok is False and reason == "fingerprint_pending"
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT fp_sha256, pending_fp_sha256 FROM {nodes_db.TABLE} "
                  f"WHERE node_id=?", ("n7",))
        assert c.fetchone() == ("", fp), "候选入列但不绑定"
    # 未确认前反复来仍拒（绝不自动放行）
    ok, reason = nodes_db.require_node_auth("n7", secret, fp)
    assert ok is False and reason == "fingerprint_pending"
    # 管理台一键采纳（绑候选）→ 清除候选、放行
    assert nodes_db.bind_fingerprint("n7", fp) is True
    ok, reason = nodes_db.require_node_auth("n7", secret, fp)
    assert ok is True and reason == ""
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT fp_sha256, pending_fp_sha256 FROM {nodes_db.TABLE} "
                  f"WHERE node_id=?", ("n7",))
        assert c.fetchone() == (fp, "")
    # 采纳后异机指纹仍拒
    ok, reason = nodes_db.require_node_auth("n7", secret, "8" * 64)
    assert ok is False and reason == "fingerprint_mismatch"
    # 缺指纹头仍拒
    ok, reason = nodes_db.require_node_auth("n7", secret, "")
    assert ok is False and reason == "fingerprint_mismatch"


def test_rotate_invalidates_old_secret(nodes_db):
    node_id, secret_old = nodes_db.create_node("n6", fp_sha256="e" * 64)
    out = nodes_db.rotate_node("n6")
    _, secret_new = out
    assert secret_new != secret_old
    ok, _ = nodes_db.require_node_auth("n6", secret_old, "e" * 64)
    assert ok is False, "旧凭据轮换后即刻失效"
    ok, _ = nodes_db.require_node_auth("n6", secret_new, "e" * 64)
    assert ok is True


def test_compute_fingerprint_stable():
    fp1 = nodes_db_module().compute_fingerprint("machine-A")
    fp2 = nodes_db_module().compute_fingerprint("machine-A")
    assert fp1 == fp2 and len(fp1) == 64
    assert fp1 != nodes_db_module().compute_fingerprint("machine-B")


def nodes_db_module():
    from src.domains.runtime import llm_broker_nodes
    return llm_broker_nodes


def test_node_readiness_counts_and_gate(nodes_db):
    """就绪节点=启用、指纹已确认（绑定或免检）且心跳在线；待采集/待确认/离线不算。"""
    _, secret = nodes_db.create_node("n_ready")  # 未绑定 → pending
    assert nodes_db.has_ready_node() is False
    assert nodes_db.node_readiness_counts() == {"total": 1, "ready": 0, "pending": 1}
    # 首次来访只记候选并更新 last_seen_at（仍不算 ready）
    ok, reason = nodes_db.require_node_auth("n_ready", secret, "a" * 64)
    assert ok is False and reason == "fingerprint_pending"
    nodes_db.bind_fingerprint("n_ready", "a" * 64)
    assert nodes_db.has_ready_node() is True
    assert nodes_db.node_readiness_counts() == {"total": 1, "ready": 1, "pending": 0}
    _, exempt_secret = nodes_db.create_node("n_exempt", fp_exempt=True)
    assert nodes_db.require_node_auth("n_exempt", exempt_secret, "")[0] is True
    assert nodes_db.node_readiness_counts() == {"total": 2, "ready": 2, "pending": 0}
    nodes_db.set_enabled("n_ready", False)
    assert nodes_db.node_readiness_counts()["ready"] == 1  # exempt still ready


def test_node_offline_after_heartbeat_threshold(nodes_db, monkeypatch):
    """已绑定指纹但心跳过期（离线）的节点不得算就绪。"""
    import time as _time
    import datetime as _dt

    _, secret = nodes_db.create_node("n_off", fp_sha256="b" * 64)
    assert nodes_db.require_node_auth("n_off", secret, "b" * 64)[0] is True
    assert nodes_db.node_readiness_counts()["ready"] == 1
    old = _dt.datetime.utcfromtimestamp(
        _time.time() - nodes_db.NODE_OFFLINE_AFTER_S - 60
    ).strftime("%Y-%m-%d %H:%M:%S")
    conn, lock = nodes_db._pair()
    with lock:
        conn.cursor().execute(
            f"UPDATE {nodes_db.TABLE} SET last_seen_at=? WHERE node_id=?",
            (old, "n_off"))
        conn.commit()
    assert nodes_db.node_readiness_counts()["ready"] == 0
    assert nodes_db.has_ready_node() is False
    assert nodes_db.is_node_online(old) is False
    assert nodes_db.is_node_online(_dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")) is True


def test_node_presence_audited_and_online_flag(nodes_db, monkeypatch):
    """presence 401/403/pending/ok 全落审计；管理台列表带 online 状态。"""
    from src.domains.runtime.routes import llm_broker_control as ctrl
    audited = []
    monkeypatch.setattr(
        "src.domains.insight.public.record_broker_ctrl",
        lambda **kw: audited.append(kw) or True)
    node_id, secret = nodes_db.create_node("n_audit", fp_sha256="c" * 64)
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    import asyncio
    app = FastAPI()
    app.include_router(ctrl.control_router)

    async def _run():
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://t") as c:
            h = {"X-Broker-Node-Id": node_id, "Authorization": f"Bearer {secret}",
                 "X-Broker-Node-Fp": "c" * 64}
            r = await c.post("/api/runtime/llm-broker/node/presence", json={}, headers=h)
            assert r.status_code == 200 and r.json().get("status") == "bound"
            r = await c.post("/api/runtime/llm-broker/node/presence", json={})
            assert r.status_code == 401
            r = await c.post("/api/runtime/llm-broker/node/presence", json={},
                             headers={**h, "X-Broker-Node-Fp": "d" * 64})
            assert r.status_code == 403
    asyncio.run(_run())
    results = [a.get("result") for a in audited]
    assert "ok" in results and "denied" in results
    assert all(a.get("node_id") == node_id for a in audited if a.get("result") == "ok")
    assert any(a.get("http_status") == 401 for a in audited)
    assert any(a.get("http_status") == 403 for a in audited)
