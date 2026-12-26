# -*- coding: utf-8 -*-
"""Issue #5251：production-release 端点被贪婪两段路由 /{owner}/{repo} 抢占的回归用例。

缺陷形态：`GET /{owner}/{repo}`（列表）与 `POST /{owner}/{repo}`（建单）先注册，
`GET/POST /{issue_id}/production-release` 后注册 —— 请求 `/api/issues/<id>/production-release`
被当作 owner=<id>、repo=production-release，恒返 200 issues 列表信封；幽灵 id 也不 404。

本文件锁死四条验收线：
1. 真实 issue id 的 GET 命中 production-release 列表端点（release 语义字段，非 issues 信封）
2. 幽灵 issue id 的 GET → 404（detail 携带「需求不存在」）
3. 真实 issue id 的 POST 命中发布创建端点（进入发布校验链，而非建单路由）
4. 回归：`/{owner}/{repo}` 列表分页语义与建单端点行为不变

另加源级注册顺序守卫（避免后续插入新路由时把 production-release 又挤到贪婪路由之后）。
"""

import os
import sys
import uuid
import inspect
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.auth import grape_account_db  # noqa: E402

client = TestClient(app)

REPO_KEY = "gitcode:issue5251-org/repo"
OWNER = "issue5251-org"
REPO = "repo"

_uid = None
_headers = {}

GHOST_ID = 987654321


def _jwt(user):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user["id"], user["username"], get_token_version(user["id"]))


def setup_module():
    global _uid, _headers
    from src.api.db_setup import init_database
    init_database()
    _clean()
    _uname = f"issue5251_user_{uuid.uuid4().hex[:6]}"
    _uid = (grape_account_db.create_grape_account(_uname, email=None, password="pw123")
            or grape_account_db.get_grape_account_by_username(_uname))
    _headers = {"Authorization": f"Bearer {_jwt(_uid)}"}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)",
            (_uid["id"], REPO_KEY, OWNER, REPO))
        db.commit()


def teardown_module():
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("issue", "issue_state", "events", "agent_tasks"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _seed_issue(status="active", stage="sre", number=5251):
    """建 issue 卡片行（归属 = 当前用户），返回卡片 id。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (_uid["id"], "issue5251_tester", REPO_KEY, number, f"Task #{number}", status))
        tid = c.lastrowid
        db.commit()
    if stage:
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO_KEY, f"#{number}", stage, "user")
    return tid


class TestProductionReleaseReachable:
    def test_get_real_issue_hits_release_endpoint(self):
        """真实 id：GET 命中 release 列表端点（含 release 语义字段），不是 issues 列表信封。"""
        _clean()
        tid = _seed_issue(number=5251)
        r = client.get(f"/api/issues/{tid}/production-release", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "issues" not in data and "per_page" not in data, \
            f"被贪婪两段路由抢占，返回了 issues 列表信封: {data}"
        assert set(data) >= {"issue_id", "issue_number", "repo_key", "releases", "total"}, data
        assert data["issue_id"] == tid and data["total"] == 0

    def test_get_ghost_issue_returns_404(self):
        """幽灵 id：GET → 404，detail 携带「需求不存在」。"""
        r = client.get(f"/api/issues/{GHOST_ID}/production-release", headers=_headers)
        assert r.status_code == 404, r.text
        detail = r.json().get("detail") or {}
        assert detail.get("code") == 404, detail
        assert "需求不存在" in str(detail.get("message") or ""), detail

    def test_post_real_issue_enters_release_validation_chain(self):
        """真实 id：POST 进入发布校验链（非终态 → not_terminal），不是建单路由的 400/200。"""
        _clean()
        tid = _seed_issue(status="active", number=5252)
        r = client.post(f"/api/issues/{tid}/production-release",
                        json={"candidate_sha": "a" * 40, "target_env": "prod"},
                        headers=_headers)
        assert r.status_code == 400, r.text
        detail = r.json().get("detail") or {}
        assert detail.get("error_code") == "not_terminal", \
            f"应命中发布校验链（not_terminal），实际 detail={detail}"

    def test_post_ghost_issue_returns_404(self):
        """幽灵 id：POST → 404，不再被建单路由当作 owner=<id> 建单。"""
        r = client.post(f"/api/issues/{GHOST_ID}/production-release",
                        json={"candidate_sha": "a" * 40, "target_env": "prod"},
                        headers=_headers)
        assert r.status_code == 404, r.text
        detail = r.json().get("detail") or {}
        assert "需求不存在" in str(detail.get("message") or ""), detail


class TestGreedyRoutesUnchanged:
    def test_list_route_pagination_envelope_unchanged(self):
        """回归：/{owner}/{repo} 列表端点仍返回带分页字段的 issues 信封。"""
        _clean()
        _seed_issue(number=5253)
        r = client.get(f"/api/issues/{OWNER}/{REPO}?page=1&per_page=1", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "issues" in data, data
        assert {"total", "page", "per_page", "has_more"} <= set(data), data
        assert data["page"] == 1 and data["per_page"] in (1,)

    def test_create_route_still_handles_post(self):
        """回归：POST /{owner}/{repo} 仍由建单端点处理（未被 release 路由截走）。"""
        _clean()
        with mock.patch("src.api.issues_center.create_task_via_issue",
                        new=mock.AsyncMock(return_value={"ok": True, "issue_number": 4242,
                                                         "created": True})):
            r = client.post(f"/api/issues/{OWNER}/{REPO}",
                            json={"title": "created via unified entry"},
                            headers=_headers)
        assert r.status_code == 200, r.text
        assert r.json().get("ok") is True, r.text


class TestRegistrationOrderGuard:
    """源级守卫：production-release 的 GET/POST 注册必须早于贪婪两段路由。"""

    def test_production_release_registered_before_greedy_routes(self):
        from src.domains.runtime.routes import issues as _issues_mod
        src = inspect.getsource(_issues_mod)
        _post_pr = src.index('@router.post("/{issue_id}/production-release"')
        _get_pr = src.index('@router.get("/{issue_id}/production-release"')
        _get_greedy = src.index('@router.get("/{owner}/{repo}"')
        _post_greedy = src.index('@router.post("/{owner}/{repo}"')
        assert _post_pr < _get_greedy, "POST production-release 必须早于 GET /{owner}/{repo} 注册"
        assert _get_pr < _post_greedy, "GET production-release 必须早于 POST /{owner}/{repo} 注册"