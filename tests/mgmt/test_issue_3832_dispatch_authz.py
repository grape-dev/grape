# -*- coding: utf-8 -*-
"""Issue #3832：下派 create/cancel/retry 的鉴权矩阵与创建者语义。

验收矩阵（Spec v3）：
  T1 org_member 建 own_org 批次 → 201（旧 admin 前置会拦成 403）
  T2 非成员建批次 → 403
  T3 member 取消自己创建的批次 → 200
  T4 member 取消他人批次 → 403；admin 代操作他人批次 → 200
  T5 retry 与 cancel 同一归属口径
  T6 历史批次无 created_by → 创建者豁免不成立（member 403 / admin 200）
  T7 shadow 样本非恒 0，且成员建批产生 legacy=deny / decision=allow 的真实分歧

路由层判定为被测对象，下派域调用（建单、取消、重派的外部副作用）在此打桩，
避免用例依赖仓库解析与外部平台调用。
"""
import pytest
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry, Counter

from src.kernel.session_manager import db, db_lock

ORG = "3832"
MEMBER = {"id": "3832m1", "username": "m3832_member", "auth_type": "jwt"}
OTHER_MEMBER = {"id": "3832m2", "username": "m3832_other", "auth_type": "jwt"}
ADMIN = {"id": "3832a1", "username": "m3832_admin", "auth_type": "jwt"}
OUTSIDER = {"id": "3832x9", "username": "m3832_outsider", "auth_type": "jwt"}

DISPATCH_ID = "3832dispatch0000000000000000000001"
LEGACY_DISPATCH_ID = "3832dispatch0000000000000000000002"

_current = {"user": MEMBER}


def _fake_org_api_user():
    return dict(_current["user"])


@pytest.fixture
def client():
    from src.api.main import app
    from src.api.deps import require_no_session_token, require_org_api_user

    app.dependency_overrides[require_org_api_user] = _fake_org_api_user
    app.dependency_overrides[require_no_session_token] = _fake_org_api_user
    yield TestClient(app)
    for dep in (require_org_api_user, require_no_session_token):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM organization WHERE id=?", (ORG,))
        c.execute("DELETE FROM org_member WHERE org_id=?", (ORG,))
        c.execute("DELETE FROM grape_t_org_dispatch WHERE org_id=?", (ORG,))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) "
            "VALUES (?, ?, ?, ?, 0)",
            (ORG, "org3832", "org3832", ADMIN["id"]),
        )
        for user, role in ((MEMBER, "member"), (OTHER_MEMBER, "member"), (ADMIN, "admin")):
            c.execute(
                "INSERT INTO org_member (org_id, user_id, role) VALUES (?, ?, ?)",
                (ORG, user["id"], role),
            )
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, status, created_by) "
            "VALUES (?, ?, '100', 'running', ?)",
            (DISPATCH_ID, ORG, MEMBER["id"]),
        )
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, status, created_by) "
            "VALUES (?, ?, '101', 'running', '')",
            (LEGACY_DISPATCH_ID, ORG),
        )
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM organization WHERE id=?", (ORG,))
        c.execute("DELETE FROM org_member WHERE org_id=?", (ORG,))
        c.execute("DELETE FROM grape_t_org_dispatch WHERE org_id=?", (ORG,))
        db.commit()


@pytest.fixture
def shadow_metric(monkeypatch):
    """把 shadow 计数器挂到独立 registry，用例可读真实样本。"""
    from src.kernel import org_metrics

    registry = CollectorRegistry()
    counter = Counter(
        "grape_org_dispatch_authz_shadow_total",
        "Dispatch authz shadow samples by endpoint and legacy/decision outcome.",
        ["endpoint", "legacy", "decision"],
        registry=registry,
    )
    monkeypatch.setattr(org_metrics, "_AUTHZ_SHADOW_TOTAL", counter)
    return registry


@pytest.fixture
def stubbed_domain(monkeypatch):
    """下派域调用打桩：被测路径只保留鉴权判定。"""
    from src.domains.mgmt.routes import org_dispatches as routes

    calls = {"create": 0, "cancel": 0, "retry": 0}

    async def _create(*_a, **_kw):
        calls["create"] += 1
        return {"ok": True, "dispatch_id": DISPATCH_ID}, 201

    def _cancel(org_id, dispatch_id, *, user):
        calls["cancel"] += 1
        assert user["id"]
        return {"ok": True, "dispatch_id": dispatch_id, "status": "cancelled"}

    async def _retry(org_id, dispatch_id, repo_key, *, user):
        calls["retry"] += 1
        assert user["id"]
        return {"ok": True, "dispatch_id": dispatch_id, "repo_key": repo_key}

    monkeypatch.setattr(routes, "create_dispatch", _create)
    monkeypatch.setattr(routes, "cancel_dispatch", _cancel)
    monkeypatch.setattr(routes, "retry_target", _retry)
    return calls


def _as(user):
    _current["user"] = user


def _create(client):
    return client.post(f"/api/orgs/{ORG}/dispatches",
                       json={"org_issue_number": "100", "targets": ["gitcode:o/r"]})


def _cancel(client, dispatch_id=DISPATCH_ID):
    return client.post(f"/api/orgs/{ORG}/dispatches/{dispatch_id}/cancel")


def _retry(client, dispatch_id=DISPATCH_ID):
    return client.post(f"/api/orgs/{ORG}/dispatches/{dispatch_id}/targets/gitcode:o%2Fr/retry")


def test_member_can_create_dispatch_in_own_org(client, stubbed_domain):
    """T1：矩阵 create=allow(own_org) 在路由上真正可达。"""
    _as(MEMBER)
    resp = _create(client)
    assert resp.status_code == 201, resp.text
    assert stubbed_domain["create"] == 1


def test_non_member_create_is_forbidden(client, stubbed_domain):
    """T2：非成员不得建批次，且域调用不被触达。"""
    _as(OUTSIDER)
    resp = _create(client)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error_code"] == "PERMISSION_DENIED"
    assert stubbed_domain["create"] == 0


def test_member_cancels_own_dispatch(client, stubbed_domain):
    """T3：创建者语义恢复——成员可取消自己的批次。"""
    _as(MEMBER)
    assert _cancel(client).status_code == 200
    assert stubbed_domain["cancel"] == 1


def test_member_cannot_cancel_others_dispatch(client, stubbed_domain):
    """T4a：他人批次 403。"""
    _as(OTHER_MEMBER)
    resp = _cancel(client)
    assert resp.status_code == 403, resp.text
    assert stubbed_domain["cancel"] == 0


def test_admin_can_cancel_others_dispatch(client, stubbed_domain):
    """T4b：管理员代操作仍成立（can(delete) 侧）。"""
    _as(ADMIN)
    assert _cancel(client).status_code == 200
    assert stubbed_domain["cancel"] == 1


def test_non_member_cancel_is_forbidden(client, stubbed_domain):
    """T4c：非成员即便身为外部身份也不得越组织操作。"""
    _as(OUTSIDER)
    assert _cancel(client).status_code == 403
    assert stubbed_domain["cancel"] == 0


def test_retry_follows_same_ownership_as_cancel(client, stubbed_domain):
    """T5：retry 与 cancel 同一归属口径（创建者本人 ∨ 管理员侧）。"""
    _as(MEMBER)
    assert _retry(client).status_code == 200
    _as(OTHER_MEMBER)
    assert _retry(client).status_code == 403
    _as(ADMIN)
    assert _retry(client).status_code == 200
    assert stubbed_domain["retry"] == 2


def test_legacy_dispatch_without_creator_denies_member(client, stubbed_domain):
    """T6：历史批次无 created_by，创建者豁免不可推导，只能管理员侧放行。"""
    _as(MEMBER)
    assert _cancel(client, LEGACY_DISPATCH_ID).status_code == 403
    _as(ADMIN)
    assert _cancel(client, LEGACY_DISPATCH_ID).status_code == 200
    assert stubbed_domain["cancel"] == 1


def test_shadow_samples_are_not_stuck_at_zero(client, stubbed_domain, shadow_metric):
    """T7：legacy 决策按真实角色计算，成员建批产生非 0 的分歧样本。"""
    _as(MEMBER)
    assert _create(client).status_code == 201
    _as(ADMIN)
    assert _create(client).status_code == 201

    divergent = shadow_metric.get_sample_value(
        "grape_org_dispatch_authz_shadow_total",
        {"endpoint": "org_dispatch_create", "legacy": "deny", "decision": "allow"})
    agreed = shadow_metric.get_sample_value(
        "grape_org_dispatch_authz_shadow_total",
        {"endpoint": "org_dispatch_create", "legacy": "allow", "decision": "allow"})
    assert divergent == 1.0
    assert agreed == 1.0