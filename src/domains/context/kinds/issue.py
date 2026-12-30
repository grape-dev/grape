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
    View,
    Visibility,
    contribution_from_plan,
)
from .issue_events import is_issue_event, issue_number_from_payload


class IssueKind:
    kind = "issue"

    def __init__(self) -> None:
        pass

    def unit_key(self, number: str) -> str:
        return f"issue:{number}"

    @property
    def unit_prefix(self) -> str:
        return "issue:"

    def owns(self, unit_key: str) -> bool:
        return str(unit_key or "").startswith(self.unit_prefix)

    def _claim_id(self, unit: str, raw) -> str:
        raw_id = str(raw or "").strip()
        if raw_id.startswith("claim:"):
            raw_id = raw_id[len("claim:"):]
        if not raw_id:
            raw_id = "1"
        return f"claim:{unit}:{raw_id}"

    def unit_keys_from_event(self, event_header: str, payload: dict) -> tuple[str, ...]:
        if not is_issue_event(event_header, payload):
            return ()
        number = issue_number_from_payload(payload)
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
        claims: list[dict] = []
        if extracted:
            summary_text = str(extracted.get("summary") or "").strip()
            overview_text = str(extracted.get("overview") or "").strip() or summary_text
            claims = [item for item in (extracted.get("claims") or ())
                      if isinstance(item, dict) and str(item.get("id") or "").strip()]
        citation_id = f"cite:{unit}:{snapshot_hash[:12]}"
        claim_entities: list[Claim] = []
        evidence_claims: list[dict] = []
        for claim in claims:
            raw_id = str(claim.get("id") or "").strip()
            if not raw_id:
                continue
            claim_id = self._claim_id(unit, raw_id)
            claim_entities.append(Claim(
                id=claim_id,
                state=ClaimState.ACTIVE,
                evidence=(citation_id,),
                unit_key=unit,
            ))
            statement = str(claim.get("statement") or "").strip()
            if statement:
                evidence_claims.append({"id": claim_id, "statement": statement})
        evidence_text = (
            json.dumps({"claims": evidence_claims}, ensure_ascii=False, indent=2)
            if evidence_claims else ""
        )
        contents = [
            ContentDraft(view=View.SOURCE, content=source_text),
            ContentDraft(view=View.SUMMARY, content=summary_text),
            ContentDraft(view=View.OVERVIEW, content=overview_text),
        ]
        if evidence_text:
            contents.append(ContentDraft(view=View.EVIDENCE, content=evidence_text))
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
            claims=tuple(claim_entities),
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