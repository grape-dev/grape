"""Issue #7540: OAuth first login creates an account even when the HTTP client double omits status_code."""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch

from src.api.main import app
from src.domains.mgmt.user import db as user_db
from src.kernel.session_manager import db, db_lock


class _TokenResp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


class _UserResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _state():
    value = "i7540-state-" + uuid.uuid4().hex[:8]
    user_db.save_oauth_state(value, "gitcode", {})
    return value


def _cleanup(external_id: str):
    from src.domains.mgmt.auth.grape_account_db import (
        delete_external_identity, get_external_identity, soft_delete_account)
    ident = get_external_identity("gitcode", external_id)
    if ident:
        delete_external_identity(ident["grape_user_id"], "gitcode")
        soft_delete_account(ident["grape_user_id"])


def test_oauth_first_login_creates_account_without_status_code_attr():
    gid = str(900000 + uuid.uuid4().int % 100000)
    uname = "i7540oauth" + uuid.uuid4().hex[:6]
    state = _state()
    try:
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="x"), \
             patch("requests.post", return_value=_TokenResp(
                 {"access_token": "at", "refresh_token": "rt"})), \
             patch("requests.get", return_value=_UserResp(
                 {"id": gid, "login": uname, "name": "OAuth"})), \
             patch("src.kernel.config.is_user_allowed", return_value=True), \
             patch("src.domains.mgmt.auth.signup_policy.evaluate_oauth_signup_policy",
                   return_value={"decision": "allowed", "mode": "open"}):
            resp = TestClient(app).get(
                "/api/auth/callback/gitcode",
                params={"state": state, "code": "c"}, follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers.get("location", "")
        assert "exchange_code=" in location, location
        assert "create_failed" not in location
        from src.domains.mgmt.auth.grape_account_db import get_external_identity
        assert get_external_identity("gitcode", gid) is not None
    finally:
        _cleanup(gid)
