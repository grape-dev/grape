"""Issue #7375：runtime 凭据撤销墓碑 + burst 归因/跨 master 抑制作业 + worker 立即收口。

验收路径（公开面驱动，私有解析只留最小用例）：
- 401 HTTP 主链：吊销（删除行）后 401 语义不变、增量撤销信号、diag=revoked_deleted；
- burst 聚合 ERROR 的归因字段与同 hash 跨 master 持久抑制（HTTP 拒绝链驱动）；
- 墓碑写入（mgmt revoke / install 删 host）+ 可见性快照，删除回滚不留活跃凭据墓碑；
- 「需重新签发」待办按当前登录身份的 org/scope/owner/repo 可见性收窄；
- worker 识别信号立即 retire（不等 5 轮），旧版无信号时 5 轮兜底保持。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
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

SIGNAL_BODY = ('{"detail":{"code":401,"message":"runtime credential revoked or not found",'
               '"credential_signal":{"code":"credential_revoked_deleted","credential_id":42}}}')
NO_SIGNAL_BODY = ('{"detail":{"code":401,"message":"runtime credential revoked or not found"}}')

_ORG_A = 947401          # 非个人组织 A（当前登录用户所属）
_ORG_B = 947402          # 非个人组织 B（其它租户）
_USER_A = 401           # org A 成员
_USER_B = 402           # org B 成员


def _token(i: int = 0) -> str:
    return f"rta_issue7375_tomb_{i}_{uuid.uuid4().hex[:8]}"


def _full_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _reset_reject_state(monkeypatch):
    """聚合状态、IP 失败预算隔离 + 阈值窗口 env 固定。"""
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "3")
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "100")
    rt._CRED_REJECT_STATE.clear()
    rt.auth_failure_gate.reset()
    yield
    rt._CRED_REJECT_STATE.clear()
    rt.auth_failure_gate.reset()


@pytest.fixture()
def api_client():
    from src.domains.runtime.routes.runtime import router

    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)


def _seed_credential(token: str, status: str = "active", device: str = "worker-7375",
                     scope: str = "user", owner: str = "tester", org_id="", owner_id=""):
    th = _full_hash(token)
    name = f"cred-7375-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, owner_id, org_id, status, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')",
            (th, name, device, scope, owner, owner_id, org_id, status))
        cid = c.lastrowid
        db.commit()
    return cid, th, name


def _delete_credential(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _write_tombstone(cid: int, th: str, *, name: str = "tomb-name", device: str = "worker-7375",
                     owner: str = "tester", org_id=None, scope: str = "user",
                     owner_id=None, repo_key: str = "") -> bool:
    from src.domains.insight.public import write_tombstone
    return write_tombstone(cid, th, name=name, device_name=device, owner_name=owner,
                           org_id=org_id, scope=scope, owner_id=owner_id, repo_key=repo_key)


def _cleanup_tombstone(th: str):
    from src.domains.insight.observability.runtime_credential_tombstones import token_fp_of
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_obs_runtime_credential_tombstones WHERE token_hash=?",
                  (th,))
        c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects WHERE token_fp=?",
                  (token_fp_of(th),))
        db.commit()


def _seed_reject(th: str, credential_id: int, rejected_at: str | None = None):
    """写一条近窗口内的拒绝台账（待办判据）。"""
    from src.domains.insight.observability.runtime_credential_rejects import clean_ip
    from src.domains.insight.observability.runtime_credential_tombstones import token_fp_of
    _ts = rejected_at or datetime.now(timezone.utc).isoformat(timespec="microseconds")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_obs_runtime_credential_rejects "
            "(id, token_fp, ip, method, path, reason, credential_id, "
            "credential_status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, token_fp_of(th), clean_ip("9.9.9.9"), "POST",
             "/api/runtime/register", "not_found", credential_id, "deleted", _ts))
        db.commit()


def _post_register(api_client, token: str, device: str = "worker-7375",
                   runtime_ids=(7, 8)):
    return api_client.post(
        "/api/runtime/register",
        json={"device_name": device, "runtime_ids": list(runtime_ids),
              "runtimes": [{"name": "opencode", "version": "1.0"}]},
        headers={"Authorization": f"Bearer {token}"})


def _burst_messages(caplog):
    return [r.getMessage() for r in caplog.records
            if "runtime credential rejected burst" in r.getMessage()]


class TestTombstoneSnapshot:
    """墓碑写读 seam：重写墓碑覆盖快照但保留跨 master 抑制状态。"""

    def test_rewrite_covers_snapshot_and_keeps_suppression(self):
        from src.domains.insight.observability.runtime_credential_tombstones import token_fp_of
        from src.domains.insight.public import burst_alarm_accept, lookup_tombstone
        th = _full_hash(_token())
        try:
            assert _write_tombstone(7, th, org_id=_ORG_A, scope="repo",
                                    owner_id="alice", repo_key="gitcode:o/r")
            assert burst_alarm_accept(th) is True, "首个窗口告警必须放行"
            assert _write_tombstone(7, th, name="renamed", org_id=_ORG_A)
            assert burst_alarm_accept(th) is False, "重写墓碑不得重置抑制窗口"
            tb = lookup_tombstone(th)
            assert tb["name"] == "renamed"
            assert token_fp_of(th) == "sha256:" + th[:12], \
                "token_fp 必须与拒绝台账指纹同口径（sha256 前 12 位）"
        finally:
            _cleanup_tombstone(th)


class TestHTTP401SignalAndDiag:
    """HTTP 层：撤销（删除行）后 401 语义不变 + 增量信号与归因（红线回归）。"""

    def test_deleted_credential_401_carries_signal_and_diag(self, api_client, caplog):
        token = _token()
        cid, th, name = _seed_credential(token)
        try:
            _delete_credential(cid)          # 吊销=物理删除行
            _write_tombstone(cid, th, name=name)
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                resp = _post_register(api_client, token)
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
            resp = _post_register(api_client, "rta_7375_never_issued", device="typo-worker")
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
                resp = _post_register(api_client, token)
            assert resp.status_code == 401
            detail = resp.json()["detail"]
            assert detail["message"] == "runtime credential revoked or not found"
            assert "credential_signal" not in detail
            msg = [r.getMessage() for r in caplog.records
                   if "runtime credential rejected:" in r.getMessage()][0]
            assert "cred=unknown(no row for this hash)" in msg
        finally:
            _cleanup_tombstone(th)


class TestBurstAlarmOverHTTP:
    """burst 聚合走 401 拒绝链：归因字段完整、跨 master 同 hash 只一条。"""

    def test_burst_error_carries_attribution(self, api_client, caplog):
        token = _token()
        cid, th, name = _seed_credential(token)
        try:
            _delete_credential(cid)
            _write_tombstone(cid, th, name=name)
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _ in range(3):
                    assert _post_register(api_client, token).status_code == 401
            errs = _burst_messages(caplog)
            assert len(errs) == 1
            msg = errs[0]
            assert f"credential={cid}" in msg
            assert "device_name=worker-7375" in msg
            assert "runtime_ids=[7, 8]" in msg
            assert "engines=['opencode']" in msg
            assert "diag=revoked_deleted" in msg
        finally:
            _cleanup_tombstone(th)

    def test_cross_master_persistent_suppression(self, api_client, caplog):
        """第二台 master = 内存态为空、同 hash 再拒 → 持久层抑制，不再出声。"""
        token = _token()
        cid, th, name = _seed_credential(token)
        try:
            _delete_credential(cid)
            _write_tombstone(cid, th, name=name)
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _ in range(3):
                    assert _post_register(api_client, token).status_code == 401
            assert len(_burst_messages(caplog)) == 1, "第一台 master 出一条聚合告警"

            rt._CRED_REJECT_STATE.clear()      # 模拟第二台 master：进程内存态为空
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _ in range(3):
                    assert _post_register(api_client, token).status_code == 401
            assert not _burst_messages(caplog), "同 hash 窗口内第二台 master 必须被持久抑制"

            with db_lock:
                c = db.cursor()
                c.execute("SELECT last_burst_alarm_at FROM "
                          "grape_t_obs_runtime_credential_tombstones WHERE token_hash=?",
                          (th,))
                row = c.fetchone()
            assert row and row[0], "抑制时间戳必须已持久化"
        finally:
            _cleanup_tombstone(th)

    def test_persistent_suppression_only_for_tombstone_hashes(self, api_client, caplog):
        """非墓碑 hash（diag != revoked_deleted）只走内存窗口，语义不变（#3878 回归）。"""
        token = _token()
        cid, th, _name = _seed_credential(token, status="revoked")
        try:
            with caplog.at_level(logging.ERROR, logger="devops-bot"):
                for _ in range(3):
                    assert _post_register(api_client, token).status_code == 401
            errs = _burst_messages(caplog)
            assert len(errs) == 1
            assert "diag=revoked" in errs[0]
        finally:
            _delete_credential(cid)


class TestWorkerSignal:
    """worker 侧信号解析：三种响应体形态 + 错误携带标记（最小用例）。"""

    def test_parse_shapes_and_error_flag(self):
        from src.domains.runtime.engine.client import CredentialRevokedError, _revoked_deleted_signal
        assert _revoked_deleted_signal(SIGNAL_BODY) == (True, 42)
        assert _revoked_deleted_signal(
            '{"code":"credential_revoked_deleted"}') == (True, 0)
        for _body in (NO_SIGNAL_BODY, "", "not json"):
            assert _revoked_deleted_signal(_body) == (False, 0)
        e = CredentialRevokedError("/api/runtime/heartbeat", SIGNAL_BODY)
        assert e.revoked_deleted is True and e.credential_id == 42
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
    """revoke 主链路（mgmt seam）：删行提交后写墓碑（含可见性快照）；失败不阻断。"""

    def _revoke(self, cid: int):
        from src.domains.mgmt.routes.settings import revoke_runtime_credential
        # 函数级调用：第二位参是 confirm，user 必须走关键字（路由签名里它是 Depends）。
        return revoke_runtime_credential(
            cid, user={"id": 1, "username": "tester", "auth_type": "api_key"})

    def test_revoke_records_tombstone_with_scope_snapshot(self):
        from src.domains.insight.public import lookup_tombstone
        token = _token()
        th = _full_hash(token)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, owner_id, org_id, repo_key, status) "
                "VALUES (?, ?, ?, 'user', 'tester', 'u-1', ?, '', 'active')",
                (th, "rev-cred", "worker-7375", str(_ORG_A)))
            cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, scope) "
                "VALUES (?, 'opencode', 'online', 1, 'user')", (cid,))
            db.commit()
        try:
            out = self._revoke(cid)
            assert "已吊销并删除" in (out or {}).get("message", "")
            tb = lookup_tombstone(th)
            assert tb is not None, "删行后必须写墓碑（401 归因依赖它）"
            assert tb["credential_id"] == cid
            assert tb["device_name"] == "worker-7375"
            with db_lock:
                c = db.cursor()
                c.execute("SELECT org_id, scope, owner_id FROM "
                          "grape_t_obs_runtime_credential_tombstones WHERE token_hash=?", (th,))
                snap = c.fetchone()
            assert snap == (str(_ORG_A), "user", "u-1"), \
                "待办可见性依赖吊销时的 org/scope/owner 快照"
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


class TestInstallHostDeleteWritesTombstone:
    """删 install host 经 delete_runtime_credential 直删，同样要落墓碑（Obj.2 覆盖）。"""

    def test_delete_host_records_tombstone(self):
        from src.domains.insight.public import lookup_tombstone
        from src.domains.mgmt.routes.install import delete_install_host

        token = _token()
        th = _full_hash(token)
        hid = f"t7375-{uuid.uuid4().hex[:8]}"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, owner_id, org_id, status) "
                "VALUES (?, 'host-cred', 'worker-7375', 'user', 'tester', 'u-1', ?, 'active')",
                (th, str(_ORG_A)))
            cid = c.lastrowid
            c.execute("INSERT INTO grape_t_install_hosts (id, name, credential_id) "
                      "VALUES (?, 't7375-host', ?)", (hid, cid))
            db.commit()
        try:
            out = delete_install_host(hid, user={"id": 1, "username": "tester"})
            assert out.get("credential_revoked") is True
            tb = lookup_tombstone(th)
            assert tb is not None, "删 host 联动的凭据删除也必须写墓碑"
            assert tb["credential_id"] == cid
            with db_lock:
                c = db.cursor()
                c.execute("SELECT COUNT(*) FROM grape_t_install_hosts WHERE id=?", (hid,))
                assert c.fetchone()[0] == 0
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_install_hosts WHERE id=?", (hid,))
                db.commit()
            _delete_credential(cid)
            _cleanup_tombstone(th)


@pytest.fixture()
def _seed_orgs():
    """两个非个人组织 + 各自一个成员（可见性用例的身份来源）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (_ORG_A, _ORG_B))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_USER_A, _USER_B))
        c.execute("INSERT INTO organization (id, name, slug, owner_id, is_personal) "
                  "VALUES (?,?,?,?,0)", (_ORG_A, "t7375-org-a", "t7375-org-a", _USER_A))
        c.execute("INSERT INTO organization (id, name, slug, owner_id, is_personal) "
                  "VALUES (?,?,?,?,0)", (_ORG_B, "t7375-org-b", "t7375-org-b", _USER_B))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_A, "t7375user_a"))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_B, "t7375user_b"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (_ORG_A, _ORG_B))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_USER_A, _USER_B))
        db.commit()


def _user(user_id: int, username: str, org_id) -> dict:
    return {"id": user_id, "username": username, "auth_type": "jwt", "org_id": str(org_id)}


class TestNeedsReissueVisibility:
    """「需重新签发」待办按当前登录身份收窄：墓碑是全局表，跨租户不得下发。"""

    def _todos(self, user):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        return get_agent_runtimes(user=user)["needs_reissue"]

    def test_todo_requires_recent_reject_activity(self, _seed_orgs):
        th, th_quiet = _full_hash(_token()), _full_hash(_token())
        try:
            assert _write_tombstone(11, th, org_id=_ORG_A, owner="t7375user_a",
                                    owner_id=str(_USER_A))
            assert _write_tombstone(12, th_quiet, org_id=_ORG_A, owner="t7375user_a",
                                    owner_id=str(_USER_A), name="quiet-cred")
            _seed_reject(th, 11)
            todos = self._todos(_user(_USER_A, "t7375user_a", _ORG_A))
            mine = [t for t in todos if t["credential_id"] == 11]
            assert len(mine) == 1
            assert mine[0]["rejects_in_window"] >= 1
            assert mine[0]["device_name"] == "worker-7375"
            assert all(t["credential_id"] != 12 for t in todos), \
                "无近期拒绝活动的墓碑不得出待办（风暴已收口）"
        finally:
            _cleanup_tombstone(th)
            _cleanup_tombstone(th_quiet)

    def test_other_org_member_cannot_see_todo(self, _seed_orgs):
        """组织隔离：B 组织的吊销凭据不得出现在 A 组织成员的待办里。"""
        th = _full_hash(_token())
        try:
            assert _write_tombstone(21, th, org_id=_ORG_B, owner="t7375user_b",
                                    owner_id=str(_USER_B))
            _seed_reject(th, 21)
            assert all(t["credential_id"] != 21 for t in self._todos(
                _user(_USER_A, "t7375user_a", _ORG_A))), "跨组织待办泄露"
            assert any(t["credential_id"] == 21 for t in self._todos(
                _user(_USER_B, "t7375user_b", _ORG_B))), "本组织应看到自己的待办"
        finally:
            _cleanup_tombstone(th)

    def test_other_user_cannot_see_user_scope_todo(self, _seed_orgs):
        """user scope：只有凭据 owner 本人可见。"""
        th = _full_hash(_token())
        try:
            assert _write_tombstone(22, th, org_id="", scope="user", owner="alice",
                                    owner_id="alice-id")
            _seed_reject(th, 22)
            assert all(t["credential_id"] != 22 for t in self._todos(
                _user(_USER_B, "t7375user_b", _ORG_B))), "他人 user scope 待办泄露"
            assert any(t["credential_id"] == 22 for t in self._todos(
                {"id": 999, "username": "alice", "auth_type": "jwt", "org_id": ""})), \
                "凭据 owner 应看到自己的待办"
        finally:
            _cleanup_tombstone(th)

    def test_repo_scope_todo_follows_repo_membership(self, _seed_orgs):
        """repo scope：仅该仓库成员可见，且凭据 org 归属不越权。"""
        th = _full_hash(_token())
        try:
            assert _write_tombstone(23, th, org_id="", scope="repo", owner="owner-x",
                                    owner_id="", repo_key="gitcode:team-x/repo-x")
            _seed_reject(th, 23)
            stranger = self._todos(_user(_USER_B, "t7375user_b", _ORG_B))
            assert all(t["credential_id"] != 23 for t in stranger), "非仓库成员不得看到待办"
        finally:
            _cleanup_tombstone(th)