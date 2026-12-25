import json
import re

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
from src.domains.mgmt.auth.providers import invalidate_provider_cache


GITEE_CHANNEL = {
    "gitee": {
        "name": "Gitee", "type": "oauth2",
        "auth_url": "https://gitee.com/oauth/authorize",
        "token_url": "https://gitee.com/oauth/token",
        "user_url": "https://gitee.com/api/v5/user",
        "scope": "user_info", "id_field": "id", "login_field": "login",
        "name_field": "name", "pkce_enabled": False, "brand_color": "#c71d23",
        "accept_header": "application/json",
    }
}


@pytest.fixture()
def gitee_channel():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('oauth_providers_config', ?)",
            (json.dumps(GITEE_CHANNEL),))
        db.commit()
    invalidate_provider_cache()
    invalidate_platform_card_cache()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='oauth_providers_config'")
        db.commit()
    invalidate_provider_cache()


def _drop_whitelist_col(col):
    with db_lock:
        try:
            db.cursor().execute(f"ALTER TABLE login_whitelist DROP COLUMN {col}")
        except Exception:
            pass
        db.commit()



def test_s73_whitelist_column_created_on_every_boot(gitee_channel):
    _drop_whitelist_col("gitee_username")
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(login_whitelist)")]
    assert {"provider", "username"} <= set(cols)
    from src.domains.mgmt.admin.db import add_login_whitelist
    from src.kernel.config import is_user_allowed, invalidate_login_whitelist_cache
    from src.domains.mgmt.user.db import set_meta_value
    _u = "s73wl_user"
    with db_lock:
        db.execute("DELETE FROM login_whitelist WHERE username=?", (_u,))
        db.commit()
    assert add_login_whitelist("gitee", _u) is True
    set_meta_value("login_whitelist_enabled", "true")
    invalidate_login_whitelist_cache()
    try:
        assert is_user_allowed("gitee", _u) is True
        assert is_user_allowed("gitcode", _u) is False
    finally:
        set_meta_value("login_whitelist_enabled", "false")
        invalidate_login_whitelist_cache()
        with db_lock:
            db.execute("DELETE FROM login_whitelist WHERE username=?", (_u,))
            db.commit()



def test_s73_pipeline_no_bare_int_ident_cast():
    offenders = []
    for path, patterns in (
        ("src/domains/runtime/pipeline/event_pipeline.py", [r"int\(_issue_num\)", r"int\(issue_number\)"]),
        ("src/domains/runtime/issues_center.py", [r"int\(issue_number\)"]),
    ):
        src = open(path, encoding="utf-8").read()
        for pat in patterns:
            for m in re.finditer(pat, src):
                offenders.append(f"{path}: {m.group(0)}")
    assert not offenders, f"bare int() ident casts remain: {offenders}"



def test_s73_repo_context_token_sites_use_provider_derivation():
    files = [
        "src/domains/runtime/routes/issues.py",
        "src/domains/runtime/engine/agent.py",
        "src/domains/runtime/agents/executor.py",
    ]
    for f in files:
        src = open(f, encoding="utf-8").read()
        assert "get_user_token_with_refresh" not in src, (
            f"{f} 仍含 get_user_token_with_refresh（repo 上下文折叠 gitcode）")
        assert "get_user_token_for_repo" in src, (
            f"{f} 未接 get_user_token_for_repo（provider 派生入口）")
