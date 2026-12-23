from __future__ import annotations

from typing import Any

from src.domains.grape_context.core.canonical import content_hash, file_hash
from src.domains.grape_context.core.paths import safe_path
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import (
    SCHEMA_VERSION,
    FileSet,
    Manifest,
    ManifestEntry,
    PublishedState,
    SourceBinding,
)


def empty_manifest(kind_versions: dict[str, int] | None = None,
                   sources_fingerprint: str = "") -> Manifest:
    return Manifest(
        schema_version=SCHEMA_VERSION,
        kind_versions=dict(kind_versions or {}),
        sources_fingerprint=sources_fingerprint,
    )


def manifest_hash(manifest: Manifest | None) -> str:
    if manifest is None:
        return ""
    return content_hash(manifest.to_dict())


def validate_manifest(raw: Any, supported_schema: int = SCHEMA_VERSION,
                      kind_versions: dict[str, int] | None = None) -> Manifest | None:
    if raw is None:
        return None
    if isinstance(raw, Manifest):
        manifest = raw
    elif isinstance(raw, dict):
        try:
            manifest = Manifest.from_dict(raw)
        except Exception as exc:
            raise ValidationError(f"manifest is invalid: {exc}") from exc
    else:
        raise ValidationError("manifest must be an object")
    if manifest.schema_version <= 0 or manifest.schema_version > supported_schema:
        raise ValidationError(
            f"manifest schema_version {manifest.schema_version} unsupported (max {supported_schema})")
    for kind, version in manifest.kind_versions.items():
        max_version = (kind_versions or {}).get(kind)
        if max_version is not None and version > max_version:
            raise ValidationError(
                f"manifest kind {kind} version {version} unsupported (max {max_version})")
    for unit_key, entry in manifest.entries.items():
        if (not unit_key or "/" in unit_key or "\\" in unit_key or ".." in unit_key):
            raise ValidationError(f"manifest has invalid unit key: {unit_key!r}")
        for path in entry.files:
            safe_path(path)
    for kind, agg in manifest.aggregates.items():
        if not kind or "/" in kind or "\\" in kind or ".." in kind:
            raise ValidationError(f"manifest has invalid aggregate kind: {kind!r}")
        for path in agg.files:
            safe_path(path)
    return manifest


def compute_sources_fingerprint(sources: list[SourceBinding]) -> str:
    rows = [
        {"short_name": s.short_name, "provider": s.provider,
         "owner": s.owner, "repo": s.repo, "kind": s.kind}
        for s in sources
    ]
    rows.sort(key=lambda r: (r["short_name"], r["kind"], r["provider"], r["owner"], r["repo"]))
    return content_hash(rows)


def verify_file_hashes(manifest: Manifest, files: FileSet | dict[str, str]) -> list[dict[str, Any]]:
    contents = files.files if isinstance(files, FileSet) else dict(files or {})
    mismatches: list[dict[str, Any]] = []
    for unit_key, entry in manifest.entries.items():
        for path, digest in entry.files.items():
            content = contents.get(path)
            if content is None or file_hash(content) != digest:
                mismatches.append({"kind": entry.kind, "unit_key": unit_key, "path": path,
                                   "reason": "missing" if content is None else "hash_mismatch"})
    for kind, agg in manifest.aggregates.items():
        for path, digest in agg.files.items():
            content = contents.get(path)
            if content is None or file_hash(content) != digest:
                mismatches.append({"kind": kind, "unit_key": "", "aggregate": True,
                                   "path": path,
                                   "reason": "missing" if content is None else "hash_mismatch"})
    return mismatches


def verify_published(published: PublishedState) -> bool:
    mismatches = verify_file_hashes(published.manifest, published.files)
    if mismatches:
        raise ValidationError(f"published state verification failed: {mismatches[:3]}")
    return True


def apply_batch(manifest: Manifest, entries: dict[str, "ManifestEntry"]) -> Manifest:
    from src.domains.grape_context.domain.models import Manifest as _Manifest, ManifestEntry

    result = _Manifest.from_dict(manifest.to_dict())
    for unit_key, entry in (entries or {}).items():
        if isinstance(entry, dict):
            entry = ManifestEntry.from_dict(entry)
        result.entries[str(unit_key)] = entry
    return result
