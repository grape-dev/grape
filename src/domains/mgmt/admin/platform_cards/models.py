from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = ["CardView", "CardSaveRequest", "CardSaveResult"]


@dataclass(frozen=True)
class CardView:

    provider: str
    raw: dict[str, Any]
    overrides: dict[str, Any] = field(default_factory=dict)
    bot_token_configured: bool = False
    webhook_token_configured: bool = False
    webhook_token_supported: bool = False
    bot_token_health: dict[str, Any] = field(default_factory=dict)
    managed_by: str = "file"

    def as_dict(self) -> dict[str, Any]:
        out = dict(self.raw)
        out["overrides"] = dict(self.overrides)
        out["bot_token_configured"] = self.bot_token_configured
        out["webhook_token_configured"] = self.webhook_token_configured
        out["webhook_token_supported"] = self.webhook_token_supported
        out["bot_token_health"] = dict(self.bot_token_health)
        out["managed_by"] = self.managed_by
        return out


@dataclass(frozen=True)
class CardSaveRequest:

    cards: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    bot_tokens: Mapping[str, str] = field(default_factory=dict)
    webhook_tokens: Mapping[str, str] = field(default_factory=dict)
    operator_id: int = 0

    @property
    def providers(self) -> list[str]:
        return sorted(p for p in self.cards if isinstance(p, str) and p)


@dataclass(frozen=True)
class CardSaveResult:

    cards: list[str] = field(default_factory=list)
    rows: dict[str, str] = field(default_factory=dict)
    overrides: dict[str, dict] = field(default_factory=dict)
    rows_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "message": "VCS platform cards saved (cache invalidated)",
            "cards": list(self.cards),
            "rows": dict(self.rows),
            "overrides": {p: dict(v) for p, v in self.overrides.items()},
        }
        if self.rows_error:
            out["rows_error"] = self.rows_error
        return out


class CardValidationError(ValueError):

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = list(errors)
