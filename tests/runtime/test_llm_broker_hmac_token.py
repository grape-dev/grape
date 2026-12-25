# llm-broker 票据 HMAC 化 + TTL 同源派生回归（阶段 0 spec：docs 2026-11-27 演进文档 §6.1）
#
# 覆盖：
# - 格式：tkh1.<b64u(task_id)>.<b64u(backend)>.<exp>.<sig>；篡改/伪签名/坏格式 → TokenError
# - TTL：同源派生自 RUNTIME_TASK_TIMEOUT + 300（不再独立魔数 3900）
# - 本地验签零 DB：签名有效但 exp 已过 → TokenExpiredError 且不触 DB
# - 吊销权威仍在 DB：本地验签过了但行被 purge → TokenError
# - issue→verify 全链（monkeypatch mgmt public 存取）
import hashlib
import time

import pytest

from src.domains.runtime.agents.sandbox import token as tk


def _fake_db(monkeypatch, rows):
    """替身失效名单（阶段 3 C3 语义）：revoke 落名单、verify/is_revoked 查名单。
    rows = set(task_id)。票行链（mgmt public）已被 C4 停用——不再 mock。"""
    import src.domains.runtime.llm_broker_revocations as rev

    def _revoke(task_id):
        rows.add(task_id)

    def _is_revoked(task_id):
        return task_id in rows

    def _clear(task_id):
        rows.discard(task_id)

    monkeypatch.setattr(rev, "revoke_task", _revoke)
    monkeypatch.setattr(rev, "is_revoked", _is_revoked)
    monkeypatch.setattr(rev, "clear_task", _clear)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "unit-test-secret")
    monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)


def test_token_format_and_roundtrip(monkeypatch):
    rows = set()
    _fake_db(monkeypatch, rows)
    t = tk.issue_proxy_token("task-001", "hermes:4f44e0f2:openai")
    parts = t.split(".")
    assert parts[0] == "tkh1" and len(parts) == 5
    assert tk._b64u_dec(parts[1]) == "task-001"
    assert tk._b64u_dec(parts[2]) == "hermes:4f44e0f2:openai"  # 四段引擎名含冒号必须可编码
    assert tk.verify_proxy_token(t) == ("task-001", "hermes:4f44e0f2:openai")


def test_ttl_derives_from_runtime_task_timeout(monkeypatch):
    assert tk._token_ttl() == 3600 + 300  # 默认值
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
    assert tk._token_ttl() == 7200 + 300  # 调大任务超时票据自动跟涨——不再靠注释维系耦合
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "junk")
    assert tk._token_ttl() == 3900  # 坏配置回默认


def test_issue_expiry_tracks_ttl(monkeypatch):
    rows = set()
    _fake_db(monkeypatch, rows)
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
    before = time.time()
    t = tk.issue_proxy_token("task-002", "hermes")
    exp = int(t.split(".")[3])
    assert before + 7500 - 5 <= exp <= time.time() + 7500  # exp = now + 7200 + 300


def test_tampered_payload_rejected(monkeypatch):
    rows = set()
    _fake_db(monkeypatch, rows)
    t = tk.issue_proxy_token("task-003", "hermes")
    parts = t.split(".")
    # 篡改 task_id 段（签名不再匹配）
    fake_task = tk._b64u("task-999")
    tampered = ".".join([parts[0], fake_task, parts[2], parts[3], parts[4]])
    with pytest.raises(tk.TokenError):
        tk._verify_local(tampered)  # 本地即拒，无需 DB


def test_wrong_secret_rejected(monkeypatch):
    rows = set()
    _fake_db(monkeypatch, rows)
    t = tk.issue_proxy_token("task-004", "hermes")
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "another-secret")
    with pytest.raises(tk.TokenError):
        tk._verify_local(t)


def test_local_expiry_without_db(monkeypatch):
    """签名正确但 exp 已过：TokenExpiredError，且不触 DB 查询。"""
    exp = int(time.time()) - 10
    t = tk._build_token("task-005", "hermes", exp)
    import src.domains.runtime.llm_broker_revocations as rev

    def _boom(_):
        raise AssertionError("expired token must fail before revocation list")
    monkeypatch.setattr(rev, "is_revoked", _boom)
    with pytest.raises(tk.TokenExpiredError):
        tk.verify_proxy_token(t)


def test_bad_format_rejected():
    for bad in ("", "tk_x", "tkh1.only-three", "tkh1.a.b.c.d.e", "randomstring"):
        with pytest.raises(tk.TokenError):
            tk.verify_proxy_token(bad)


def test_revoke_removes_authority(monkeypatch):
    rows = set()
    _fake_db(monkeypatch, rows)
    t = tk.issue_proxy_token("task-006", "hermes")
    assert tk.verify_proxy_token(t) == ("task-006", "hermes")
    tk.revoke_proxy_token("task-006")
    with pytest.raises(tk.TokenError):  # 本地签名仍有效，但 DB 行没了 = 已吊销
        tk.verify_proxy_token(t)


def test_revocation_list_direct_hit(monkeypatch):
    """名单行直接存在（不经 revoke 动作——升级回落链里旧票行 COUNT=0 的等价形态）
    → verify 拒。"""
    rows = set()
    _fake_db(monkeypatch, rows)
    t = tk.issue_proxy_token("task-007", "hermes")
    rows.add("task-007")
    with pytest.raises(tk.TokenError):
        tk.verify_proxy_token(t)
    rows.discard("task-007")
    assert tk.verify_proxy_token(t) == ("task-007", "hermes")  # 清名单即恢复


def test_issue_writes_no_ticket_rows(monkeypatch):
    """C4/V3：签发后 mgmt 票行表零写入——upsert 若被调用即炸。"""
    import src.domains.mgmt.public as mg

    def _no_write(*_a, **_k):
        raise AssertionError("ticket row upsert must not be called (C4)")

    monkeypatch.setattr(mg, "upsert_task_proxy_token", _no_write)
    t = tk.issue_proxy_token("task-008", "hermes")
    assert t.startswith("tkh1.")


# ===== 阶段 3 c 方案（2026-12-16 spec C1/C3）=====

async def test_token_cache_ttl_hit_and_sent_ticket_fp(monkeypatch):
    """凭据缓存命中判据只有 TTL（随机串票据形态多请求复用同一票据）：
    ①TTL 内第二次 resolve 直接吃缓存（不发 HTTP）；②条目存实际票据指纹（诊断位）；
    ③过期后 miss 重拉。"""
    import time as _time
    import hashlib as _hashlib
    import httpx as _hx
    import src.domains.runtime.routes.llm_proxy as lp

    lp._CTRL_CACHE.clear()
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: True)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl-c1")

    calls = {"n": 0}

    class _Resp:
        status_code = 200
        def json(self):
            return {"ok": True, "task_id": "task-c1", "_LLM_API_KEY": "sk-x",
                    "_LLM_BASE_URL": "http://u", "llm_cred_meta": {}}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k):
            calls["n"] += 1
            return _Resp()

    monkeypatch.setattr(_hx, "AsyncClient", _Client)
    out1 = await lp._resolve_token_via_control_plane("tok-c1")
    assert out1["_LLM_API_KEY"] == "sk-x" and calls["n"] == 1
    # TTL 内第二次：吃缓存，不再打控制面
    out2 = await lp._resolve_token_via_control_plane("tok-c1")
    assert out2["_LLM_API_KEY"] == "sk-x" and calls["n"] == 1
    # 条目带实际票据指纹（sha256[:16]）
    th = _hashlib.sha256(b"tok-c1").hexdigest()
    hit = lp._CTRL_CACHE.get(th)
    assert hit and hit[2] == th[:16]
    # 过期 → miss 重拉
    lp._CTRL_CACHE[th] = (_time.time() - lp._CTRL_CACHE_TTL - 1,) + hit[1:]
    await lp._resolve_token_via_control_plane("tok-c1")
    assert calls["n"] == 2
    lp._CTRL_CACHE.clear()


def test_revocations_module_roundtrip():
    """C3 + 架构守护 B1：名单模块写/判/清幂等——真链路直测（db_registry 游标
    + SQLite 方言占位符），禁止 monkeypatch 掉被测函数（旧写法把 `%s` 缺陷
    藏在 lambda 里，套件全绿也测不出单库拓扑 401）。"""
    from src.kernel.session_manager import db as _sdb
    import src.domains.runtime.llm_broker_revocations as rev

    # 真库真表（幂等建表本身就是被测函数之一）
    rev.ensure_table()
    try:
        rev.revoke_task("task-r1")
        assert rev.is_revoked("task-r1") is True
        assert rev.is_revoked("task-r2") is False
        # 幂等：重复吊销不翻倍不报错
        rev.revoke_task("task-r1")
        assert rev.is_revoked("task-r1") is True
        # 清除即恢复（主键删）
        rev.clear_task("task-r1")
        assert rev.is_revoked("task-r1") is False
        # 空参契约
        rev.clear_task("")
        assert rev.is_revoked("") is False
        try:
            rev.revoke_task("")
            raise AssertionError("空 task 吊销必须 ValueError")
        except ValueError:
            pass
    finally:
        # 清理共享库里的测试行（不残留给其他用例）
        rev.clear_task("task-r1")
    _ = _sdb  # session_manager 主库即本用例的落点（单库拓扑 route=local）
