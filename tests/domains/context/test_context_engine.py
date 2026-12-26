from __future__ import annotations

import uuid

import pytest

from src.domains.context.aci import (
    Envelope,
    WriteOp,
    WriteOutcome,
    Manifest,
    Visibility,
    manifest_hash,
)
from src.domains.context.wiring import build_service


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.domains.mgmt.context_store import ensure_schema
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    ensure_schema(db, lock)


def _service(tmp_path):
    from src.domains.context.adapters.blob_store import StorageBlobAdapter
    from src.domains.runtime.storage.local import LocalStorage

    return build_service(blobs=StorageBlobAdapter(LocalStorage(str(tmp_path / "blobs"))))


def _env(scope: str, principal: str = "service:context-producer", clearance=Visibility.ORG) -> Envelope:
    return Envelope(principal=principal, scope=scope, purpose="test", clearance=clearance)


def _scope(tag: str) -> str:
    return f"repo:gitcode:test-{tag}/{uuid.uuid4().hex[:8]}"


def test_upload_materializes_from_blob_store_and_survives_missing_db_row(tmp_path):
    from src.kernel.owner_db import db_pair

    service = _service(tmp_path)
    scope = _scope("blob")
    env = _env(scope)
    result = service.upload(env, b"refund retry uses exponential backoff",
                            "u1", "doc", Visibility.TEAM, idem_key="idem-upload-1")
    assert result.outcome == WriteOutcome.OK
    artifact = service.read(env, result.version, "u1", "source")
    assert artifact is not None
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM t_context_content WHERE content_hash=?", (artifact.content_hash,))
            db.commit()
        finally:
            c.close()
    assert service.materialize(env, result.version, "u1", "source", artifact.content_hash) == (
        b"refund retry uses exponential backoff")


def test_publish_replays_same_idem_key_and_rejects_different_payload(tmp_path):
    service = _service(tmp_path)
    scope = _scope("idem")
    env = _env(scope)
    first = service.upload(env, b"same body", "u1", "doc", Visibility.TEAM, idem_key="idem-replay")
    second = service.upload(env, b"same body", "u1", "doc", Visibility.TEAM, idem_key="idem-replay")
    assert first.outcome == WriteOutcome.OK
    assert second.outcome == WriteOutcome.OK
    assert second.version == first.version
    conflict = service.upload(env, b"body one", "u1", "doc", Visibility.TEAM, idem_key="idem-dup")
    assert conflict.outcome == WriteOutcome.OK
    reused = service.upload(env, b"body two", "u1", "doc", Visibility.TEAM, idem_key="idem-dup")
    assert reused.outcome == WriteOutcome.INVALID


def test_redaction_requires_approval_and_hides_later_materialization(tmp_path):
    service = _service(tmp_path)
    scope = _scope("redact")
    requester = _env(scope)
    uploaded = service.upload(requester, b"secret content", "u1", "doc", Visibility.TEAM, idem_key="idem-r")
    artifact = service.read(requester, uploaded.version, "u1", "source")
    denied = service.redact(requester, uploaded.version, "redact-naked",
                            artifact.content_hash, "", "test")
    assert denied.outcome == WriteOutcome.DENIED
    service.request_approval(requester, "appr-1", WriteOp.REDACT, artifact.content_hash)
    approver = _env(scope, principal="service:context-review")
    approved = service.approve_approval(approver, "appr-1")
    assert approved is not None and approved.state.value == "approved"
    redacted = service.redact(requester, uploaded.version, "redact-op",
                              artifact.content_hash, "appr-1", "test")
    assert redacted.outcome == WriteOutcome.OK
    assert service.materialize(requester, redacted.version, "u1", "source",
                               artifact.content_hash) is None
    self_req = service.request_approval(requester, "appr-self", WriteOp.REDACT, "hash-self")
    assert self_req.id == "appr-self"
    from src.domains.context.core.engine import Denied

    with pytest.raises(Denied):
        service.approve_approval(requester, "appr-self")


def test_publish_rejects_manifest_hash_mismatch_and_stale_base(tmp_path):
    service = _service(tmp_path)
    scope = _scope("publish")
    env = _env(scope)
    uploaded = service.upload(env, b"doc", "u1", "doc", Visibility.TEAM, idem_key="idem-p")
    artifact = service.read(env, uploaded.version, "u1", "source")
    current = service.resolve(env)
    manifest = Manifest(
        version=current.current_version + 1,
        scope=scope,
        ceiling=current.ceiling,
        artifacts=(artifact,),
    )
    bad = service.publish(env, current.current_version, "pub-bad", "not-the-hash", manifest)
    assert bad.outcome == WriteOutcome.INVALID
    ok = service.publish(env, current.current_version, "pub-good", manifest_hash(manifest), manifest)
    assert ok.outcome == WriteOutcome.OK
    stale = service.publish(env, current.current_version, "pub-stale", manifest_hash(manifest), manifest)
    assert stale.outcome == WriteOutcome.CONFLICT


def test_retire_makes_unit_unreadable_and_search_by_content_finds_unit(tmp_path):
    service = _service(tmp_path)
    scope = _scope("search")
    env = _env(scope)
    uploaded = service.upload(env, b"keyword needle inside", "u1", "doc", Visibility.TEAM, idem_key="idem-s")
    assert [a.unit_key for a in service.search(env, uploaded.version, "needle", 10)] == ["u1"]
    assert [a.unit_key for a in service.search(env, uploaded.version, "u1", 10)] == ["u1"]
    assert service.search(env, uploaded.version, "absent-token", 10) == []
    retired = service.retire(env, uploaded.version, "retire-1", "u1")
    assert retired.outcome == WriteOutcome.OK
    assert service.read(env, retired.version, "u1", "source") is None
    assert service.search(env, retired.version, "needle", 10) == []


def test_ceiling_rejects_upload_above_scope_ceiling(tmp_path):
    service = _service(tmp_path)
    scope = _scope("ceiling")
    env = _env(scope)
    service.upload(env, b"base", "u1", "doc", Visibility.TEAM, idem_key="idem-c")
    reviewer = _env(scope, principal="service:context-review")
    assert service.set_ceiling(reviewer, Visibility.TEAM)
    from src.domains.context.core.engine import Invalid

    with pytest.raises(Invalid):
        service.upload(env, b"org content", "u2", "doc", Visibility.ORG, idem_key="idem-c2")
