import sqlite3
from types import SimpleNamespace

import pytest

import src.domains.platform.visibility as vis



@pytest.fixture
def table_backed(monkeypatch):
    import src.domains.platform.importer as imp
    monkeypatch.setattr(imp, "is_table_backed", lambda: True)
    yield monkeypatch


def _fake_row(provider, enabled):
    return SimpleNamespace(provider=provider, enabled=enabled)


def test_visibility_follows_platform_enabled(table_backed):
    import src.kernel.persistence.engine as eng
    import src.kernel.persistence.repositories_platform_object as repos

    rows = {"gitcode": _fake_row("gitcode", 1), "gitlab": _fake_row("gitlab", 0)}
    table_backed.setattr(repos.RepoPlatformRepo, "get",
                         staticmethod(lambda s, p: rows.get(p)))
    table_backed.setattr(eng, "get_engine", lambda: sqlite3.connect(":memory:"))

    assert vis.is_platform_visible("gitcode") is True
    assert vis.is_platform_visible("gitlab") is False
    assert vis.is_platform_visible("gitee") is True


def test_visibility_fails_open_when_table_not_ready(monkeypatch):
    import src.domains.platform.importer as imp
    monkeypatch.setattr(imp, "is_table_backed", lambda: False)
    assert vis.is_platform_visible("gitlab") is True



@pytest.fixture
def gitlab_disabled(monkeypatch):
    import src.domains.mgmt.routes.repos as R

    monkeypatch.setattr(vis, "is_platform_visible", lambda p: str(p) != "gitlab")
    monkeypatch.setattr(R, "is_platform_visible", lambda p: str(p) != "gitlab", raising=False)
    yield monkeypatch


def test_explicit_request_for_disabled_platform_is_403(gitlab_disabled, monkeypatch):
    from fastapi import HTTPException

    import src.domains.mgmt.auth.grape_account_db as gadb
    from src.domains.mgmt.routes.repos import list_member_repos

    monkeypatch.setattr(gadb, "list_platform_links", lambda uid: [{"provider": "gitlab"}])
    with pytest.raises(HTTPException) as ei:
        list_member_repos(user={"id": "1", "username": "u", "org_id": 0}, provider="gitlab")
    assert ei.value.status_code == 403
    detail = ei.value.detail
    assert isinstance(detail, dict) and detail.get("error_code") == "PLATFORM_DISABLED"


def test_disabled_platform_is_403_even_without_binding(gitlab_disabled, monkeypatch):
    from fastapi import HTTPException

    import src.domains.mgmt.auth.grape_account_db as gadb
    from src.domains.mgmt.routes.repos import list_member_repos

    monkeypatch.setattr(gadb, "list_platform_links", lambda uid: [])
    with pytest.raises(HTTPException) as ei:
        list_member_repos(user={"id": "1", "username": "u", "org_id": 0}, provider="gitlab")
    assert ei.value.status_code == 403
    assert isinstance(ei.value.detail, dict) and ei.value.detail.get("error_code") == "PLATFORM_DISABLED"



def test_merged_list_does_not_fetch_disabled_platform(gitlab_disabled, monkeypatch):
    import src.domains.mgmt.auth.grape_account_db as gadb
    import src.domains.mgmt.routes.repos as R
    import src.domains.mgmt.user.db as udb

    monkeypatch.setattr(gadb, "list_platform_links", lambda uid: [{"provider": "gitlab"}])
    monkeypatch.setattr(udb, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(udb, "get_user_repos_synced_at", lambda uid: None)
    monkeypatch.setattr(R, "with_oauth_token",
                        lambda *a, **kw: pytest.fail("disabled 平台不应触发 VCS 拉取"))

    out = R.list_member_repos(user={"id": "1", "username": "u", "org_id": 0}, provider="")
    assert out["repos"] == []



def test_registry_returns_empty_when_every_platform_is_disabled(monkeypatch):
    import src.domains.platform.registry as R

    monkeypatch.setattr(R, "_descriptors_from_tables", lambda: [])
    monkeypatch.setattr(R, "_descriptors_from_cards",
                        lambda: pytest.fail("全部 disabled 时不得回退平台卡（全关变全开）"))
    assert R.platform_descriptors() == []


def test_registry_falls_back_to_cards_only_when_table_is_empty(monkeypatch):
    import src.domains.platform.registry as R

    monkeypatch.setattr(R, "_descriptors_from_tables", lambda: None)
    monkeypatch.setattr(R, "_descriptors_from_cards", lambda: [{"provider": "gitcode"}])
    assert [d["provider"] for d in R.platform_descriptors()] == ["gitcode"]


def test_registry_filters_disabled_rows_from_real_table(monkeypatch):
    from sqlalchemy import create_engine

    import src.domains.platform.importer as imp
    import src.domains.platform.registry as R
    import src.kernel.persistence.engine as eng

    engine = create_engine("sqlite://")
    from src.kernel.persistence.models_platform_object import RepoPlatformModel
    RepoPlatformModel.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(RepoPlatformModel.__table__.insert(), [
            {"id": "1", "provider": "gitcode", "name": "GitCode", "host": "gitcode.com",
             "dialect": "github", "enabled": 0},
            {"id": "2", "provider": "gitee", "name": "Gitee", "host": "gitee.com",
             "dialect": "github", "enabled": 1},
        ])
    monkeypatch.setattr(imp, "is_table_backed", lambda: True)
    monkeypatch.setattr(eng, "get_engine", lambda: engine)

    out = R._descriptors_from_tables()
    assert out is not None, "有行时不得返回 None（否则会回退平台卡）"
    assert [d["provider"] for d in out] == ["gitee"]



def test_disable_requires_confirm_when_impact(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.admin import repo_platform_routes as A

    monkeypatch.setattr(A, "_provider_impact",
                        lambda p: {"provider": p, "repos": 7, "users": 2,
                                   "managed_repos": 1, "pat_users": 1})
    with pytest.raises(HTTPException) as ei:
        A.set_enabled("gitlab", A.EnabledBody(enabled=False), confirm=0, admin={"username": "a"})
    assert ei.value.status_code == 409
    detail = ei.value.detail
    assert isinstance(detail, dict)
    assert detail.get("error_code") == "PLATFORM_DISABLE_NEEDS_CONFIRM"
    assert detail["impact"]["repos"] == 7


def test_disable_proceeds_with_confirm(monkeypatch):
    import src.kernel.persistence.repositories_platform_object as repos
    from src.domains.mgmt.admin import repo_platform_routes as A

    monkeypatch.setattr(A, "_provider_impact",
                        lambda p: {"provider": p, "repos": 7, "users": 2,
                                   "managed_repos": 1, "pat_users": 1})
    monkeypatch.setattr(repos.RepoPlatformRepo, "set_enabled", staticmethod(lambda s, p, e: True))
    monkeypatch.setattr(A, "uow_write", lambda fn: fn(None))
    out = A.set_enabled("gitlab", A.EnabledBody(enabled=False), confirm=1, admin={"username": "a"})
    assert out["ok"] is True and out["impact"]["users"] == 2


def test_enable_needs_no_confirm(monkeypatch):
    import src.kernel.persistence.repositories_platform_object as repos
    from src.domains.mgmt.admin import repo_platform_routes as A

    monkeypatch.setattr(repos.RepoPlatformRepo, "set_enabled", staticmethod(lambda s, p, e: True))
    monkeypatch.setattr(A, "uow_write", lambda fn: fn(None))
    out = A.set_enabled("gitlab", A.EnabledBody(enabled=True), confirm=0, admin={"username": "a"})
    assert out["ok"] is True and out["impact"] is None



def test_webhook_base_is_host_only_and_platform_path_comes_from_card():
    from src.domains.mgmt.user.db import _webhook_url_for_provider

    assert _webhook_url_for_provider("https://grape.example.com/webhook/gitlab", "gitcode") \
        == "https://grape.example.com/webhook/gitcode"
    assert _webhook_url_for_provider("https://grape.example.com", "gitlab") \
        == "https://grape.example.com/webhook/gitlab"


def test_get_webhook_url_returns_configured_base_unchanged(monkeypatch):
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "get_meta_value",
                        lambda key: "https://grape.example.com" if key == "webhook_url" else "")
    monkeypatch.setattr("src.kernel.config.read_server_config", lambda: {})
    assert udb.get_webhook_url() == "https://grape.example.com"


def test_default_hidden_platforms_listed_in_init_code():
    from src.kernel.persistence.repositories_platform_object import (
        DEFAULT_HIDDEN_PLATFORMS, _default_enabled)
    assert DEFAULT_HIDDEN_PLATFORMS == frozenset({"gitlab", "gitea", "azuredevops"})
    assert _default_enabled("gitlab") == 0
    # 跨方言扩展卡也要默认关闭：主机/组织由部署方决定，未经确认不该出现在引导页
    assert _default_enabled("gitea") == 0
    assert _default_enabled("azuredevops") == 0
    assert _default_enabled("gitcode") == 1


def test_new_platform_row_is_seeded_with_default_visibility(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from src.kernel.persistence.models_platform_object import RepoPlatformModel
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    engine = create_engine("sqlite://")
    RepoPlatformModel.__table__.create(engine)
    with Session(engine) as s:
        RepoPlatformRepo.upsert_from_config(s, "gitlab", {"name": "GitLab", "host": "gitlab.com"}, "h1")
        RepoPlatformRepo.upsert_from_config(s, "gitee", {"name": "Gitee", "host": "gitee.com"}, "h2")
        s.commit()
        assert RepoPlatformRepo.get(s, "gitlab").enabled == 0
        assert RepoPlatformRepo.get(s, "gitee").enabled == 1

        RepoPlatformRepo.set_enabled(s, "gitlab", True)
        s.commit()
        RepoPlatformRepo.upsert_from_config(s, "gitlab",
                                           {"name": "GitLab", "host": "gitlab.com",
                                            "api_base": "https://gitlab.com/api/v4"}, "h1-changed")
        s.commit()
        assert RepoPlatformRepo.get(s, "gitlab").enabled == 1, "导入覆盖了管理面的开关"


def test_migration_021_applies_initial_default_and_retires_meta_list(monkeypatch):
    import json as _json

    import src.kernel.session_manager as sm
    from src.api import db_setup

    class _NoopLock:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE grape_t_repo_platforms (provider TEXT, enabled INTEGER, updated_at TEXT)")
    conn.execute("INSERT INTO meta VALUES ('vcs_platforms_hidden', ?)", (_json.dumps(["github"]),))
    for prov in ("gitcode", "github", "gitee", "gitlab"):
        conn.execute("INSERT INTO grape_t_repo_platforms VALUES (?,1,'')", (prov,))
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", _NoopLock(), raising=False)

    db_setup._fn_retire_vcs_platforms_hidden()

    rows = dict(conn.execute("SELECT provider, enabled FROM grape_t_repo_platforms"))
    assert rows["github"] == 0, "meta 名单里的平台没有落成 enabled=0"
    assert rows["gitlab"] == 0, "初始化默认不展示的平台没有落成 enabled=0"
    assert rows["gitcode"] == 1 and rows["gitee"] == 1
    assert conn.execute("SELECT value FROM meta WHERE key='vcs_platforms_hidden'").fetchone() is None
    db_setup._fn_retire_vcs_platforms_hidden()
    assert dict(conn.execute("SELECT provider, enabled FROM grape_t_repo_platforms")) == rows


def test_disable_requires_confirm_even_with_zero_impact(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.admin import repo_platform_routes as A

    monkeypatch.setattr(A, "_provider_impact",
                        lambda p: {"provider": p, "repos": 0, "users": 0,
                                   "managed_repos": 0, "pat_users": 0})
    with pytest.raises(HTTPException) as ei:
        A.set_enabled("gitlab", A.EnabledBody(enabled=False), confirm=0, admin={"username": "a"})
    assert ei.value.status_code == 409
    assert isinstance(ei.value.detail, dict)
    assert ei.value.detail.get("error_code") == "PLATFORM_DISABLE_NEEDS_CONFIRM"
    assert ei.value.detail["impact"]["repos"] == 0


def test_admin_page_shows_confirm_dialog_before_retrying(monkeypatch):
    from pathlib import Path

    vue = Path(__file__).resolve().parents[2] / "src/api/frontend/app/src/views/AdminPlatforms.vue"
    text = vue.read_text(encoding="utf-8")
    assert "PLATFORM_DISABLE_NEEDS_CONFIRM" in text, "前端没有识别 409 预检错误码"
    assert "confirm=1" in text, "前端确认后没有带 confirm=1 重发"
    assert "impact" in text, "弹窗没有展示影响面统计"
    assert "Teleport" in text and "ap-confirm-mask" in text, "确认层不是页面内 Vue 弹层"
    assert "position: fixed" in text and "inset: 0" in text, "弹层遮罩没有自带定位样式"
    assert "window.confirm(" not in text, "仍在用原生 window.confirm（用户已明确不要）"


def test_platform_cards_accept_create_repo_options():
    from pathlib import Path

    from src.domains.runtime.vcs.platform_card import builtin_cards_from_dir

    cards = builtin_cards_from_dir(
        str(Path(__file__).resolve().parents[2] / "configs" / "platforms"))
    assert cards["gitcode"].create_repo_options is True
    assert cards["gitcode"].branch_create_form == "form"
    assert cards["github"].create_repo_options is True
    assert cards["github"].branch_create_form == "refs_sha"
