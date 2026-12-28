from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Iterable, Optional

from .models import (
    ACI_SUPPORTED_VERSIONS,
    ACI_VERSION,
    Artifact,
    Claim,
    ClaimState,
    Citation,
    Edge,
    Envelope,
    Lifecycle,
    Manifest,
    Op,
    ProductionContribution,
    Visibility,
    VISIBILITY_ORDER,
)


def aci_version_supported(version: Optional[str]) -> bool:
    return bool(version) and str(version).strip().lower() in ACI_SUPPORTED_VERSIONS


def negotiate_aci_version(requested: Optional[str] = None) -> str:
    if not requested or not str(requested).strip():
        return ACI_VERSION
    normalized = str(requested).strip().lower()
    return normalized if normalized in ACI_SUPPORTED_VERSIONS else ""


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_hash(text: str) -> str:
    return content_hash(text.encode("utf-8"))


def visibility_le(lower: Visibility, higher: Visibility) -> bool:
    return VISIBILITY_ORDER[lower] <= VISIBILITY_ORDER[higher]


def visible_at(visibility: Visibility, clearance: Visibility) -> bool:
    return visibility_le(visibility, clearance)


def authorized(envelope: Envelope, scope: str, ceiling: Visibility, visibility: Visibility) -> bool:
    return (
        envelope.scope == scope
        and visible_at(visibility, ceiling)
        and visible_at(visibility, envelope.clearance)
    )


def artifacts_unique(artifacts: Iterable[Artifact]) -> bool:
    seen: set[tuple[str, str]] = set()
    for artifact in artifacts:
        key = (artifact.unit_key, artifact.view.value)
        if key in seen:
            return False
        seen.add(key)
    return True


def citations_ok(claims: Iterable[Claim], citations: Iterable[Citation]) -> bool:
    verified = {citation.id for citation in citations if citation.verified}
    for claim in claims:
        if any(evidence_id not in verified for evidence_id in claim.evidence):
            return False
    return True


def visibility_ok(artifacts: Iterable[Artifact], ceiling: Visibility) -> bool:
    return all(visible_at(artifact.visibility, ceiling) for artifact in artifacts)


def edges_closed(edges: Iterable[Edge], artifacts: Iterable[Artifact]) -> bool:
    units = {artifact.unit_key for artifact in artifacts}
    return all(edge.src in units and edge.dst in units for edge in edges)


def well_formed(manifest: Manifest) -> bool:
    return (
        artifacts_unique(manifest.artifacts)
        and citations_ok(manifest.claims, manifest.citations)
        and visibility_ok(manifest.artifacts, manifest.ceiling)
        and edges_closed(manifest.edges, manifest.artifacts)
    )


def valid_for(contribution: ProductionContribution, ceiling: Visibility) -> bool:
    return (
        artifacts_unique(contribution.artifacts)
        and citations_ok(contribution.claims, contribution.citations)
        and visibility_ok(contribution.artifacts, ceiling)
    )


def to_manifest(contribution: ProductionContribution, scope: str, ceiling: Visibility, version: int) -> Manifest:
    return Manifest(
        version=version,
        scope=scope,
        ceiling=ceiling,
        artifacts=contribution.artifacts,
        claims=contribution.claims,
        citations=contribution.citations,
        edges=contribution.edges,
    )


def allowed_claim_transition(current: ClaimState, target: ClaimState) -> bool:
    if target == ClaimState.NEEDS_REVIEW:
        return True
    if current == ClaimState.NEEDS_REVIEW and target == ClaimState.ACTIVE:
        return True
    return (current, target) in {
        (ClaimState.ACTIVE, ClaimState.ACTIVE),
        (ClaimState.ACTIVE, ClaimState.WEAKENED),
        (ClaimState.ACTIVE, ClaimState.SUPERSEDED),
        (ClaimState.ACTIVE, ClaimState.CONTRADICTED),
        (ClaimState.WEAKENED, ClaimState.CONTRADICTED),
    }


def update_claim_state(manifest: Manifest, claim_id: str, state: ClaimState) -> Manifest:
    claims = tuple(
        replace(claim, state=state)
        if claim.id == claim_id and allowed_claim_transition(claim.state, state)
        else claim
        for claim in manifest.claims
    )
    return Manifest(
        version=manifest.version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=manifest.artifacts,
        claims=claims,
        citations=manifest.citations,
        edges=manifest.edges,
    )


def next_manifest(manifest: Manifest, version: int) -> Manifest:
    return Manifest(
        version=version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=manifest.artifacts,
        claims=manifest.claims,
        citations=manifest.citations,
        edges=manifest.edges,
    )


def retire_manifest(manifest: Manifest, unit_key: str, version: int) -> Manifest:
    artifacts = tuple(
        Artifact(
            unit_key=artifact.unit_key,
            view=artifact.view,
            visibility=artifact.visibility,
            status=Lifecycle.RETIRED if artifact.unit_key == unit_key else artifact.status,
            content_hash=artifact.content_hash,
        )
        for artifact in manifest.artifacts
    )
    return Manifest(
        version=version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=artifacts,
        claims=manifest.claims,
        citations=manifest.citations,
        edges=manifest.edges,
    )


def redact_manifest_many(
    manifest: Manifest, content_hash_values: Iterable[str], version: int,
) -> Manifest:
    hashes = {str(value) for value in content_hash_values if value}
    artifacts = tuple(
        Artifact(
            unit_key=artifact.unit_key,
            view=artifact.view,
            visibility=artifact.visibility,
            status=(
                Lifecycle.REDACTED
                if artifact.content_hash in hashes and artifact.status == Lifecycle.ACTIVE
                else artifact.status
            ),
            content_hash=artifact.content_hash,
        )
        for artifact in manifest.artifacts
    )
    return Manifest(
        version=version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=artifacts,
        claims=manifest.claims,
        citations=manifest.citations,
        edges=manifest.edges,
    )


def redact_manifest(manifest: Manifest, content_hash_value: str, version: int) -> Manifest:
    return redact_manifest_many(manifest, (content_hash_value,), version)


def restore_manifest(manifest: Manifest, content_hash_value: str, version: int) -> Manifest:
    artifacts = tuple(
        Artifact(
            unit_key=artifact.unit_key,
            view=artifact.view,
            visibility=artifact.visibility,
            status=Lifecycle.ACTIVE
            if artifact.content_hash == content_hash_value and artifact.status == Lifecycle.REDACTED
            else artifact.status,
            content_hash=artifact.content_hash,
        )
        for artifact in manifest.artifacts
    )
    return Manifest(
        version=version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=artifacts,
        claims=manifest.claims,
        citations=manifest.citations,
        edges=manifest.edges,
    )


def apply_op(manifest: Manifest, op: Op) -> Manifest:
    artifacts = list(manifest.artifacts)
    edges = list(manifest.edges)
    if op.kind == "upsertArtifact" and op.artifact is not None:
        if visible_at(op.artifact.visibility, manifest.ceiling):
            artifacts = [
                artifact
                for artifact in artifacts
                if not (
                    artifact.unit_key == op.artifact.unit_key
                    and artifact.view == op.artifact.view
                )
            ]
            artifacts.insert(0, op.artifact)
    elif op.kind == "retireArtifact" and op.unit_key is not None:
        artifacts = [
            Artifact(
                unit_key=artifact.unit_key,
                view=artifact.view,
                visibility=artifact.visibility,
                status=Lifecycle.RETIRED if artifact.unit_key == op.unit_key else artifact.status,
                content_hash=artifact.content_hash,
            )
            for artifact in artifacts
        ]
    elif op.kind == "addEdge" and op.edge is not None:
        units = {artifact.unit_key for artifact in artifacts}
        if op.edge.src in units and op.edge.dst in units:
            edges.insert(0, op.edge)
    elif op.kind == "dropEdge" and op.src is not None and op.dst is not None:
        edges = [edge for edge in edges if not (edge.src == op.src and edge.dst == op.dst)]
    return Manifest(
        version=manifest.version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=tuple(artifacts),
        claims=manifest.claims,
        citations=manifest.citations,
        edges=tuple(edges),
    )


def apply_ops(manifest: Manifest, ops: Iterable[Op]) -> Manifest:
    current = manifest
    for op in ops:
        current = apply_op(current, op)
    return current


def merge_production(manifest: Manifest, contribution: ProductionContribution) -> Manifest:
    retired = set(contribution.retire)
    artifact_map: dict[tuple[str, object], Artifact] = {}
    for artifact in manifest.artifacts:
        key = (artifact.unit_key, artifact.view)
        if key[0] in retired:
            artifact = Artifact(
                unit_key=artifact.unit_key,
                view=artifact.view,
                visibility=artifact.visibility,
                status=Lifecycle.RETIRED,
                content_hash=artifact.content_hash,
            )
        artifact_map[key] = artifact
    for incoming in contribution.artifacts:
        artifact_map[(incoming.unit_key, incoming.view)] = incoming
    claims = {claim.id: claim for claim in manifest.claims}
    for claim in contribution.claims:
        existing = claims.get(claim.id)
        if existing is None:
            claims[claim.id] = claim
        elif existing.state == ClaimState.ACTIVE and claim.state == ClaimState.ACTIVE:
            claims[claim.id] = claim

    citations = {citation.id: citation for citation in manifest.citations}
    for citation in contribution.citations:
        citations[citation.id] = citation
    dropped = {(src, dst) for src, dst in contribution.drop_edges}
    edges = (
        [edge for edge in manifest.edges if (edge.src, edge.dst) not in dropped]
        if dropped
        else list(manifest.edges)
    )
    existing_edges = {(edge.src, edge.rel, edge.dst) for edge in edges}
    for edge in contribution.edges:
        key = (edge.src, edge.rel, edge.dst)
        if key not in existing_edges:
            edges.append(edge)
            existing_edges.add(key)
    return Manifest(
        version=manifest.version,
        scope=manifest.scope,
        ceiling=manifest.ceiling,
        artifacts=tuple(artifact_map.values()),
        claims=tuple(claims.values()),
        citations=tuple(citations.values()),
        edges=tuple(edges),
    )


def canonical_manifest(manifest: Manifest) -> str:
    payload = {
        "version": manifest.version,
        "scope": manifest.scope,
        "ceiling": manifest.ceiling.value,
        "artifacts": [
            {
                "unit_key": artifact.unit_key,
                "view": artifact.view.value,
                "visibility": artifact.visibility.value,
                "status": artifact.status.value,
                "content_hash": artifact.content_hash,
            }
            for artifact in sorted(manifest.artifacts, key=lambda a: (a.unit_key, a.view.value))
        ],
        "claims": [
            {
                "id": claim.id,
                "state": claim.state.value,
                "evidence": list(claim.evidence),
                "unit_key": claim.unit_key,
            }
            for claim in sorted(manifest.claims, key=lambda c: c.id)
        ],
        "citations": [
            {
                "id": citation.id,
                "source_ref": citation.source_ref,
                "source_hash": citation.source_hash,
                "verified": citation.verified,
            }
            for citation in sorted(manifest.citations, key=lambda c: c.id)
        ],
        "edges": [
            {"src": edge.src, "rel": edge.rel, "dst": edge.dst}
            for edge in sorted(manifest.edges, key=lambda e: (e.src, e.rel, e.dst))
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def manifest_hash(manifest: Manifest) -> str:
    return text_hash(canonical_manifest(manifest))


def operation_payload_hash(payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text_hash(canonical)


def approval_effective(approval) -> bool:
    from .models import ApprovalState

    return (
        approval.state == ApprovalState.APPROVED
        and approval.approver is not None
        and approval.approver != approval.requester
    )


def approval_valid(
    approval: Optional[object],
    action,
    scope: str,
    target_hash: str,
) -> bool:
    if approval is None:
        return False
    return (
        approval_effective(approval)
        and approval.action == action
        and approval.scope == scope
        and approval.target_hash == target_hash
    )


def readable_artifact(
    envelope: Envelope,
    manifest: Manifest,
    artifact: Artifact,
    redacted_hashes: Iterable[str],
    policy_allows,
) -> bool:
    return (
        artifact.status == Lifecycle.ACTIVE
        and artifact.content_hash not in set(redacted_hashes)
        and authorized(envelope, manifest.scope, manifest.ceiling, artifact.visibility)
        and bool(policy_allows(envelope, artifact))
    )

def contribution_from_plan(plan, staged: dict[tuple[str, str], str]) -> ProductionContribution:
    artifacts: list[Artifact] = []
    claims: dict[str, Claim] = {}
    citations: dict[str, Citation] = {}
    for record in plan.records:
        for citation in record.citations:
            citations[citation.id] = citation
        for claim in record.claims:
            claims[claim.id] = claim if claim.unit_key else replace(claim, unit_key=record.unit_key)
        for draft in record.contents:
            content_hash_value = staged.get((record.unit_key, draft.view))
            if content_hash_value is None:
                continue
            artifacts.append(
                Artifact(
                    unit_key=record.unit_key,
                    view=draft.view,
                    visibility=record.visibility,
                    status=Lifecycle.ACTIVE,
                    content_hash=content_hash_value,
                )
            )
    return ProductionContribution(
        artifacts=tuple(artifacts),
        claims=tuple(claims.values()),
        citations=tuple(citations.values()),
        edges=tuple(plan.edges),
        retire=tuple(plan.retire),
        drop_edges=tuple(plan.drop_edges),
    )
