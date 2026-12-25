"""形态配置表 + 管理 API 的护栏用例（阶段 1 P4，2026-12-09）。

要点：
- 表是唯一权威：改表后 resolve_target 5s 内（测试里 force）生效；
- external 没 URL 必须被拒签（不是默认回退）；
- 表在而行空 → missing_row（fail-closed）；表缺失 → 回退 env 并发告警；
- 管理 API：external 缺 URL 返回 400，且**失败也落审计**；secret 永不回显。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime import llm_broker_settings as s


@pytest.fixture(autouse=True)
def _ready_node(monkeypatch):
    """默认放行签票闸门（节点就绪）；闸门自身用例里再覆盖为 False。"""
    import src.domains.runtime.llm_broker_nodes as nodes
    monkeypatch.setattr(nodes, "has_ready_node", lambda: True)


@pytest.fixture()
def memdb(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.Lock(), raising=False)
    s.invalidate_cache()
    yield conn
    s.invalidate_cache()


def test_ensure_seeds_off_default(memdb):
    """P1 默认 off（spec §A2-2）：合码零行为翻转，直连透传；P2 另提单翻 embedded。"""
    assert s.ensure_table() is True
    cur = s.get_settings(force=True)
    assert cur["mode"] == "off" and cur["broker_url"] == ""
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert (mode, target, reason) == ("off", "", "off")


def test_switch_to_external_takes_effect(memdb):
    s.ensure_table()
    out = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert out["mode"] == "external" and out["version"] == 2
    # 任务带 server_url：按任务自己的地址派生（这台实例既有 EIP 任务也有 LAN 任务）
    mode, target, reason = s.resolve_target("http://broker.example.test:8090")
    assert mode == "external" and target == "http://broker.example.test:8090/llm-gw" and reason == ""
    mode, target, reason = s.resolve_target("http://127.0.0.1:8090/")
    assert target == "http://127.0.0.1:8090/llm-gw", "尾斜杠要归一"
    # 任务没带 server_url：回落设置里的全局入口
    mode, target, reason = s.resolve_target("")
    assert target == "https://main.example.com/llm-gw" and reason == ""


def test_external_requires_url(memdb):
    s.ensure_table()
    with pytest.raises(ValueError):
        s.update_settings("external", "", "admin")
    with pytest.raises(ValueError):
        s.update_settings("external", "ftp://x", "admin")
    with pytest.raises(ValueError):
        s.update_settings("bogus", "", "admin")


def test_external_refuses_signing_without_confirmed_node(memdb, monkeypatch):
    """external 签票前闸门：没有就绪节点（启用+指纹确认/免检）→ 拒签，
    连中转 URL 都不下发（沙箱不会先发请求到未确认机器）。"""
    import src.domains.runtime.llm_broker_nodes as nodes
    s.ensure_table()
    s.update_settings("external", "https://main.example.com", "admin")
    monkeypatch.setattr(nodes, "has_ready_node", lambda: False)
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert mode == "external" and target == "" and reason == "external_node_unconfirmed"


def test_off_mode_refuses(memdb):
    s.ensure_table()
    s.update_settings("off", "", "admin")
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert reason == "off"


def test_missing_row_is_fail_closed(memdb):
    s.ensure_table()
    memdb.execute(f"DELETE FROM {s.TABLE}")
    memdb.commit()
    s.invalidate_cache()
    # 行缺失后会自动补种一次（全新库路径），补种成功即回到 embedded；
    # 若要构造「补种也失败」，直接删表并把补种失败注入。
    cur = s.get_settings(force=True)
    assert cur["mode"] == "off", "空表应自动补种默认行（P1 seed=off），而不是拒签全站"

    s.invalidate_cache()
    s._seed_attempted = True  # 关掉补种，模拟补种失败
    memdb.execute(f"DELETE FROM {s.TABLE}")
    memdb.commit()
    s.invalidate_cache()
    cur = s.get_settings(force=True)
    assert cur.get("missing_row") is True
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert reason == "missing_row", "行缺失必须 fail-closed"


def test_missing_table_falls_back_to_env(memdb, monkeypatch):
    # 未建表：回退 env（升级瞬间不阻断）
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "embedded")
    s.invalidate_cache()
    cur = s.get_settings(force=True)
    assert cur.get("missing_table") is True
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert mode == "embedded" and target == "https://main.example.com" and reason == ""


def test_cache_is_used_until_invalidated(memdb):
    s.ensure_table()  # seed=off（P1）
    s.get_settings(force=True)
    # 直接改库（绕过 update_settings 的 invalidate）→ 缓存期内读不到
    memdb.execute(f"UPDATE {s.TABLE} SET mode='embedded' WHERE id=?", (s.ROW_ID,))
    memdb.commit()
    assert s.get_settings()["mode"] == "off"
    assert s.get_settings(force=True)["mode"] == "embedded"


# ===== 管理 API =====

def _admin_app():
    from src.api.deps import require_admin
    from src.domains.mgmt.routes import llm_broker_admin as api

    app = FastAPI()
    app.include_router(api.router)  # 路由自带 /api/admin/llm-broker 前缀
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "username": "root",
                                                       "token_type": "admin"}
    return app


async def test_api_put_validates_and_audits_failure(memdb, monkeypatch):
    import src.domains.mgmt.auth.audit as audit
    import src.domains.mgmt.routes.llm_broker_admin as api

    s.ensure_table()
    rows = []
    monkeypatch.setattr(audit, "log_audit", lambda et, **kw: rows.append((et, kw)))

    app = _admin_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.put("/api/admin/llm-broker",
                        json={"mode": "external", "broker_url": ""})
        assert r.status_code == 400
        assert rows and rows[-1][1]["detail"]["result"] == "rejected", "失败必须留审计"

        r = await c.put("/api/admin/llm-broker",
                        json={"mode": "external", "broker_url": "https://h/llm-gw"})
        assert r.status_code == 200
        assert rows[-1][1]["detail"]["result"] == "ok"
        assert rows[-1][1]["detail"]["after"]["mode"] == "external"


async def test_api_get_never_leaks_secret(memdb, monkeypatch):
    import src.domains.mgmt.routes.llm_broker_admin as api

    s.ensure_table()
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "super-secret-value")
    app = _admin_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/admin/llm-broker")
        assert r.status_code == 200
        body = r.json()
        assert body["secret_configured"] is True
        assert "super-secret-value" not in r.text, "secret 值绝不出现在响应里"

# ===== 前缀 DB 化（2026-12-15，双前缀共存切换）=====

def test_dataplane_path_resolution_order(memdb):
    """行内前缀 → 默认 /llm-gw；非法值视同未配置回落默认（签票不猜也不炸）。"""
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    cur = s.get_settings(force=True)
    assert cur["dataplane_path"] == "/llm-gw-r"
    assert s.resolve_dataplane_path(cur) == "/llm-gw-r"
    # 空 → 默认
    assert s.resolve_dataplane_path({"dataplane_path": ""}) == "/llm-gw"
    assert s.resolve_dataplane_path({}) == "/llm-gw"
    # 非法形态回落默认（行内值本不该能写进去，读序防御）
    assert s.resolve_dataplane_path({"dataplane_path": "no-slash"}) == "/llm-gw"


def test_resolve_target_uses_dataplane_path(memdb):
    """签票链拼前缀取自 DB 行——切前缀=改 DB 值，nginx 零操作。"""
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    mode, target, reason = s.resolve_target("http://127.0.0.1:8090")
    assert (mode, reason) == ("external", "")
    assert target == "http://127.0.0.1:8090/llm-gw-r", target
    # 清空回落默认前缀（存量实例行为不变）
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="")
    s.invalidate_cache()
    _, target, _ = s.resolve_target("http://127.0.0.1:8090")
    assert target == "http://127.0.0.1:8090/llm-gw"


def test_update_settings_validates_path(memdb):
    """非法前缀显式拒绝（fail-closed）；空串=清空回落；None=不动。"""
    import pytest
    with pytest.raises(ValueError):
        s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                          dataplane_path="no-slash")
    with pytest.raises(ValueError):
        s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                          dataplane_path="/llm gw")
    # None → 不动现有值
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["dataplane_path"] == "/llm-gw-r", "不提交该字段时前缀不被清空"
    # 空串 → 清空
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                             dataplane_path="")
    assert cur["dataplane_path"] == ""


# ===== 兜底入口 origin 化：前缀单一来源，两字段不脱钩（2026-12-15）=====

def test_fallback_entry_appends_path_prefix(memdb):
    """无 server_url 的任务走 broker_url 兜底：origin + 当前前缀。"""
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    mode, target, reason = s.resolve_target("")
    assert (mode, reason) == ("external", "")
    assert target == "https://main.example.com/llm-gw-r", target
    # 切前缀后兜底入口自动跟随
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw")
    s.invalidate_cache()
    _, target, _ = s.resolve_target("")
    assert target == "https://main.example.com/llm-gw", target


def test_legacy_broker_url_with_prefix_tail_is_stripped(memdb):
    """存量 broker_url 带旧尾前缀（https://main/llm-gw）：读侧剥掉再拼当前前缀。

    memdb fixture 只 patch session_manager；_conn() 走 owner_db 另一条连接，
    直接 UPDATE 会写到别处。改用 update_settings 写存量形态（旧客户端带尾
    前缀提交），落库前已被写侧规整——读侧剥除逻辑用直调 _strip_trailing_gateway
    钉住（该函数同时服务读写两侧）。
    """
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["broker_url"] == "https://main.example.com", "写侧已规整为 origin"
    # 读侧剥除钉面：函数级直调（存量值形态 → origin）
    assert s._strip_trailing_gateway("https://main.example.com/llm-gw") == "https://main.example.com"
    assert s._strip_trailing_gateway("http://127.0.0.1:8090/llm-gw-r") == "http://127.0.0.1:8090"
    assert s._strip_trailing_gateway("https://main.example.com") == "https://main.example.com"
    assert s._strip_trailing_gateway("") == ""
    # 前缀切换后兜底入口自动跟随（同为 origin，前缀单一来源）
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    _, target, reason = s.resolve_target("")
    assert reason == ""
    assert target == "https://main.example.com/llm-gw-r", target


def test_update_settings_normalizes_url_to_origin(memdb):
    """写侧规整：带尾前缀提交的 broker_url 存库前剥成 origin。"""
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["broker_url"] == "https://main.example.com", cur["broker_url"]
    # origin + 端口形态保留端口
    cur = s.update_settings("external", "http://127.0.0.1:8090/llm-gw", "admin")
    assert cur["broker_url"] == "http://127.0.0.1:8090"


# ===== 形态往返不丢 origin（2026-12-15）=====

def test_mode_roundtrip_keeps_origin(memdb):
    """external → embedded → external 往返：origin 不丢。

    旧缺陷：前端 embedded 保存传 broker_url=''（空串直写清库），切回 external
    表单载入空 origin、必填校验拦死——「保存完 embedded 无法保存独立进程」。
    修法：非 external 带值=保留存储；显式空串=清空（老语义）。
    """
    s.ensure_table()
    # external 建立基线
    out = s.update_settings("external", "http://127.0.0.1:8090", "admin")
    assert out["broker_url"] == "http://127.0.0.1:8090"
    # 切 embedded，传当前 origin（前端切档保存的形态）
    out = s.update_settings("embedded", "http://127.0.0.1:8090", "admin")
    assert out["mode"] == "embedded"
    assert out["broker_url"] == "http://127.0.0.1:8090", "embedded 保存把 origin 清了"
    # embedded 下签票仍不看 broker_url（形态语义不变）
    mode, target, reason = s.resolve_target("http://task.example.com")
    assert (mode, reason) == ("embedded", "") and target == "http://task.example.com"
    # 切回 external：origin 还在，直接可存
    out = s.update_settings("external", "http://127.0.0.1:8090", "admin")
    assert out["mode"] == "external"
    mode, target, reason = s.resolve_target("")
    assert (mode, reason) == ("external", "") and target == "http://127.0.0.1:8090/llm-gw"
    # 显式空串仍是清空（验票据形态的老语义保留）
    out = s.update_settings("embedded", "", "admin")
    assert out["broker_url"] == ""
