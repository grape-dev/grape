
from __future__ import annotations

from src.domains.authz import db, membership_sync, service


def init() -> dict:
    db.init()
    service.seed_min()
    try:
        service.backfill_legacy_api_keys()
    except Exception as exc:
        from src.kernel.config import log as _log
        _log.warning(f"legacy api key grant backfill skipped: {exc}")
    return health()


def health() -> dict:
    return db.health()


def check(payload: dict) -> dict:
    res = service.decide(payload)
    service.log_decision(payload, res)
    return {**res, "reason_zh": service.reason_label_zh(res.get("reason", ""))}


def check_batch(items: list[dict]) -> dict:
    return {"results": [check(item) for item in items]}


def list_capabilities(domain: str = "") -> list[dict]:
    return service.list_capabilities(domain)


def list_roles(org_id: str = "") -> list[dict]:
    return service.list_bundles(org_id)


def role_capabilities(code: str, org_id: str = "") -> dict:
    return service.bundle_capability_details(code, org_id)


def role_capabilities_batch(codes: list[str], org_id: str = "") -> dict[str, dict]:
    return service.bundle_capability_details_batch(codes, org_id)


def upsert_role(code: str, org_id: str = "", selector: dict | None = None,
                capabilities: list[str] | None = None) -> dict:
    if service.get_bundle(code, org_id):
        return service.update_bundle(code, org_id, selector, capabilities)
    return service.create_bundle(code, org_id, selector=selector, caps=capabilities,
                                 is_system=False)


def delete_role(code: str, org_id: str = "") -> dict:
    return service.delete_bundle(code, org_id)


def list_bindings_for_subjects(subject_refs: list[str], limit: int | None = None,
                              *, with_capabilities: bool = False) -> list[dict]:
    return service.list_bindings_for_subjects(subject_refs, limit=limit,
                                             with_capabilities=with_capabilities)


def list_bindings(scope_ref: str = "", subject_ref: str = "", limit: int | None = None,
                  *, with_capabilities: bool = False) -> list[dict]:
    return service.list_bindings(scope_ref, subject_ref, limit,
                                 with_capabilities=with_capabilities)


def grant(*, subject: str, bundle: str, scope: str,
          exclusions: list[str] | None = None, org_id: str = "",
          granted_by: str = "system", valid_until: float | None = None) -> dict:
    return service.grant(subject, bundle, scope, exclusions=exclusions, org_id=org_id,
                         granted_by=granted_by, valid_until=valid_until)


def operator_identity(operator_id: str = "", operator_source: str = "api") -> dict:
    return service.operator_identity(operator_id, operator_source)


def revoke(*, subject: str, bundle: str, scope: str, org_id: str = "",
           operator_id: str = "", operator_type: str = "user",
           operator_source: str = "api") -> dict:
    return service.revoke(subject, bundle, scope, org_id=org_id,
                          operator_id=operator_id, operator_type=operator_type,
                          operator_source=operator_source)


def list_subjects(kind: str = "", q: str = "", limit: int | None = None) -> list[dict]:
    return service.list_subjects(kind, q, limit)


def upsert_subject(external_ref: str, kind: str = "human", op: str = "upsert") -> dict:
    if op == "disable":
        return service.set_subject_status(external_ref, "disabled")
    sid = service.upsert_subject(external_ref, kind)
    if op == "enable":
        service.set_subject_status(external_ref, "active")
    return {"id": sid, "status": "active"}


def owner_bundle_for_org(org_id: str) -> str:
    return membership_sync.owner_bundle_for_org(org_id)


def sync_owner_binding(org_id: str, user_id: str) -> None:
    membership_sync.sync_owner(org_id, user_id)


def sync_vcs_role(user_id, repo_key: str, *, trigger: str = "") -> dict:
    from src.domains.authz import vcs_role_sync
    return vcs_role_sync.sync_user_repo(user_id, repo_key, trigger=trigger)


def refresh_vcs_role(user_id, repo_key: str, *, trigger: str = "") -> dict:
    from src.domains.authz import vcs_role_sync
    return vcs_role_sync.refresh_user_role(user_id, repo_key, trigger=trigger or "manual")


def vcs_sync_status() -> dict:
    from src.domains.authz import vcs_role_sync
    return vcs_role_sync.sync_status()


def vcs_sync_gate() -> dict:
    from src.domains.authz import vcs_role_sync
    return vcs_role_sync.enforce_gate()


def backfill_vcs_roles(*, dry_run: bool = False, limit: int = 0) -> dict:
    from src.domains.authz import vcs_role_sync
    return vcs_role_sync.backfill_vcs_roles(dry_run=dry_run, limit=limit)


def get_org_default(org_id: str) -> dict:
    return {"org_id": org_id, "mode": service.org_default(org_id)}


def set_org_default(org_id: str, mode: str) -> dict:
    service.set_org_default(org_id, mode)
    return {"ok": True, "org_id": org_id, "mode": mode}


def effective_capabilities(*, subject: str, scope: str,
                           credential_kind: str = "jwt", tier: str = "write") -> set[str]:
    return service.effective_capabilities(subject, scope,
                                          credential_kind=credential_kind, tier=tier)


def get_effective(*, subject: str, capability: str, scope: str,
                  actor: str = "", credential_kind: str = "jwt", tier: str = "write") -> dict:
    body = service.effective(subject, capability, scope, actor, credential_kind, tier)
    return {**body, "reason_zh": service.reason_label_zh(body.get("reason", ""))}


def list_decisions(*, scope: str = "", reason: str = "", subject_ref: str = "",
                   limit: int | None = None) -> list[dict]:
    return service.list_decisions(scope, reason, 0.0, limit, subject_ref)


def registry_sync(module: str, capabilities: list[dict]) -> dict:
    return service.registry_sync(module, capabilities)