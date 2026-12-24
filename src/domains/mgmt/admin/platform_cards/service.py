from __future__ import annotations

import dataclasses as _dc
import json
import re as _re

_PROVIDER_ID_RE = _re.compile(r"^[a-z][a-z0-9_-]{0,39}$")

from src.domains.mgmt.admin.platform_cards.models import (
    CardSaveRequest,
    CardSaveResult,
    CardValidationError,
    CardView,
)
from src.domains.mgmt.admin.platform_cards.repository import CardRowStore, PlatformRowRepository

__all__ = ["PlatformCardService"]


class PlatformCardService:

    def __init__(self, rows: CardRowStore | None = None) -> None:
        self._rows = rows or PlatformRowRepository()

    def list_cards(self) -> tuple[dict[str, CardView], str]:
        from src.domains.mgmt.user.db import get_meta_value
        from src.domains.runtime.public import get_platform_card, list_vcs_platforms

        health, checked_at = self._bot_health(get_meta_value)
        overrides = self._overrides(get_meta_value)
        managed = self._managed_by_map()

        views: dict[str, CardView] = {}
        for provider in list_vcs_platforms():
            card = get_platform_card(provider)
            if card is None:
                continue
            raw = _dc.asdict(card)
            raw.pop("provider", None)
            raw.pop("resources", None)
            raw.pop("capabilities", None)
            raw["event_map"] = raw.pop("event_map_overrides", {})
            raw["fields"] = raw.pop("fields_overrides", {})
            raw["token_env"] = card.token_env
            bot_key = card.global_bot_meta_key or f"global_bot_{provider}_token"
            views[provider] = CardView(
                provider=provider,
                raw=raw,
                overrides=overrides.get(provider, {}),
                bot_token_configured=bool(get_meta_value(bot_key)),
                webhook_token_configured=bool(get_meta_value(f"{provider}_webhook_token")),
                webhook_token_supported=bool(card.webhook_token_field),
                bot_token_health=health.get(provider, {}),
                managed_by=managed.get(provider, "file"),
            )
        return views, checked_at

    @staticmethod
    def _managed_by_map() -> dict[str, str]:
        try:
            from sqlalchemy.orm import Session

            from src.kernel.persistence.engine import get_engine
            from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

            with Session(get_engine()) as session:
                return {str(row.provider): ("table" if str(row.source or "") == "manual" else "file")
                        for row in RepoPlatformRepo.list_all(session)}
        except Exception:
            return {}

    def save_cards(self, request: CardSaveRequest) -> CardSaveResult:
        from src.domains.runtime import public as runtime
        from src.domains.runtime.public import (
            build_platform_card,
            invalidate_platform_card_cache,
            PlatformCardError,
        )

        cleaned = self._validate_cards(request.cards, build_platform_card, PlatformCardError)
        self._assert_unique(cleaned)

        meta_pairs = self._meta_pairs(request, cleaned, build_platform_card, runtime)
        overrides = self._merge_overrides(cleaned, request, runtime, meta_pairs)
        runtime.set_meta_values_any(meta_pairs)
        invalidate_platform_card_cache()

        rows, rows_error = self._write_rows(cleaned, invalidate_platform_card_cache)
        self._audit(request, cleaned, rows)

        return CardSaveResult(
            cards=sorted(cleaned),
            rows=rows,
            overrides={p: overrides.get(p, {}) for p in cleaned},
            rows_error=rows_error,
        )

    @staticmethod
    def _bot_health(get_meta) -> tuple[dict, str]:
        try:
            raw = get_meta("bot_token_health")
            if not raw:
                return {}, ""
            data = json.loads(raw) or {}
            return data.get("platforms") or {}, data.get("checked_at") or ""
        except Exception:
            return {}, ""

    @staticmethod
    def _overrides(get_meta) -> dict[str, dict]:
        from src.domains.runtime.public import platform_card_overrides_meta_key

        try:
            return json.loads(get_meta(platform_card_overrides_meta_key()) or "{}") or {}
        except Exception:
            return {}

    @staticmethod
    def _validate_cards(cards, build_card, platform_card_error) -> dict[str, dict]:
        cleaned: dict[str, dict] = {}
        errors: list[str] = []
        for provider, raw in (cards or {}).items():
            if not _PROVIDER_ID_RE.match(str(provider or "")):
                errors.append(f"{provider}: provider id 非法（小写字母开头，字母/数字/下划线/短横，≤40）")
                continue
            try:
                card = build_card(provider, dict(raw or {}))
            except platform_card_error as exc:
                errors.append(f"{provider}: {exc}")
                continue
            payload = _dc.asdict(card)
            payload.pop("provider", None)
            payload["event_map"] = payload.pop("event_map_overrides", {})
            payload["fields"] = payload.pop("fields_overrides", {})
            caps = payload.get("capabilities")
            if caps:
                payload["capabilities"] = list(caps)
            else:
                payload.pop("capabilities", None)
            cleaned[provider] = payload
        if errors:
            raise CardValidationError(errors)
        return cleaned

    @staticmethod
    def _assert_unique(cleaned: dict[str, dict]) -> None:
        errors: list[str] = []
        hosts: dict[str, str] = {}
        paths: dict[str, str] = {}
        for provider, raw in cleaned.items():
            host = raw.get("host", "")
            if host in hosts:
                errors.append(f"{provider}: host 与 {hosts[host]} 重复")
            hosts[host] = provider
            path = raw.get("webhook_path", "")
            if path in paths:
                errors.append(f"{provider}: webhook_path 与 {paths[path]} 重复")
            paths[path] = provider
        if errors:
            raise CardValidationError(errors)

    @staticmethod
    def _meta_pairs(request: CardSaveRequest, cleaned: dict[str, dict], build_card, runtime) -> list:
        pairs: list[tuple[str, str]] = []
        for provider, token in (request.bot_tokens or {}).items():
            token = str(token or "").strip()
            if not token:
                continue
            if provider not in cleaned:
                raise CardValidationError([f"bot_tokens 含不在册平台: {provider}"])
            card = build_card(provider, cleaned[provider])
            pairs.append((card.global_bot_meta_key or f"global_bot_{provider}_token", token))
        for provider, token in (request.webhook_tokens or {}).items():
            token = str(token or "").strip()
            if not token:
                continue
            if provider not in cleaned:
                raise CardValidationError([f"webhook_tokens 含不在册平台: {provider}"])
            pairs.append((f"{provider}_webhook_token", token))
        return pairs

    @staticmethod
    def _merge_overrides(cleaned, request, runtime, meta_pairs) -> dict[str, dict]:
        from src.domains.mgmt.user.db import get_meta_value
        from src.domains.runtime.public import (
            compute_card_overrides,
            platform_card_overrides_meta_key,
        )

        key = platform_card_overrides_meta_key()
        try:
            current = get_meta_value(key) or ""
        except Exception:
            current = ""
        return compute_card_overrides(cleaned, current)

    def _write_rows(self, cleaned: dict[str, dict], invalidate) -> tuple[dict[str, str], str]:
        from src.kernel.config import log

        try:
            actions = self._rows.upsert_cards(cleaned)
            invalidate()
            return actions, ""
        except Exception as exc:
            log.warning(f"vcs-platforms: 平台行落库失败（卡已保存）: {exc}")
            return {}, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _audit(request: CardSaveRequest, cleaned: dict, rows: dict) -> None:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit(
            "admin_vcs_platforms_saved",
            operator_id=request.operator_id,
            detail={"providers": sorted(cleaned), "rows": rows},
        )
