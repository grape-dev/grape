import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
    "bot_username": "grape_bot_gitee",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()



def test_s1_login_platform_independent(gitee_card):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, create_external_identity
    from src.domains.mgmt.vcs import create_provider
    acc = create_grape_account(username=f"s1_{uuid.uuid4().hex[:8]}", email="", password="pw")
    assert acc
    create_external_identity(acc["id"], "gitcode", "91001", access_token="at_gitcode_login")
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_credentials (user_id, provider, config_json, updated_at) "
            "VALUES (?,?,?,datetime('now'))",
            (acc["id"], "gitee_pat", json.dumps({"token": "pat_gitee_s1"})))
        db.commit()
    try:
        p = create_provider("gitee")
        token = p.fetch_user_token(acc["username"], acc["id"])
        assert token == "pat_gitee_s1"
        assert token != "at_gitcode_login"
        gc = create_provider("gitcode")
        assert gc.fetch_user_token(acc["username"], acc["id"]) == "at_gitcode_login"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM user_credentials WHERE user_id=? AND provider='gitee_pat'",
                                (acc["id"],))
            db.commit()



def test_s19_bot_username_source_chain(gitee_card):
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config, resolve_bot_username
    assert resolve_bot_username("gitee") == "grape_bot_gitee"
    assert get_hosting_provider_config("github")["bot_username"] is not None
    import pytest as _pytest
    with _pytest.raises(ValueError, match="未知 VCS 平台 'nonexist'"):
        resolve_bot_username("nonexist")


def test_s19_bot_token_source_chain(gitee_card):
    from src.domains.mgmt.user.db import get_global_bot_token_for
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('global_bot_gitee_token', 'gbt_gitee')")
        db.commit()
    try:
        assert get_global_bot_token_for("gitee") == "gbt_gitee"
        assert get_global_bot_token_for("nonexist") == ""
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key='global_bot_gitee_token'")
            db.commit()



def test_sc1_cli_repo_env_override(gitee_card, monkeypatch, tmp_path):
    import src.kernel.worker_package as wp

    monkeypatch.setattr(wp, "GRAPE_CLI_REPO", "https://gitcode.com/grape-dev/grape-cli.git")
    monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    seen = []

    class _Stop(Exception):
        pass

    def _fake_git(args, **kw):
        seen.append(list(args))

    def _no_pip(*a, **kw):
        raise _Stop

    monkeypatch.setattr(wp, "_git_retry", _fake_git)
    monkeypatch.setattr(wp.subprocess, "run", _no_pip)
    wp._ensure_grape_cli_wheel(str(wheels))
    assert seen[0][0:4] == ["clone", "--depth", "1", "https://gitcode.com/grape-dev/grape-cli.git"]

    monkeypatch.setattr(wp, "GRAPE_CLI_REPO", "https://mirror.internal/grape-cli.git")
    seen.clear()
    wp._ensure_grape_cli_wheel(str(wheels))
    assert seen[0][0:4] == ["clone", "--depth", "1", "https://mirror.internal/grape-cli.git"]



def test_f1_user_visible_platform_catalog(gitee_card):
    from fastapi.testclient import TestClient
    from src.api.main import app
    c = TestClient(app)
    r = c.get("/api/settings/vcs/platforms")
    assert r.status_code == 200
    plats = {p["provider"]: p for p in r.json()["platforms"]}
    assert {"gitcode", "github"} <= set(plats)
    assert "gitlab" not in plats and "gitee" not in plats
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('oauth_gitee_client_id', 'cid_gitee')")
        db.commit()
    try:
        r2 = c.get("/api/settings/vcs/platforms")
        plats2 = {p["provider"]: p for p in r2.json()["platforms"]}
        assert "gitee" in plats2
        assert plats2["gitee"]["host"] == "gitee.com"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key='oauth_gitee_client_id'")
            db.commit()
    assert set(plats2["gitee"].keys()) <= {"provider", "name", "host", "dialect", "pat_create_url", "brand_color"}



def test_guard_no_new_platform_branches():
    import os
    import re
    root = os.path.join(os.path.dirname(__file__), "..", "..", "src")
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if re.search(r'==\s*["\']gitee["\']|["\']gitee["\']\s*==', line):
                        hits.append(f"{path}:{i}: {line.strip()[:80]}")
    assert hits == [], "出现 gitee 平台名分支（违反配置驱动不变量）：\n" + "\n".join(hits)



def test_d17_commit_identity_host_derived():
    from src.domains.mgmt.user.repo_manager import _host_of_url
    assert _host_of_url("https://github.com/o/r.git") == "github.com"
    assert _host_of_url("https://gitee.com/o/r.git") == "gitee.com"
    assert _host_of_url("https://oauth2:tk@gitcode.com/o/r.git") == "gitcode.com"
    assert _host_of_url("bad") == ""


def test_d17_templates_repo_env_respected(monkeypatch):
    import inspect
    from src.api import main as _main
    src_text = inspect.getsource(_main)
    assert '_os.environ.get("TEMPLATES_REPO")' in src_text
    assert 'env={**_os.environ, "TEMPLATES_REPO": "https://gitcode.com' not in src_text
