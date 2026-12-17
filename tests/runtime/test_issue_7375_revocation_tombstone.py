"""Issue #7375：runtime 凭据撤销墓碑 + burst 归因/双层抑制 + worker 立即收口。

覆盖验收四条：
- 墓碑写入与反查（insight public seam；吊销=物理删除后 diag 不再恒 unknown）；
- burst ERROR 归因字段（credential/runtime_ids/engines/device_name）与同 hash 跨
  master 24h 持久抑制（多连接模拟第二台 master）；
- 401 detail 结构化撤销信号（credential_signal）——message/code 语义不变（红线回归）；
- worker 识别信号立即 retire（不等 5 轮）；旧版无信号时 5 轮兜底保持。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.routes import runtime as rt  # noqa: E402

TEST_DB = os.path.join(ROOT, "data", "test_sessions.db")

SIGNAL_BODY = ('{"detail":{"code":401,"message":"runtime credential revoked or not found",'
               '"credential_signal":{"code":"credential_revoked_deleted","credential_id":42}}}')
NO_SIGNAL_BODY = ('{"detail":{"code":401,"message":"runtime credential revoked or not found"}}')


def _token(i: int = 0) -> str:
    return f"rta_issue7375_tomb_{i}_{uuid.uuid4().hex[:8]}"


def _full_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _reset_reject_state(monkeypatch):
    """聚合状态隔离 + 阈值窗口 env 固定；用例后清掉本单写入的墓碑行。"""
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "3")
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "100")
    rt._CRED_REJECT_STATE.clear()
    yield
    rt._CRED_REJECT_STATE.clear()


@pytest.fixture()
def api_client():
    from src.domains.runtime.routes.runtime import router

    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)


def _seed_credential(token: str, status: str = "active", device: str = "worker-7375"):
    th = _full_hash(token)
    name = f"cred-7375-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) VALUES (?, ?, ?, 'user', 'tester', ?, '')",
            (th, name, device, status))
        cid = c.lastrowid
        db.commit()
    return cid, th, name


def _delete_credential(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _write_tombstone(cid: int, th: str, name: str = "tomb-name", device: str = "worker-7375"):
    from src.domains.insight.public import write_tombstone
    assert write_tombstone(cid, th, name=name, device_name=device, owner_name="tester")


def _cleanup_tombstone(th: str):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_obs_runtime_credential_tombstones WHERE token_hash=?",
                  (th,))
        db.commit()


class TestTombstoneRoundTrip:
    """墓碑写入与反查（insight public seam——跨域调用方真正走的面）。"""

    def test_write_then_lookup(self):
        from src.domains.insight.public import lookup_tombstone
        th = _full_hash(_token())
        try:
            _write_tombstone(42, th)
            tb = lookup_tombstone(th)
            assert tb is not None
            assert tb["credential_id"] == 42
            assert tb["name"] == "tomb-name"
            assert tb["device_name"] == "worker-7375"
            assert tb["owner_name"] == "tester"
            assert tb["revoked_at"], "revoked_at 必须落时间戳"
        finally:
            _cleanup_tombstone(th)

    def test_rewrite_keeps_burst_alarm_state(self):
        """同 hash 重写墓碑：快照覆盖但抑制状态保留（观测事实不属于快照）。"""
        from src.domains.insight.observability.runtime_credential_tombstones import (
            burst_alarm_accept, token_fp_of)
        from src.domains.insight.public import lookup_tombstone
        th = _full_hash(_token())
        try:
            _write_tombstone(7, th)
            assert burst_alarm_accept(th) is True, "首个 24h 告警必须放行"
            _write_tombstone(7, th, name="renamed")
            assert burst_alarm_accept(th) is False, "重写墓碑不得重置抑制窗口"
            tb = lookup_tombstone(th)
            assert tb["name"] == "renamed"
            assert token_fp_of(th) == "sha256:" + th[:12], \
                "token_fp 必须与拒绝台账指纹同口径（sha256 前 12 位）"
        finally:
            _cleanup_tombstone(th)

    def test_lookup_miss_returns_none(self):
        from src.domains.insight.public import lookup_tombstone
        assert lookup_tombstone("f" * 64) is None
        assert lookup_tombstone("") is None


class TestRejectDiag:
    def test_diag_revoked_deleted_from_tombstone(self):
        diag, hint, engines = rt._credential_reject_diag(
            None, tombstone={"credential_id": 42, "name": "cred-a",
                             "device_name": "worker-7375", "owner_name": "tester"})
        assert diag == "revoked_deleted"
        assert "cred id=42" in hint and "cred-a" in hint
        assert "deleted(revoked)" in hint
        assert engines == [], "引擎行已随吊销级联删除，不再回查"

    def test_diag_unknown_without_tombstone(self):
        assert rt._credential_reject_diag(None)[0] == "unknown"


class TestHTTP401SignalAndDiag:
    """HTTP 层：撤销（删除行）后 401 语义不变 + 增量信号与归因（红线回归）。"""

    def test_deleted_credential_401_carries_signal_and_diag(self, api_client, caplog):
        token = _token()
        cid, th, name = _seed_credential(token)
        try:
            _delete_credential(cid)          # 吊销=物理删除行
            _write_tombstone(cid, th, name=name)
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                resp = api_client.post(
                    "/api/runtime/register",
                    json={"device_name": "worker-7375",
                          "runtimes": [{"name": "opencode", "version": "1.0"}]},
                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 401
            detail = resp.json()["detail"]
            # 红线：code/message 语义不变
            assert detail["message"] == "runtime credential revoked or not found"
            assert detail["code"] == 401
            # 增量结构化撤销信号（新版 worker 识别后立即 retire）
            sig = detail.get("credential_signal") or {}
            assert sig.get("code") == "credential_revoked_deleted"
            assert sig.get("credential_id") == cid
            # 拒绝日志归因：不再恒 unknown
            warn = [r.getMessage() for r in caplog.records
                    if "runtime credential rejected:" in r.getMessage()]
            assert warn, "拒绝日志必须留痕"
            msg = warn[0]
            assert f"cred id={cid}" in msg
            assert "deleted(revoked)" in msg
        finally:
            _cleanup_tombstone(th)

    def test_unknown_token_401_has_no_signal(self, api_client, caplog):
        """token 抄错/从未签发：无墓碑 → 无信号、diag=unknown（向后兼容）。"""
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            resp = api_client.post(
                "/api/runtime/register",
                json={"device_name": "typo-worker",
                      "runtimes": [{"name": "opencode", "version": "1.0"}]},
                headers={"Authorization": "Bearer rta_7375_never_issued"})
        assert resp.status_code == 401
        detail = resp.json()["detail"]
        assert detail["message"] == "runtime credential revoked or not found"
        assert "credential_signal" not in detail
        assert "cred=unknown(no row for this hash)" in [
            r.getMessage() for r in caplog.records
            if "runtime credential rejected:" in r.getMessage()][0]

    def test_tombstone_lookup_failure_keeps_401(self, api_client, monkeypatch, caplog):
        """墓碑查询抛错 → 回落 unknown、不加信号：观测缺位绝不改变 401（红线）。"""
        token = _token()
        cid, th, name = _seed_credential(token)
        try:
            _delete_credential(cid)
            _write_tombstone(cid, th, name=name)

            def _boom(token_hash):
                raise RuntimeError("insight down")

            monkeypatch.setattr(
                "src.domains.insight.public.lookup_tombstone", _boom)
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                resp = api_client.post(
                    "/api/runtime/register",
                    json={"device_name": "worker-7375"},
                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 401
            detail = resp.json()["detail"]
            assert detail["message"] == "runtime credential revoked or not found"
            assert "credential_signal" not in detail
            msg = [r.getMessage() for r in caplog.records
                   if "runtime credential rejected:" in r.getMessage()][0]
            assert "cred=unknown(no row for this hash)" in msg
        finally:
            _cleanup_tombstone(th)


class TestBurstAttributionAndCrossMasterSuppression:
    def test_burst_error_carries_attribution(self, caplog):
        """burst ERROR 必须含 credential/runtime_ids/engines/device_name 归因。"""
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            for _t in (1000, 1010, 1020):
                fired = rt._record_credential_rejection(
                    "5.5.5.5", "73750001", "revoked_deleted", now_ts=_t,
                    credential_id=42, cred_hint="cred id=42 name='cred-a' status=deleted",
                    device_name="worker-7375", engines=["opencode"],
                    runtime_ids=[7, 8], token_hash="a" * 64)
        assert fired["burst_alarm"] is True
        errs = [r.getMessage() for r in caplog.records
                if "runtime credential rejected burst" in r.getMessage()]
        assert len(errs) == 1
        msg = errs[0]
        assert "credential=42" in msg
        assert "device_name=worker-7375" in msg
        assert "runtime_ids=[7, 8]" in msg
        assert "engines=['opencode']" in msg

    def test_cross_master_24h_persistent_suppression(self, caplog):
        """第二层持久抑制：清内存态模拟第二台 master（不同 IP、同 hash）→ 不再出声。"""
        th = _full_hash(_token())
        try:
            _write_tombstone(1, th, name="storm-cred")   # 持久抑制只对墓碑命中 hash 生效
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _t in (1000, 1010, 1020):
                    rt._record_credential_rejection(
                        "1.1.1.1", "73750002", "revoked_deleted", now_ts=_t,
                        credential_id=1, token_hash=th)
            first = [r.getMessage() for r in caplog.records
                     if "runtime credential rejected burst" in r.getMessage()]
            assert len(first) == 1, "第一台 master 出一条聚合告警"

            # 模拟第二台 master：独立进程 = 内存态为空；同秒各过内存窗口。
            rt._CRED_REJECT_STATE.clear()
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _t in (2000, 2010, 2020):
                    fired2 = rt._record_credential_rejection(
                        "2.2.2.2", "73750002", "revoked_deleted", now_ts=_t,
                        credential_id=1, token_hash=th)
            assert fired2["burst_alarm"] is False, "同 hash 24h 内第二台 master 必须被持久抑制"
            assert not [r for r in caplog.records
                         if "runtime credential rejected burst" in r.getMessage()]

            # 多连接证据：第二台 master 用自己的 sqlite 连接读墓碑行
            with sqlite3.connect(TEST_DB) as conn:
                row = conn.execute(
                    "SELECT last_burst_alarm_at FROM "
                    "grape_t_obs_runtime_credential_tombstones WHERE token_hash=?",
                    (th,)).fetchone()
            assert row and row[0], "抑制时间戳必须已持久化"

            # 窗口滑过（>24h）后放行重燃
            past = datetime.fromisoformat(
                datetime.now(timezone.utc).isoformat()).timestamp() - 90000
            with sqlite3.connect(TEST_DB) as conn:
                conn.execute(
                    "UPDATE grape_t_obs_runtime_credential_tombstones "
                    "SET last_burst_alarm_at=? WHERE token_hash=?",
                    (datetime.fromtimestamp(past, timezone.utc)
                     .isoformat(timespec="microseconds"), th))
                conn.commit()
            from src.domains.insight.public import burst_alarm_accept
            assert burst_alarm_accept(th) is True, "24h 后同 hash 重新放行"
        finally:
            _cleanup_tombstone(th)

    def test_layer2_only_applies_to_tombstone_hashes(self, caplog):
        """非墓碑 hash（diag != revoked_deleted）不进第二层：内存窗口语义不变（#3878 回归）。"""
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            for _t in (1000, 1010, 1020):
                fired = rt._record_credential_rejection(
                    "3.3.3.3", "73750003", "revoked", now_ts=_t)
        assert fired["burst_alarm"] is True
        assert len([r for r in caplog.records
                    if "runtime credential rejected burst" in r.getMessage()]) == 1


class TestWorkerSignalParsing:
    """worker 侧：401 body 结构化信号的解析 seam（client.py 唯一实现）。"""

    def test_parse_fastapi_detail_shape(self):
        from src.domains.runtime.engine.client import _revoked_deleted_signal
        assert _revoked_deleted_signal(SIGNAL_BODY) == (True, 42)

    def test_parse_bare_and_no_signal_shapes(self):
        from src.domains.runtime.engine.client import _revoked_deleted_signal
        assert _revoked_deleted_signal(NO_SIGNAL_BODY) == (False, 0)
        assert _revoked_deleted_signal("") == (False, 0)
        assert _revoked_deleted_signal("not json") == (False, 0)

    def test_error_carries_immediate_flag(self):
        from src.domains.runtime.engine.client import CredentialRevokedError
        e = CredentialRevokedError("/api/runtime/heartbeat", SIGNAL_BODY)
        assert e.revoked_deleted is True and e.credential_id == 42
        # 旧版调用形态（仅 path）：无信号 → 5 轮兜底语义不变
        legacy = CredentialRevokedError("register rejected with HTTP 401")
        assert legacy.revoked_deleted is False and legacy.credential_id == 0


class TestPullWorkerImmediateRetire:
    """pull_worker：识别撤销信号 → 立即 retire（不等 5 轮）；无信号 → streak 照旧。"""

    def test_heartbeat_retires_immediately_on_signal(self, monkeypatch):
        from src.domains.runtime.engine import pull_worker as pw
        from src.domains.runtime.engine.client import CredentialRevokedError
        retired = []
        monkeypatch.setattr(pw, "retire_unit", lambda reason: retired.append(reason))

        class _Boom(Exception):
            pass

        monkeypatch.setattr(pw.os, "_exit", lambda code: (_ for _ in ()).throw(_Boom()))

        class _Client:
            async def heartbeat(self, *a, **k):
                raise CredentialRevokedError("/api/runtime/heartbeat", SIGNAL_BODY)

        with pytest.raises(_Boom):
            asyncio.run(pw._heartbeat_loop(_Client()))
        assert len(retired) == 1 and "revoked-deleted" in retired[0]
        assert "401 x5" not in retired[0], "撤销信号必须绕过 5 轮 streak"

    def test_heartbeat_without_signal_keeps_streak(self, monkeypatch):
        from src.domains.runtime.engine import pull_worker as pw
        from src.domains.runtime.engine.client import CredentialRevokedError
        retired = []
        monkeypatch.setattr(pw, "retire_unit", lambda reason: retired.append(reason))

        class _Stop(Exception):
            pass

        async def _fake_sleep(_s):
            raise _Stop()

        monkeypatch.setattr(pw.asyncio, "sleep", _fake_sleep)

        class _Client:
            async def heartbeat(self, *a, **k):
                raise CredentialRevokedError("/api/runtime/heartbeat", NO_SIGNAL_BODY)

        with pytest.raises(_Stop):
            asyncio.run(pw._heartbeat_loop(_Client()))
        assert retired == [], "无信号的第一轮 401 不得立即退役（5 轮兜底保留）"


class TestRevokeWritesTombstone:
    """revoke 主链路（mgmt seam）：删行前写墓碑；墓碑失败不阻断吊销。"""

    def _revoke(self, cid: int):
        from src.domains.mgmt.routes.settings import revoke_runtime_credential
        # 函数级调用：第二位参是 confirm，user 必须走关键字（路由签名里它是 Depends）。
        return revoke_runtime_credential(
            cid, user={"id": 1, "username": "tester", "auth_type": "api_key"})

    def test_revoke_records_tombstone(self):
        from src.domains.insight.public import lookup_tombstone
        token = _token()
        th = _full_hash(token)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, status) VALUES (?, ?, ?, 'user', 'tester', 'active')",
                (th, "rev-cred", "worker-7375"))
            cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, scope) "
                "VALUES (?, 'opencode', 'online', 1, 'user')", (cid,))
            db.commit()
        try:
            out = self._revoke(cid)
            assert "已吊销并删除" in (out or {}).get("message", "")
            tb = lookup_tombstone(th)
            assert tb is not None, "删行前必须写墓碑（401 归因依赖它）"
            assert tb["credential_id"] == cid
            assert tb["device_name"] == "worker-7375"
        finally:
            _delete_credential(cid)
            _cleanup_tombstone(th)

    def test_revoke_survives_tombstone_failure(self, monkeypatch):
        """墓碑写入抛错 → 只告警，吊销主链路照常删行（红线：观测失败不阻断）。"""
        from src.domains.insight.public import lookup_tombstone

        def _boom(*a, **k):
            raise RuntimeError("insight down")

        monkeypatch.setattr("src.domains.insight.public.write_tombstone", _boom)
        token = _token()
        th = _full_hash(token)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, scope, owner_name, status) "
                "VALUES (?, ?, 'user', 'tester', 'active')", (th, "rev-cred-2"))
            cid = c.lastrowid
            db.commit()
        try:
            out = self._revoke(cid)
            assert "已吊销并删除" in (out or {}).get("message", ""), "墓碑失败不得阻断吊销"
            with db_lock:
                c = db.cursor()
                c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
                assert c.fetchone()[0] == 0, "凭据行必须照常删除"
            assert lookup_tombstone(th) is None
        finally:
            _delete_credential(cid)
            _cleanup_tombstone(th)


class TestReissueTodos:
    """「需重新签发」待办：墓碑命中且近窗口拒绝台账仍有活动。"""

    def test_todo_requires_recent_reject_activity(self):
        from src.domains.insight.public import runtime_credential_reissue_todos
        from src.domains.insight.observability.runtime_credential_rejects import clean_ip
        th = _full_hash(_token())
        th2 = _full_hash(_token())
        fp = "sha256:" + th[:12]
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        try:
            _write_tombstone(11, th)
            _write_tombstone(12, th2, name="quiet-cred")   # 无拒绝活动 → 不出待办
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO grape_t_obs_runtime_credential_rejects "
                    "(id, token_fp, ip, method, path, reason, credential_id, "
                    "credential_status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, fp, clean_ip("9.9.9.9"), "POST",
                     "/api/runtime/register", "not_found", 11, "deleted", now))
                db.commit()
            todos = runtime_credential_reissue_todos()
            mine = [t for t in todos if t["credential_id"] == 11]
            assert len(mine) == 1
            assert mine[0]["rejects_in_window"] >= 1
            assert mine[0]["hash8"] == th[:8]
            assert mine[0]["device_name"] == "worker-7375"
            assert all(t["credential_id"] != 12 for t in todos), \
                "无近期拒绝活动的墓碑不得出待办（风暴已收口）"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects WHERE token_fp=?",
                          (fp,))
                db.commit()
            _cleanup_tombstone(th)
            _cleanup_tombstone(th2)
