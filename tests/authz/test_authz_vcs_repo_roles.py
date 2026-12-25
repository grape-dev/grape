"""VCS 角色分层的系统角色包：repo-developer / repo-maintainer 与读基线。"""

import pytest


@pytest.fixture()
def authz(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    yield service
    db.reset()


def _caps(service, code):
    return service.bundle_caps(service.get_bundle(code))


def _cred():
    return {"kind": "jwt", "tier": "write"}


def _decide(service, subject, capability):
    return service.decide({
        "subject": subject,
        "capability": capability,
        "scope": "org:acme/repo:R",
        "credential": _cred(),
    })


def test_new_system_roles_and_labels_seeded(authz):
    roles = {r["code"]: r for r in authz.list_bundles("")}
    assert {"repo-viewer", "repo-developer", "repo-maintainer", "repo-admin"} <= set(roles)
    assert roles["repo-developer"]["name_zh"] == "开发者（内容写入）"
    assert roles["repo-maintainer"]["name_zh"] == "维护者（内容治理）"


def test_developer_capability_boundary(authz):
    caps = _caps(authz, "repo-developer")
    assert {"repo.code.read", "repo.code.push",
            "repo.issue.create", "repo.issue.update",
            "repo.comment.create", "repo.comment.update",
            "repo.pull_request.create", "repo.pull_request.update"} <= caps
    for forbidden in (
        "repo.code.delete",
        "repo.issue.close", "repo.issue.delete",
        "repo.comment.delete",
        "repo.pull_request.merge", "repo.pull_request.delete",
        "repo.label.write", "repo.milestone.write",
        "repo.settings.write", "repo.scene.create",
        "repo.autopilot.create", "repo.knowledge.create",
        "repo.task.cancel",
    ):
        assert forbidden not in caps, forbidden


def test_maintainer_adds_governance_but_not_config_writes(authz):
    dev = _caps(authz, "repo-developer")
    maintainer = _caps(authz, "repo-maintainer")
    assert dev <= maintainer
    assert maintainer - dev == {
        "repo.code.delete",
        "repo.issue.close", "repo.issue.delete",
        "repo.comment.delete",
        "repo.pull_request.merge", "repo.pull_request.delete",
        "repo.label.write", "repo.milestone.write",
    }
    for forbidden in (
        "repo.settings.write", "repo.settings.delete",
        "repo.scene.create", "repo.scene.update",
        "repo.autopilot.create", "repo.autopilot.update",
        "repo.knowledge.create", "repo.knowledge.update",
        "repo.task.cancel",
    ):
        assert forbidden not in maintainer, forbidden


def test_developer_can_push_but_cannot_merge(authz):
    authz.upsert_subject("grape:dev", "human")
    authz.add_org_repo("acme", "R", True)
    authz.grant("grape:dev", "org-member", "org:acme")
    authz.grant("grape:dev", "repo-developer", "org:acme/repo:R")
    assert _decide(authz, "grape:dev", "repo.code.push")["allow"] is True
    merge = _decide(authz, "grape:dev", "repo.pull_request.merge")
    assert merge["allow"] is False


def test_maintainer_can_merge_but_cannot_change_settings(authz):
    authz.upsert_subject("grape:maint", "human")
    authz.add_org_repo("acme", "R", True)
    authz.grant("grape:maint", "org-member", "org:acme")
    authz.grant("grape:maint", "repo-maintainer", "org:acme/repo:R")
    assert _decide(authz, "grape:maint", "repo.pull_request.merge")["allow"] is True
    assert _decide(authz, "grape:maint", "repo.label.write")["allow"] is True
    settings = _decide(authz, "grape:maint", "repo.settings.write")
    assert settings["allow"] is False


def test_org_admin_gets_repo_read_baseline_only(authz):
    authz.upsert_subject("grape:admin", "human")
    authz.add_org_repo("acme", "R", True)
    authz.grant("grape:admin", "org-admin", "org:acme")
    assert _decide(authz, "grape:admin", "repo.code.read")["allow"] is True
    assert _decide(authz, "grape:admin", "repo.code.push")["allow"] is False