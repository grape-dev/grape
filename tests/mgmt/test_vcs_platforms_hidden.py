"""平台目录（``list_vcs_platforms_public``）的可见性契约。

重要历史：``meta.vcs_platforms_hidden`` 这个「隐藏名单」配置已经被**整体退役** ——
迁移 ``202611170040``（``db_setup._fn_retire_vcs_platforms_hidden``）把名单里的平台
搬成 ``grape_t_repo_platforms.enabled = 0``，随后 ``DELETE FROM meta WHERE
key='vcs_platforms_hidden'``。此后可见性的**唯一权威**是平台行的 ``enabled``
（``is_platform_visible`` → ``platform_enabled``）。

原先这里有一条 ``test_hidden_platforms_filtered_from_catalog`` 断言「名单里的平台
不出现在目录」，钉的是退役前的读侧行为，因此长期红着 —— 而「一直是红的」恰好把
真回归埋掉。现已按现行口径重写：残留旧键不参与判定，开关只看 ``enabled``。
"""
import json

import src.domains.platform.public as platform_public
from src.domains.mgmt.routes import settings as settings_routes
from src.domains.mgmt.user import db as user_db
from src.domains.runtime.vcs.platform_card import list_vcs_platforms


def _providers():
    return [p["provider"] for p in settings_routes.list_vcs_platforms_public()["platforms"]]


def _meta_with(*, hidden="", oauth_gitee="cfg"):
    def fake_meta(k):
        if k == "vcs_platforms_hidden":
            return hidden
        if k == "oauth_gitee_client_id":
            return oauth_gitee
        return ""
    return fake_meta


def test_catalog_visibility_follows_platform_enabled(monkeypatch):
    """可见性唯一权威 = enabled：关掉谁，目录里就少谁。"""
    monkeypatch.setattr(user_db, "get_meta_value", _meta_with())
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: str(p) != "gitlab")
    providers = _providers()
    assert "gitlab" not in providers, "enabled=0 的平台仍出现在目录"
    assert "gitcode" in providers and "gitee" in providers


def test_retired_hidden_meta_key_is_ignored(monkeypatch):
    """残留的旧隐藏名单（升级前写下的 ["gitlab"]）不得再让平台消失。

    回归护栏：若有人把读侧改回读这个 meta 键，本条会红 —— 那等于让
    「管理面开关」和「历史配置」两套真源重新并存。
    """
    monkeypatch.setattr(user_db, "get_meta_value", _meta_with(hidden=json.dumps(["gitlab"])))
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: True)
    assert "gitlab" in _providers(), "已退役的 vcs_platforms_hidden 又影响了目录"


def test_default_platforms_always_visible(monkeypatch):
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
    providers = _providers()
    assert "gitcode" in providers and "github" in providers, "默认平台被过滤"


def test_non_default_platform_visible_without_oauth(monkeypatch):
    """OAuth 未配只影响「用平台账号登录」，不影响「把仓库托管过来」。"""
    monkeypatch.setattr(user_db, "get_meta_value", _meta_with(oauth_gitee="cfg"))
    providers = _providers()
    assert "gitee" in providers, "非默认平台应可见（OAuth 已配）"
    assert "gitlab" in providers, "OAuth 缺失不该把平台从目录摘掉"


def test_catalog_covers_every_platform_card(monkeypatch):
    """目录 = 平台卡全量（不写字面集合，新增卡时不必再来改这里）。"""
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: True)
    assert set(_providers()) == set(list_vcs_platforms()), \
        "目录与平台卡全量不一致（有卡没进目录，或目录里有不存在的平台）"


def test_retired_hidden_key_tolerates_bad_json(monkeypatch):
    """残留旧键内容非法也不该炸目录（读侧本就不解析它，此条为兜底）。"""
    monkeypatch.setattr(user_db, "get_meta_value", _meta_with(hidden="not-json["))
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: True)
    assert len(_providers()) >= 3
