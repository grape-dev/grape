from __future__ import annotations

from typing import Any

from src.domains.grape_context.core.canonical import content_hash
from src.domains.grape_context.core.paths import namespace_path
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import (
    AggregateDelta,
    AggregateRequest,
    AggregateResult,
    AggregateView,
    FileSet,
    Generated,
    Snapshot,
)
from src.domains.grape_context.kinds.issue import extraction, identity

INDEX_MD = """# Issue Context Index

Each issue directory is `issue/<source>-issue-<number>/` and contains `issue.md`,
`abstract.md`, and `overview.md` in increasing depth.

Open a known issue directly, for example `issue/github-issue-123/abstract.md`.
Search guides with `rg "<keyword>" issue/*/abstract.md` and widen to `issue/*/issue.md`
for source text. For related history, look up the issue in `issue/similar.md`.
"""


def build_aggregate_delta(snapshot: Snapshot, generated: Generated,
                          aggregate_view: AggregateView) -> AggregateDelta | None:
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in generated.payload.get("topics") or []:
        heading = str(item.get("heading") or "").strip()
        line = str(item.get("line") or "").strip()
        if not heading or not line or heading in seen:
            continue
        seen.add(heading)
        entries.append({"heading": heading, "line": line})
    return AggregateDelta(kind="issue", unit_key=identity.unit_key(snapshot.source_ref),
                          entries=entries)


def _copy_groups(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for group in groups or []:
        entries = []
        for entry in group.get("entries") or []:
            if isinstance(entry, dict):
                entries.append({"unit_key": str(entry.get("unit_key") or ""),
                                "line": str(entry.get("line") or "")})
        out.append({"heading": str(group.get("heading") or ""), "entries": entries})
    return out


def apply_aggregate_deltas(view: AggregateView, deltas: list[AggregateDelta]) -> AggregateView:
    groups = _copy_groups(view.groups)
    for delta in deltas:
        for group in groups:
            group["entries"] = [e for e in group["entries"] if e.get("unit_key") != delta.unit_key]
        for item in delta.entries:
            heading = str(item.get("heading") or "").strip()
            line = str(item.get("line") or "").strip()
            if not heading or not line:
                continue
            target = next((g for g in groups if g["heading"] == heading), None)
            if target is None:
                target = {"heading": heading, "entries": []}
                groups.append(target)
            target["entries"] = [e for e in target["entries"] if e.get("unit_key") != delta.unit_key]
            target["entries"].append({"unit_key": delta.unit_key, "line": line})
    groups = [g for g in groups if g["entries"]]
    return AggregateView(kind=view.kind, groups=groups)


def build_aggregate_request(target_key: str, units: list[dict[str, Any]],
                            aggregate_view: AggregateView) -> AggregateRequest:
    return extraction.build_aggregate_request(target_key, units, aggregate_view)


def validate_aggregate(raw: AggregateResult | dict[str, Any]) -> AggregateResult:
    payload = raw.payload if isinstance(raw, AggregateResult) else raw
    if not isinstance(payload, dict):
        raise ValidationError("aggregate result must be an object")
    groups: list[dict[str, Any]] = []
    seen_headings: set[str] = set()
    for group in payload.get("groups") or []:
        if not isinstance(group, dict):
            raise ValidationError("aggregate group must be an object")
        heading = str(group.get("heading") or "").strip()
        if not heading:
            continue
        if heading in seen_headings:
            raise ValidationError(f"duplicate aggregate heading: {heading}")
        seen_headings.add(heading)
        entries: list[dict[str, str]] = []
        seen_units: set[str] = set()
        for entry in group.get("entries") or []:
            if not isinstance(entry, dict):
                raise ValidationError("aggregate entry must be an object")
            unit_key = str(entry.get("unit_key") or "").strip()
            line = str(entry.get("line") or "").strip()
            if not unit_key or not line:
                raise ValidationError("aggregate entry requires unit_key and line")
            if unit_key in seen_units:
                continue
            seen_units.add(unit_key)
            entries.append({"unit_key": unit_key, "line": line})
        if entries:
            groups.append({"heading": heading, "entries": entries})
    return AggregateResult(kind="issue", payload={"groups": groups})


def aggregate_view_from_result(result: AggregateResult) -> AggregateView:
    return AggregateView(kind="issue", groups=_copy_groups(result.groups()))


def render_aggregate(view: AggregateView | AggregateResult) -> FileSet:
    groups = result_groups(view)
    lines: list[str] = []
    for group in groups:
        heading = str(group.get("heading") or "").strip()
        if not heading:
            continue
        entries = group.get("entries") or []
        if not entries:
            continue
        lines.append(f"## {heading}")
        for entry in entries:
            unit_key = str(entry.get("unit_key") or "")
            line = str(entry.get("line") or "")
            if unit_key and line:
                lines.append(f"- {unit_key} — {line}")
        lines.append("")
    similar_md = "\n".join(lines).rstrip() + "\n" if lines else ""
    return FileSet({
        namespace_path("issue", "similar.md"): similar_md,
        namespace_path("issue", "index.md"): INDEX_MD,
    })


def result_groups(view: AggregateView | AggregateResult) -> list[dict[str, Any]]:
    if isinstance(view, AggregateResult):
        return _copy_groups(view.groups())
    if isinstance(view, AggregateView):
        return _copy_groups(view.groups)
    raise ValidationError("render_aggregate expects AggregateView or AggregateResult")


def aggregate_input_hash(view: AggregateView | AggregateResult) -> str:
    return content_hash(result_groups(view))


def render_index_md() -> str:
    return INDEX_MD
