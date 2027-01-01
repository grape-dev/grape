from __future__ import annotations

from typing import Optional, Protocol

from .models import (
    AccessEvent,
    Approval,
    Artifact,
    AuditEvent,
    Capabilities,
    VersionChanges,
    CitedClaim,
    ClaimState,
    Envelope,
    Manifest,
    NavigatedUnit,
    ProductionPlan,
    ProductionContribution,
    SearchFilter,
    WriteResult,
    ScopeInfo,
    StagedContent,
    VerifyReport,
    View,
    Visibility,
    WriteOp,
)


class ContextConsumer(Protocol):
    def capabilities(self) -> Capabilities: ...

    def resolve(self, envelope: Envelope) -> ScopeInfo | None: ...

    def read(self, envelope: Envelope, version: int, unit_key: str, view: str) -> Artifact | None: ...

    def search(
        self,
        envelope: Envelope,
        version: int,
        query: str,
        limit: int = 32,
        filter: Optional[SearchFilter] = None,
    ) -> list[Artifact]: ...

    def assemble(self, envelope: Envelope, version: int, budget: int) -> list[Artifact]: ...

    def navigate(
        self,
        envelope: Envelope,
        version: int,
        start: str,
        max_hops: int,
    ) -> list[NavigatedUnit]: ...

    def cite(self, envelope: Envelope, version: int, unit_key: str, view: str) -> list[CitedClaim] | None: ...

    def materialize(
        self,
        envelope: Envelope,
        version: int,
        unit_key: str,
        view: str,
        content_hash: str,
    ) -> bytes | None: ...

    def changes(self, envelope: Envelope, since_version: int) -> VersionChanges: ...


class ContextProducer(Protocol):
    def stage_content(self, envelope: Envelope, data: bytes) -> StagedContent: ...

    def publish(
        self,
        envelope: Envelope,
        base: int | None,
        idem_key: str,
        content_hash: str,
        manifest: Manifest,
    ) -> WriteResult: ...

    def produce(
        self,
        envelope: Envelope,
        contribution: ProductionContribution,
        *,
        idem_key: str,
        base_manifest: Manifest | None = None,
    ) -> WriteResult: ...

    def upload(
        self,
        envelope: Envelope,
        data: bytes,
        unit_key: str,
        title: str,
        visibility: Visibility,
        *,
        idem_key: str | None = None,
    ) -> WriteResult: ...

    def retire(
        self,
        envelope: Envelope,
        base: int | None,
        idem_key: str,
        unit_key: str,
    ) -> WriteResult: ...


class ContextGovernance(Protocol):
    def set_ceiling(self, envelope: Envelope, ceiling: Visibility) -> bool: ...

    def request_approval(
        self,
        envelope: Envelope,
        approval_id: str,
        action: WriteOp,
        target_hash: str,
    ) -> Approval: ...

    def approve_approval(self, envelope: Envelope, approval_id: str) -> Approval | None: ...

    def reject_approval(self, envelope: Envelope, approval_id: str) -> Approval | None: ...

    def expire_approval(self, envelope: Envelope, approval_id: str) -> Approval | None: ...

    def publish_claim_state(
        self,
        envelope: Envelope,
        base: int | None,
        idem_key: str,
        target_hash: str,
        claim_id: str,
        state: ClaimState,
        approval_id: str,
        reason: str,
    ) -> WriteResult: ...

    def restore_redaction(
        self,
        envelope: Envelope,
        base: int | None,
        idem_key: str,
        content_hash: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult: ...

    def redact(
        self,
        envelope: Envelope,
        base: int | None,
        idem_key: str,
        content_hash: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult: ...

    def audit_list(self, envelope: Envelope, limit: int = 100) -> list[AuditEvent]: ...

    def access_list(self, envelope: Envelope, limit: int = 100) -> list[AccessEvent]: ...

    def verify(self, envelope: Envelope, version: int) -> VerifyReport: ...


class ContextKind(Protocol):
    kind: str

    def owns(self, unit_key: str) -> bool: ...

    @property
    def unit_prefix(self) -> str: ...

    def unit_keys_from_event(self, event_header: str, payload: dict) -> tuple[str, ...]: ...

    def snapshot_hash(self, snapshot: dict) -> str: ...

    def plan(
        self,
        snapshot: dict,
        extracted: Optional[dict],
        snapshot_hash: Optional[str] = None,
        existing_units: tuple[str, ...] = (),
    ) -> ProductionPlan: ...

    def resolve_plan(
        self,
        staged: dict[tuple[str, View], str],
        plan: ProductionPlan,
    ) -> ProductionContribution: ...


class AgentContextInterface(ContextConsumer, ContextProducer, ContextGovernance, Protocol):
    pass
