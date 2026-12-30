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
from ..core.engine import Invalid


class KnowledgeKind:
    kind = "knowledge"

    def __init__(self, triggers=()) -> None:
        self.triggers = tuple(triggers)

    def unit_key(self, source_key: str) -> str:
        source = str(source_key or "").strip()
        return f"knowledge:{source}" if source else ""

    @property
    def unit_prefix(self) -> str:
        return "knowledge:"

    def owns(self, unit_key: str) -> bool:
        value = str(unit_key or "")
        return value.startswith(self.unit_prefix) and bool(value[len(self.unit_prefix):].strip())

    def _claim_id(self, unit: str, raw) -> str:
        raw_id = str(raw or "").strip()
        if raw_id.startswith("claim:"):
            raw_id = raw_id[len("claim:"):]
        if not raw_id:
            raw_id = "1"
        return f"claim:{unit}:{raw_id}"

    def _source_key(self, snapshot: dict) -> str:
        value = snapshot.get("source_key")
        return value.strip() if isinstance(value, str) else ""

    def unit_keys_from_event(self, event_header: str, payload: dict) -> tuple[str, ...]:
        matched: list[str] = []
        for trigger in self.triggers:
            resolve = getattr(trigger, "resolve", None)
            if not callable(resolve):
                continue
            for source_key in resolve(event_header, payload) or ():
                unit = self.unit_key(str(source_key or ""))
                if unit and unit not in matched:
                    matched.append(unit)
        return tuple(matched)

    @staticmethod
    def snapshot_hash(snapshot: dict) -> str:
        return hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _knowledge_items(self, extracted: Optional[dict]) -> list[dict]:
        if not extracted:
            return []
        items = []
        for item in extracted.get("knowledge") or ():
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "").strip()
            statement = str(item.get("statement") or "").strip()
            if raw_id and statement:
                entry = {"id": raw_id, "statement": statement}
                section = str(item.get("section") or "").strip()
                if section:
                    entry["section"] = section
                items.append(entry)
        return items

    def _record(
        self, snapshot: dict, extracted: Optional[dict], snapshot_hash: str,
        unit: str, source_key: str,
    ) -> ArtifactRecord:
        summary_text = str((extracted or {}).get("summary") or "").strip()
        overview_text = str((extracted or {}).get("overview") or "").strip()
        items = self._knowledge_items(extracted)
        citation_id = f"cite:{unit}:{snapshot_hash[:12]}"
        claim_entities: list[Claim] = []
        evidence_items: list[dict] = []
        statements: list[str] = []
        for item in items:
            claim_id = self._claim_id(unit, item["id"])
            claim_entities.append(Claim(
                id=claim_id,
                state=ClaimState.ACTIVE,
                evidence=(citation_id,),
                unit_key=unit,
            ))
            evidence_entry = {"id": claim_id, "statement": item["statement"]}
            if item.get("section"):
                evidence_entry["section"] = item["section"]
            evidence_items.append(evidence_entry)
            statements.append(item["statement"])
        if not summary_text and statements:
            summary_text = statements[0]
        if not overview_text and statements:
            overview_text = "\n".join(f"- {statement}" for statement in statements)
        evidence_text = json.dumps(
            {"knowledge": evidence_items}, ensure_ascii=False, indent=2) if evidence_items else ""
        contents = [
            ContentDraft(view=View.SUMMARY, content=summary_text),
            ContentDraft(view=View.OVERVIEW, content=overview_text),
        ]
        if evidence_text:
            contents.append(ContentDraft(view=View.EVIDENCE, content=evidence_text))
        source_ref = str(snapshot.get("url") or f"{snapshot.get('repo_key') or ''}#{source_key}")
        return ArtifactRecord(
            unit_key=unit,
            visibility=Visibility.TEAM,
            citations=(
                Citation(
                    id=citation_id,
                    source_ref=source_ref,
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
        source_key = self._source_key(snapshot)
        unit = self.unit_key(source_key)
        if not unit:
            raise Invalid("knowledge snapshot is missing source_key")
        if not self._knowledge_items(extracted):
            retire = (unit,) if unit in existing_units else ()
            return ProductionPlan(records=(), retire=retire)
        return ProductionPlan(records=(
            self._record(snapshot, extracted, snapshot_hash, unit, source_key),
        ))

    def resolve_plan(self, staged: dict, plan: ProductionPlan) -> ProductionContribution:
        return contribution_from_plan(plan, staged)