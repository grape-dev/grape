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


def test_search_ranks_all_query_terms_above_frequent_partial_matches(tmp_path):
    from src.domains.context.aci import (
        Artifact, Claim, ClaimState, Citation, Lifecycle, ProductionContribution, View,
    )

    service = _service(tmp_path)
    scope = _scope("searchrank")
    env = _env(scope)
    docs = {
        "u-long": ("上下文 " * 20) + ("引擎 " * 3),
        "u-exact": "本文介绍上下文引擎的设计。",
        "u-separate": ("上下文 " * 5) + "无关内容 " + ("引擎 " * 5),
        "u-engine": "引擎 " * 20,
    }
    staged = service.engine.stage_contents(env, [d.encode() for d in docs.values()])
    for index, (unit_key, _doc) in enumerate(docs.items()):
        result = service.produce(
            env,
            ProductionContribution(
                artifacts=(Artifact(unit_key, View.EVIDENCE, Visibility.TEAM,
                                    Lifecycle.ACTIVE, staged[index].content_hash),),
                claims=(Claim(f"claim:{unit_key}:c1", ClaimState.ACTIVE, ("cite:c",), unit_key),),
                citations=(Citation("cite:c", "u", "h", True),),
            ),
            idem_key=f"rank-{index}",
        )
        assert result.outcome == WriteOutcome.OK, result
        version = result.version
    assert [a.unit_key for a in service.search(env, version, "上下文引擎", 10)] == [
        "u-exact", "u-long", "u-separate", "u-engine"]
    assert [a.unit_key for a in service.search(env, version, "u-exact", 10)] == ["u-exact"]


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


def test_takeover_session_is_bound_to_its_repository(tmp_path):
    from src.domains.context.adapters.policy import ContextPolicy
    from src.kernel.owner_db import db_pair

    repo_key = f"gitcode:acme/takeover-{uuid.uuid4().hex[:8]}"
    session_key = f"takeover:t-{uuid.uuid4().hex[:8]}"
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            c.execute("INSERT INTO managed_repos"
                      " (repo_key, repo_owner, repo_name, full_name, org_id)"
                      " VALUES (?,?,?,?,?)", (repo_key, "acme", "demo", "acme/demo", ""))
            c.execute("INSERT OR IGNORE INTO user_repos"
                      " (user_id, repo_key, owner, name, is_admin, is_join)"
                      " VALUES (?,?,?,?,0,1)", ("u1", repo_key, "acme", "demo"))
            c.execute("INSERT OR IGNORE INTO session_api_tokens"
                      " (session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind)"
                      " VALUES (?,?,?,?,?,?,?)",
                      (session_key, repo_key, "coding", "u1", f"sha-{uuid.uuid4().hex}", 9999999999, "session"))
            db.commit()
        finally:
            c.close()
    try:
        policy = ContextPolicy(cache_ttl=0)
        takeover = Envelope(
            principal=f"takeover:{session_key}:u:u1",
            scope=f"repo:{repo_key}",
            purpose="test",
            clearance=Visibility.TEAM,
        )
        assert policy.allows_read_scope(takeover, takeover.scope)
    finally:
        with lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM session_api_tokens WHERE session_key=?", (session_key,))
                c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
                db.commit()
            finally:
                c.close()


def test_org_scope_reads_audience_and_restricts_writes(tmp_path):
    from src.kernel.owner_db import db_pair

    service = _service(tmp_path)
    org_id = f"org-{uuid.uuid4().hex[:8]}"
    second_org = f"org-{uuid.uuid4().hex[:8]}"
    repo_key = f"gitcode:acme/org-{uuid.uuid4().hex[:8]}"
    scope = f"org:{org_id}"
    repo_scope = f"repo:{repo_key}"
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            for oid, uid, role in ((org_id, "u1", "owner"), (org_id, "u2", "member"),
                                   (second_org, "u4", "member")):
                c.execute("INSERT OR IGNORE INTO organization (id, name, slug, owner_id, is_personal)"
                          " VALUES (?,?,?,?,0)", (oid, oid, oid, uid))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                      (org_id, "u1", "owner"))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                      (org_id, "u2", "member"))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                      (second_org, "u4", "member"))
            c.execute("INSERT INTO managed_repos"
                      " (repo_key, repo_owner, repo_name, full_name, org_id)"
                      " VALUES (?,?,?,?,?)", (repo_key, "acme", "demo", "acme/demo", org_id))
            c.execute("INSERT INTO grape_t_org_repo_map (id, org_id, repo_key, full_name)"
                      " VALUES (?,?,?,?)", (uuid.uuid4().hex, second_org, repo_key, "acme/demo"))
            c.execute("INSERT OR IGNORE INTO session_api_tokens"
                      " (session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind)"
                      " VALUES (?,?,?,?,?,?,?)",
                      ("agent-org-session", repo_key, "coding", "u2",
                       f"sha-{uuid.uuid4().hex}", 9999999999, "session"))
            db.commit()
        finally:
            c.close()
    try:
        owner = _env(scope, principal="u:u1", clearance=Visibility.ORG)
        member = _env(scope, principal="u:u2", clearance=Visibility.ORG)
        outsider = _env(scope, principal="u:u3", clearance=Visibility.ORG)
        uploaded = service.upload(owner, b"org handbook", "doc:handbook", "handbook",
                                  Visibility.TEAM, idem_key="org-scope-1")
        assert uploaded.outcome == WriteOutcome.OK
        assert service.read(member, uploaded.version, "doc:handbook", "source") is not None
        assert service.read(outsider, uploaded.version, "doc:handbook", "source") is None
        denied = service.upload(member, b"member doc", "doc:member", "member",
                                Visibility.TEAM, idem_key="org-scope-2")
        assert denied.outcome == WriteOutcome.DENIED
        agent_member = _env(scope, principal="agent:agent-org-session:u:u2",
                            clearance=Visibility.TEAM)
        assert service.upload(agent_member, b"agent member doc", "doc:agent-member", "agent",
                              Visibility.TEAM, idem_key="org-scope-agent-2").outcome == WriteOutcome.DENIED
        agent_owner = _env(scope, principal="agent:agent-org-session:u:u1",
                           clearance=Visibility.TEAM)
        assert service.upload(agent_owner, b"agent owner doc", "doc:agent-owner", "agent",
                              Visibility.TEAM, idem_key="org-scope-agent-1").outcome == WriteOutcome.OK
        assert service.resolve(outsider) is None

        repo_env = _env(repo_scope, principal="u:u1", clearance=Visibility.ORG)
        repo_doc = service.upload(repo_env, b"repo note", "doc:note", "note",
                                  Visibility.TEAM, idem_key="repo-scope-1")
        assert repo_doc.outcome == WriteOutcome.OK
        associated = _env(repo_scope, principal="u:u4", clearance=Visibility.ORG)
        assert service.read(associated, repo_doc.version, "doc:note", "source") is not None
        assert service.read(_env(repo_scope, principal="u:u3", clearance=Visibility.ORG),
                            repo_doc.version, "doc:note", "source") is None
    finally:
        with lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM session_api_tokens WHERE session_key=?", ("agent-org-session",))
                c.execute("DELETE FROM org_member WHERE org_id IN (?,?)", (org_id, second_org))
                c.execute("DELETE FROM organization WHERE id IN (?,?)", (org_id, second_org))
                c.execute("DELETE FROM grape_t_org_repo_map WHERE repo_key=?", (repo_key,))
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
                db.commit()
            finally:
                c.close()


def test_scope_directory_pages_readable_scopes(tmp_path):
    from src.domains.context.adapters.scope_directory import InvalidCursor, ScopeDirectory
    from src.kernel.owner_db import db_pair

    org_id = f"org-{uuid.uuid4().hex[:8]}"
    repos = [f"gitcode:acme/s{i}" for i in range(3)]
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            c.execute("INSERT INTO organization (id, name, slug, owner_id, is_personal)"
                      " VALUES (?,?,?,?,0)", (org_id, org_id, org_id, "u1"))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                      (org_id, "u1", "owner"))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                      (org_id, "u2", "member"))
            for i, repo_key in enumerate(repos):
                c.execute("INSERT INTO managed_repos"
                          " (repo_key, repo_owner, repo_name, full_name, org_id)"
                          " VALUES (?,?,?,?,?)", (repo_key, "acme", f"s{i}", f"acme/s{i}", org_id))
                c.execute("INSERT INTO t_context_scope"
                          " (scope, ceiling, current_version, next_version, created_at, updated_at)"
                          " VALUES (?,?,?,?,?,?)", (f"repo:{repo_key}", "team", 1, 2, "now", "now"))
            c.execute("INSERT INTO t_context_scope"
                      " (scope, ceiling, current_version, next_version, created_at, updated_at)"
                      " VALUES (?,?,?,?,?,?)", (f"org:{org_id}", "team", 1, 2, "now", "now"))
            c.execute("INSERT INTO t_context_scope"
                      " (scope, ceiling, current_version, next_version, created_at, updated_at)"
                      " VALUES (?,?,?,?,?,?)", (f"repo:{repos[0]}-empty", "team", None, 0, "now", "now"))
            db.commit()
        finally:
            c.close()
    try:
        directory = ScopeDirectory(_service(tmp_path).store, max_limit=2)
        first_items, first_cursor, first_more = directory.list_scopes("u2", limit=2)
        assert len(first_items) == 2 and first_more and first_cursor
        second_items, second_cursor, second_more = directory.list_scopes(
            "u2", limit=2, cursor=first_cursor)
        assert len(second_items) == 2 and not second_more and second_cursor is None
        scopes = [it["scope"] for it in (*first_items, *second_items)]
        assert scopes == sorted({f"org:{org_id}", *(f"repo:{r}" for r in repos)})
        assert all("empty" not in scope for scope in scopes)
        assert directory.list_scopes("u3") == ([], None, False)
        org_only = directory.list_scopes("u2", kind="org")[0]
        assert [it["scope"] for it in org_only] == [f"org:{org_id}"]
        all_scopes = sorted({f"org:{org_id}", *(f"repo:{r}" for r in repos)})
        allowed = set(all_scopes[1:])
        filtered_items: list[dict] = []
        cursor = ""
        more = True
        while more:
            page, cursor, more = directory.list_scopes(
                "u2", limit=2, cursor=cursor, scope_filter=lambda scope: scope in allowed)
            filtered_items.extend(page)
        assert [it["scope"] for it in filtered_items] == sorted(allowed)
        with pytest.raises(InvalidCursor):
            directory.list_scopes("u2", cursor="!!!")
        with pytest.raises(ValueError):
            directory.list_scopes("u2", kind="team")
    finally:
        with lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
                c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?,?)", repos)
                c.execute("DELETE FROM t_context_scope WHERE scope IN (?,?,?,?,?)",
                          (f"org:{org_id}", *(f"repo:{r}" for r in repos), f"repo:{repos[0]}-empty"))
                db.commit()
            finally:
                c.close()
