from __future__ import annotations

from typing import Any

from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import (
    AggregateRequest,
    AggregateView,
    ExtractRequest,
    Generated,
    Snapshot,
)
from src.domains.grape_context.kinds.issue import identity

_RESPONSE_SCHEMA = {
    "type": "object",
    "required": ["abstract", "overview", "topics", "images"],
    "properties": {
        "abstract": {"type": "string"},
        "overview": {"type": "string"},
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["heading", "line"],
                "properties": {"heading": {"type": "string"}, "line": {"type": "string"}},
            },
        },
        "images": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["url"],
                "properties": {
                    "url": {"type": "string"},
                    "description": {"type": "string"},
                    "error": {"type": "string"},
                },
            },
        },
    },
}


def build_extract_request(snapshot: Snapshot, aggregate_view: AggregateView) -> ExtractRequest:
    p = snapshot.payload
    headings = aggregate_view.headings()
    parts = [
        "You analyze one issue and produce a JSON object with abstract, overview, topics, and images.",
        "Follow the language of the issue. State only conclusions supported by the issue text.",
        "abstract: short guide (about 300 characters). overview: detailed guide (about 2000 characters).",
        "topics: list of {heading, line}. heading uses <module>的<feature>功能 for Chinese or natural equivalent; "
        "the module name must appear verbatim in the issue; reuse an existing heading when it fits; "
        "line is one concise sentence without the issue number.",
        "images: list of {url, description} for every image URL; if an image failed permanently use {url, error}.",
        f"Existing headings: {headings}",
        f"Issue: {p.get('title', '')}",
        f"State: {p.get('state', '')} Labels: {p.get('labels', [])} URL: {p.get('url', '')}",
        f"Body:\n{p.get('body', '')}",
    ]
    for idx, c in enumerate(p.get("comments") or [], start=1):
        parts.append(
            f"Comment {idx} ({c.get('author', '')}, {c.get('created_at', '')}"
            f"{', reply_to ' + str(c.get('reply_to')) if c.get('reply_to') else ''}):\n{c.get('body', '')}"
        )
    if p.get("linked_prs"):
        parts.append(f"Linked PRs: {p.get('linked_prs')}")
    if p.get("linked_commits"):
        parts.append(f"Linked commits: {p.get('linked_commits')}")
    if snapshot.assets:
        parts.append("Image URLs: " + ", ".join(a.url for a in snapshot.assets))
    return ExtractRequest(
        kind="issue",
        target_key=snapshot.source_ref.target_key,
        unit_key=identity.unit_key(snapshot.source_ref),
        source_ref=snapshot.source_ref,
        snapshot=snapshot,
        aggregate_view=aggregate_view,
        prompt="\n\n".join(parts),
        response_schema=_RESPONSE_SCHEMA,
        metadata={"image_urls": {a.canonical_key: a.url for a in snapshot.assets}},
    )


def validate_generated(raw: Generated | dict[str, Any],
                       request: ExtractRequest | None = None) -> Generated:
    payload = raw.payload if isinstance(raw, Generated) else raw
    if not isinstance(payload, dict):
        raise ValidationError("generated result must be an object")
    abstract = str(payload.get("abstract") or "").strip()
    overview = str(payload.get("overview") or "").strip()
    if not abstract or not overview:
        raise ValidationError("generated result requires abstract and overview")
    topics: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in payload.get("topics") or []:
        if not isinstance(item, dict):
            raise ValidationError("topic must be an object")
        heading = str(item.get("heading") or "").strip()
        line = str(item.get("line") or "").strip()
        if not heading or not line:
            raise ValidationError("topic requires heading and line")
        if heading in seen:
            continue
        seen.add(heading)
        topics.append({"heading": heading, "line": line})
    images: list[dict[str, str]] = []
    seen_images: set[str] = set()
    for item in payload.get("images") or []:
        if not isinstance(item, dict):
            raise ValidationError("image must be an object")
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        if url in seen_images:
            continue
        seen_images.add(url)
        entry = {"url": url}
        if item.get("description"):
            entry["description"] = str(item["description"]).strip()
        elif item.get("error"):
            entry["error"] = str(item["error"]).strip()
        else:
            entry["error"] = "description missing"
        images.append(entry)
    if request and request.asset_errors:
        by_key = {a.canonical_key: a.url for a in request.snapshot.assets}
        existing_urls = {i["url"] for i in images}
        for key, reason in request.asset_errors.items():
            url = by_key.get(key, key)
            if url in existing_urls:
                for img in images:
                    if img["url"] == url:
                        img.pop("description", None)
                        img["error"] = reason
            else:
                images.append({"url": url, "error": reason})
    return Generated(kind="issue", payload={
        "abstract": abstract,
        "overview": overview,
        "topics": topics,
        "images": images,
    })


def build_aggregate_request(target_key: str, units: list[dict[str, Any]],
                            aggregate_view: AggregateView) -> AggregateRequest:
    prompt = "\n\n".join([
        "You maintain the cross-issue similar grouping for issue context.",
        "Return JSON with groups: list of {heading, entries:[{unit_key, line}]}.",
        "Merge near-duplicate headings, normalize wording, remove empty groups, keep all member entries; "
        "headings use <module>的<feature>功能 for Chinese or natural equivalent. Return JSON only.",
        "Current groups:\n" + str(aggregate_view.groups),
        "Units:\n" + str(units),
    ])
    schema = {
        "type": "object",
        "required": ["groups"],
        "properties": {
            "groups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["heading", "entries"],
                    "properties": {
                        "heading": {"type": "string"},
                        "entries": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["unit_key", "line"],
                                "properties": {"unit_key": {"type": "string"},
                                               "line": {"type": "string"}},
                            },
                        },
                    },
                },
            },
        },
    }
    return AggregateRequest(
        kind="issue",
        target_key=target_key,
        aggregate_view=aggregate_view,
        units=units,
        prompt=prompt,
        response_schema=schema,
    )
