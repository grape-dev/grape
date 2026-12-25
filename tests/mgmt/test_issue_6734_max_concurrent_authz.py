"""MR !4348 A9 整改回归：PUT /settings/runtime-credentials/{cid}/max-concurrent。

架构守护 3.0 复审 BLOCKED 项：该新增端点曾仅 ``require_no_session_token``、无归属
校验——任意已认证用户可改他人凭据并发上限（设 1 满载 / 设 0 解除限额 OOM）。
整改后鉴权链与 scope/revoke 端点同口径：``require_org_member`` + owner 校验。
模式仿 tests/mgmt/test_authz_sweep9.py（dependency_overrides 注入 JWT 身份）。
"""
import hashlib
import secrets

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

ALICE = {"id": "1", "username": "i6734z_alice", "auth_type": "jwt"}
BOB = {"id": "2", "username": "i6734z_bob", "auth_type": "jwt"}

_current = {"user": ALICE}


def _fake_user():
    return dict(_current["user"])


@pytest.fixture
def client():
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i6734z_%'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i6734z_%'")
        db.commit()


def _mk_cred(owner_name, max_concurrent=0):
    token = "rta_" + secrets.token_urlsafe(24)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope, owner_id, "
            "owner_name, status, max_concurrent) VALUES (?,?, 'user', '', ?, 'active', ?)",
            (hashlib.sha256(token.encode()).hexdigest(),
             f"i6734z_{owner_name}", owner_name, max_concurrent))
        cid = c.lastrowid
        db.commit()
    return cid


def _get_max(cid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT max_concurrent FROM runtime_credentials WHERE id=?",
            (cid,)).fetchone()
    return int(row[0] or 0) if row else None


class TestMaxConcurrentAuthz:
    def test_other_user_403_value_unchanged(self, client):
        cid = _mk_cred("i6734z_alice", max_concurrent=0)
        _current["user"] = BOB
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 1})
        assert r.status_code == 403, r.text
        assert _get_max(cid) == 0, "越权写不得落库（不得把他人 worker 打成满载）"

    def test_owner_200_sets_value(self, client):
        cid = _mk_cred("i6734z_alice", max_concurrent=0)
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 3})
        assert r.status_code == 200, r.text
        assert r.json().get("max_concurrent") == 3
        assert _get_max(cid) == 3

    def test_owner_can_reset_to_unlimited(self, client):
        cid = _mk_cred("i6734z_alice", max_concurrent=2)
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 0})
        assert r.status_code == 200, r.text
        assert _get_max(cid) == 0

    def test_negative_value_400(self, client):
        cid = _mk_cred("i6734z_alice")
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": -1})
        assert r.status_code == 400, r.text

    def test_missing_credential_404(self, client):
        _current["user"] = ALICE
        r = client.put("/api/settings/runtime-credentials/99999999/max-concurrent",
                       json={"max_concurrent": 1})
        assert r.status_code == 404, r.text

    def test_owner_set_writes_audit(self, client):
        """C3 整改：写操作必须落 runtime_credential_max_concurrent_set 审计。"""
        cid = _mk_cred("i6734z_alice", max_concurrent=1)
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 4})
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT detail FROM audit_logs WHERE event_type=? AND "
                "detail LIKE ? ORDER BY seq DESC LIMIT 1",
                ("runtime_credential_max_concurrent_set", f'%"{cid}"%')).fetchone()
        assert row, "缺审计记录：上限改动必须可归因（old/new/operator）"


class TestMaxConcurrentA11CrossDomainRead:
    """MR !4348 A11 整改回归：审计旧值取数必须走 runtime 具名查询，禁止 mgmt
    路由 ``db.cursor()`` 直连 runtime_credentials 表（三库拓扑下 mgmt 连接读不
    到该表，异常被吞后 old 值静默失真为 0，且形成 mgmt→runtime 跨域通道）。"""

    def test_old_value_read_via_named_query_not_raw_cursor(self, client, monkeypatch):
        """旧值取数必须调用具名查询 runtime_credential_max_concurrent。"""
        from src.domains.mgmt import routes as _routes_pkg  # noqa: F401
        import src.domains.mgmt.routes.settings as _settings_mod
        calls = {"names": []}
        _orig = _settings_mod._rt.read_one_any

        def _spy(name, params=()):
            calls["names"].append(name)
            return _orig(name, params)

        monkeypatch.setattr(_settings_mod._rt, "read_one_any", _spy)
        cid = _mk_cred("i6734z_alice", max_concurrent=2)
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 5})
        assert r.status_code == 200, r.text
        assert "runtime_credential_max_concurrent" in calls["names"], (
            "A11: 审计旧值必须经 runtime 具名查询取数，不得 db.cursor() 直连")

    def test_audit_records_real_old_and_new(self, client):
        """三库拓扑口径：审计 old/new 必须是真实旧值/新值（非静默 0）。"""
        import json as _json
        cid = _mk_cred("i6734z_alice", max_concurrent=2)
        _current["user"] = ALICE
        r = client.put(f"/api/settings/runtime-credentials/{cid}/max-concurrent",
                       json={"max_concurrent": 5})
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT detail FROM audit_logs WHERE event_type=? AND "
                "detail LIKE ? ORDER BY seq DESC LIMIT 1",
                ("runtime_credential_max_concurrent_set", f'%"{cid}"%')).fetchone()
        assert row, "缺审计记录"
        detail = _json.loads(row[0])
        assert detail.get("old") == 2, f"A11: 审计 old 失真为 {detail.get('old')}"
        assert detail.get("new") == 5
