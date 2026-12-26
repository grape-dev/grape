import os
import re

import pytest

from src.domains.mgmt.routes import _host_identity
from src.domains.mgmt.routes import repos



class TestResolveOwnerToken:
    def test_prefers_explicit_user_token(self):
        assert _host_identity.resolve_owner_token("USER", "global", "BOT") == "USER"

    def test_global_bot_token_is_never_owner_token(self):
        assert _host_identity.resolve_owner_token("", "global", "BOT") == ""

    def test_rc_bot_token_used_as_repo_scoped_identity(self):
        assert _host_identity.resolve_owner_token("", "rc", "BOT") == "BOT"
        assert _host_identity.resolve_owner_token("USER", "rc", "BOT") == "USER"

    def test_user_layer_credential_counts_as_owner(self):
        assert _host_identity.resolve_owner_token("", "user", "USER2") == "USER2"

    def test_unknown_source_and_empty_inputs(self):
        assert _host_identity.resolve_owner_token("", "", "") == ""
        assert _host_identity.resolve_owner_token(None, None, None) == ""

    def test_strips_whitespace(self):
        assert _host_identity.resolve_owner_token("  USER  ", "global", "BOT") == "USER"



_REPOS_SRC_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "routes", "repos.py")


def _repos_source() -> str:
    with open(_REPOS_SRC_PATH, encoding="utf-8") as f:
        return f.read()


def _host_repo_body(src: str) -> str:
    start = src.index("def host_repo(")
    rest = src[start:]
    nxt = re.search(r"\n@router\.|\ndef [a-z_]+\(.*\).*:\n", rest[10:])
    return rest[: nxt.start() + 10] if nxt else rest


class TestHostRepoWiring:
    def test_invite_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "add_collaborator(_owner_token, owner, repo_name, global_bot_username" in body

    def test_invite_never_uses_resolver_bot_token(self):
        body = _host_repo_body(_repos_source())
        assert "add_collaborator(api_token" not in body

    def test_path_b_fallbacks_use_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "webhook_token = api_token" not in body
        assert body.count("webhook_token = _path_b_owner_token()") == 5

    def test_rc_source_skips_global_bot_invite(self):
        body = _host_repo_body(_repos_source())
        assert 'if _vcs_source == "rc":' in body
        assert "skip global bot invite" in body

    def test_precheck_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "_gitlab_host_precheck(provider, owner, repo_name, _owner_token)" in body
        assert "_v5_host_precheck(provider, owner, repo_name, _owner_token, user, _fail_record)" in body

    def test_owner_token_derived_from_identity_module(self):
        body = _host_repo_body(_repos_source())
        assert "resolve_owner_token(_legacy_user_token, _cred_source, api_token)" in body

    def test_path_b_missing_owner_token_fails_structured(self):
        body = _host_repo_body(_repos_source())
        assert 'error_code": "TOKEN_NOT_BOUND"' in body
        assert "owner_token" in body

    def test_github_invite_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "_try_github_bot_collaborator(api_token" not in body
        assert "_try_github_bot_collaborator(_owner_token" in body



class TestHostFailureMessage:
    def test_classify_403_is_permission_denied(self):
        err = RuntimeError("GitCode API PUT https://gitcode.com/api/v5/x failed (403): {json}")
        assert repos._classify_host_error(err) == "permission_denied"

    def test_classify_500_is_upstream_unavailable(self):
        err = RuntimeError("GitCode API PUT https://gitcode.com/api/v5/x failed (500): {json}")
        assert repos._classify_host_error(err) == "upstream_unavailable"

    def test_permission_message_is_actionable(self):
        assert "权限不足" in repos._host_error_text("permission_denied")


    def test_host_failure_exception_layers_permission_vs_transient(self):
        from fastapi import HTTPException

        perm = RuntimeError("GitCode API POST https://gitcode.com/api/v5/x/hooks failed (403): {}")
        err = repos._host_failure_exception("host_setup", perm, "permission_denied")
        assert isinstance(err, HTTPException)
        assert err.status_code == 403
        assert err.detail.get("retryable") is False

        transient = RuntimeError("GitCode API GET https://gitcode.com/api/v5/x failed (502): {}")
        err2 = repos._host_failure_exception("host_setup", transient, "upstream_unavailable")
        assert err2.status_code == 502
        assert err2.detail.get("retryable") is True
