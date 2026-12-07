"""authz 18 端点 · HTTP 层验收（收编后清单的冒烟）。"""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.api.grape_authz_server import app
    from src.domains.authz import db

    db.reset()
    with TestClient(app) as c:
        yield c
    db.reset()


def _put_bundle(client, code, actions, org_id=""):
    return client.put(f"/v1/roles/{code}", json={
        "code": code, "org_id": org_id,
        "selector": {"actions": actions},
    })


@pytest.fixture()
def seeded(client):
    assert client.post("/v1/subjects/upsert", json={
        "external_ref": "grape:9", "kind": "human",
    }).status_code == 200
    assert client.post("/v1/bindings", json={
        "op": "grant", "subject": "grape:9", "bundle": "org-member", "scope": "org:acme",
    }).status_code == 200
    assert client.post("/v1/bindings", json={
        "op": "grant", "subject": "grape:9", "bundle": "repo-writer", "scope": "org:acme/repo:A",
    }).status_code == 200
    return client


def test_subject_upsert_and_list(client):
    res = client.post("/v1/subjects/upsert", json={"external_ref": "grape:9", "kind": "human"})
    assert res.status_code == 200
    assert res.json()["status"] == "active"
    items = client.get("/v1/subjects?q=grape:9").json()["items"]
    assert [x["external_ref"] for x in items] == ["grape:9"]


def test_registry_sync_is_idempotent(client):
    payload = {"module": "test", "capabilities": [
        {"code": "repo.code.read", "scope": "repo", "mutating": 0},
        {"code": "repo.code.pus", "scope": "repo"},
    ]}
    first = client.post("/v1/registry/sync", json=payload).json()
    second = client.post("/v1/registry/sync", json=payload).json()
    assert "repo.code.read" in first["applied"]
    assert first["rejected"] and first["rejected"][0]["reason"] == "CAP_ACTION_INVALID"
    assert second["rejected"] == first["rejected"]


def test_check_allows_writer(seeded):
    res = seeded.post("/v1/check", json={
        "subject": "grape:9", "capability": "repo.code.read",
        "scope": "org:acme/repo:A", "credential": {"kind": "jwt", "tier": "write"},
    })
    assert res.status_code == 200
    body = res.json()
    assert body["allow"] is True
    assert body["contract_version"]


def test_deny_rule_overrides(seeded):
    assert seeded.post("/v1/deny-rules", json={
        "op": "add", "scope_ref": "org:acme/repo:A", "capability": "repo.code.push",
    }).status_code == 200
    body = seeded.post("/v1/check", json={
        "subject": "grape:9", "capability": "repo.code.push",
        "scope": "org:acme/repo:A", "credential": {"kind": "jwt", "tier": "write"},
    }).json()
    assert body["allow"] is False
    assert body["reason"] == "EXPLICIT_DENY"


def test_bundle_in_use_cannot_be_deleted(seeded):
    assert _put_bundle(seeded, "acc-inuse", ["repo.code.read"]).status_code == 200
    assert seeded.post("/v1/bindings", json={
        "op": "grant", "subject": "grape:9", "bundle": "acc-inuse", "scope": "org:acme/repo:A",
    }).status_code == 200
    res = seeded.delete("/v1/roles/acc-inuse")
    assert res.status_code == 400
    assert res.json()["error_code"] == "BUNDLE_IN_USE"


def test_org_default_selected_requires_whitelist(seeded):
    assert seeded.put("/v1/org-default", json={"org_id": "acme", "mode": "selected"}).status_code == 200
    assert seeded.post("/v1/subjects/upsert", json={"external_ref": "grape:10"}).status_code == 200
    assert seeded.post("/v1/bindings", json={
        "op": "grant", "subject": "grape:10", "bundle": "org-member", "scope": "org:acme",
    }).status_code == 200
    denied = seeded.post("/v1/check", json={
        "subject": "grape:10", "capability": "repo.code.read",
        "scope": "org:acme/repo:A", "credential": {"kind": "jwt", "tier": "write"},
    }).json()
    assert denied["allow"] is False


def test_effective_explains(seeded):
    body = seeded.get("/v1/effective", params={
        "subject": "grape:9", "capability": "repo.code.read", "scope": "org:acme/repo:A",
    }).json()
    assert body["allow"] is True
    assert "repo.code.read" in body["grants"]
    assert body["binding_version"] >= 1
    # 同一能力，按只读 key 解释 → 收窄原因可复现
    denied = seeded.get("/v1/effective", params={
        "subject": "grape:9", "capability": "repo.code.push", "scope": "org:acme/repo:A",
        "credential_kind": "key", "tier": "read",
    }).json()
    assert denied["allow"] is False
    assert denied["reason"] == "CREDENTIAL_NARROWED"


def test_decisions_query(seeded):
    seeded.post("/v1/check", json={
        "subject": "grape:9", "capability": "repo.code.read",
        "scope": "org:acme/repo:A", "credential": {"kind": "jwt", "tier": "write"},
    })
    items = seeded.get("/v1/decisions", params={"scope": "org:acme/repo:A"}).json()["items"]
    assert items and items[0]["capability"] == "repo.code.read"
    by_subject = seeded.get("/v1/decisions", params={"subject_ref": "grape:9"}).json()["items"]
    assert by_subject
    assert seeded.get("/v1/decisions", params={"subject_ref": "grape:none"}).json()["items"] == []


def test_contract_version_mismatch_is_503(client):
    res = client.post("/v1/check", headers={"X-Contract-Version": "0.0.0"}, json={
        "subject": "grape:9", "capability": "repo.code.read", "scope": "org:acme/repo:A",
    })
    assert res.status_code == 503


def test_check_batch_rejects_over_200(client):
    items = [{"subject": "x", "capability": "repo.code.read", "scope": "org:a/repo:b"}] * 201
    res = client.post("/v1/check_batch", json={"items": items})
    assert res.status_code == 422


def test_capabilities_and_roles_are_described_in_chinese(seeded):
    caps = seeded.get("/v1/capabilities?domain=repo").json()["items"]
    by_code = {item["code"]: item for item in caps}
    assert by_code["repo.code.push"]["name_zh"] == "推送代码"
    assert by_code["repo.issue.close"]["name_zh"] == "关闭 Issue"

    roles = seeded.get("/v1/roles").json()["items"]
    writer = next(item for item in roles if item["code"] == "repo-writer")
    assert writer["name_zh"] == "开发者（可推送代码）"

    denied = seeded.post("/v1/check", json={
        "subject": "grape:9", "capability": "repo.code.delete",
        "scope": "org:acme/repo:A", "credential": {"kind": "jwt", "tier": "write"},
    }).json()
    assert denied["reason"] == "TIER_INSUFFICIENT"
    assert denied["reason_zh"] == "权限档位不足"