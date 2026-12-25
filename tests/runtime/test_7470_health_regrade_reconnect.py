"""Issue #7470：心跳过期与探活瞬时失败分级、并发占用降级、0 分恢复入口。

验收对应：
- 心跳过期超阈值（默认 max(100s, 15s×3)）→ 真离线 heartbeat_expired，健康分 0；
- 心跳新鲜 + 探活单次失败 → probe_transient degraded，保留原分；
- 启动并发占用 → concurrent_occupied degraded，不进入连败链；
- 0 分引擎恢复入口强制重算后回到原分。
"""
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.domains.runtime.engine import health_scorer, probe_dispatch
from src.kernel.session_manager import db, db_lock


def _row(credential_id, status, last_seen_at, healthy, installed, probe_status,
         probe_fail_count=0, probe_reason="", probe_error=""):
    return (credential_id, status, last_seen_at, healthy, installed, probe_status,
            probe_fail_count, probe_reason, probe_error)


def _patch_row(row):
    mock_db = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = row
    mock_db.return_value.cursor.return_value = mock_cursor
    mock_lock = MagicMock()
    mock_lock.return_value.__enter__ = MagicMock()
    mock_lock.return_value.__exit__ = MagicMock(return_value=False)
    return mock_db, mock_lock


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _ago_iso(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _empty_stats():
    return {"total": 0, "failed": 0, "completed": 0,
            "consecutive_failures": 0, "last_status": ""}


def _state(row):
    mock_db, mock_lock = _patch_row(row)
    with patch.object(health_scorer, '_db', mock_db), \
         patch.object(health_scorer, '_lock', mock_lock):
        return health_scorer._heartbeat_state(7470001)


def _compute(row, rid=7470001):
    mock_db, mock_lock = _patch_row(row)
    with patch.object(health_scorer, '_db', mock_db), \
         patch.object(health_scorer, '_lock', mock_lock), \
         patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
         patch.object(health_scorer, '_persist_score'):
        return health_scorer._compute_and_persist(rid)


class TestHeartbeatGrading:
    def test_transient_probe_failure_keeps_score(self):
        state = _state(_row(1, "online", _now_iso(), 1, 1, "fail",
                            probe_fail_count=1, probe_reason="network"))
        assert state == {"alive": True, "state": "degraded",
                         "reason": "probe_transient"}
        data = _compute(_row(1, "online", _now_iso(), 1, 1, "fail",
                             probe_fail_count=1, probe_reason="network"))
        assert data["health_score"] == 100
        assert data["heartbeat_alive"] is True
        assert data["health_degraded"] is True
        assert data["health_degrade_reason"] == "probe_transient"

    def test_structural_probe_failure_zeroes_score(self):
        state = _state(_row(1, "online", _now_iso(), 1, 1, "fail",
                            probe_fail_count=2, probe_reason="startup"))
        assert state["alive"] is False
        assert state["reason"] == "probe_failed"
        data = _compute(_row(1, "online", _now_iso(), 1, 1, "fail",
                             probe_fail_count=2, probe_reason="startup"))
        assert data["health_score"] == 0
        assert data["heartbeat_alive"] is False

    def test_heartbeat_expired_zeroes_score(self):
        state = _state(_row(1, "online", _ago_iso(400), 1, 1, "ok"))
        assert state == {"alive": False, "state": "offline",
                         "reason": "heartbeat_expired"}
        data = _compute(_row(1, "online", _ago_iso(400), 1, 1, "ok"))
        assert data["health_score"] == 0

    def test_concurrent_occupied_is_degraded_not_failure(self):
        state = _state(_row(1, "online", _now_iso(), 1, 1, "fail",
                            probe_fail_count=5,
                            probe_reason="concurrent_occupied"))
        assert state == {"alive": True, "state": "degraded",
                         "reason": "concurrent_occupied"}
        data = _compute(_row(1, "online", _now_iso(), 1, 1, "fail",
                             probe_fail_count=5,
                             probe_reason="concurrent_occupied"))
        assert data["health_score"] == 100
        assert data["health_degraded"] is True
        assert data["health_degrade_reason"] == "concurrent_occupied"

    def test_local_transient_probe_failure_keeps_score(self):
        state = _state(_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 1,
                            "failed", probe_fail_count=1))
        assert state["alive"] is True
        assert state["state"] == "degraded"

    def test_local_structural_probe_failure_zeroes_score(self):
        state = _state(_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 1,
                            "failed", probe_fail_count=3))
        assert state["alive"] is False


class TestProbeClassification:
    @pytest.mark.parametrize("error", [
        "engine is busy", "concurrent session in use", "at capacity",
        "already running another task",
    ])
    def test_concurrent_markers_classified(self, error):
        assert (probe_dispatch._classify_probe_failure(error)
                == probe_dispatch._PROBE_FAIL_CONCURRENT)

    @pytest.mark.parametrize("error", [
        "port 8081 is in use", "port 8081 already in use",
        "listen tcp :8081: bind: address already in use",
        "EADDRINUSE: address already in use 0.0.0.0:8081",
    ])
    def test_port_conflict_not_classified_concurrent(self, error):
        from src.domains.runtime.engine.health import is_concurrent_occupied
        assert is_concurrent_occupied(error=error) is False
        assert (probe_dispatch._classify_probe_failure(error)
                != probe_dispatch._PROBE_FAIL_CONCURRENT)

    def test_unrelated_error_still_classified(self):
        assert (probe_dispatch._classify_probe_failure("model not found")
                == probe_dispatch._PROBE_FAIL_CLI)


def _request():
    req = MagicMock()
    req.client.host = "127.0.0.1"
    req.headers = {}
    return req


class TestRecoveryEntry:
    def test_recalc_returns_restored_score(self):
        from src.domains.runtime.routes import runtime as runtime_routes
        with patch("src.domains.runtime.engine.health_scorer.get_health_score",
                   return_value={"health_score": 100, "heartbeat_alive": True,
                                 "health_abnormal": False, "health_reason": "",
                                 "health_degraded": False,
                                 "health_degrade_reason": ""}), \
             patch("src.domains.mgmt.public.log_audit"):
            out = runtime_routes.machine_health_recalc(7470001, _request(),
                                                       user={"id": 1})
        assert out["health_score"] == 100
        assert out["heartbeat_alive"] is True

    def test_recalc_missing_engine_404(self):
        from fastapi import HTTPException

        from src.domains.runtime.routes import runtime as runtime_routes
        with patch("src.domains.runtime.engine.health_scorer.get_health_score",
                   return_value=None), pytest.raises(HTTPException) as exc:
            runtime_routes.machine_health_recalc(7470001, _request(),
                                                 user={"id": 1})
        assert exc.value.status_code == 404


class TestRecalcAuthAudit:
    """Issue #7470 F7：写入口收紧到引擎归属矩阵并落审计（旧分/新分/操作者）。"""

    @pytest.fixture(autouse=True)
    def _clean_recalc_data(self):
        def _run():
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                          "(SELECT id FROM agent_runtimes WHERE name LIKE 'b7470h-%')")
                c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'b7470h-%'")
                c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'b7470h-%'")
                c.execute("DELETE FROM audit_logs WHERE event_type='engine_health_recalc'")
                db.commit()
        _run()
        yield _run()
        from src.api.deps import _resolve_user_or_platform_admin
        from src.api.main import app
        app.dependency_overrides.pop(_resolve_user_or_platform_admin, None)

    def _mk_engine(self, owner_name="owner_alice"):
        token = "rta_" + secrets.token_urlsafe(16)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_id, owner_name, status, org_id) VALUES (?,?,?,?,?,?,'active','')",
                (hashlib.sha256(token.encode()).hexdigest(),
                 "b7470h-cred-" + secrets.token_hex(4), "dev-b7470h", "user",
                 "4001", owner_name))
            cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
                "healthy, installed, scope, owner_id, org_id, agent_tags) "
                "VALUES (?,?,?, 'online', 1, 1, 'user', '4001', '', '[]')",
                ("b7470h-" + secrets.token_hex(4), "b7470h", cid))
            rid = c.lastrowid
            db.commit()
        return rid

    def _post(self, user, rid):
        from fastapi.testclient import TestClient
        from src.api.deps import _resolve_user_or_platform_admin
        from src.api.main import app
        app.dependency_overrides[_resolve_user_or_platform_admin] = lambda: user
        client = TestClient(app)
        return client.post(f"/api/runtime/admin/machine-health/{rid}/recalc")

    def _audits(self):
        with db_lock:
            rows = db.cursor().execute(
                "SELECT operator_id, detail FROM audit_logs "
                "WHERE event_type='engine_health_recalc' ORDER BY seq DESC").fetchall()
        out = []
        for operator_id, detail in rows:
            try:
                out.append((operator_id, json.loads(detail or "{}")))
            except Exception:
                continue
        return out

    def test_non_owner_post_403(self):
        rid = self._mk_engine(owner_name="owner_alice")
        with patch("src.domains.runtime.engine.health_scorer.get_health_score") as get_score:
            r = self._post({"id": 4002, "username": "mallory", "auth_type": "jwt",
                            "is_platform_admin": False}, rid)
        assert r.status_code == 403, r.text
        assert not get_score.called, "非属主请求必须在鉴权层拦截，不得触发重算写库"
        assert not self._audits()

    def test_session_token_post_403(self):
        rid = self._mk_engine(owner_name="owner_alice")
        with patch("src.domains.runtime.engine.health_scorer.get_health_score") as get_score:
            r = self._post({"id": 4001, "username": "", "auth_type": "session_token",
                            "is_platform_admin": False}, rid)
        assert r.status_code == 403, r.text
        assert not get_score.called
        assert not self._audits()

    def test_owner_recalc_writes_audit_row(self):
        rid = self._mk_engine(owner_name="owner_alice")
        old = {"health_score": 0, "heartbeat_alive": False, "health_abnormal": True,
               "health_reason": "heartbeat_lost", "health_degraded": False,
               "health_degrade_reason": ""}
        new = {"health_score": 100, "heartbeat_alive": True, "health_abnormal": False,
               "health_reason": "", "health_degraded": False,
               "health_degrade_reason": ""}

        def _fake_get(runtime_id, force_refresh=False, allow_compute=True):
            assert runtime_id == rid
            return new if force_refresh else old

        with patch("src.domains.runtime.engine.health_scorer.get_health_score",
                   side_effect=_fake_get):
            r = self._post({"id": 4001, "username": "owner_alice", "auth_type": "jwt",
                            "is_platform_admin": False}, rid)
        assert r.status_code == 200, r.text
        assert r.json()["health_score"] == 100
        audits = [(op, d) for op, d in self._audits()
                  if int(d.get("runtime_id") or 0) == int(rid)]
        assert audits, "recalc 未落 audit_logs（EVENT_TYPES 未登记时 log_audit 直接 return）"
        operator_id, detail = audits[0]
        assert str(operator_id) == "4001"
        assert detail.get("operator") == "owner_alice"
        assert detail.get("old_score") == 0
        assert detail.get("new_score") == 100
        assert detail.get("source") == "runtime_machine_health_recalc"


class TestHeartbeatIngestConcurrent:
    """并发占用心跳端到端：不进入连败链，也不误触发后端熔断（Issue #7470）。"""

    def _row_backend(self, name, cid):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT healthy, probe_fail_count, backend_status, circuit_open_until "
                "FROM agent_runtimes WHERE name=? AND credential_id=?",
                (name, cid)).fetchone()

    def test_busy_heartbeat_not_counted_and_circuit_untouched(self):
        import uuid
        from probe_state_support import (
            cleanup, heartbeat, insert_credential, insert_runtime)
        cid = insert_credential("cred-7470")
        name = f"engine-7470-busy-{uuid.uuid4().hex[:6]}"
        try:
            rid = insert_runtime(cid, name, healthy=1, probe_fail_count=1)
            heartbeat({name: {"status": "fail", "latency": 0,
                              "last_probe": "2026-12-18T00:00:01+00:00",
                              "reason": "concurrent_occupied",
                              "error": "engine is busy"}}, [rid], cid)
            healthy, count, bstatus, until = self._row_backend(name, cid)
            assert count == 1, "并发占用不得递增 probe_fail_count"
            assert healthy == 1, "并发占用不得改写 healthy"
            assert bstatus != "degraded", "并发占用不得把后端能力闸打到 degraded"
            assert not until, "并发占用不得开后端熔断冷却"
        finally:
            cleanup(cid)

    @pytest.mark.parametrize("error", [
        "address already in use", "port 8081 is in use",
    ])
    def test_port_conflict_is_failure_not_concurrent(self, error):
        import uuid
        from probe_state_support import (
            cleanup, heartbeat, insert_credential, insert_runtime)
        cid = insert_credential("cred-7470p")
        name = f"engine-7470-port-{uuid.uuid4().hex[:6]}"
        try:
            rid = insert_runtime(cid, name, healthy=1, probe_fail_count=1)
            heartbeat({name: {"status": "fail", "latency": 0,
                              "last_probe": "2026-12-18T00:00:02+00:00",
                              "reason": "startup",
                              "error": error}}, [rid], cid)
            healthy, count, _bstatus, _until = self._row_backend(name, cid)
            assert count == 2, "端口冲突是结构性失败，须计入 probe_fail_count"
            assert healthy == 0, "连续探活失败应摘除 healthy"
        finally:
            cleanup(cid)


def _read_counter(counter, **labels):
    return counter.labels(**labels)._value.get()


class TestObservabilityMetrics:
    """Issue #7470 QA（架构 A13）：健康跃迁/重算/重注册三事件应有可聚合 Counter。"""

    def test_health_transition_increments_counter(self):
        c = health_scorer._health_transition_total
        if c is None:
            pytest.skip("prometheus_client 不可用（降级形态）")
        rid = 7470901
        health_scorer._cache[rid] = {
            "score": 0, "data": {"health_score": 0, "health_degraded": False},
        }
        try:
            before = _read_counter(c, event="health_recovered", reason="unknown")
            health_scorer._log_health_transition(rid, {
                "health_score": 100, "health_degraded": False})
            after = _read_counter(c, event="health_recovered", reason="unknown")
        finally:
            health_scorer._cache.pop(rid, None)
        assert after == before + 1

    def test_recalc_increments_counter_ok_and_not_found(self):
        from fastapi import HTTPException

        from src.domains.runtime.routes import runtime as runtime_routes
        c = health_scorer._health_recalc_total
        if c is None:
            pytest.skip("prometheus_client 不可用（降级形态）")
        ok_before = _read_counter(c, outcome="ok")
        with patch("src.domains.runtime.engine.health_scorer.get_health_score",
                   return_value={"health_score": 100, "heartbeat_alive": True,
                                 "health_abnormal": False, "health_reason": "",
                                 "health_degraded": False,
                                 "health_degrade_reason": ""}), \
             patch("src.domains.mgmt.public.log_audit"):
            runtime_routes.machine_health_recalc(7470001, _request(), user={"id": 1})
        assert _read_counter(c, outcome="ok") == ok_before + 1

        nf_before = _read_counter(c, outcome="not_found")
        with patch("src.domains.runtime.engine.health_scorer.get_health_score",
                   return_value=None), pytest.raises(HTTPException):
            runtime_routes.machine_health_recalc(7470001, _request(), user={"id": 1})
        assert _read_counter(c, outcome="not_found") == nf_before + 1

    def test_reregister_trigger_increments_counter(self):
        import asyncio
        from src.domains.runtime.engine import agent as agent_mod
        c = agent_mod._reregister_event_total
        if c is None:
            pytest.skip("prometheus_client 不可用（降级形态）")

        async def _fake_rereg(client, installed, device_name, cli_version=""):
            return [7], {7: "coding"}, installed

        before = _read_counter(c, event="reregister_trigger",
                               trigger="forced", result="unknown")
        asyncio.run(agent_mod._reregister_cycle(
            object(), [{"name": "coding", "installed": True}], "dev",
            now=1000.0, last_reregister=0.0, last_fast_scan=0.0, force=True,
            reregister_fn=_fake_rereg, probe_fn=lambda *a, **k: None))
        after = _read_counter(c, event="reregister_trigger",
                              trigger="forced", result="unknown")
        assert after == before + 1


def _capture_feature_spans(monkeypatch):
    """记录 feature_span 名（OTel 未启用时它是空上下文，这里只验接线）。"""
    import src.kernel.otel as otel

    rec = []

    class _Ctx:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            rec.append(self.name)
            return None

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(otel, "feature_span", lambda name, attrs=None: _Ctx(name))
    return rec


class TestObservabilitySpans:
    """Issue #7470 QA（架构 A13 F1）：重注册/健康跃迁/重算必须接 Tempo span。"""

    def test_reregister_cycle_span_wired(self, monkeypatch):
        import asyncio
        from src.domains.runtime.engine import agent as agent_mod
        rec = _capture_feature_spans(monkeypatch)

        async def _fake_rereg(client, installed, device_name, cli_version=""):
            return [7], {7: "coding"}, installed

        asyncio.run(agent_mod._reregister_cycle(
            object(), [{"name": "coding"}], "dev",
            now=1000.0, last_reregister=0.0, last_fast_scan=0.0, force=True,
            reregister_fn=_fake_rereg, probe_fn=lambda *a, **k: None))
        assert "runtime.reregister.cycle" in rec, "重注册链路必须有 span"

    def test_health_transition_span_wired(self, monkeypatch):
        rec = _capture_feature_spans(monkeypatch)
        rid = 7470902
        health_scorer._cache[rid] = {
            "score": 0, "data": {"health_score": 0, "health_degraded": False},
        }
        try:
            health_scorer._log_health_transition(rid, {
                "health_score": 100, "health_degraded": False})
        finally:
            health_scorer._cache.pop(rid, None)
        assert "runtime.health.transition" in rec, "健康跃迁必须有 span"

    def test_health_compute_span_wired(self, monkeypatch):
        rec = _capture_feature_spans(monkeypatch)
        _compute(_row(1, "online", _now_iso(), 1, 1, "ok"))
        assert "runtime.health.compute" in rec, "健康分重算必须有 span"
