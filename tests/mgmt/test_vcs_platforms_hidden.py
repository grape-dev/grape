import json
from types import SimpleNamespace

from src.domains.mgmt.user import db as user_db
from src.domains.runtime.vcs import platform_card
from src.domains.mgmt.routes import settings as settings_routes


def _fake_user():
    return {"id": 1, "username": "t", "org_id": 0}


def test_hidden_platforms_filtered_from_catalog(monkeypatch):
    def fake_meta(k):
        if k == "vcs_platforms_hidden":
            return json.dumps(["gitlab"])
        if k == "oauth_gitee_client_id":
            return "cfg"
        return ""
    monkeypatch.setattr(user_db, "get_meta_value", fake_meta)
    out = settings_routes.list_vcs_platforms_public()
    providers = [p["provider"] for p in out["platforms"]]
    assert "gitlab" not in providers, "隐藏名单平台仍出现在目录"
    assert "gitcode" in providers and "gitee" in providers


def test_default_platforms_always_visible(monkeypatch):
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
    out = settings_routes.list_vcs_platforms_public()
    providers = [p["provider"] for p in out["platforms"]]
    assert "gitcode" in providers and "github" in providers, "默认平台被过滤"


def test_non_default_platform_visible_without_oauth(monkeypatch):
    def fake_meta(k):
        if k == "vcs_platforms_hidden":
            return "[]"
        if k.startswith("oauth_") and k.endswith("_client_id"):
            return "cfg" if k == "oauth_gitee_client_id" else ""
        return ""
    monkeypatch.setattr(user_db, "get_meta_value", fake_meta)
    out = settings_routes.list_vcs_platforms_public()
    providers = [p["provider"] for p in out["platforms"]]
    assert "gitee" in providers and "gitlab" in providers, "非隐藏平台应全部可见（含未配 OAuth 的）"


def test_empty_hidden_list_keeps_all(monkeypatch):
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "" )
    out = settings_routes.list_vcs_platforms_public()
    providers = [p["provider"] for p in out["platforms"]]
    # 本用例钉的是「目录=平台卡全量」这条语义（可见性唯一权威是 enabled），
    # 所以字面集合要跟着仓内平台卡一起长：新增卡时这里同步加名字。
    assert set(providers) == {"gitcode", "gitee", "github", "gitlab",
                              "gitea", "azuredevops"}, \
        "隐藏名单为空 = 全部平台卡可见（可见性唯一权威）"


def test_hidden_list_tolerates_bad_json(monkeypatch):
    def fake_meta(k):
        if k == "vcs_platforms_hidden":
            return "not-json["
        if k == "oauth_gitee_client_id":
            return "cfg"
        return ""
    monkeypatch.setattr(user_db, "get_meta_value", fake_meta)
    out = settings_routes.list_vcs_platforms_public()
    assert len(out["platforms"]) >= 3, "非法隐藏名单应视为空（不炸目录）"
