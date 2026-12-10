from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "CardOverrides",
    "CardOverridesError",
    "META_KEY",
    "diff_card_fields",
]

META_KEY = "vcs_platform_overrides"

_FIELD_ALIAS = {"event_map": "event_map_overrides", "fields": "fields_overrides"}

#: 非「定义字段」：代码派生或凭据域所有，不参与覆盖比较
_SKIP_FIELDS = {"provider", "resources", "capabilities", "token_env"}


class CardOverridesError(ValueError):
    pass


def _json_norm(value: Any) -> str:
    if value is None or value == "":
        return '""'
    if isinstance(value, (tuple, list)):
        return json.dumps(list(value), sort_keys=True, ensure_ascii=False, default=str)
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


@dataclass
class CardOverrides:

    by_provider: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> "CardOverrides":
        return cls({})

    @classmethod
    def from_mapping(cls, raw: Mapping | None) -> "CardOverrides":
        if not raw:
            return cls({})
        if not isinstance(raw, Mapping):
            raise CardOverridesError(f"覆盖层必须是对象，收到 {type(raw).__name__}")
        clean: dict[str, dict] = {}
        for provider, fields in raw.items():
            if not isinstance(provider, str) or not provider:
                continue
            if not isinstance(fields, Mapping) or not fields:
                continue
            clean[provider] = {str(k): v for k, v in fields.items() if isinstance(k, str)}
        return cls(clean)

    @classmethod
    def from_json(cls, text: str | None) -> "CardOverrides":
        if not text:
            return cls({})
        try:
            return cls.from_mapping(json.loads(text))
        except (ValueError, CardOverridesError):
            return cls({})

    def to_json(self) -> str:
        return json.dumps(self.by_provider, ensure_ascii=False, sort_keys=True)

    def for_provider(self, provider: str) -> dict:
        return dict(self.by_provider.get(provider) or {})

    def providers(self) -> list[str]:
        return sorted(self.by_provider)

    def with_provider(self, provider: str, fields: Mapping | None) -> "CardOverrides":
        next_map = {p: dict(f) for p, f in self.by_provider.items()}
        if fields:
            next_map[provider] = {str(k): v for k, v in fields.items()}
        else:
            next_map.pop(provider, None)
        return CardOverrides(next_map)

    def recompute(self, submitted: Mapping[str, Mapping], base_lookup) -> "CardOverrides":
        next_map = {p: dict(f) for p, f in self.by_provider.items()}
        for provider, fields in (submitted or {}).items():
            changed = diff_card_fields(fields, base_lookup(provider))
            if changed:
                next_map[provider] = changed
            else:
                next_map.pop(provider, None)
        return CardOverrides(next_map)

    def prune_stale(self, base_lookup) -> "CardOverrides":
        next_map: dict[str, dict] = {}
        for provider, fields in self.by_provider.items():
            try:
                base = base_lookup(provider)
            except Exception:  # noqa: BLE001 - 基线条不出来不该让读卡失败
                base = None
            if base is None:
                next_map[provider] = dict(fields)
                continue
            kept = diff_card_fields(fields, base)
            if kept:
                next_map[provider] = kept
        return CardOverrides(next_map)

    def stale_providers(self, base_lookup) -> list[str]:
        out: list[str] = []
        for provider, fields in self.by_provider.items():
            try:
                base = base_lookup(provider)
            except Exception as lookup_err:  # noqa: BLE001 - 基线不可得=无法判「残留」，留痕后跳过
                from src.kernel.config import log as _log
                _log.debug(f"stale_providers: baseline lookup failed for {provider}: {lookup_err}")
                continue
            if base is not None and not diff_card_fields(fields, base):
                out.append(provider)
        return sorted(out)

    def apply_to(self, base_raws: dict) -> None:
        for provider, fields in self.by_provider.items():
            if provider not in base_raws or not fields:
                continue
            base_raws[provider].update(fields)


def diff_card_fields(submitted: Mapping | None, card) -> dict:
    import dataclasses as _dc

    if card is None or not isinstance(submitted, Mapping):
        return {}
    current = _dc.asdict(card)
    out: dict[str, Any] = {}
    for key, value in submitted.items():
        if not isinstance(key, str) or key in _SKIP_FIELDS:
            continue
        current_value = current.get(_FIELD_ALIAS.get(key, key))
        if _json_norm(value) != _json_norm(current_value):
            out[key] = value
    return out