import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

_REPO_KEY = "gitcode:i3508/repo1"


@pytest.fixture()
def client():
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key, require_no_session_token
    from src.kernel.session_manager import db, db_lock

    _mock_user = {"id": 1, "username": "i3508-user", "auth_type": "api_key"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(_mock_user)
    app.dependency_overrides[require_no_session_token] = lambda: dict(_mock_user)

    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i3508-rt-%')")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i3508-rt-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i3508-rt-%'")
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                  "VALUES ('i3508-rt-offline', '离线引擎', 1, 'offline', 0, 1, ?)", (now,))
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                  "VALUES ('i3508-rt-lowscore', '低分引擎', 1, 'online', 1, 1, ?)", (now,))
        db.commit()
        c.execute("SELECT id, name FROM agent_runtimes WHERE name LIKE 'i3508-rt-%'")
        ids = {r[1]: r[0] for r in c.fetchall()}
        for _rid in ids.values():
            c.execute("INSERT OR REPLACE INTO engine_capabilities "
                      "(runtime_id, tag, enabled) VALUES (?, 'all', 1)", (_rid,))
        c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                  "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                  "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                  "VALUES (?, 10, 50, 40, 10, 0, 0.8, '', 7, ?)",
                  (ids["i3508-rt-lowscore"], now))
        c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                  "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                  "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                  "VALUES (?, 100, 50, 0, 50, 0, 0.0, '', 7, ?)",
                  (ids["i3508-rt-offline"], now))
        db.commit()

    yield {"ids": ids}

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i3508-rt-%')")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i3508-rt-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i3508-rt-%'")
        db.commit()
    app.dependency_overrides.clear()


def _scene_status(scene_id, nodes, repo_key=_REPO_KEY):
    from src.domains.mgmt.routes.scenes import _scene_engine_status
    return _scene_engine_status(scene_id, nodes, repo_key=repo_key)


class TestPhysicallyUnreachable:

    def test_offline_engine_unreachable_with_reason(self, client):
        rid = client["ids"]["i3508-rt-offline"]
        nodes = [{"id": "sre", "tag": "sre", "enabled": True, "engine_runtime_ids": [rid]}]
        with patch("src.domains.runtime.engine.engine_select.get_scene_pool_engine_ids",
                   return_value=None):
            status = _scene_status("i3508-s1", nodes)
        assert status["offline_nodes"] == ["sre"]
        assert status["all_offline"] is True
        entry = next(e for e in status["engines"] if e["id"] == rid)
        assert entry["reachability"] == "unreachable"
        # 心跳超阈值/status 非在线 → 真失联，文案由前端词条渲染
        assert entry["health_reason"] == "heartbeat_lost"
        assert entry["reason"] == ""
        # 健康分字段恒在（结构化返回 {health_score, reachability, reason}）
        assert entry["health_score"] == 100
        assert status["low_score_nodes"] == []


class TestUnreachableReasonCodes:
    """Issue #6556：不可达原因码按心跳事实分列，心跳达标不算失联。"""

    def test_fresh_heartbeat_health_bit_denied_is_probe_failed(self, client):
        """Issue #6556 REQ-D14：心跳达标但健康位判否 → probe_failed（不再出 engine_unhealthy）。"""
        from src.domains.mgmt.routes.scenes import _engine_health_entry
        from src.kernel.session_manager import db, db_lock
        now = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes "
                      "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                      "VALUES ('i3508-rt-unhealthy', '健康位判否', 1, 'online', 0, 1, ?)", (now,))
            db.commit()
            c.execute("SELECT id FROM agent_runtimes WHERE name='i3508-rt-unhealthy'")
            rid = c.fetchone()[0]
        entry = _engine_health_entry(rid, "qa")
        assert entry["reachability"] == "unreachable"
        assert entry["health_reason"] == "probe_failed"
        assert entry["reason"] == ""

    def test_stale_heartbeat_is_heartbeat_expired(self, client):
        """Issue #6556 REQ-D14：心跳过期（status 在线但 last_seen 超阈值）→ heartbeat_expired。"""
        from src.domains.mgmt.routes.scenes import _engine_health_entry
        from src.kernel.session_manager import db, db_lock
        stale = (datetime.now(timezone.utc)
                 - timedelta(seconds=600)).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes "
                      "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                      "VALUES ('i3508-rt-expired', '心跳过期', 1, 'online', 1, 1, ?)", (stale,))
            db.commit()
            c.execute("SELECT id FROM agent_runtimes WHERE name='i3508-rt-expired'")
            rid = c.fetchone()[0]
        try:
            entry = _engine_health_entry(rid, "qa")
            assert entry["reachability"] == "unreachable"
            assert entry["health_reason"] == "heartbeat_expired"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (rid,))
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
                db.commit()


class TestHealthScoreLow:

    def test_reachable_low_score_node_classified(self, client):
        rid = client["ids"]["i3508-rt-lowscore"]
        nodes = [{"id": "sre", "tag": "sre", "enabled": True, "engine_runtime_ids": [rid]}]
        with patch("src.domains.runtime.engine.engine_select.get_scene_pool_engine_ids",
                   return_value=[rid]):
            status = _scene_status("i3508-s2", nodes)
        entry = next(e for e in status["engines"] if e["id"] == rid)
        assert entry["reachability"] == "reachable"
        assert entry["health_score"] == 10
        assert "健康分不足" in entry["reason"]
        assert status["low_score_nodes"] == ["sre"]
        assert status["offline_nodes"] == []


class TestDegradedNot500:

    def test_route_degrades_on_config_error(self, client):
        from fastapi.testclient import TestClient
        from src.api.main import app

        with patch("src.domains.mgmt.pipeline_config.get_pipeline_config",
                   side_effect=RuntimeError("db down")):
            with TestClient(app) as tc:
                r = tc.get("/api/scenes/i3508-s1/engine-status?repo=i3508/repo1")
        assert r.status_code == 200
        body = r.json()
        assert body.get("degraded") is True
        assert body.get("error")
        assert body.get("engines") == []


class TestSanitizeAndNodeField:

    def test_sanitize_drops_invalid_and_missing_ids(self, client):
        from src.domains.mgmt.routes.scenes import _sanitize_scene_engine_ids
        good = client["ids"]["i3508-rt-lowscore"]
        nodes = [
            {"id": "sre", "tag": "sre", "enabled": True,
             "engine_runtime_ids": ["abc", 999999, good]},
            "legacy-dirty-node",
        ]
        out = _sanitize_scene_engine_ids(nodes)
        assert out[0]["engine_runtime_ids"] == [good]
        assert out[1] == "legacy-dirty-node"

    def test_scene_node_field_safe_for_dirty_nodes(self, client):
        from src.domains.mgmt.routes.scenes import _scene_node_field
        assert _scene_node_field(None, "tag", "") == ""
        assert _scene_node_field("legacy", "tag", "") == ""
        assert _scene_node_field({"tag": "qa"}, "tag", "") == "qa"

        class _N:
            tag = "qa"

        assert _scene_node_field(_N(), "tag", "") == "qa"


class TestUpdateSceneBindingSanitize:

    def test_update_scene_drops_dangling_engine_ids(self, client):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'i3508-%'")
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled) "
                "VALUES ('i3508-s3', 'I3508 S3', ?, '[]', 1, 0)", (_REPO_KEY,))
            db.commit()
        try:
            with TestClient(app) as tc:
                r = tc.put("/api/scenes/i3508-s3?repo=i3508/repo1", json={
                    "nodes": [{"id": "coding", "tag": "coding", "skill": "",
                               "engine_runtime_ids": [999999, "abc"]}],
                })
                assert r.status_code == 400, r.text
                assert "不存在" in (r.json().get("detail") or {}).get("message", "")
                r2 = tc.put("/api/scenes/i3508-s3?repo=i3508/repo1", json={
                    "nodes": [{"id": "sre", "tag": "sre", "skill": "",
                               "engine_runtime_ids": [999999]}],
                })
                assert r2.status_code == 400
                assert "不存在" in (r2.json().get("detail") or {}).get("message", "")
                good = client["ids"]["i3508-rt-lowscore"]
                r3 = tc.put("/api/scenes/i3508-s3?repo=i3508/repo1", json={
                    "nodes": [{"id": "coding", "tag": "coding", "skill": "",
                               "engine_runtime_ids": [999999, good]}],
                })
                assert r3.status_code == 200, r3.text
            with db_lock:
                c = db.cursor()
                c.execute("SELECT nodes_json FROM devops_pipeline_scene "
                          "WHERE scene_id='i3508-s3' AND repo_key=?", (_REPO_KEY,))
                import json as _json
                nodes = _json.loads(c.fetchone()[0])
                coding = next(n for n in nodes if (n.get("id") or n.get("tag")) == "coding")
                assert coding["engine_runtime_ids"] == [good]
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'i3508-%'")
                db.commit()

class TestMultiEngineClassification:

    def test_mixed_reachable_low_and_unreachable_classified_low_score(self, client):
        offline = client["ids"]["i3508-rt-offline"]
        low = client["ids"]["i3508-rt-lowscore"]
        nodes = [{"id": "qa", "tag": "qa", "enabled": True,
                  "engine_runtime_ids": [offline, low]}]
        status = _scene_status("i3508-mix", nodes)
        assert status["low_score_nodes"] == ["qa"]
        assert status["offline_nodes"] == []

    def test_one_low_many_healthy_node_classified_low_score(self, client):
        from src.kernel.session_manager import db, db_lock
        now = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes "
                      "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                      "VALUES ('i3508-rt-healthy', '健康引擎', 1, 'online', 1, 1, ?)", (now,))
            db.commit()
            c.execute("SELECT id FROM agent_runtimes WHERE name='i3508-rt-healthy'")
            healthy = c.fetchone()[0]
            c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                      "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                      "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                      "VALUES (?, 100, 50, 0, 50, 0, 0.0, '', 7, ?)", (healthy, now))
            db.commit()
        low = client["ids"]["i3508-rt-lowscore"]
        nodes = [{"id": "qa", "tag": "qa", "enabled": True,
                  "engine_runtime_ids": [low, healthy]}]
        status = _scene_status("i3508-mix2", nodes)
        assert status["low_score_nodes"] == ["qa"]
        assert status["offline_nodes"] == []

    def test_reason_uses_structured_health_reason_not_score_guess(self, client):
        from src.domains.mgmt.routes.scenes import _engine_health_entry
        from src.kernel.session_manager import db, db_lock
        now = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes "
                      "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                      "VALUES ('i3508-rt-cf', '连败引擎', 1, 'online', 1, 1, ?)", (now,))
            db.commit()
            c.execute("SELECT id FROM agent_runtimes WHERE name='i3508-rt-cf'")
            rid = c.fetchone()[0]
            c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                      "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                      "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                      "VALUES (?, 100, 50, 0, 50, 6, 0.0, '', 7, ?)", (rid, now))
            db.commit()
        entry = _engine_health_entry(rid, "qa")
        assert entry["health_abnormal"] is True
        assert "连续失败" in entry["reason"]
        assert "健康分不足" not in entry["reason"]

    def test_route_engine_status_multi_engine_low_score(self, client):
        from fastapi.testclient import TestClient
        from src.api.main import app
        offline = client["ids"]["i3508-rt-offline"]
        low = client["ids"]["i3508-rt-lowscore"]
        cfg = {"scene_id": "i3508-route-mix", "nodes": [
            {"id": "qa", "tag": "qa", "enabled": True,
             "engine_runtime_ids": [offline, low]}]}
        with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=cfg):
            with TestClient(app) as tc:
                r = tc.get("/api/scenes/i3508-route-mix/engine-status?repo=i3508/repo1")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["low_score_nodes"] == ["qa"]
        assert body["offline_nodes"] == []
        assert any(e.get("health_abnormal") for e in body["engines"])


class TestUidBindingPreserved:

    def test_update_scene_preserves_uid_string_binding(self, client):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.kernel.session_manager import db, db_lock

        good = client["ids"]["i3508-rt-lowscore"]
        uid = str(uuid.uuid4())
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'i3508-%'")
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled) "
                "VALUES ('i3508-s4', 'I3508 S4', ?, '[]', 1, 0)", (_REPO_KEY,))
            db.commit()
        try:
            with patch("src.domains.mgmt.user.db.get_runtime_id_by_engine_uid",
                       return_value=good), \
                 patch("src.domains.mgmt.user.db.get_engine_uid_by_runtime_id",
                       return_value=None):
                with TestClient(app) as tc:
                    r = tc.put("/api/scenes/i3508-s4?repo=i3508/repo1", json={
                        "nodes": [{"id": "coding", "tag": "coding", "skill": "",
                                   "engine_runtime_ids": [uid]}],
                    })
            assert r.status_code == 200, r.text
            with db_lock:
                c = db.cursor()
                c.execute("SELECT nodes_json FROM devops_pipeline_scene "
                          "WHERE scene_id='i3508-s4' AND repo_key=?", (_REPO_KEY,))
                import json as _json
                node = next(n for n in _json.loads(c.fetchone()[0])
                            if (n.get("id") or n.get("tag")) == "coding")
            assert node["engine_runtime_ids"] == [good]
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'i3508-%'")
                db.commit()


class TestHealthQueryFailure:

    def test_query_failure_not_counted_as_offline(self, client):
        rid = client["ids"]["i3508-rt-lowscore"]
        nodes = [{"id": "sre", "tag": "sre", "enabled": True, "engine_runtime_ids": [rid]}]
        with patch("src.domains.runtime.public.runtime_health_row",
                   side_effect=RuntimeError("runtime db down")):
            status = _scene_status("i3508-qf", nodes)
        assert status["offline_nodes"] == []
        assert status["all_offline"] is False
        assert status["low_score_nodes"] == []
        entry = next(e for e in status["engines"] if e["id"] == rid)
        assert entry["reachability"] == "unknown"
        assert entry["query_failed"] is True
        assert "暂不可用" in entry["reason"]

    def test_health_read_is_side_effect_free(self, client):
        from src.domains.mgmt.routes.scenes import _engine_health_entry
        from src.kernel.session_manager import db, db_lock

        rid = client["ids"]["i3508-rt-lowscore"]
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (rid,))
            db.commit()
        entry = _engine_health_entry(rid, "qa")
        assert entry["health_score"] is None
        assert entry["reachability"] == "reachable"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_health_scores WHERE runtime_id=?", (rid,))
            assert c.fetchone()[0] == 0

