from __future__ import annotations

import pytest

from src.domains.platform import credential_resolver as cr


@pytest.fixture()
def stubs(monkeypatch):
    box = {"pat": "", "identities": [], "token": "", "status": "1"}

    monkeypatch.setattr(cr, "_pat_token", lambda u, p: box["pat"])
    monkeypatch.setattr(cr, "_active_channels",
                        lambda u: [{"provider": i[0], "status": i[1]} for i in box["identities"]])
    monkeypatch.setattr(cr, "_channel_token", lambda s, u, c: box["token"])

    return box


def test_pat_wins_over_channel(stubs):
    stubs.update(pat="pat-token", identities=[("gitee", "1")], token="oauth-token")
    c = cr.resolve_user_credential("u1", "gitee", need_scope="projects")
    assert c.ok and c.source == "pat" and c.token == "pat-token"


def test_channel_token_when_pat_missing(stubs):
    stubs.update(pat="", identities=[("gitee", "1")], token="oauth-token")
    c = cr.resolve_user_credential("u1", "gitee", need_scope="projects")
    assert c.ok and c.source == "oauth:gitee" and c.token == "oauth-token"


def test_any_active_channel_is_used(stubs):
    stubs.update(pat="", identities=[("huawei", "1")], token="hw-token")
    c = cr.resolve_user_credential("u1", "codearts")
    assert c.ok and c.source == "oauth:huawei" and c.token == "hw-token"


def test_scope_does_not_gate(stubs):
    stubs.update(pat="", identities=[("gitee", "1")], token="oauth-token")
    c = cr.resolve_user_credential("u1", "gitee", need_scope="projects issues pull_requests")
    assert c.ok and c.source == "oauth:gitee"


def test_expired_token(stubs):
    stubs.update(identities=[("gitee", "4")], token="")
    c = cr.resolve_user_credential("u1", "gitee")
    assert not c.ok and c.reason == cr.TOKEN_EXPIRED


def test_no_channel(stubs):
    stubs.update(identities=[], pat="")
    c = cr.resolve_user_credential("u1", "gitee")
    assert not c.ok and c.reason == cr.NO_CHANNEL


def test_describe_never_leaks_token(stubs):
    stubs.update(pat="secret-token")
    d = cr.describe("u1", "gitee")
    assert "secret-token" not in str(d) and d["source"] == "pat" and d["available"] is True
