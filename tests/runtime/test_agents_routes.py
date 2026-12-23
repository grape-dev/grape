"""Agent 路由测试（src/domains/mgmt/routes/agents.py）。

覆盖：类型列表、Agent 详情（session/事件/VOD 群）、clean、配置（backend/pool/vod/技能）。
"""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db

UID = 98901
USERNAME = "agent_tester"


def _inst_row(app_id: str):
    """读 grape_t_channel_installation（走 engine_wiring 自己的连接，与写入方同一条路径）。"""
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    conn = _connect(default_db_path())
    try:
        return conn.execute(
            "SELECT status, config FROM grape_t_channel_installation WHERE legacy_app_id=?", (app_id,)).fetchone()
    finally:
        conn.close()


def _cleanup_inst(app_id: str) -> None:
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    conn = _connect(default_db_path())
    try:
        conn.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id=?", (app_id,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _client():
    app.dependency_overrides[get_current_user] = lambda: {"id": UID, "username": USERNAME, "auth_type": "api_key"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": USERNAME, "auth_type": "api_key"}
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'gitcode:org/ag%' OR repo_key LIKE 'gitcode:org/a%'")
        c2.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:org/ag%' OR repo_key LIKE 'gitcode:org/a%'")
        c2.execute("DELETE FROM agent_type WHERE agent_type IN ('vod','issue','coding','qa','sre')")
        c2.execute("DELETE FROM skill WHERE skill_name LIKE 'agsk%'")
        c2.execute("DELETE FROM agent_runtimes WHERE name LIKE 'ag_rt%'")
        c2.execute("DELETE FROM runtime_credentials WHERE name LIKE 'ag_cred%'")
        db.commit()


def _seed_agent_types():
    with db_lock:
        c = db.cursor()
        for at, dn in [("vod", "VOD Agent"), ("issue", "Issue Agent"), ("coding", "Coding Agent"),
                       ("qa", "QA Agent"), ("sre", "SRE Agent")]:
            c.execute("INSERT OR REPLACE INTO agent_type (agent_type, display_name, description, icon, order_num, enable) VALUES (?,?,?,?,?,1)",
                      (at, dn, f"desc {at}", "●", {"vod": 1, "issue": 2, "coding": 3, "qa": 4, "sre": 5}[at]))
        db.commit()


def _seed_session(repo_key, agent_type, rid=0, im_app_id="", im_app_secret="sec"):
    """建 devops agent 会话；给了 im_app_id 就在安装表建对应 repo 轨安装行。

    A2 Phase B 后 devops_agent_session.im_* 三列已 DROP —— IM 绑定只认
    grape_t_channel_installation。
    """
    sid = "agsess-%s" % uuid.uuid4().hex[:8]
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, runtime_id, skill, status, runtime_session_id, repo_gitcode_token, enable, subscribe_events) "
            "VALUES (?,?,?,?,?,?,?,?,1,'[]')",
            (sid, repo_key, agent_type, rid or None, "askill", "idle", "sess_x", "tok"))
        db.commit()
    if im_app_id:
        from src.domains.runtime.im.engine_wiring import sync_installation
        sync_installation("repo", repo_key=repo_key, app_id=im_app_id,
                          app_secret=im_app_secret)
    return sid


def _seed_engine():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                  "VALUES ('h%s','ag_cred','ag-dev','global','tester','active')" % uuid.uuid4().hex)
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                  "VALUES ('ag_rt', 'ag_rt', ?, 'online', datetime('now'), 'global', '', 1, 1)", (cid,))
        db.commit()
        return c.lastrowid


class TestTypes:
    def test_list_types(self, _client):
        _seed_agent_types()
        r = _client.get("/api/agents/types")
        assert r.status_code == 200
        types = r.json()["types"]
        assert len(types) == 5
        assert types[0]["enable"] is True


class TestDetail:
    def test_unknown_agent_404(self, _client):
        assert _client.get("/api/agents/foo/org/repo").status_code == 404

    def test_missing_meta_404(self, _client):
        assert _client.get("/api/agents/vod/org/ag1").status_code == 404

    def test_detail_with_session_and_events(self, _client):
        _seed_agent_types()
        rk = "gitcode:org/agia1"
        _seed_session(rk, "issue")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status) VALUES (?,?,?,?,?,?)",
                      (rk, "issue_opened", "issue", "t", "{}", "completed"))
            db.commit()
        r = _client.get("/api/agents/issue/org/agia1")
        assert r.status_code == 200
        data = r.json()
        assert data["agent_type"] == "issue"
        assert data["status"] == "idle"
        assert data["metrics"]["total_events"] == 1
        assert data["repo_token_exists"] == True
        assert data["highlight_issue_id"] == ""

    def test_detail_with_issue_number_highlight(self, _client):
        """Issue #108: issue_number 参数归一化为 #N 并在响应中返回"""
        _seed_agent_types()
        rk = "gitcode:org/agih1"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, issue_id) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t1", "{}", "completed", "#108"))
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, issue_id) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t2", "{}", "completed", "#99"))
            db.commit()
        r = _client.get("/api/agents/coding/org/agih1?issue_number=108")
        assert r.status_code == 200
        data = r.json()
        assert data["highlight_issue_id"] == "#108"
        assert len(data["recent_events"]) == 2

    def test_detail_with_issue_number_strips_hash(self, _client):
        """Issue #108: issue_number 带不带 # 都能归一化"""
        _seed_agent_types()
        rk = "gitcode:org/agih2"
        _seed_session(rk, "qa")
        r = _client.get("/api/agents/qa/org/agih2?issue_number=%2342")
        assert r.status_code == 200
        assert r.json()["highlight_issue_id"] == "#42"

    def test_detail_without_issue_number_no_highlight(self, _client):
        """Issue #108: 不传 issue_number 时 highlight_issue_id 为空（向后兼容）"""
        _seed_agent_types()
        rk = "gitcode:org/agih3"
        _seed_session(rk, "sre")
        r = _client.get("/api/agents/sre/org/agih3")
        assert r.status_code == 200
        assert r.json()["highlight_issue_id"] == ""

    def test_detail_vod_conversations(self, _client):
        _seed_agent_types()
        rk = "gitcode:org/agvod1"
        sid = _seed_session(rk, "vod", im_app_id="cli_vod")
        from src.domains.runtime.im.engine_wiring import sync_installation
        assert sync_installation("repo", repo_key=rk, app_id="cli_vod", app_secret="s")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO vod_conversations (agent_session_id, im_chat_id, status) VALUES (?,?,?)", (sid, "oc_v", "active"))
            db.commit()
        try:
            r = _client.get("/api/agents/vod/org/agvod1")
            assert r.status_code == 200
            data = r.json()
            assert data["im"] is not None
            assert data["im"]["connected"] is True
            assert len(data["im"]["conversations"]) == 1
            assert data["im"]["conversations"][0]["chat_id"] == "oc_v"
            assert data["im"]["im_app_id"] == "cli_vod"
        finally:
            _cleanup_inst("cli_vod")

    # ── Issue #127: 搜索 + 分页测试 ──

    def test_detail_pagination_default(self, _client):
        """默认 page=1, page_size=10，返回 events_total"""
        _seed_agent_types()
        rk = "gitcode:org/agpg1"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(15):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"evt-{i}", "{}", "completed", 100 + i))
            db.commit()
        r = _client.get("/api/agents/coding/org/agpg1")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 15
        assert data["events_page"] == 1
        assert data["events_page_size"] == 10
        assert len(data["recent_events"]) == 10

    def test_detail_pagination_custom_page_size(self, _client):
        """page_size=5 返回 5 条，page=2 返回后 5 条"""
        _seed_agent_types()
        rk = "gitcode:org/agpg2"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(12):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"evt-{i}", "{}", "completed", 200 + i))
            db.commit()
        r = _client.get("/api/agents/coding/org/agpg2?page=2&page_size=5")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 12
        assert data["events_page"] == 2
        assert data["events_page_size"] == 5
        assert len(data["recent_events"]) == 5

    # ── Issue #5394: seq 精确定位 + 跨分页 ──

    def test_detail_seq_highlight_and_target_page(self, _client):
        """seq 定位：目标事件不在第 1 页时回目标页与 highlight_seq"""
        _seed_agent_types()
        rk = "gitcode:org/agseq1"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(15):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"evt-{i}", "{}", "completed", 800 + i))
            db.commit()
        # seq 倒序第 15 条（最小 seq）→ page 2
        r = _client.get("/api/agents/coding/org/agseq1?seq=800&page=1&page_size=10")
        assert r.status_code == 200
        data = r.json()
        assert data["highlight_seq"] == 800
        assert data["events_page"] == 2
        assert any(ev["seq"] == 800 for ev in data["recent_events"])

    def test_detail_seq_absent_backward_compatible(self, _client):
        """不带 seq 时 highlight_seq=0、page 行为与现状一致"""
        _seed_agent_types()
        rk = "gitcode:org/agseq2"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(15):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"evt-{i}", "{}", "completed", 900 + i))
            db.commit()
        r = _client.get("/api/agents/coding/org/agseq2?page=1&page_size=10")
        assert r.status_code == 200
        data = r.json()
        assert data["highlight_seq"] == 0
        assert data["events_page"] == 1
        assert len(data["recent_events"]) == 10

    def test_detail_seq_respects_keyword_filter(self, _client):
        """seq 在 keyword 过滤结果内才重算页码，否则保持传入 page"""
        _seed_agent_types()
        rk = "gitcode:org/agseq3"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(6):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"target-{i}", "{}", "completed", 950 + i))
            for i in range(6):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"other-{i}", "{}", "completed", 960 + i))
            db.commit()
        # 过滤 target 后正好 6 条、page_size=5，最小 seq 950 落在第 2 页
        r = _client.get("/api/agents/coding/org/agseq3?keyword=target&seq=950&page=1&page_size=5")
        assert r.status_code == 200
        data = r.json()
        assert data["highlight_seq"] == 950
        assert data["events_page"] == 2
        assert any(ev["seq"] == 950 for ev in data["recent_events"])
        # 不在过滤结果内的 seq → 不重算页码
        r2 = _client.get("/api/agents/coding/org/agseq3?keyword=target&seq=960&page=1&page_size=5")
        data2 = r2.json()
        assert data2["highlight_seq"] == 960
        assert data2["events_page"] == 1

    def test_detail_keyword_search_by_title(self, _client):
        """keyword 搜索 title 字段"""
        _seed_agent_types()
        rk = "gitcode:org/agkw1"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "fix login bug", "{}", "completed", 300))
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "add feature", "{}", "completed", 301))
            db.commit()
        r = _client.get("/api/agents/coding/org/agkw1?keyword=login")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 1
        assert len(data["recent_events"]) == 1
        assert data["recent_events"][0]["title"] == "fix login bug"

    def test_detail_keyword_search_by_seq(self, _client):
        """keyword 搜索 seq 字段（数字模糊匹配）"""
        _seed_agent_types()
        rk = "gitcode:org/agkw2"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t1", "{}", "completed", 400))
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t2", "{}", "completed", 401))
            db.commit()
        r = _client.get("/api/agents/coding/org/agkw2?keyword=400")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 1
        assert data["recent_events"][0]["seq"] == 400

    def test_detail_keyword_search_by_issue_id(self, _client):
        """keyword 搜索 issue_id 字段"""
        _seed_agent_types()
        rk = "gitcode:org/agkw3"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq, issue_id) VALUES (?,?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t1", "{}", "completed", 500, "#127"))
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq, issue_id) VALUES (?,?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "t2", "{}", "completed", 501, "#99"))
            db.commit()
        r = _client.get("/api/agents/coding/org/agkw3?keyword=127")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 1
        assert data["recent_events"][0]["issue_id"] == "#127"

    def test_detail_keyword_search_combined_with_pagination(self, _client):
        """搜索 + 分页组合：keyword 过滤后分页"""
        _seed_agent_types()
        rk = "gitcode:org/agkw4"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            for i in range(8):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq, issue_id) VALUES (?,?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"search-match-{i}", "{}", "completed", 600 + i, f"#{i}"))
            for i in range(5):
                c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                          (rk, "a2a_event", "coding", f"other-{i}", "{}", "completed", 700 + i))
            db.commit()
        r = _client.get("/api/agents/coding/org/agkw4?keyword=search&page=1&page_size=5")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 8
        assert len(data["recent_events"]) == 5
        # 第二页
        r2 = _client.get("/api/agents/coding/org/agkw4?keyword=search&page=2&page_size=5")
        data2 = r2.json()
        assert len(data2["recent_events"]) == 3

    def test_detail_keyword_no_result(self, _client):
        """keyword 无匹配时返回空列表 + total=0"""
        _seed_agent_types()
        rk = "gitcode:org/agkw5"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO events (repo_key, event_type, agent_type, title, payload, status, seq) VALUES (?,?,?,?,?,?,?)",
                      (rk, "a2a_event", "coding", "visible", "{}", "completed", 800))
            db.commit()
        r = _client.get("/api/agents/coding/org/agkw5?keyword=nonexistent")
        assert r.status_code == 200
        data = r.json()
        assert data["events_total"] == 0
        assert len(data["recent_events"]) == 0


    def test_detail_events_carry_trace_receipt_fields(self, _client):
        _seed_agent_types()
        rk = "gitcode:org/agtrace1"
        _seed_session(rk, "coding")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, title, payload, status, actor) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (9101, rk, "a2a_event", "coding", "origin", "{}", "completed", "user"))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, title, payload, status, actor) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (9102, rk, "runtime_blocked", "coding", "trace",
                 '{"receipt_kind": "failed", "failed_event_seq": 9101}',
                 "completed", "grape-runtime"))
            db.commit()
        r = _client.get("/api/agents/coding/org/agtrace1")
        assert r.status_code == 200, r.text
        traces = [e for e in r.json()["recent_events"] if e["seq"] == 9102]
        assert len(traces) == 1
        assert traces[0].get("is_trace") is True
        assert traces[0].get("receipt_kind") == "failed"
        assert traces[0].get("origin_event_seq") == 9101

    def test_detail_missing_runtime_dsn_fails_loudly(self, _client, monkeypatch, caplog):
        import logging

        from src.api import deps
        from src.domains.mgmt.routes import agents as agents_route
        from src.kernel import db_registry
        import src.kernel.gsb.provider as gsb_provider

        monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
        monkeypatch.setenv("DEVOPS_DB_NAME", "grape_prod_mgmt")
        monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)
        monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
        monkeypatch.setattr(db_registry, "_forbidden", set(), raising=False)
        monkeypatch.setattr(db_registry, "_retry_after", {}, raising=False)
        monkeypatch.setattr(
            agents_route, "_get_agent_type_meta",
            lambda name: {
                "agent_type": name, "display_name": "Coding Agent", "icon": "",
                "description": "", "default_backend": "", "order_num": 0, "enable": True})
        monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)

        class _Gsb:
            def get_agent_session_row(self, *a, **k):
                return None

            def get_event_status_counts(self, *a, **k):
                return []

            def search_events(self, *a, **k):
                return {"total": 1, "rows": [(
                    9202, "runtime_blocked", "trace", "grape-runtime", "trace",
                    "completed", "2026-12-23T00:00:00", "", "", None, None,
                    "", "", "", "gitcode:org/agdstrace1")]}

        monkeypatch.setattr(gsb_provider, "get_service", lambda name: _Gsb())

        with caplog.at_level(logging.WARNING):
            with TestClient(app, raise_server_exceptions=False) as client:
                r = client.get("/api/agents/coding/org/agdstrace1")
        assert r.status_code == 500, r.text
        assert "agent events trace origins unavailable" in caplog.text
        assert "GRAPE_DSN_RUNTIME" in caplog.text

class TestClean:
    def test_unknown_agent_404(self, _client):
        assert _client.post("/api/agents/foo/org/repo/clean").status_code == 404

    def test_clean_clears_session(self, _client):
        _seed_agent_types()
        rk = "gitcode:org/agc1"
        _seed_session(rk, "issue")
        with db_lock:
            db.cursor().execute("UPDATE devops_agent_session SET runtime_session_id='sess_keep' WHERE repo_key=? AND agent_type='issue'", (rk,))
            db.commit()
        r = _client.post(f"/api/agents/issue/org/agc1/clean")
        assert r.status_code == 200
        assert r.json()["cleaned"] is True
        with db_lock:
            row = db.cursor().execute("SELECT runtime_session_id FROM devops_agent_session WHERE repo_key=? AND agent_type='issue'", (rk,)).fetchone()
        assert row[0] == ""


class TestUpdateConfig:
    def test_unknown_agent_404(self, _client):
        assert _client.put("/api/agents/foo/org/repo", json={"backend": "x"}).status_code == 404

    def test_backend_single(self, _client):
        _seed_agent_types()
        _seed_engine()
        r = _client.put("/api/agents/issue/org/agupd1", json={"backend": "ag_rt", "skill": ""})
        assert r.status_code == 200, r.text
        assert r.json()["session_id"]
        with db_lock:
            row = db.cursor().execute(
                "SELECT runtime_id, skill FROM devops_agent_session WHERE repo_key=? AND agent_type='issue'",
                ("gitcode:org/agupd1",)).fetchone()
        assert row and row[0] and row[0] > 0

    def test_pool_mode_unknown_engine_400(self, _client):
        r = _client.put("/api/agents/issue/org/repo", json={"backends": ["nope_engine"]})
        assert r.status_code == 400

    def test_pool_mode_binds(self, _client):
        _seed_agent_types()
        rid = _seed_engine()
        r = _client.put("/api/agents/issue/org/agpl1", json={"backends": ["ag_rt"]})
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type='issue'",
                ("gitcode:org/agpl1",)).fetchone()
        assert row and row[0] == rid

    def test_vod_chat_bot_conflict_400(self, _client):
        """A2 收尾：独占校验查 active 安装行——user 轨已占用的 app_id 不能绑 VOD。"""
        _seed_agent_types()
        from src.domains.runtime.im.engine_wiring import sync_installation
        assert sync_installation("user", owner_user_id=str(UID), app_id="cli_chatx", app_secret="s")
        try:
            r = _client.put("/api/agents/vod/org/repo", json={"im_app_id": "cli_chatx", "im_app_secret": "s"})
            assert r.status_code == 400
            assert "Chat Agent" in r.json()["detail"]["message"]
        finally:
            _cleanup_inst("cli_chatx")

    def test_vod_success_adds_bot(self, _client):
        """A2 M2：VOD 保存 IM 后不再经 BotManager 热加载，改为新表安装行 active。"""
        _seed_agent_types()
        app_id = "cli_vodx"
        try:
            r = _client.put("/api/agents/vod/org/agv1", json={"im_app_id": app_id, "im_app_secret": "sec"})
            assert r.status_code == 200, r.text
            row = _inst_row(app_id)
            assert row and row[0] == "active", f"应建出 active 安装行，实际={row}"
            # secret 快照进 config，引擎扫描时无需再回查 legacy 表
            assert "sec" in (row[1] or ""), f"config 应含 app_secret 快照，实际={row[1]}"
        finally:
            _cleanup_inst(app_id)

    def test_skill_repo_resolution(self, _client):
        _seed_agent_types()
        sname = "agsk_%s" % uuid.uuid4().hex[:4]
        rk = "gitcode:org/agupd2"
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR REPLACE INTO skill (skill_name, display_name, description, agent_type, skill_path, scope, owner_id, is_active) "
                      "VALUES (?,?,'d','issue',?,'repo',?,1)", (sname, sname, sname, rk))
            sid = c.lastrowid
            db.commit()
        r = _client.put(f"/api/agents/issue/org/agupd2", json={"skill": sname, "skill_scope": "repo"})
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute("SELECT skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type='issue'", (rk,)).fetchone()
        assert row and row[0] == sid

    def test_vod_placeholder_secret_reuses_stored(self, _client):
        _seed_agent_types()
        rk = "gitcode:org/agv2"
        _seed_session(rk, "vod", im_app_id="cli_vodx2")
        from src.domains.runtime.im.engine_wiring import sync_installation
        app_id = "cli_vodx2"
        assert sync_installation("repo", repo_key=rk, app_id=app_id, app_secret="stored_sec")
        try:
            r = _client.put("/api/agents/vod/org/agv2", json={"im_app_id": app_id, "im_app_secret": "********"})
            assert r.status_code == 200, r.text
            row = _inst_row(app_id)
            assert row and row[0] == "active", f"应建出 active 安装行，实际={row}"
            assert "stored_sec" in (row[1] or ""), f"占位 secret 应复用库里旧值，实际 config={row[1]}"
        finally:
            _cleanup_inst(app_id)

    def test_vod_unbind_clears_im_only(self, _client):
        """Issue #294：VOD 解绑（im_unbind）→ IM 三字段清空 + 释放注册表 + 删群会话，引擎/技能保留。"""
        _seed_agent_types()
        rid = _seed_engine()
        app_id = "cli_vodub_%s" % uuid.uuid4().hex[:6]
        rk = "gitcode:org/agunb1"
        sid = _seed_session(rk, "vod", im_app_id=app_id)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE devops_agent_session SET runtime_id=?, skill='askill', skill_id=7 WHERE id=?",
                      (rid, sid))
            c.execute("INSERT INTO vod_conversations (agent_session_id, im_chat_id, status) VALUES (?, 'oc_unb', 'active')", (sid,))
            db.commit()
        from src.domains.runtime.im.engine_wiring import revoke_installation, sync_installation
        assert sync_installation("repo", repo_key=rk, app_id=app_id, app_secret="sec")
        try:
            # A2 M2：解绑不再经 BotManager 摘 bot，改为把新表安装行置 revoked
            r = _client.put("/api/agents/vod/org/agunb1", json={"im_unbind": True})
            assert r.status_code == 200, r.text
            assert r.json()["session_id"] == sid
            row_inst = _inst_row(app_id)
            assert row_inst and row_inst[0] == "revoked", f"解绑应把安装行置 revoked，实际={row_inst}"
            with db_lock:
                c = db.cursor()
                row = c.execute("SELECT runtime_id, skill_id FROM devops_agent_session WHERE id=?", (sid,)).fetchone()
                conv = c.execute("SELECT COUNT(*) FROM vod_conversations WHERE agent_session_id=?", (sid,)).fetchone()[0]
            assert row[0] == rid and row[1] == 7, "解绑不应重置引擎/技能配置"
            assert conv == 0, "解绑后该仓库群会话应被清理"
            # 解绑后同一凭证可重新绑定
            r2 = _client.put("/api/agents/vod/org/agunb1", json={"im_app_id": app_id, "im_app_secret": "sec"})
            assert r2.status_code == 200, r2.text
            row_inst2 = _inst_row(app_id)
            assert row_inst2 and row_inst2[0] == "active", f"重绑后安装行应回到 active，实际={row_inst2}"

        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM vod_conversations WHERE agent_session_id=?", (sid,))
                c.execute("DELETE FROM devops_agent_session WHERE id=?", (sid,))
                db.commit()
            _cleanup_inst(app_id)

    def test_vod_plain_save_keeps_im(self, _client):
        """Issue #294：不带 IM 字段/解绑标记的普通保存不得误清既有 IM 绑定。"""
        _seed_agent_types()
        _seed_engine()
        app_id = "cli_vodkeep_%s" % uuid.uuid4().hex[:6]
        rk = "gitcode:org/agkeep1"
        sid = _seed_session(rk, "vod", im_app_id=app_id)
        try:
            r = _client.put("/api/agents/vod/org/agkeep1", json={"backends": ["ag_rt"]})
            assert r.status_code == 200, r.text
            row = _inst_row(app_id)
            assert row and row[0] == "active", f"普通保存不应把安装行置非 active，实际={row}"
            assert app_id in (row[1] or "") and "sec" in (row[1] or ""), \
                f"普通保存不应清空既有 IM 绑定，实际 config={row[1]}"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM devops_agent_session WHERE id=?", (sid,))
                db.commit()
            _cleanup_inst(app_id)