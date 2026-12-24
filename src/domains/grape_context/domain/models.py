from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class SourceBinding:
    short_name: str
    provider: str
    owner: str
    repo: str
    kind: str = "issue"

    def to_dict(self) -> dict[str, Any]:
        return {
            "short_name": self.short_name,
            "provider": self.provider,
            "owner": self.owner,
            "repo": self.repo,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceBinding":
        return cls(
            short_name=str(data.get("short_name") or ""),
            provider=str(data.get("provider") or ""),
            owner=str(data.get("owner") or ""),
            repo=str(data.get("repo") or ""),
            kind=str(data.get("kind") or "issue"),
        )


@dataclass(frozen=True)
class SourceRef:
    kind: str
    target_key: str
    short_name: str
    provider: str
    owner: str
    repo: str
    object_id: str

    @property
    def source_identity(self) -> str:
        return f"{self.short_name}:{self.owner}/{self.repo}#{self.object_id}"

    @property
    def repo_key(self) -> str:
        return f"{self.provider}:{self.owner}/{self.repo}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target_key": self.target_key,
            "short_name": self.short_name,
            "provider": self.provider,
            "owner": self.owner,
            "repo": self.repo,
            "object_id": self.object_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceRef":
        return cls(
            kind=str(data.get("kind") or ""),
            target_key=str(data.get("target_key") or ""),
            short_name=str(data.get("short_name") or ""),
            provider=str(data.get("provider") or ""),
            owner=str(data.get("owner") or ""),
            repo=str(data.get("repo") or ""),
            object_id=str(data.get("object_id") or ""),
        )


@dataclass(frozen=True)
class UnitTrigger:
    kind: str
    target_key: str
    source_ref: SourceRef
    origin: str
    force: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target_key": self.target_key,
            "source_ref": self.source_ref.to_dict(),
            "origin": self.origin,
            "force": bool(self.force),
        }


@dataclass(frozen=True)
class AssetRef:
    url: str
    canonical_key: str
    alt: str = ""
    source_ref: SourceRef | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "canonical_key": self.canonical_key,
            "alt": self.alt,
            "source_ref": self.source_ref.to_dict() if self.source_ref else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssetRef":
        ref = data.get("source_ref")
        return cls(
            url=str(data.get("url") or ""),
            canonical_key=str(data.get("canonical_key") or ""),
            alt=str(data.get("alt") or ""),
            source_ref=SourceRef.from_dict(ref) if isinstance(ref, dict) else None,
        )


@dataclass(frozen=True)
class Asset:
    data: bytes
    mime: str
    url: str = ""


@dataclass(frozen=True)
class Snapshot:
    kind: str
    source_ref: SourceRef
    payload: dict[str, Any]
    assets: list[AssetRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source_ref": self.source_ref.to_dict(),
            "payload": self.payload,
            "assets": [a.to_dict() for a in self.assets],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Snapshot":
        return cls(
            kind=str(data.get("kind") or ""),
            source_ref=SourceRef.from_dict(data.get("source_ref") or {}),
            payload=dict(data.get("payload") or {}),
            assets=[AssetRef.from_dict(a) for a in (data.get("assets") or [])],
        )


@dataclass
class Generated:
    kind: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "payload": self.payload}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Generated":
        return cls(kind=str(data.get("kind") or ""), payload=dict(data.get("payload") or {}))


@dataclass
class FileSet:
    files: dict[str, str] = field(default_factory=dict)

    def merge(self, other: "FileSet | dict[str, str]") -> None:
        items = other.files if isinstance(other, FileSet) else other
        for path, content in items.items():
            self.files[str(path)] = str(content)

    def hashes(self) -> dict[str, str]:
        from src.domains.grape_context.core.canonical import file_hash

        return {path: file_hash(content) for path, content in sorted(self.files.items())}

    def to_dict(self) -> dict[str, str]:
        return dict(self.files)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "FileSet":
        return cls({str(k): str(v) for k, v in (data or {}).items()})


@dataclass(frozen=True)
class ManifestEntry:
    kind: str
    source_ref: dict[str, Any]
    source_hash: str
    files: dict[str, str]
    kind_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source_ref": self.source_ref,
            "source_hash": self.source_hash,
            "files": dict(self.files),
            "kind_version": self.kind_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestEntry":
        return cls(
            kind=str(data.get("kind") or ""),
            source_ref=dict(data.get("source_ref") or {}),
            source_hash=str(data.get("source_hash") or ""),
            files={str(k): str(v) for k, v in (data.get("files") or {}).items()},
            kind_version=int(data.get("kind_version") or 1),
        )


@dataclass(frozen=True)
class AggregateEntry:
    kind: str
    groups: list[dict[str, Any]]
    input_hash: str
    files: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "groups": self.groups,
            "input_hash": self.input_hash,
            "files": dict(self.files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AggregateEntry":
        return cls(
            kind=str(data.get("kind") or ""),
            groups=list(data.get("groups") or []),
            input_hash=str(data.get("input_hash") or ""),
            files={str(k): str(v) for k, v in (data.get("files") or {}).items()},
        )


@dataclass
class Manifest:
    schema_version: int = SCHEMA_VERSION
    kind_versions: dict[str, int] = field(default_factory=dict)
    sources_fingerprint: str = ""
    entries: dict[str, ManifestEntry] = field(default_factory=dict)
    aggregates: dict[str, AggregateEntry] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind_versions": dict(self.kind_versions),
            "sources_fingerprint": self.sources_fingerprint,
            "entries": {k: v.to_dict() for k, v in self.entries.items()},
            "aggregates": {k: v.to_dict() for k, v in self.aggregates.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Manifest":
        return cls(
            schema_version=int(data.get("schema_version") or 0),
            kind_versions={str(k): int(v) for k, v in (data.get("kind_versions") or {}).items()},
            sources_fingerprint=str(data.get("sources_fingerprint") or ""),
            entries={str(k): ManifestEntry.from_dict(v) for k, v in (data.get("entries") or {}).items()},
            aggregates={str(k): AggregateEntry.from_dict(v) for k, v in (data.get("aggregates") or {}).items()},
        )


@dataclass
class PublishedState:
    manifest: Manifest
    files: FileSet


@dataclass
class AggregateView:
    kind: str
    groups: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_manifest(cls, manifest: Manifest | None, kind: str) -> "AggregateView":
        if manifest is None:
            return cls(kind=kind)
        entry = manifest.aggregates.get(kind)
        if entry is None:
            return cls(kind=kind)
        return cls(kind=kind, groups=[dict(g) for g in entry.groups])

    def headings(self) -> list[str]:
        return [str(g.get("heading") or "") for g in self.groups if str(g.get("heading") or "")]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "groups": self.groups}

    def copy(self) -> "AggregateView":
        return AggregateView(self.kind, [dict(g) for g in self.groups])


@dataclass(frozen=True)
class AggregateDelta:
    kind: str
    unit_key: str
    entries: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "unit_key": self.unit_key, "entries": self.entries}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AggregateDelta":
        return cls(
            kind=str(data.get("kind") or ""),
            unit_key=str(data.get("unit_key") or ""),
            entries=list(data.get("entries") or []),
        )


@dataclass
class ExtractRequest:
    kind: str
    target_key: str
    unit_key: str
    source_ref: SourceRef
    snapshot: Snapshot
    aggregate_view: AggregateView
    assets: list[Asset] = field(default_factory=list)
    asset_errors: dict[str, str] = field(default_factory=dict)
    prompt: str = ""
    response_schema: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AggregateRequest:
    kind: str
    target_key: str
    aggregate_view: AggregateView
    units: list[dict[str, Any]] = field(default_factory=list)
    prompt: str = ""
    response_schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class AggregateResult:
    kind: str
    payload: dict[str, Any]

    def groups(self) -> list[dict[str, Any]]:
        return list(self.payload.get("groups") or [])

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "payload": self.payload}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AggregateResult":
        return cls(kind=str(data.get("kind") or ""), payload=dict(data.get("payload") or {}))


@dataclass
class WorkItem:
    id: str
    target_key: str
    kind: str
    unit_key: str
    source_ref: SourceRef
    state: str = "pending"
    force: bool = False
    source_hash: str = ""
    attempts: int = 0
    next_retry_at: float = 0.0
    generated: Generated | None = None
    files: FileSet | None = None
    aggregate_delta: AggregateDelta | None = None
    last_error: str = ""


@dataclass
class PublishBatch:
    items: list[WorkItem] = field(default_factory=list)

    def files(self) -> FileSet:
        out = FileSet()
        for item in self.items:
            if item.files:
                out.merge(item.files)
        return out

    def deltas(self) -> dict[str, list[AggregateDelta]]:
        result: dict[str, list[AggregateDelta]] = {}
        for item in self.items:
            if item.aggregate_delta:
                result.setdefault(item.kind, []).append(item.aggregate_delta)
        return result


@dataclass
class PublishChange:
    base_manifest_hash: str
    files: FileSet
    manifest: Manifest
    base_aggregate_input_hash: str = ""
    aggregate_kind: str = ""


@dataclass
class AggregateSchedule:
    target_key: str
    kind: str
    last_run_at: float = 0.0
    next_due_at: float = 0.0


@dataclass
class TargetConfig:
    target_key: str
    enabled: bool = False
    sources: list[SourceBinding] = field(default_factory=list)
    base_branch: str = ""
    publish_state: str = ""
    publish_attempts: int = 0
    publish_next_retry_at: float = 0.0
    last_error: str = ""

    def binding_for(self, short_name: str, kind: str | None = None) -> SourceBinding | None:
        for binding in self.sources:
            if binding.short_name != short_name:
                continue
            if kind is not None and binding.kind != kind:
                continue
            return binding
        return None
