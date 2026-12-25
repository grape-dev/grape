"""auth 内嵌 mgmt：facade 直调 + 模块级 enforce。"""

import pytest


def test_facade_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, facade

    db.reset()
    info = facade.init()
    assert info["ok"] is True
    try:
        facade.upsert_subject("grape:9", "human")
        facade.upsert_role("repo-reader", selector={"capabilities": ["repo.code.read"]})
        facade.grant(subject="grape:9", bundle="org-member", scope="org:a")
        facade.grant(subject="grape:9", bundle="repo-reader", scope="org:a/repo:A")
        res = facade.check({
            "subject": "grape:9", "capability": "repo.code.read",
            "scope": "org:a/repo:A", "credential": {"kind": "jwt", "tier": "write"},
        })
        assert res["allow"] is True
        eff = facade.get_effective(subject="grape:9", capability="repo.code.read",
                                   scope="org:a/repo:A")
        assert eff["allow"] is True
        assert eff["reason_zh"]
        assert facade.list_decisions(scope="org:a/repo:A")
    finally:
        db.reset()


def test_mode_for_module_enforce(monkeypatch):
    from src.api import authz_pep

    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setenv("GRAPE_AUTHZ_ENFORCE_MODULES", "repo.issue,org.member")
    assert authz_pep.mode_for("repo.issue.close") == "enforce"
    assert authz_pep.mode_for("org.member.grant") == "enforce"
    assert authz_pep.mode_for("repo.comment.read") == "shadow"

    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    assert authz_pep.mode_for("repo.issue.close") == "off"

    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    assert authz_pep.mode_for("repo.comment.read") == "enforce"


def test_authorize_module_enforce_returns_deny(monkeypatch):
    from src.api import authz_pep

    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setenv("GRAPE_AUTHZ_ENFORCE_MODULES", "repo.issue")
    monkeypatch.setattr(authz_pep, "check",
                        lambda **kw: {"allow": False, "reason": "TIER_INSUFFICIENT"})
    ok, res = authz_pep.authorize(subject="grape:9", capability="repo.issue.close",
                                  scope="org:a/repo:A")
    assert ok is False
    assert res["reason"] == "TIER_INSUFFICIENT"