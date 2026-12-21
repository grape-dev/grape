"""PEP 客户端：off / shadow / enforce 三档语义。"""

from __future__ import annotations

import pytest

from src.api import authz_pep


def test_off_does_not_call(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")

    def boom(**kwargs):
        raise AssertionError("off 模式不得调 PDP")

    monkeypatch.setattr(authz_pep, "check", boom)
    ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                  scope="org:acme/repo:A")
    assert ok is True
    assert res["mode"] == "off"


def test_shadow_allows_but_logs(monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "TIER_INSUFFICIENT"})
    with caplog.at_level("WARNING"):
        ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                      scope="org:acme/repo:A")
    assert ok is True
    assert res["reason"] == "TIER_INSUFFICIENT"
    assert "[AUTHZ] shadow deny" in caplog.text


def test_enforce_denies(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "EXPLICIT_DENY"})
    ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                  scope="org:acme/repo:A")
    assert ok is False
    assert res["mode"] == "enforce"


def test_unavailable_fails_closed(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")

    def down(**kwargs):
        raise authz_pep.AuthzUnavailable("connection refused")

    monkeypatch.setattr(authz_pep, "check", down)
    with pytest.raises(authz_pep.AuthzUnavailable):
        authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                            scope="org:acme/repo:A")


def test_non_mgmt_process_uses_gsb_authz_check(monkeypatch):
    """A11：event/worker 进程不得本地 import facade，必须走 mgmt GSB 内部接口。"""
    from src.kernel.gsb import provider
    from src.kernel.gsb.client import GsbClient

    monkeypatch.setattr(provider, "caller_domain", lambda: "runtime")
    calls = []

    class _FakeGsb:
        def __init__(self, service_name, caller_name=""):
            calls.append(("init", service_name))

        def post(self, path, json_data=None, *, idempotent=None):
            calls.append(("post", path, json_data, idempotent))
            return {"allow": True, "reason": "OK", "matched": "test"}

    monkeypatch.setattr("src.kernel.gsb.client.GsbClient", _FakeGsb)
    res = authz_pep.check(subject="key:k1", capability="repo.issue.read",
                          scope="org:acme/repo:web", credential={"kind": "key"})
    assert res["allow"] is True
    assert calls[0] == ("init", "mgmt")
    assert calls[1][0:2] == ("post", "/internal/authz/check")
    assert calls[1][2]["subject"] == "key:k1"
    assert calls[1][2]["capability"] == "repo.issue.read"
    assert calls[1][3] is True


def test_unknown_process_domain_fails_closed(monkeypatch):
    from src.kernel.gsb import provider

    monkeypatch.setattr(provider, "caller_domain", lambda: None)
    with pytest.raises(authz_pep.AuthzUnavailable):
        authz_pep.check(subject="grape:9", capability="repo.code.read",
                        scope="org:acme/repo:A")


def test_mgmt_internal_authz_check_endpoint(tmp_path, monkeypatch):
    """GSB 目标端点是真实 mgmt local authz_check，而不是测试替身。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.mgmt.routes import internal
    from src.domains.authz import db, membership_sync, service

    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    db.reset()
    db.init()
    service.seed_min()
    try:
        membership_sync.sync_owner("org-9", "9")
        app = FastAPI()
        app.include_router(internal.readonly_router)
        with TestClient(app) as client:
            r = client.post("/internal/authz/check", json={
                "subject": "grape:9", "capability": "org.member.read",
                "scope": "org:org-9",
            })
            assert r.status_code == 200
            assert set(r.json()) >= {"allow", "reason"}
    finally:
        db.reset()
