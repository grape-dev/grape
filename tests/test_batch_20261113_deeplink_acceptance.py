"""深链特性批级验收（20261113）——/app/<owner>/<repo>/#tasks/N

需求目的：把仓库维度放进路径，使同一链接在任何页签/任何人手里都指向同一条需求。
验证方式：用模拟数据驱动**真实函数**（SPA 路由 + /repos/member 缓存命中路径），
并核对前后端契约（前端 deeplink.js 依赖的字段必须由该接口真实返回）。

跑法：
    cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_20261113_deeplink_acceptance.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import pytest

SRC = os.path.join(os.path.dirname(__file__), "..")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

USER = {"id": 771001, "username": "dl_user", "auth_type": "jwt", "org_id": 0}


# ---------------------------------------------------------------- fixtures

@pytest.fixture()
def member_route(tmp_path, monkeypatch):
    """真实 /repos/member 的缓存命中路径：只打桩身份与回源，DB 读取保持真实。"""
    monkeypatch.setenv("DEVOPS_DB_PATH", str(tmp_path / "dl.db"))
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.auth import grape_account_db as acct_db

    fresh = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(repos_route.user_db, "get_user_repos_synced_at", lambda uid: fresh)
    monkeypatch.setattr(acct_db, "get_user_identities", lambda uid: [{"provider": "gitcode"}])
    monkeypatch.setattr(repos_route, "with_oauth_token", lambda *a, **kw: [])
    monkeypatch.setattr(repos_route, "_start_stale_probe_async", lambda *a, **kw: None)
    return repos_route


def seed(n, owner_pool=20):
    from src.domains.mgmt.user import db as user_db
    user_db.clear_user_repos(USER["id"])
    repos = [{"full_name": f"org{i % owner_pool}/repo{i}", "owner": f"org{i % owner_pool}",
              "name": f"repo{i}", "description": "seed", "role": "Admin", "is_admin": True,
              "repo_key": f"gitcode:org{i % owner_pool}/repo{i}"} for i in range(n)]
    user_db.save_user_repos(USER["id"], repos)
    return repos


# ---------------------------------------------------------------- 1. 仓库解析契约

def test_member_payload_has_fields_deeplink_needs(member_route):
    """前端解析/匹配依赖 full_name + owner + name + repo_key —— 接口必须真实返回这些字段。"""
    seed(20)
    res = member_route.list_member_repos(USER, provider="", refresh=0)
    assert res.get("_cached") is True, "缓存命中路径不应回源"
    assert res["repos"], "应有仓库"
    for r in res["repos"]:
        for key in ("full_name", "owner", "name"):
            assert r.get(key), f"缺字段 {key}: {r}"
        assert "/" in r["full_name"], "full_name 必须是 owner/name 形式"
        assert r["full_name"].split("/")[1] == r["name"], "name 必须是 URL 语义（可用作路径段）"


def test_deeplink_target_found_in_large_repo_list(member_route):
    """1000 个仓库里定位深链目标（含大小写不一致）——模拟前端 sameRepo 匹配。"""
    cached = seed(1000)
    target = cached[700]["full_name"]
    res = member_route.list_member_repos(USER, provider="", refresh=0)
    assert len(res["repos"]) == 1000

    def same_repo(a, b):
        return str(a or "").lower() == str(b or "").lower()

    hit = [r for r in res["repos"] if same_repo(r["full_name"], target.upper())]
    assert len(hit) == 1, "大小写不一致也应唯一命中"
    assert hit[0]["owner"] == target.split("/")[0]
    assert hit[0]["name"] == target.split("/")[1]


def test_deeplink_unknown_repo_not_in_payload(member_route):
    """未托管/无权限的仓库不在列表 → 前端走「提示 + 原路由」分支（不白屏）。"""
    seed(50)
    res = member_route.list_member_repos(USER, provider="", refresh=0)
    names = [r["full_name"].lower() for r in res["repos"]]
    assert "someone/else" not in names


def test_unicode_owner_survives_payload(member_route):
    """中文 owner：payload 必须原样保留（前端 encodeURIComponent 拼路径才不丢字）。"""
    from src.domains.mgmt.user import db as user_db
    user_db.clear_user_repos(USER["id"])
    user_db.save_user_repos(USER["id"], [
        {"full_name": "马岩松/demo", "owner": "马岩松", "name": "demo",
         "role": "Admin", "is_admin": True, "repo_key": "gitcode:马岩松/demo"}])
    res = member_route.list_member_repos(USER, provider="", refresh=0)
    assert res["repos"][0]["full_name"] == "马岩松/demo"


# ---------------------------------------------------------------- 2. SPA 路由承接深链

def test_spa_serves_index_for_app_paths():
    """/app/<owner>/<repo>/ 与 /en 前缀都回 index.html；/api/* 不被吞。"""
    from fastapi.testclient import TestClient
    import src.api.grape_server as gs

    c = TestClient(gs.app, raise_server_exceptions=False)
    for p in ("/app/acme/demo/", "/app/acme/demo", "/en/app/acme/demo/", "/en/app/acme/demo"):
        r = c.get(p)
        assert r.status_code == 200, p
        assert "text/html" in r.headers.get("content-type", ""), p
        assert "/static/js/deeplink.js?v=1" in r.text, f"{p} 未加载深链解析器"
        assert "/static/js/app.js?v=258" in r.text, f"{p} app.js 版本串未 bump"
    assert c.get("/api/definitely-not-a-route").status_code == 404, "API 不能被 SPA 吞掉"


def test_frontend_assets_served():
    """解析器与语言包可实际取到（版本串一致，不漏 404）。"""
    from fastapi.testclient import TestClient
    import src.api.grape_server as gs

    c = TestClient(gs.app, raise_server_exceptions=False)
    js = c.get("/static/js/deeplink.js?v=1")
    assert js.status_code == 200 and "parseAppPath" in js.text
    for lang in ("zh", "en"):
        r = c.get(f"/static/locales/{lang}/app.json")
        assert r.status_code == 200
        data = json.loads(r.text)
        assert data.get("deeplink", {}).get("repo_not_found"), f"{lang} 缺 deeplink 文案"