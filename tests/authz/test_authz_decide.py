"""authz 判定内核 · 模型 v2 的 14 条口径。"""

import pytest


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    service.create_bundle("org-member", selector={"actions": ["org.member.read"]}, is_system=True)
    # 默认档用例要一个「没有 repo 只读能力位」的成员身份：org-member 自 ORG-02 起自带
    # repo.*.read（Issue #6981），会把默认档结论盖住，故另建只含 org.member.read 的成员包。
    service.create_bundle("org-member-bare", selector={"actions": ["org.member.read"]}, is_system=True)
    service.create_bundle("org-owner", selector={"actions": ["org.*"]}, is_system=True)
    service.create_bundle("platform-admin", selector={"actions": ["platform.*"]}, is_system=True)
    service.create_bundle("repo-writer", selector={"actions": ["repo.code.*", "repo.issue.*"], "exclude": ["*.delete"]}, is_system=True)
    service.upsert_subject("grape:1", "human")
    service.upsert_subject("grape:2", "human")
    service.upsert_subject("key:1", "service")
    service.upsert_subject("agent:1", "agent")
    service.grant("grape:1", "org-member-bare", "org:acme")
    service.grant("grape:2", "org-member-bare", "org:acme")
    service.grant("grape:1", "repo-writer", "org:acme/repo:A")
    service.add_org_repo("acme", "A", True)
    yield service
    db.reset()


def _cred(**kw):
    base = {"kind": "jwt", "tier": "write"}
    base.update(kw)
    return base


def test_writer_can_read_and_push(svc):
    assert svc.decide({"subject": "grape:1", "capability": "repo.code.read",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"]
    assert svc.decide({"subject": "grape:1", "capability": "repo.code.push",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"]


def test_writer_cannot_delete(svc):
    res = svc.decide({"subject": "grape:1", "capability": "repo.code.delete",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is False
    assert res["reason"] == "TIER_INSUFFICIENT"


def test_credential_scope_whitelist(svc):
    res = svc.decide({"subject": "grape:1", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A",
                      "credential": _cred(scopes=["org:acme/repo:B"])})
    assert res["allow"] is False
    assert res["reason"] == "SCOPE_OUT_OF_CREDENTIAL"


def test_readonly_credential_cannot_push(svc):
    res = svc.decide({"subject": "grape:1", "capability": "repo.code.push",
                      "scope": "org:acme/repo:A", "credential": _cred(tier="read")})
    assert res["allow"] is False
    assert res["reason"] == "CREDENTIAL_NARROWED"


def test_org_default_all_gives_read_only(svc):
    svc.set_org_default("acme", "all")
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"]
    push = svc.decide({"subject": "grape:2", "capability": "repo.code.push",
                       "scope": "org:acme/repo:A", "credential": _cred()})
    assert push["allow"] is False


def test_org_default_none_denies(svc):
    svc.set_org_default("acme", "none")
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is False
    assert res["reason"] == "ORG_DEFAULT_NONE"


def test_service_does_not_eat_org_default(svc):
    svc.grant("key:1", "org-member-bare", "org:acme")
    svc.set_org_default("acme", "all")
    res = svc.decide({"subject": "key:1", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred(kind="key")})
    assert res["allow"] is False


def test_platform_scope(svc):
    svc.grant("grape:1", "platform-admin", "platform")
    res = svc.decide({"subject": "grape:1", "capability": "platform.config.write",
                      "scope": "platform", "credential": _cred()})
    assert res["allow"] is True


def test_self_scope_only_self(svc):
    ok = svc.decide({"subject": "grape:1", "capability": "self.credential.read",
                     "scope": "self", "credential": _cred()})
    assert ok["allow"] is True
    bad = svc.decide({"subject": "grape:1", "actor": "grape:2",
                      "capability": "self.credential.read", "scope": "self",
                      "credential": _cred()})
    assert bad["reason"] == "SELF_SCOPE_DENIED"


def test_agent_requires_actor(svc):
    res = svc.decide({"subject": "agent:1", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred(kind="session")})
    assert res["reason"] == "ACTOR_MISSING"


def test_agent_inherits_actor_caps(svc):
    ok = svc.decide({"subject": "agent:1", "actor": "grape:1",
                     "capability": "repo.code.push", "scope": "org:acme/repo:A",
                     "credential": _cred(kind="session")})
    assert ok["allow"] is True


def test_credential_kind_required(svc):
    svc.grant("grape:1", "org-owner", "org:acme")
    res = svc.decide({"subject": "grape:1", "capability": "org.settings.delete",
                      "scope": "org:acme", "credential": _cred(kind="key")})
    assert res["allow"] is False
    assert res["reason"] == "CREDENTIAL_KIND_NOT_ALLOWED"


def test_credential_deny_tier(svc):
    res = svc.decide({"subject": "grape:1", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred(tier="deny")})
    assert res["reason"] == "CREDENTIAL_NARROWED"


def test_org_default_all_requires_known_repo(svc):
    """FR-06：all 也必须校验仓库归属；未登记仓 → fail-closed。"""
    svc.set_org_default("acme", "all")
    unknown = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                          "scope": "org:acme/repo:B", "credential": _cred()})
    assert unknown["allow"] is False
    svc.add_org_repo("acme", "B", True)
    known = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                        "scope": "org:acme/repo:B", "credential": _cred()})
    assert known["allow"] is True


def test_expired_binding_is_ignored(svc):
    import time

    svc.grant("grape:2", "repo-writer", "org:acme/repo:A", valid_until=time.time() + 0.2)
    time.sleep(0.4)
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is False


def test_revoke_is_immediate(svc):
    svc.grant("grape:2", "repo-writer", "org:acme/repo:A")
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is True
    svc.revoke("grape:2", "repo-writer", "org:acme/repo:A")
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is False


def test_selected_row_without_read_flag_denies(svc):
    svc.set_org_default("acme", "selected")
    svc.add_org_repo("acme", "B", False)
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:B", "credential": _cred()})
    assert res["allow"] is False


def test_global_scope_read_for_logged_in(svc):
    svc.create_bundle("global-reader", selector={"actions": ["global.*"]}, is_system=True)
    svc.grant("grape:1", "global-reader", "global")
    res = svc.decide({"subject": "grape:1", "capability": "global.skill.read",
                      "scope": "global", "credential": _cred()})
    assert res["allow"] is True


def test_bundle_version_pin_keeps_old_binding(svc):
    """M8：绑定 pin 模板版本；改包不漂移旧绑定，新绑定才用新版本。"""
    svc.create_bundle("pin-me", selector={"actions": ["repo.code.read"]}, is_system=False)
    svc.grant("grape:2", "pin-me", "org:acme/repo:A")
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is True
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.push",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is False

    svc.update_bundle("pin-me", selector={"actions": ["repo.*"]})
    # 旧绑定仍按 v1 快照判——不因改包而漂移
    assert svc.decide({"subject": "grape:2", "capability": "repo.code.push",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is False

    svc.grant("grape:1", "pin-me", "org:acme/repo:A")
    assert svc.decide({"subject": "grape:1", "capability": "repo.code.push",
                       "scope": "org:acme/repo:A", "credential": _cred()})["allow"] is True


def test_effective_explains_session_by_actor(svc):
    """agent 的解释页必须按 actor 算，不能与真实判定分叉。"""
    res = svc.effective("agent:1", "repo.code.read", "org:acme/repo:A",
                        actor="grape:1", credential_kind="session")
    assert res["allow"] is True
    assert "repo.code.read" in res["grants"]


def test_effective_explains_takeover(svc):
    res = svc.effective("grape:1", "self.credential.read", "self",
                        credential_kind="takeover")
    assert res["allow"] is True
def test_default_members_allows_member_read(svc):
    svc.set_org_default("acme", "members")
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is True


def test_default_members_can_be_opted_out_per_repo(svc):
    svc.set_org_default("acme", "members")
    svc.add_org_repo("acme", "A", False)
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is False


def test_custom_org_bundle_grant_resolves_by_scope_org(svc):
    svc.create_bundle("repo-custom", org_id="acme", selector={"capabilities": ["repo.code.read"]})
    svc.grant("grape:2", "repo-custom", "org:acme/repo:A")
    res = svc.decide({"subject": "grape:2", "capability": "repo.code.read",
                      "scope": "org:acme/repo:A", "credential": _cred()})
    assert res["allow"] is True
def test_last_owner_cannot_be_revoked(svc):
    svc.grant("grape:1", "org-owner", "org:acme")
    import pytest
    with pytest.raises(ValueError):
        svc.revoke("grape:1", "org-owner", "org:acme")
def test_self_grant_owner_denied(svc):
    import pytest
    with pytest.raises(ValueError):
        svc.grant("grape:1", "org-owner", "org:acme", granted_by="grape:1")

def test_prune_decisions_drops_only_expired_rows(svc):
    """判定流水按留存窗口回收：窗口外的删，窗口内的留（影子观察期数据仍可查）。"""
    import time

    from src.domains.authz import db

    payload = {"subject": "grape:1", "capability": "repo.code.read",
               "scope": "org:acme/repo:A"}
    svc.log_decision(payload, {"allow": True, "reason": "ALLOW"})
    db.conn().execute("UPDATE grape_t_auth_decision_log SET ts=?", (time.time() - 40 * 86400,))
    db.conn().commit()
    svc.log_decision({**payload, "capability": "repo.code.push"},
                     {"allow": True, "reason": "ALLOW"})

    assert svc.prune_decisions(30) == 1
    rows = db.conn().execute(
        "SELECT capability FROM grape_t_auth_decision_log").fetchall()
    assert [row[0] for row in rows] == ["repo.code.push"]
