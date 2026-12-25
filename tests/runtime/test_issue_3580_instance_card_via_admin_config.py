from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from src.domains.mgmt.admin.routes import VcsPlatformCardBody, vcs_platforms_put
from src.domains.mgmt.user.db import get_meta_value
from src.domains.runtime.vcs.platform_card import (
    get_platform_card, invalidate_platform_card_cache,
)
from src.kernel.session_manager import db, db_lock

INSTANCE = "gitlab-corp"


def _raw(**over) -> dict:
    raw = {
        "name": "GitLab Corp", "dialect": "gitlab", "host": "gitlab.corp.example.com",
        "webhook_path": f"/webhook/{INSTANCE}", "event_header": "X-Gitlab-Event",
        "api_base": "https://gitlab.corp.example.com/api/v4",
        "api_auth": "private_token", "webhook_verify": "token_compare",
        "clone_auth": "oauth2", "webhook_dialect": "gitlab_v4",
        "download_base": "https://gitlab.corp.example.com",
    }
    raw.update(over)
    return raw


def _cards_meta() -> dict:
    with db_lock:
        row = db.cursor().execute(
            "SELECT value FROM meta WHERE key='vcs_providers_config'").fetchone()
    return json.loads(row[0]) if row and row[0] else {}


@pytest.fixture()
def orm_engine(monkeypatch):
    from sqlalchemy import create_engine

    from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL

    eng = create_engine("sqlite://", future=True)
    raw = eng.raw_connection()
    raw.executescript(PLATFORM_OBJECT_DDL)
    raw.commit()
    import src.kernel.persistence.engine as _eng_mod

    monkeypatch.setattr(_eng_mod, "get_engine", lambda: eng)

    from src.domains.platform import importer as _imp

    monkeypatch.setattr(_imp, "is_table_backed", lambda: True)

    from src.kernel.gsb import provider as _gsb

    class _MgmtSvc:
        @staticmethod
        def get_repo_platform_cards(enabled_only=True):
            from sqlalchemy.orm import Session

            from src.kernel.persistence.models_platform_object import RepoPlatformModel
            from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

            with Session(eng) as session:
                rows = RepoPlatformRepo.list_all(session, enabled_only=enabled_only)
                cols = [c.name for c in RepoPlatformModel.__table__.columns]
                return [{k: getattr(r, k, None) for k in cols} for r in rows]

    monkeypatch.setattr(_gsb, "get_service", lambda name: _MgmtSvc())
    return eng


@pytest.fixture(autouse=True)
def _clean_meta():
    def _wipe():
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
            db.commit()
        invalidate_platform_card_cache()

    _wipe()
    yield
    _wipe()


def test_valid_instance_card_is_written_and_visible(orm_engine):
    body = VcsPlatformCardBody(cards={INSTANCE: _raw()})
    res = vcs_platforms_put(body, admin={"id": 1, "username": "admin"})

    assert res["cards"] == [INSTANCE]
    assert INSTANCE not in _cards_meta()
    invalidate_platform_card_cache()
    assert get_platform_card(INSTANCE) is not None
    invalidate_platform_card_cache()
    card = get_platform_card(INSTANCE)
    assert card is not None and card.api_base.endswith("/api/v4")
    assert card.webhook_path == f"/webhook/{INSTANCE}"

    from src.domains.mgmt.routes.settings import list_vcs_platforms_public

    visible = list_vcs_platforms_public()
    providers = {str(row.get("provider")) for row in visible["platforms"]}
    assert INSTANCE in providers, f"实例未出现在 /settings/vcs/platforms: {visible}"


def test_instance_card_rejected_when_fields_invalid():
    for bad in ({"api_base": "ftp://gl.corp/api/v4"},
                {"ca_bundle": "certs/ca.pem"},
                {"dialect": "unknown_dialect"}):
        body = VcsPlatformCardBody(cards={INSTANCE: _raw(**bad)})
        with pytest.raises(HTTPException) as ei:
            vcs_platforms_put(body, admin={"id": 1})
        assert ei.value.status_code == 400
        assert "platform card validation failed" in str(ei.value.detail)
        assert INSTANCE not in _cards_meta(), f"非法卡不得写入库: {bad}"


def test_duplicate_host_rejected():
    body = VcsPlatformCardBody(cards={
        "gitlab": {"name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
                   "webhook_path": "/webhook/gitlab", "event_header": "X-Gitlab-Event",
                   "api_base": "https://gitlab.com/api/v4", "api_auth": "private_token",
                   "webhook_verify": "token_compare", "clone_auth": "oauth2",
                   "webhook_dialect": "gitlab_v4"},
        INSTANCE: _raw(host="gitlab.com"),
    })
    with pytest.raises(HTTPException) as ei:
        vcs_platforms_put(body, admin={"id": 1})
    assert ei.value.status_code == 400
    assert "host" in str(ei.value.detail)
    assert INSTANCE not in _cards_meta()


def test_secret_channels_are_separate_from_card(orm_engine):
    body = VcsPlatformCardBody(cards={INSTANCE: _raw()},
                               bot_tokens={INSTANCE: "glpat-bot"}, webhook_tokens={INSTANCE: "whsec"})
    vcs_platforms_put(body, admin={"id": 1})
    from dataclasses import asdict

    invalidate_platform_card_cache()
    card = get_platform_card(INSTANCE)
    assert card is not None
    assert "glpat-bot" not in json.dumps(asdict(card), ensure_ascii=False)
    assert get_meta_value("global_bot_gitlab-corp_token") == "glpat-bot"
    assert get_meta_value("gitlab-corp_webhook_token") == "whsec"


def test_minimal_card_derives_gitlab_defaults(orm_engine):
    body = VcsPlatformCardBody(cards={INSTANCE: {"dialect": "gitlab",
                                                 "host": "gitlab.corp.example.com"}})
    res = vcs_platforms_put(body, admin={"id": 1})
    assert res["rows"] == {INSTANCE: "inserted"}
    assert "rows_error" not in res

    invalidate_platform_card_cache()
    card = get_platform_card(INSTANCE)
    assert card.api_base == "https://gitlab.corp.example.com/api/v4"
    assert card.api_auth == "private_token"
    assert card.clone_auth == "oauth2"
    assert card.webhook_dialect == "gitlab_v4"
    assert card.event_header == "X-Gitlab-Event"
    assert card.webhook_path == f"/webhook/{INSTANCE}"
    assert card.download_base == "https://gitlab.corp.example.com"


def test_instance_row_is_manual_and_listed(orm_engine):
    body = VcsPlatformCardBody(cards={INSTANCE: {"dialect": "gitlab",
                                                 "host": "gitlab.corp.example.com"}})
    vcs_platforms_put(body, admin={"id": 1})

    from sqlalchemy.orm import Session

    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    with Session(orm_engine) as s:
        row = RepoPlatformRepo.get(s, INSTANCE)
        assert row is not None
        assert str(row.source) == "manual"
        assert int(row.enabled) == 1
        assert str(row.api_base) == "https://gitlab.corp.example.com/api/v4"
        assert str(row.host) == "gitlab.corp.example.com"
        assert str(row.webhook_dialect) == "gitlab_v4"
        assert str(row.branch_create_form) != ""

    from src.domains.mgmt.routes.settings import list_vcs_platforms_public

    providers = {str(p.get("provider")) for p in list_vcs_platforms_public()["platforms"]}
    assert INSTANCE in providers

    from src.domains.mgmt.admin.platform_cards.service import PlatformCardService

    views, _checked = PlatformCardService().list_cards()
    assert views[INSTANCE].managed_by == "table"
    assert views["gitcode"].managed_by == "file"


def test_admin_save_promotes_file_backed_row(orm_engine):
    from sqlalchemy.orm import Session

    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

    with Session(orm_engine) as s:
        RepoPlatformRepo.upsert_from_config(
            s, "gitcode", {"name": "GitCode", "host": "gitcode.com"}, "hash-config")
        s.commit()

    body = VcsPlatformCardBody(cards={"gitcode": {
        "name": "GitCode-Edited", "dialect": "github", "host": "gitcode.com",
        "api_base": "https://gitcode.com/api/v5", "api_auth": "query_token",
        "webhook_path": "/webhook/gitcode", "event_header": "X-GitCode-Event",
        "webhook_verify": "hmac", "webhook_dialect": "gitee_v5", "clone_auth": "x_access_token"}})
    with Session(orm_engine) as s:
        RepoPlatformRepo.set_enabled(s, "gitcode", False)
        s.commit()

    res = vcs_platforms_put(body, admin={"id": 1})
    assert res["rows"] == {"gitcode": "promoted"}

    with Session(orm_engine) as s:
        row = RepoPlatformRepo.get(s, "gitcode")
        assert str(row.source) == "manual"
        assert str(row.name) == "GitCode-Edited"
        assert int(row.enabled) == 0
