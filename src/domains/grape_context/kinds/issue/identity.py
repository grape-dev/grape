from __future__ import annotations

import re

from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import SourceBinding, SourceRef

SHORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def validate_binding(binding: SourceBinding) -> None:
    if binding.kind != "issue":
        raise ValidationError(f"issue binding has invalid kind: {binding.kind!r}")
    if not SHORT_NAME_RE.match(binding.short_name or ""):
        raise ValidationError(f"invalid source short_name: {binding.short_name!r}")
    if not (binding.provider or "").strip():
        raise ValidationError("source provider is required")
    if not binding.owner or not binding.repo or ".." in binding.owner or ".." in binding.repo:
        raise ValidationError("invalid source owner/repo")
    if "/" in binding.repo or "\\" in binding.owner or "\\" in binding.repo:
        raise ValidationError("invalid source owner/repo")
    if not (_OWNER_RE.match(binding.owner) and _OWNER_RE.match(binding.repo)):
        raise ValidationError("invalid source owner/repo characters")


def unit_key(ref: SourceRef) -> str:
    number = str(ref.object_id or "").strip()
    if not number or "/" in number or "\\" in number or ".." in number:
        raise ValidationError(f"invalid issue number: {ref.object_id!r}")
    return f"{ref.short_name}-issue-{number}"


def source_identity(ref: SourceRef) -> str:
    return f"{ref.short_name}:{ref.owner}/{ref.repo}#{ref.object_id}"
