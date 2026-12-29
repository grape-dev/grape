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


def _clean_value(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return text if text and text.lower() != "none" else ""


def _noteable_type(payload: dict) -> str:
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        value = _clean_value(attrs.get("noteable_type"))
        if value:
            return value.lower()
    return _clean_value(payload.get("noteable_type")).lower()


def _is_note_payload(payload: dict, event_header: str = "") -> bool:
    kind = _clean_value(payload.get("object_kind")).lower()
    if kind == "note":
        return True
    if _noteable_type(payload):
        return True
    return "note" in str(event_header or "").lower()


def _is_pr_payload(payload: dict, action: str, event_header: str) -> bool:
    for key in ("pull_request", "merge_request"):
        if isinstance(payload.get(key), dict):
            return True
    issue = payload.get("issue")
    if isinstance(issue, dict) and issue.get("pull_request"):
        return True
    if _noteable_type(payload) in ("mergerequest", "merge_request", "pullrequest", "pull_request"):
        return True
    haystack = f"{action} {event_header}".lower()
    return "merge_request" in haystack or "pull_request" in haystack


def _issue_number_from_payload(payload: dict) -> str:
    issue = payload.get("issue")
    if isinstance(issue, dict):
        for key in ("number", "iid", "id"):
            value = _clean_value(issue.get(key))
            if value:
                return value
    attrs = payload.get("object_attributes")
    if isinstance(attrs, dict):
        for key in ("noteable_iid", "noteable_id"):
            value = _clean_value(attrs.get(key))
            if value:
                return value
        if not _is_note_payload(payload):
            for key in ("iid", "number", "id"):
                value = _clean_value(attrs.get(key))
                if value:
                    return value
    for key in ("noteable_iid", "number", "issue_number"):
        value = _clean_value(payload.get(key))
        if value:
            return value
    return ""


def _is_issue_event(event_header: str, payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    action = str(payload.get("action") or payload.get("object_kind") or "").lower()
    header = str(event_header or "").lower()
    if _is_pr_payload(payload, action, header):
        return False
    if _is_note_payload(payload, header):
        noteable = _noteable_type(payload)
        if noteable and noteable != "issue":
            return False
        if noteable == "issue" or isinstance(payload.get("issue"), dict) or "issue" in header:
            return bool(_issue_number_from_payload(payload))
        return False
    if isinstance(payload.get("issue"), dict) or "issue" in header or "issue" in action or payload.get("issue_number"):
        return bool(_issue_number_from_payload(payload))
    return False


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