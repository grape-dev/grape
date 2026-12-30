from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, "/app")

from src.api.db_setup import init_database
from src.api import contracts_wiring
from src.domains.context.aci import Envelope, Visibility, ClaimState, WriteOutcome, WriteOp
from src.domains.context.adapters.policy import scope_for_repo
from src.domains.context.adapters.source import IssueSourceAdapter, SourceRouter
from src.domains.context.scheduler import ContextScheduler
from src.domains.context.wiring import get_service
from src.domains.mgmt.context_store import DbContextStore
from src.kernel.owner_db import db_pair


class GitClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def _get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return json.loads(response.read().decode())

    def get_issue(self, number):
        return self._get(f"/repos/acme/demo/issues/{number}")

    def list_issue_comments(self, number):
        return self._get(f"/repos/acme/demo/issues/{number}/comments")


def main() -> None:
    init_database()
    contracts_wiring.bind_all(replace=True)
    store = DbContextStore()
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES ('gitcode:acme/demo','acme','demo','acme/demo')")
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) VALUES ('u1','gitcode:acme/demo','acme','demo',1,1)")
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) VALUES ('u2','gitcode:acme/demo','acme','demo',1,1)")
        db.commit()
        c.close()

    repo_key = "gitcode:acme/demo"
    scope = scope_for_repo(repo_key)
    git_base = os.environ["CONTEXT_E2E_GIT_BASE"]
    user = Envelope(principal="u:u1", scope=scope, purpose="e2e", clearance=Visibility.TEAM)
    reviewer = Envelope(principal="u:u2", scope=scope, purpose="e2e", clearance=Visibility.TEAM)
    service = get_service()
    service.source = SourceRouter(issue_source=IssueSourceAdapter(
        token_resolver=lambda _repo_key: "token",
        client_factory=lambda _repo_key, _token: GitClient(git_base),
    ))

    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal

    delivery_id = MgmtServiceLocal().context_ingest_webhook(
        repo_key, "gitcode", "X-GitCode-Event",
        {"action": "open", "issue": {"number": 88}}, "delivery-1")
    duplicate_id = MgmtServiceLocal().context_ingest_webhook(
        repo_key, "gitcode", "X-GitCode-Event",
        {"action": "open", "issue": {"number": 88}}, "delivery-1")

    scheduler = ContextScheduler(service)
    scan = scheduler.run_once()
    state = service.resolve(user)
    version = state.current_version
    search = service.search(user, version, "退款", 10)
    read = service.read(user, version, "issue:88", "summary")
    materialized = service.materialize(user, version, "issue:88", "summary", read.content_hash)
    assembled = service.assemble(user, version, 2)
    cited = service.cite(user, version, "issue:88", "summary")
    changed = service.changes(user, 0)
    verified = service.verify(user, version)
    audit = service.audit_list(user, 100)
    access = service.access_list(user, 100)

    upload = service.upload(user, "排障手册内容".encode(), "doc:manual", "排障手册", Visibility.TEAM, idem_key="upload-1")
    uploaded_version = service.resolve(user).current_version
    uploaded_artifact = service.read(user, uploaded_version, "doc:manual", "source")
    approval = service.request_approval(user, "ap-redact-1", WriteOp.REDACT, uploaded_artifact.content_hash)
    approve = service.approve_approval(reviewer, "ap-redact-1")
    redact = service.redact(user, uploaded_version, "redact-1", uploaded_artifact.content_hash, "ap-redact-1", "sensitive")
    redacted_version = service.resolve(user).current_version
    redacted_read = service.read(user, redacted_version, "doc:manual", "source")
    verify_after_redact = service.verify(user, version)

    restore_request = service.request_approval(user, "ap-restore-1", WriteOp.RESTORE_REDACTION, uploaded_artifact.content_hash)
    restore_approve = service.approve_approval(reviewer, "ap-restore-1")
    restore = service.restore_redaction(user, redacted_version, "restore-1", uploaded_artifact.content_hash, "ap-restore-1", "rewritten")
    restored_version = service.resolve(user).current_version
    restored_read = service.read(user, restored_version, "doc:manual", "source")

    claim = service.publish_claim_state(user, restored_version, "claim-1", "x", "claim:issue:88:1", ClaimState.CONTRADICTED, "", "contradicted")
    direct_restore = service.publish_claim_state(user, restored_version + 1, "claim-2", "x", "claim:issue:88:1", ClaimState.ACTIVE, "", "direct")
    needs_review = service.publish_claim_state(user, restored_version + 1, "claim-3", "x", "claim:issue:88:1", ClaimState.NEEDS_REVIEW, "", "review")
    result = {
        "delivery_id": delivery_id,
        "duplicate_delivery": duplicate_id,
        "scan": scan,
        "version": version,
        "search": [(a.unit_key, a.view.value) for a in search],
        "read_content": materialized.decode("utf-8") if materialized else None,
        "assembled": len(assembled),
        "cited": len(cited),
        "changes": list(changed.versions),
        "verified": verified.well_formed,
        "audit": len(audit),
        "access": len(access),
        "access_ops": sorted({e.operation.value for e in access}),
        "upload": upload.outcome.value,
        "approval_state": approve.state.value,
        "redact": redact.outcome.value,
        "redacted_read_is_none": redacted_read is None,
        "redacted_hash_visible": uploaded_artifact.content_hash in verify_after_redact.redacted_hashes,
        "restore": restore.outcome.value,
        "restored_read": restored_read is not None,
        "claim": claim.outcome.value,
        "direct_restore": direct_restore.outcome.value,
        "needs_review": needs_review.outcome.value,
        "self_approve_denied": _self_approve_denied(service, user),
        "delivery_retry": _delivery_retry(store),
    }
    print(json.dumps(result, ensure_ascii=False))


def _self_approve_denied(service, user):
    try:
        approval = service.request_approval(user, "ap-self", WriteOp.REDACT, "hash-self")
        if approval is None:
            return False
    except Exception:
        return False
    try:
        service.approve_approval(user, "ap-self")
    except Exception:
        return True
    return False


def _delivery_retry(store):
    store.delivery_enqueue("repo:gitcode:acme/demo", "gitcode", "delivery-retry", "X-GitCode-Event", "{}")
    claimed = store.delivery_claim_due(10, 0.01)
    if not claimed:
        return "no-claim"
    return "leased"


if __name__ == "__main__":
    main()
