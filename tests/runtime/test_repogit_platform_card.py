import json
import tempfile

import pytest

from src.domains.runtime.engine import repogit
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


@pytest.fixture()
def gitee_card():
    raw = {
        "name": "Gitee", "dialect": "github", "host": "gitee.com",
        "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
        "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
        "webhook_verify": "token_compare", "clone_auth": "basic_password",
    }
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": raw}),))
        db.commit()
    invalidate_platform_card_cache()
    yield raw
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def test_s7_clone_url_from_card(gitee_card):
    assert repogit.clone_url_for("gitee:o/r") == "https://gitee.com/o/r.git"


def test_s7_unknown_provider_fail_fast():
    with pytest.raises(ValueError):
        repogit.clone_url_for("svn:o/r")


def test_s7_known_platforms_unchanged(gitee_card):
    assert repogit.clone_url_for("gitcode:o/r") == "https://gitcode.com/o/r.git"
    assert repogit.clone_url_for("github:o/r") == "https://github.com/o/r.git"
    assert repogit.clone_url_for("o/r") == "https://gitcode.com/o/r.git"


def test_s8_scheme_per_platform(gitee_card):
    tok = "tk"
    assert repogit._clone_auth_scheme_for("gitcode:o/r") == "x_access_token"
    assert repogit._clone_auth_scheme_for("github:o/r") == "x_access_token"
    assert repogit._clone_auth_scheme_for("gitee:o/r") == "basic_password"
    import base64
    assert base64.b64decode(repogit._basic_auth(tok, "basic_password")).decode() == f":{tok}"
    assert base64.b64decode(repogit._basic_auth(tok, "oauth2")).decode() == f"oauth2:{tok}"
    assert base64.b64decode(repogit._basic_auth(tok)).decode() == f"x-access-token:{tok}"


def test_s8_askpass_new_platform_uses_card_env(gitee_card):
    with tempfile.TemporaryDirectory() as td:
        p = repogit._write_askpass(td, "gitee:o/r")
        s = open(p).read()
        assert "BOT_GITEE_TOKEN" in s and "USER_GITEE_TOKEN" in s
        assert s.index("BOT_GITEE_TOKEN") < s.index("BOT_TOKEN")
        p2 = repogit._write_askpass(td, "github:o/r")
        assert "BOT_GITHUB_TOKEN" in open(p2).read()
        p3 = repogit._write_askpass(td, "gitcode:o/r")
        assert "BOT_GITCODE_TOKEN" in open(p3).read()


def test_s8_run_git_command_injection_format():
    import base64
    with tempfile.TemporaryDirectory() as td:
        r = repogit._run_git(["--version"], token="", timeout=10)
        assert r is not None and r.returncode == 0
        hdr = repogit._basic_auth("abc", "basic_password")
        assert base64.b64decode(hdr).decode() == ":abc"
