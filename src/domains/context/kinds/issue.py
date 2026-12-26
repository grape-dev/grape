from __future__ import annotations

import hashlib
import json
from typing import Optional

from src.domains.context.aci import (
    ArtifactRecord,
    Citation,
    Claim,
    ClaimState,
    ContentDraft,
    ProductionPlan,
    ProductionContribution,
    ViewRole,
    Visibility,
    contribution_from_plan,
)


def _issue_number_from_payload(payload: dict) -> str:
    issue = payload.get("issue")
    if isinstance(issue, dict):
        number = issue.get("number") or issue.get("iid") or issue.get("id")
        if number:
            return str(number)
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        number = attrs.get("iid") or attrs.get("number") or attrs.get("id")
        if number:
            return str(number)
    number = payload.get("number") or payload.get("issue_number")
    return str(number) if number else ""


def _is_issue_event(event_header: str, payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    action = str(payload.get("action") or payload.get("object_kind") or "").lower()
    header = str(event_header or "").lower()
    if isinstance(payload.get("pull_request"), dict) or "merge_request" in action or "pull_request" in action:
        return False
    if isinstance(payload.get("issue"), dict):
        return bool(_issue_number_from_payload(payload))
    if "issue" in header or "issue" in action or payload.get("issue_number"):
        return bool(_issue_number_from_payload(payload))
    return False


class IssueKind:
    kind = "issue"

    def __init__(self) -> None:
        pass

    def unit_key(self, number: str) -> str:
        return f"issue:{number}"

    def owns(self, unit_key: str) -> bool:
        return str(unit_key or "").startswith("issue:")

    def _claim_id(self, unit: str, raw) -> str:
        raw_id = str(raw or "").strip()
        if raw_id.startswith("claim:"):
            raw_id = raw_id[len("claim:"):]
        if not raw_id:
            raw_id = "1"
        return f"claim:{unit}:{raw_id}"

    def unit_keys_from_event(self, event_header: str, payload: dict) -> tuple[str, ...]:
        if not _is_issue_event(event_header, payload):
            return ()
        number = _issue_number_from_payload(payload)
        return (self.unit_key(number),) if number else ()

    @staticmethod
    def snapshot_hash(snapshot: dict) -> str:
        payload = {k: v for k, v in snapshot.items() if k != "markdown"}
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _record(self, snapshot: dict, extracted: Optional[dict], snapshot_hash: str) -> ArtifactRecord:
        number = str(snapshot.get("number") or "")
        unit = self.unit_key(number)
        source_text = snapshot.get("markdown") or ""
        summary_text = ""
        overview_text = ""
        claims = [{"id": "claim:1"}]
        if extracted:
            summary_text = str(extracted.get("summary") or "").strip()
            overview_text = str(extracted.get("overview") or "").strip() or summary_text
            claims = list(extracted.get("claims") or claims)
        contents = (
            ContentDraft(role=ViewRole.SOURCE, content=source_text),
            ContentDraft(role=ViewRole.SUMMARY, content=summary_text),
            ContentDraft(role=ViewRole.OVERVIEW, content=overview_text),
        )
        citation_id = f"cite:{unit}:{snapshot_hash[:12]}"
        return ArtifactRecord(
            unit_key=unit,
            visibility=Visibility.TEAM,
            citations=(
                Citation(
                    id=citation_id,
                    source_ref=str(snapshot.get("url") or f"{snapshot.get('repo_key')}#{number}"),
                    source_hash=snapshot_hash,
                    verified=True,
                ),
            ),
            claims=tuple(
                Claim(
                    id=self._claim_id(unit, claim.get("id")),
                    state=ClaimState.ACTIVE,
                    evidence=(citation_id,),
                    unit_key=unit,
                )
                for claim in claims
            ),
            contents=contents,
        )

    def plan(
        self,
        snapshot: dict,
        extracted: Optional[dict],
        snapshot_hash: Optional[str] = None,
        existing_units: tuple[str, ...] = (),
    ) -> ProductionPlan:
        if snapshot_hash is None:
            snapshot_hash = self.snapshot_hash(snapshot)
        return ProductionPlan(records=(self._record(snapshot, extracted, snapshot_hash),))

    def resolve_plan(self, staged: dict, plan: ProductionPlan) -> ProductionContribution:
        return contribution_from_plan(plan, staged)