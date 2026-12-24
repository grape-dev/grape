from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = ["CardRowStore", "PlatformRowRepository"]


@runtime_checkable
class CardRowStore(Protocol):

    def upsert_cards(self, cards: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
        ...


class PlatformRowRepository:

    @staticmethod
    def card_columns() -> set[str]:
        from src.kernel.persistence.models_platform_object import RepoPlatformModel

        return {c.name for c in RepoPlatformModel.__table__.columns}

    def upsert_cards(self, cards: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        columns = self.card_columns()
        actions: dict[str, str] = {}
        with Session(get_engine()) as session:
            for provider, fields in cards.items():
                payload = {k: v for k, v in fields.items() if k in columns}
                actions[provider] = RepoPlatformRepo.upsert_admin(session, provider, payload)
            session.commit()
        return actions
