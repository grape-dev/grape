from __future__ import annotations

from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.kinds.base import ContextKind
from src.domains.grape_context.kinds.issue import IssueKind


class KindRegistry:
    def __init__(self) -> None:
        self._kinds: dict[str, ContextKind] = {}

    def register(self, kind: ContextKind) -> None:
        if not kind.kind or not kind.namespace:
            raise ValidationError("kind and namespace are required")
        if kind.kind in self._kinds:
            raise ValidationError(f"duplicate context kind: {kind.kind}")
        self._kinds[kind.kind] = kind

    def resolve(self, kind: str) -> ContextKind:
        impl = self._kinds.get(str(kind or ""))
        if impl is None:
            raise ValidationError(f"unknown context kind: {kind!r}")
        return impl

    def all(self) -> list[ContextKind]:
        return list(self._kinds.values())

    def kind_versions(self) -> dict[str, int]:
        return {k.kind: int(k.kind_version) for k in self._kinds.values()}


def build_default_registry() -> KindRegistry:
    registry = KindRegistry()
    registry.register(IssueKind())
    return registry
