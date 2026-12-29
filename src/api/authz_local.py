
from __future__ import annotations

from src.domains.authz import facade


def list_capabilities(domain: str = "") -> list[dict]:
    return facade.list_capabilities(domain)


def list_roles(org_id: str = "") -> list[dict]:
    return facade.list_roles(org_id)


def list_bindings(scope_ref: str = "", subject_ref: str = "", limit: int | None = None,
                  *, with_capabilities: bool = False) -> list[dict]:
    return facade.list_bindings(scope_ref, subject_ref, limit,
                                with_capabilities=with_capabilities)


def list_subjects(kind: str = "", q: str = "", limit: int | None = None) -> list[dict]:
    return facade.list_subjects(kind, q, limit)


def upsert_subject(external_ref: str, kind: str = "human", op: str = "upsert") -> dict:
    return facade.upsert_subject(external_ref, kind, op)


def grant(*, subject: str, bundle: str, scope: str,
          exclusions: list[str] | None = None, org_id: str = "",
          granted_by: str = "system", valid_until: float | None = None) -> dict:
    return facade.grant(subject=subject, bundle=bundle, scope=scope,
                        exclusions=exclusions, org_id=org_id,
                        granted_by=granted_by, valid_until=valid_until)


def revoke(*, subject: str, bundle: str, scope: str, org_id: str = "",
           operator_id: str = "", operator_type: str = "user",
           operator_source: str = "api") -> dict:
    return facade.revoke(subject=subject, bundle=bundle, scope=scope, org_id=org_id,
                         operator_id=operator_id, operator_type=operator_type,
                         operator_source=operator_source)


def get_org_default(org_id: str) -> dict:
    return facade.get_org_default(org_id)


def set_org_default(org_id: str, mode: str) -> dict:
    return facade.set_org_default(org_id, mode)


def get_decisions(*, scope: str = "", reason: str = "", subject_ref: str = "",
                  limit: int | None = None) -> list[dict]:
    return facade.list_decisions(scope=scope, reason=reason,
                                 subject_ref=subject_ref, limit=limit)


def upsert_role(code: str, org_id: str = "", selector: dict | None = None,
                capabilities: list[str] | None = None) -> dict:
    return facade.upsert_role(code, org_id, selector, capabilities)


def delete_role(code: str, org_id: str = "") -> dict:
    return facade.delete_role(code, org_id)


def role_capabilities(code: str, org_id: str = "") -> dict:
    return facade.role_capabilities(code, org_id)


def role_capabilities_batch(codes: list[str], org_id: str = "") -> dict:
    return facade.role_capabilities_batch(codes, org_id)


def list_bindings_for_subjects(subject_refs: list[str], limit: int | None = None,
                              *, with_capabilities: bool = False) -> list:
    return facade.list_bindings_for_subjects(subject_refs, limit=limit,
                                            with_capabilities=with_capabilities)


def effective_capabilities(*, subject: str, scope: str,
                           credential_kind: str = "jwt", tier: str = "write") -> set[str]:
    return facade.effective_capabilities(subject=subject, scope=scope,
                                         credential_kind=credential_kind, tier=tier)


def get_effective(*, subject: str, capability: str, scope: str,
                  actor: str = "", credential_kind: str = "jwt", tier: str = "write") -> dict:
    return facade.get_effective(subject=subject, capability=capability, scope=scope,
                                actor=actor, credential_kind=credential_kind, tier=tier)