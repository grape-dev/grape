import json
import uuid

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache, get_platform_card


def _admin_client():
    from src.api.main import app
    c = TestClient(app)
    r = c.post("/api/admin/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    c.headers.update({"Authorization": f"Bearer {token}"})
    return c


def _cleanup_meta():
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


GITEE = {"dialect": "github", "host": "gitee.com", "api_auth": "query_token"}


def test_s18_put_capability_fields_roundtrip():
    _cleanup_meta()
    c = _admin_client()
    card = dict(GITEE)
    card.update({
        "issue_write_form": "owner_param",
        "branch_create_form": "form",
        "user_images_base": "https://assets.gitee.com/user-images",
        "download_base": "https://gitee.com",
        "issue_search": False,
        "token_storage_field": "bot_gitee_token",
        "webhook_token_field": "gitee_hook_token",
        "session_token_field": "gitee_session_token",
        "pat_create_url": "https://gitee.com/profile/personal_access_tokens",
    })
    r = c.put("/api/admin/vcs-platforms", json={"cards": {"gitee": card}})
    assert r.status_code == 200, r.text
    _c = get_platform_card("gitee")
    assert _c is not None
    assert _c.issue_write_form == "owner_param", (
        f"issue_write_form lost on save: {_c.issue_write_form!r}")
    assert _c.branch_create_form == "form"
    assert _c.user_images_base == "https://assets.gitee.com/user-images"
    assert _c.download_base == "https://gitee.com"
    assert _c.token_storage_field == "bot_gitee_token"
    assert _c.webhook_token_field == "gitee_hook_token"
    assert _c.session_token_field == "gitee_session_token"
    assert _c.pat_create_url == "https://gitee.com/profile/personal_access_tokens"


def test_s18_list_contains_builtin_cards():
    c = _admin_client()
    r = c.get("/api/admin/vcs-platforms")
    assert r.status_code == 200
    cards = r.json()["cards"]
    assert {"gitcode", "github", "gitlab"} <= set(cards)
    assert cards["gitcode"]["host"] == "gitcode.com"


def test_s18_put_valid_card_and_hot_effect():
    _cleanup_meta()
    c = _admin_client()
    r = c.put("/api/admin/vcs-platforms", json={"cards": {"gitee": GITEE}})
    assert r.status_code == 200, r.text
    assert r.json()["cards"] == ["gitee"]
    assert get_platform_card("gitee") is not None
    assert get_platform_card("gitee").host == "gitee.com"
    _cleanup_meta()
    _g = get_platform_card("gitee")
    assert _g is not None and _g.host == "gitee.com"
    assert _g.issue_write_form == "owner_param"


def test_s18_put_invalid_card_rejected_with_errors():
    _cleanup_meta()
    c = _admin_client()
    r = c.put("/api/admin/vcs-platforms", json={"cards": {
        "bad1": {"dialect": "svn", "host": "x.com"},
        "bad2": {"host": "y.com", "token_env": "not-upper"},
    }})
    assert r.status_code == 400
    errs = r.json()["detail"]["errors"]
    assert any("bad1" in e and "dialect" in e for e in errs)
    assert any("bad2" in e and "token_env" in e for e in errs)
    assert get_platform_card("bad1") is None
    _cleanup_meta()


def test_s18_put_duplicate_host_rejected():
    _cleanup_meta()
    c = _admin_client()
    r = c.put("/api/admin/vcs-platforms", json={"cards": {
        "p1": {"dialect": "github", "host": "dup.example.com"},
        "p2": {"dialect": "github", "host": "dup.example.com", "webhook_path": "/webhook/p2"},
    }})
    assert r.status_code == 400
    assert any("host" in e and "重复" in e for e in r.json()["detail"]["errors"])
    _cleanup_meta()


def test_s18_requires_admin():
    from src.api.main import app
    c = TestClient(app)
    assert c.get("/api/admin/vcs-platforms").status_code in (401, 403)
