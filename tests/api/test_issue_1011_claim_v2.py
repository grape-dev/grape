import sqlite3
import threading

import pytest
from fastapi import HTTPException

import src.domains.runtime.routes.runtime as rt
import src.domains.runtime.engine.service as service_mod
import src.kernel.session_manager as session_manager_mod


@pytest.fixture()
def env(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "v2.db"), check_same_thread=False)
    conn.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        credential_id INTEGER DEFAULT 0,
        name TEXT NOT NULL,
        engine_uid VARCHAR(36) DEFAULT NULL,
        status TEXT DEFAULT 'offline',
        pending_skill_scan INTEGER DEFAULT 0,
        last_seen_at TEXT DEFAULT NULL,
        busy_slots INTEGER DEFAULT 0
    );
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY,
        engine_uid VARCHAR(36) DEFAULT NULL,
        runtime_id INTEGER DEFAULT 0,
        status TEXT DEFAULT 'queued',
        user_id TEXT DEFAULT '',
        account TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT DEFAULT 'global',
        owner_name TEXT DEFAULT '',
        owner_id TEXT DEFAULT '',
        status TEXT DEFAULT 'active'
    );
    """)
    conn.execute("INSERT INTO agent_runtimes (id, credential_id, name, engine_uid) VALUES (1, 7, 'eng-a', '11111111-1111-5111-8111-111111111111')")
    conn.execute("INSERT INTO agent_runtimes (id, credential_id, name, engine_uid) VALUES (2, 7, 'eng-b', '22222222-2222-5222-8222-222222222222')")
    conn.execute("INSERT INTO agent_runtimes (id, credential_id, name, engine_uid) VALUES (9, 8, 'eng-x', '99999999-9999-5999-8999-999999999999')")
    conn.execute("INSERT INTO agent_tasks (id, engine_uid, runtime_id) VALUES ('t-owned', '11111111-1111-5111-8111-111111111111', 1)")
    conn.execute("INSERT INTO agent_tasks (id, engine_uid, runtime_id) VALUES ('t-legacy', NULL, 2)")
    conn.execute("INSERT INTO runtime_credentials (id, scope, owner_name, owner_id) VALUES (7, 'global', 'owner-a', '')")
    conn.execute("INSERT INTO runtime_credentials (id, scope, owner_name, owner_id) VALUES (8, 'global', 'owner-b', '')")
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(rt, "db", conn, raising=True)
    monkeypatch.setattr(rt, "db_lock", lock, raising=True)
    monkeypatch.setattr(service_mod, "db", conn, raising=True)
    monkeypatch.setattr(service_mod, "db_lock", lock, raising=True)
    monkeypatch.setattr(session_manager_mod, "db", conn, raising=True)
    monkeypatch.setattr(session_manager_mod, "db_lock", lock, raising=True)
    calls = []

    def fake_claim(runtime_id, expected_task_id=None, expected_event_seq=None):
        calls.append(("claim", runtime_id, expected_task_id, expected_event_seq))
        return {"id": "t1", "skill": ""}

    def fake_claim_by_tag(tag, runtime_id, expected_task_id=None, expected_event_seq=None):
        calls.append(("claim_by_tag", tag, runtime_id))
        return {"id": "t2", "skill": ""}

    monkeypatch.setattr(service_mod, "claim", fake_claim)
    monkeypatch.setattr(service_mod, "claim_by_tag", fake_claim_by_tag)
    return conn, calls


UID_A = "11111111-1111-5111-8111-111111111111"
UID_B = "22222222-2222-5222-8222-222222222222"
UID_STALE = "deadbeef-dead-5dea-8dea-deaddeaddead"



class TestClaimV2:
    def test_uid_hit(self, env):
        conn, calls = env
        resp = rt.runtime_claim_v2(UID_A, rt.RuntimeClaimBodyV2(), credential_id=7)
        assert calls == [("claim", 1, None, None)], "uid 未解析到正确引擎行"
        assert resp["task"]["id"] == "t1"

    def test_uid_stale_fallback_runtime_id(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(runtime_id=2)
        resp = rt.runtime_claim_v2(UID_STALE, body, credential_id=7)
        assert calls == [("claim", 2, None, None)], "uid 失效未回退 body.runtime_id"
        assert resp["task"]["id"] == "t1"

    def test_both_stale_404(self, env):
        conn, calls = env
        with pytest.raises(HTTPException) as ei:
            rt.runtime_claim_v2(UID_STALE, rt.RuntimeClaimBodyV2(runtime_id=55), credential_id=7)
        assert ei.value.status_code == 404
        assert ei.value.detail["code"] == "UNKNOWN_ENGINE_UID"
        assert calls == [], "双失效不应触达服务层（不造行）"

    def test_uid_priority_over_body_id(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(runtime_id=2)
        rt.runtime_claim_v2(UID_A, body, credential_id=7)
        assert calls[0][1] == 1, "uid 命中时应优先于 body.runtime_id"

    def test_uid_of_other_credential_stale(self, env):
        conn, calls = env
        with pytest.raises(HTTPException) as ei:
            rt.runtime_claim_v2("99999999-9999-5999-8999-999999999999",
                                rt.RuntimeClaimBodyV2(), credential_id=7)
        assert ei.value.status_code == 404

    def test_expected_fields_passthrough(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(expected_task_id="t9", expected_event_seq=42)
        rt.runtime_claim_v2(UID_A, body, credential_id=7)
        assert calls[0][2] == "t9" and calls[0][3] == 42, "expected 字段未透传服务层"



class TestClaimVariantsV2:
    async def test_claim_by_tag_uid(self, env):
        import inspect
        assert inspect.iscoroutinefunction(rt.runtime_claim_by_tag), \
            "v1 runtime_claim_by_tag must stay async (to_thread wrapper)"
        assert inspect.iscoroutinefunction(rt.runtime_claim_by_tag_v2), \
            "v2 runtime_claim_by_tag_v2 must be async and await the async v1"
        conn, calls = env
        await rt.runtime_claim_by_tag_v2(UID_A, "coding", rt.RuntimeClaimBodyV2(), credential_id=7)
        assert calls == [("claim_by_tag", "coding", 1)]

    def test_claim_bound_owned_uid(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(expected_task_id="t9", expected_event_seq=42)
        resp = rt.runtime_claim_bound_v2(UID_A, body, credential_id=7)
        assert calls == [("claim", 1, "t9", 42)]

    def test_claim_bound_uid_not_owned_403(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(expected_task_id="t9", expected_event_seq=42)
        with pytest.raises(HTTPException) as ei:
            rt.runtime_claim_bound_v2(UID_STALE, body, credential_id=7)
        assert ei.value.status_code == 403
        assert calls == []

    def test_claim_by_tag_bound_uid(self, env):
        conn, calls = env
        body = rt.RuntimeClaimBodyV2(expected_task_id="t9", expected_event_seq=42)
        rt.runtime_claim_by_tag_bound_v2(UID_A, "coding", body, credential_id=7)
        assert calls == [("claim_by_tag", "coding", 1)]

    def test_capabilities_uid_claim(self, env):
        conn, calls = env
        resp = rt.runtime_claim_capabilities_v2(UID_A, credential_id=7)
        assert resp["capabilities"]["uid_claim"] is True
        assert resp["capabilities"]["bound_claim"] is True
        assert resp["runtime_id"] == 1 and resp["engine_uid"] == UID_A

    def test_capabilities_not_owned_403(self, env):
        with pytest.raises(HTTPException) as ei:
            rt.runtime_claim_capabilities_v2(UID_STALE, credential_id=7)
        assert ei.value.status_code == 403



class _FakeRequest:
    def __init__(self):
        from types import SimpleNamespace
        self.headers = {}
        self.client = SimpleNamespace(host="127.0.0.1")


class TestHeartbeatV2:
    def test_v1_heartbeat_is_async_and_v2_awaits(self, env):
        import inspect
        assert inspect.iscoroutinefunction(rt.runtime_heartbeat), \
            "v1 runtime_heartbeat must stay async (to_thread wrapper)"
        assert inspect.iscoroutinefunction(rt.runtime_heartbeat_v2), \
            "v2 runtime_heartbeat_v2 must be async and await the async v1"

    async def test_uids_priority_and_fallback(self, env, monkeypatch):
        conn, calls = env
        seen = {}
        orig = rt.runtime_heartbeat

        async def fake_hb(body, request, credential_id):
            seen["ids"] = list(body.runtime_ids)
            return {"status": "ok", "cancelled_tasks": [], "latest_version": ""}

        monkeypatch.setattr(rt, "runtime_heartbeat", fake_hb)
        body = rt.HeartbeatBodyV2(engine_uids=[UID_A, UID_STALE], runtime_ids=[2])
        resp = await rt.runtime_heartbeat_v2(body, _FakeRequest(), credential_id=7)
        assert seen["ids"] == [1, 2], "uid 优先解析 + 失效回退 runtime_ids"
        assert resp["engine_uids_resolved"] == 1
        assert resp["engine_uids_stale"] == 1

    async def test_all_stale_no_row_created(self, env, monkeypatch):
        conn, _ = env
        before = conn.execute(
            "SELECT COUNT(*) FROM agent_runtimes WHERE engine_uid=?", (UID_STALE,)).fetchone()[0]
        seen = {}

        async def fake_hb(body, request, credential_id):
            seen["ids"] = list(body.runtime_ids)
            return {"status": "ok", "cancelled_tasks": [], "latest_version": ""}

        monkeypatch.setattr(rt, "runtime_heartbeat", fake_hb)
        body = rt.HeartbeatBodyV2(engine_uids=[UID_STALE])
        await rt.runtime_heartbeat_v2(body, _FakeRequest(), credential_id=7)
        assert seen["ids"] == []
        after = conn.execute(
            "SELECT COUNT(*) FROM agent_runtimes WHERE engine_uid=?", (UID_STALE,)).fetchone()[0]
        assert after == before, "全失效 uid 不得造行"



class TestReportV2:
    @pytest.fixture()
    def report_env(self, env, monkeypatch):
        done = {}

        def fake_complete(task_id, body, credential_id):
            done["complete"] = task_id
            return {"status": "completed"}

        def fake_fail(task_id, body, credential_id):
            done["fail"] = task_id
            return {"status": "failed"}

        def fake_progress(task_id, body, credential_id):
            done["progress"] = task_id
            return {"status": "ok"}

        monkeypatch.setattr(rt, "runtime_task_complete", fake_complete)
        monkeypatch.setattr(rt, "runtime_task_fail", fake_fail)
        monkeypatch.setattr(rt, "runtime_task_progress", fake_progress)
        return done

    def test_complete_uid_match(self, env, report_env):
        rt.runtime_task_complete_v2(
            "t-owned", rt.CompleteBodyV2(engine_uid=UID_A), credential_id=7)
        assert report_env["complete"] == "t-owned"

    def test_complete_uid_mismatch_403(self, env, report_env):
        with pytest.raises(HTTPException) as ei:
            rt.runtime_task_complete_v2(
                "t-owned", rt.CompleteBodyV2(engine_uid=UID_B), credential_id=7)
        assert ei.value.status_code == 403
        assert ei.value.detail["code"] == "TASK_ENGINE_UID_MISMATCH"
        assert "complete" not in report_env

    def test_complete_legacy_task_uid_empty_allowed(self, env, report_env):
        rt.runtime_task_complete_v2(
            "t-legacy", rt.CompleteBodyV2(engine_uid=UID_A), credential_id=7)
        assert report_env["complete"] == "t-legacy"

    def test_fail_uid_mismatch_403(self, env, report_env):
        with pytest.raises(HTTPException) as ei:
            rt.runtime_task_fail_v2(
                "t-owned", rt.FailBodyV2(engine_uid=UID_B), credential_id=7)
        assert ei.value.status_code == 403

    def test_progress_uid_mismatch_403(self, env, report_env):
        with pytest.raises(HTTPException) as ei:
            rt.runtime_task_progress_v2(
                "t-owned", rt.ProgressBodyV2(engine_uid=UID_B), credential_id=7)
        assert ei.value.status_code == 403
