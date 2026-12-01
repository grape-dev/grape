"""Issue #5231：可关联清单合并「已托管可关联」+「组织可见（未托管）」。

覆盖：
- ``GET /orgs/{id}/repos/available`` 返回组织命名空间枚举到的全部仓库（含未托管），
  未托管项 ``bindable=False`` + ``reason_code=REPO_NOT_HOSTED``（不静默隐藏）；
- 顶层 ``inventory`` 带组织级同步状态/原因与计数，空列表也有原因；
- 原字段（``bound_here``/``from_personal``/``is_org_repo``/``repo_key``）向后兼容。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.kernel.session_manager import db, db_lock

UID = 52312
USERNAME = "issue5231-api-owner"
SLUG = "issue5231-api-team"

HOSTED_KEY = "gitcode:issue5231/hosted"
ORG_REPO_KEY = "gitcode:AIDevSpace/aidevspace"
UNHOSTED_KEYS = (
    "gitcode:AIDevSpace/DevSpaceConsole",
    "gitcode:AIDevSpace/DevSpaceWebReport",
    "gitcode:AIDevSpace/openGW-Report",
)

ALL_KEYS = (HOSTED_KEY, *UNHOSTED_KEYS)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


def _cleanup() -> None:
    with db_lock:
        c = db.cursor()
        org_ids = [
            str(r[0])
            for r in c.execute(
                "SELECT id FROM organization WHERE owner_id=?", (UID,)
            ).fetchall()
        ]
        for org_id in org_ids:
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM managed_repos WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_repo_map WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_repo_sync WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE owner_id=?", (UID,))
        for key in ALL_KEYS:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (key,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (key,))
            c.execute("DELETE FROM grape_t_org_repo_map WHERE repo_key=?", (key,))
        db.commit()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    _cleanup()
    # 后台同步在单测里不能打真上游：入口处直接短路
    from src.domains.mgmt import org_repo_inventory as inv

    monkeypatch.setattr(inv, "schedule_inventory_sync", lambda *a, **kw: None)
    yield
    _cleanup()


def _seed_org() -> str:
    from src.domains.mgmt.user.org_db import create_org, update_org_provision_fields

    org = create_org(name=SLUG, slug=SLUG, owner_id=UID)
    assert org
    assert update_org_provision_fields(
        org["id"], provision_status="ready", org_repo_key=ORG_REPO_KEY)
    return str(org["id"])


def _seed_hosted(repo_key: str, *, org_id: str = "") -> None:
    from src.domains.mgmt.user.db import add_managed_repo
    from src.kernel.repo_key import parse_repo_key

    _p, owner, name = parse_repo_key(repo_key)
    assert add_managed_repo(repo_key, owner, name, webhook_id=7100, org_id=org_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO user_repos (repo_key, user_id, is_join, is_admin) "
            "VALUES (?, ?, 1, 1)",
            (repo_key, UID),
        )
        db.commit()


def _seed_inventory(org_id: str, repo_keys) -> None:
    from src.domains.mgmt.org_repo_map import ensure_repo_entries

    ensure_repo_entries(org_id, [
        {"repo_key": key, "full_name": key.split(":", 1)[1]} for key in repo_keys
    ])


def _client(monkeypatch):
    def _fake_user():
        return {"id": UID, "user_id": UID, "username": USERNAME, "auth_type": "jwt"}

    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    return TestClient(app)


def _close():
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_available_merges_inventory_and_marks_unhosted(monkeypatch):
    org_id = _seed_org()
    _seed_hosted(HOSTED_KEY)
    _seed_inventory(org_id, UNHOSTED_KEYS)
    from src.domains.mgmt import org_repo_inventory as inv

    inv._write_sync_state(org_id, status=inv.STATUS_OK, fetched=4, merged=3,
                          synced_at=inv._utc_now(), namespace_owner="AIDevSpace",
                          provider="gitcode")

    api = _client(monkeypatch)
    try:
        r = api.get(f"/api/orgs/{org_id}/repos/available")
    finally:
        _close()

    assert r.status_code == 200, r.text
    body = r.json()
    items = {item["repo_key"]: item for item in body["repos"]}

    assert HOSTED_KEY in items, "已托管可关联仓库仍需出现（向后兼容）"
    assert items[HOSTED_KEY]["hosted"] is True
    assert items[HOSTED_KEY]["bindable"] is True

    for key in UNHOSTED_KEYS:
        assert key in items, f"组织可见仓库 {key} 必须出现在清单里（用户反馈的核心）"
        item = items[key]
        assert item["hosted"] is False
        assert item["bindable"] is False, "未托管仓库不可直接勾选关联"
        assert item["reason_code"] == "REPO_NOT_HOSTED"
        assert item["reason"], "不可关联必须给可执行原因"
        assert item["org_visible"] is True

    inv_block = body["inventory"]
    assert inv_block["status"] == inv.STATUS_OK
    # visible = 组织命名空间枚举到的仓库数；listed = 清单总条目（含已托管可关联）
    assert inv_block["counts"]["visible"] == 3
    assert inv_block["counts"]["listed"] == 4
    assert inv_block["counts"]["bindable"] == 1
    assert inv_block["counts"]["unhosted"] == 3
    assert inv_block["pending"] is False


def test_available_surfaces_reason_instead_of_bare_empty_list(monkeypatch):
    org_id = _seed_org()
    from src.domains.mgmt import org_repo_inventory as inv

    inv._write_sync_state(
        org_id, status=inv.STATUS_PERMISSION_DENIED,
        reason_code=inv.REASON_UPSTREAM_403,
        reason="代码平台拒绝访问该组织仓库列表（403）：当前凭据在组织中权限不足。")

    api = _client(monkeypatch)
    try:
        r = api.get(f"/api/orgs/{org_id}/repos/available")
    finally:
        _close()

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["repos"] == []
    assert body["inventory"]["reason_code"] == inv.REASON_UPSTREAM_403
    assert "权限不足" in body["inventory"]["reason"]


def test_available_empty_namespace_reports_reason(monkeypatch):
    org_id = _seed_org()
    from src.domains.mgmt import org_repo_inventory as inv

    inv._write_sync_state(org_id, status=inv.STATUS_EMPTY,
                          reason_code=inv.REASON_ORG_NAMESPACE_EMPTY,
                          reason="同步成功，但该组织命名空间下没有当前凭据可见的仓库。")

    api = _client(monkeypatch)
    try:
        r = api.get(f"/api/orgs/{org_id}/repos/available")
    finally:
        _close()

    body = r.json()
    assert body["repos"] == []
    assert body["inventory"]["reason"], "「组织下确实没有仓库」也要有原因，不能裸空列表"
    assert body["inventory"]["status"] == inv.STATUS_EMPTY


def test_available_refresh_pulls_synchronously(monkeypatch):
    """?refresh=1 穿透 TTL：同步跑一次枚举并把结果落进清单。"""
    org_id = _seed_org()
    from src.api import deps
    from src.domains.mgmt import org_repo_inventory as inv
    from src.domains.mgmt import vcs

    class _Provider:
        def list_namespace_repos(self, token, owner, page=1, per_page=100):
            if page > 1:
                return {"items": [], "page": page, "per_page": per_page, "total": 0}
            return {"items": [{"full_name": "AIDevSpace/DevSpaceConsole"}],
                    "page": 1, "per_page": per_page, "total": 1}

    monkeypatch.setattr(vcs, "create_provider", lambda name: _Provider())
    monkeypatch.setattr(deps, "get_user_token_for", lambda *a, **kw: "tk_fake")

    api = _client(monkeypatch)
    try:
        r = api.get(f"/api/orgs/{org_id}/repos/available?refresh=1")
    finally:
        _close()

    assert r.status_code == 200, r.text
    body = r.json()
    keys = {item["repo_key"] for item in body["repos"]}
    assert "gitcode:AIDevSpace/DevSpaceConsole" in keys
    assert body["inventory"]["status"] == inv.STATUS_OK
    assert body["inventory"]["counts"]["visible"] == 1


def test_available_keeps_legacy_shape(monkeypatch):
    org_id = _seed_org()
    _seed_hosted(HOSTED_KEY)

    api = _client(monkeypatch)
    try:
        r = api.get(f"/api/orgs/{org_id}/repos/available")
    finally:
        _close()

    body = r.json()
    assert body["org_repo_key"] == ORG_REPO_KEY
    item = body["repos"][0]
    for field in ("repo_key", "full_name", "bound_here", "from_personal",
                  "is_org_repo", "analysis_branch", "webhook_id"):
        assert field in item, f"原契约字段 {field} 丢失"