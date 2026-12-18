from __future__ import annotations

from typing import Any

from src.domains.grape_context.domain.models import (
    AggregateDelta,
    AggregateRequest,
    AggregateResult,
    AggregateView,
    ExtractRequest,
    FileSet,
    Generated,
    Snapshot,
    SourceBinding,
    SourceRef,
    UnitTrigger,
)
from src.domains.grape_context.kinds.issue import aggregate, extraction, identity, render, snapshot


class IssueKind:
    kind = "issue"
    namespace = "issue"
    kind_version = 1
    supports_aggregate = True

    def unit_key(self, ref: SourceRef) -> str:
        return identity.unit_key(ref)

    def validate_binding(self, binding: SourceBinding) -> None:
        identity.validate_binding(binding)

    def normalize_event(self, payload: dict[str, Any], target_key: str,
                        binding: SourceBinding) -> list[UnitTrigger]:
        return snapshot.normalize_event(payload, target_key, binding)

    def decode_snapshot(self, ref: SourceRef, raw: dict[str, Any]) -> Snapshot:
        return snapshot.decode_snapshot(ref, raw)

    def hash_snapshot(self, snap: Snapshot) -> str:
        return snapshot.hash_snapshot(snap)

    def build_extract_request(self, snap: Snapshot, aggregate_view: AggregateView) -> ExtractRequest:
        return extraction.build_extract_request(snap, aggregate_view)

    def validate_generated(self, raw: Generated | dict[str, Any],
                           request: ExtractRequest | None = None) -> Generated:
        return extraction.validate_generated(raw, request)

    def render(self, snap: Snapshot, generated: Generated) -> FileSet:
        return render.render_files(snap, generated)

    def render_issue_md(self, snap: Snapshot, generated: Generated | list[dict] | None = None) -> str:
        return render.render_issue_md(snap, generated)

    def render_guides(self, snap: Snapshot, generated: Generated) -> dict[str, str]:
        return render.render_guides(snap, generated)

    def render_index_md(self) -> str:
        return aggregate.render_index_md()

    def build_aggregate_delta(self, snap: Snapshot, generated: Generated,
                              aggregate_view: AggregateView) -> AggregateDelta | None:
        return aggregate.build_aggregate_delta(snap, generated, aggregate_view)

    def apply_aggregate_deltas(self, view: AggregateView,
                               deltas: list[AggregateDelta]) -> AggregateView:
        return aggregate.apply_aggregate_deltas(view, deltas)

    def build_aggregate_request(self, units: list[dict[str, Any]],
                                aggregate_view: AggregateView) -> AggregateRequest:
        target_key = str(units[0].get("target_key") or "") if units else ""
        return aggregate.build_aggregate_request(target_key, units, aggregate_view)

    def validate_aggregate(self, raw: AggregateResult | dict[str, Any]) -> AggregateResult:
        return aggregate.validate_aggregate(raw)

    def render_aggregate(self, view: AggregateView | AggregateResult) -> FileSet:
        return aggregate.render_aggregate(view)

    def aggregate_view_from_result(self, result: AggregateResult) -> AggregateView:
        return aggregate.aggregate_view_from_result(result)
