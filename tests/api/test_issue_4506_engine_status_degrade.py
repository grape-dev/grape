# -*- coding: utf-8 -*-
"""Issue #4506 回归：engine-status 健康分读取失败显式降级（不静默、不误报）。

事故原样：2026-11-26T16:17:07Z 部署包瞬时缺
`src/domains/runtime/engine/health_scorer.py`，一次 engine-status 请求对 12 台 runtime
（24 条绑定）读健康分全部抛 `No module named`；旧实现只打 warning 并把聚合判空，
响应里没有任何降级标记 → 派发前预检「看不见」健康数据缺失。

验收（对应 Issue Spec）：
1. 健康读失败仍返回 200，条目保留 health_score=None 且带 health_degraded/health_error；
2. 聚合新增 degraded_nodes / health_unavailable，且**不**误报 offline_nodes / low_score_nodes；
3. 失败日志为 error 级且含 runtime id（固定 "health_scorer" 前缀，obs q 可检索）；
4. 混合节点（一台健康 + 一台降级）仍不误入 low_score。
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

_REPO_KEY = "gitcode:i4506/repo1"
_MISSING_MSG = "No module named 'src.domains.runtime.engine.health_scorer'"


@pytest.fixture()
def engines():
    """两台在线可达引擎：#1 健康分正常，#2 用于健康读失败注入。"""
    from src.kernel.session_manager import db, db_lock

    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i4506-rt-%')")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i4506-rt-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i4506-rt-%'")
        for name in ("i4506-rt-ok", "i4506-rt-boom"):
            c.execute("INSERT INTO agent_runtimes "
                      "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                      "VALUES (?, ?, 1, 'online', 1, 1, ?)", (name, name, now))
        db.commit()
        c.execute("SELECT id, name FROM agent_runtimes WHERE name LIKE 'i4506-rt-%'")
        ids = {r[1]: r[0] for r in c.fetchall()}
        for rid in ids.values():
            c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                      "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                      "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                      "VALUES (?, 80, 20, 4, 16, 0, 0.2, '', 7, ?)", (rid, now))
        db.commit()

    yield ids

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i4506-rt-%')")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i4506-rt-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i4506-rt-%'")
        db.commit()


@pytest.fixture()
def client(engines):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key, require_no_session_token

    user = {"id": 1, "username": "i4506-user", "auth_type": "api_key"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(user)
    app.dependency_overrides[require_no_session_token] = lambda: dict(user)
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


@pytest.fixture()
def client_dual_scope(engines):
    """双 scope 回归：只放行 get_current_user_or_api_key，会话令牌守卫显式拒绝。

    engine-status 是只读端点，基线（含 d073a62 dual-scope 修复）要求会话令牌可读
    （get_current_user_or_api_key）。若回退成 require_no_session_token，本 fixture 里
    该守卫直接抛 403 —— 断言由绿变红，拦得住回退。
    """
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key, require_no_session_token

    user = {"id": 1, "username": "i4506-user", "auth_type": "api_key"}

    def _reject_session_token():
        raise HTTPException(status_code=403, detail="session token not allowed")

    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(user)
    app.dependency_overrides[require_no_session_token] = _reject_session_token
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


def _health_read_fails(runtime_id, force_refresh=False, allow_compute=True):
    raise ModuleNotFoundError(_MISSING_MSG)


def _health_ok(runtime_id, force_refresh=False, allow_compute=True):
    return {"health_score": 80, "health_abnormal": False, "health_reason": ""}


def _nodes(rids, tag="qa"):
    return [{"id": tag, "tag": tag, "enabled": True, "engine_runtime_ids": list(rids)}]


class TestEntryDegrade:
    def test_entry_marks_health_read_failure(self, engines, monkeypatch):
        from src.domains.mgmt.routes import scenes

        calls = []
        monkeypatch.setattr(scenes.log, "error",
                            lambda msg, *a, **k: calls.append(str(msg)), raising=False)
        rid = engines["i4506-rt-boom"]
        with patch("src.domains.runtime.public.get_health_score", side_effect=_health_read_fails):
            entry = scenes._engine_health_entry(rid, "qa")

        assert entry["health_score"] is None
        assert entry["health_degraded"] is True
        assert "ModuleNotFoundError" in entry["health_error"]
        assert "health_scorer" in entry["health_error"]
        assert entry["health_reason"] == "health_unavailable"
        assert "暂不可用" in entry["reason"]
        assert entry["reachability"] == "reachable"
        # 日志 error 级 + runtime id + 固定 health_scorer 前缀（obs q 可检索）
        assert any(f"runtime={rid}" in m and "health_scorer" in m for m in calls), calls

    def test_entry_without_degradation_stays_clean(self, engines):
        from src.domains.mgmt.routes import scenes

        rid = engines["i4506-rt-ok"]
        with patch("src.domains.runtime.public.get_health_score", side_effect=_health_ok):
            entry = scenes._engine_health_entry(rid, "qa")
        assert entry["health_score"] == 80
        assert entry["health_degraded"] is False
        assert entry["health_error"] == ""


class TestAggregateDegrade:
    def _status(self, rids):
        from src.domains.mgmt.routes.scenes import _scene_engine_status
        return _scene_engine_status(f"i4506-{uuid.uuid4().hex[:8]}",
                                    _nodes(rids), repo_key=_REPO_KEY)

    def test_health_read_failure_single_column(self, engines):
        rid = engines["i4506-rt-boom"]
        with patch("src.domains.runtime.public.get_health_score", side_effect=_health_read_fails):
            status = self._status([rid])
        assert status["degraded_nodes"] == ["qa"]
        assert status["health_unavailable"] is True
        # 健康数据缺失 ≠ 引擎异常：两条旧口径都不得命中
        assert status["offline_nodes"] == []
        assert status["low_score_nodes"] == []
        assert status["all_offline"] is False
        entry = next(e for e in status["engines"] if e["id"] == rid)
        assert entry["health_degraded"] is True

    def test_mixed_healthy_and_degraded_not_low_score(self, engines):
        """一台健康 + 一台降级 → 只记 degraded_nodes，不进 low_score_nodes。"""
        ok, boom = engines["i4506-rt-ok"], engines["i4506-rt-boom"]

        def _side_effect(runtime_id, force_refresh=False, allow_compute=True):
            if runtime_id == boom:
                raise ModuleNotFoundError(_MISSING_MSG)
            return _health_ok(runtime_id)

        with patch("src.domains.runtime.public.get_health_score", side_effect=_side_effect):
            status = self._status([ok, boom])
        assert status["degraded_nodes"] == ["qa"]
        assert status["health_unavailable"] is True
        assert status["low_score_nodes"] == []
        assert status["offline_nodes"] == []

    def test_reachability_derive_failure_counts_degraded(self, engines):
        """Issue #4506 复审 Optional：可达性派生失败也要进 degraded_nodes。"""
        rid = engines["i4506-rt-ok"]

        def _boom(*a, **k):
            raise RuntimeError("reachability derive failed")

        with patch("src.domains.runtime.public.engine_health_ok", side_effect=_boom), \
             patch("src.domains.runtime.public.get_health_score", side_effect=_health_ok):
            status = self._status([rid])
        assert status["degraded_nodes"] == ["qa"]
        assert status["health_unavailable"] is True
        assert status["offline_nodes"] == []
        assert status["low_score_nodes"] == []
        entry = next(e for e in status["engines"] if e["id"] == rid)
        assert entry["health_degraded"] is True
        assert "RuntimeError" in entry["health_error"]

    def test_clean_scene_has_no_degrade_fields_set(self, engines):
        with patch("src.domains.runtime.public.get_health_score", side_effect=_health_ok):
            status = self._status([engines["i4506-rt-ok"]])
        assert status["degraded_nodes"] == []
        assert status["health_unavailable"] is False

    def test_mixed_node_degraded_and_real_low_score(self, engines):
        """复审 Optional：同一节点内「一台降级 + 一台可达低分」→ 两条口径并行。"""
        boom, low = engines["i4506-rt-boom"], engines["i4506-rt-ok"]

        def _side_effect(runtime_id, force_refresh=False, allow_compute=True):
            if runtime_id == boom:
                raise ModuleNotFoundError(_MISSING_MSG)
            return {"health_score": 20, "health_abnormal": True,
                    "health_reason": "low_score"}

        with patch("src.domains.runtime.public.get_health_score", side_effect=_side_effect):
            status = self._status([boom, low])
        # 降级引擎本身不计低分，节点内其它可达引擎的真实低分仍单列
        assert status["degraded_nodes"] == ["qa"]
        assert status["low_score_nodes"] == ["qa"]
        assert status["health_unavailable"] is True
        assert status["offline_nodes"] == []


class TestRoute:
    def test_route_session_token_can_read(self, client_dual_scope, engines):
        """Issue #4506 复审 Required：只读 engine-status 必须走 dual scope。

        回归断言：会话令牌守卫被显式拒绝时，端点仍应 200（依赖 get_current_user_or_api_key），
        回退为 require_no_session_token 则 403 —— 回退版本红、恢复后绿。
        """
        rid = engines["i4506-rt-ok"]
        cfg = {"scene_id": "i4506-dual", "nodes": _nodes([rid])}
        with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=cfg), \
             patch("src.domains.runtime.public.get_health_score", side_effect=_health_ok):
            r = client_dual_scope.get(
                "/api/scenes/i4506-dual/engine-status?repo=i4506/repo1")
        assert r.status_code == 200, r.text

    def test_route_200_with_degradation_marker(self, client, engines):
        rid = engines["i4506-rt-boom"]
        cfg = {"scene_id": "i4506-route", "nodes": _nodes([rid])}
        with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=cfg), \
             patch("src.domains.runtime.public.get_health_score",
                   side_effect=_health_read_fails):
            r = client.get("/api/scenes/i4506-route/engine-status?repo=i4506/repo1")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["degraded_nodes"] == ["qa"]
        assert body["health_unavailable"] is True
        assert body["offline_nodes"] == []
        assert body["low_score_nodes"] == []
        entry = next(e for e in body["engines"] if e["id"] == rid)
        assert entry["health_degraded"] is True
        assert entry["health_score"] is None

    def test_route_global_fallback_marks_scene_wide_unavailable(self, client, monkeypatch):
        """复审 Optional：整体查询失败 → health_unavailable=True（场景级不可用）。"""
        from src.domains.mgmt import pipeline_config as _pc

        def _boom(*a, **k):
            raise RuntimeError("config read failed")

        monkeypatch.setattr(_pc, "get_pipeline_config", _boom)
        r = client.get("/api/scenes/i4506-fallback/engine-status?repo=i4506/repo1")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["degraded"] is True
        assert body["health_unavailable"] is True
        # 场景级不可用 ≠ 逐节点降级：没有节点粒度证据时 degraded_nodes 保持空
        assert body["degraded_nodes"] == []
