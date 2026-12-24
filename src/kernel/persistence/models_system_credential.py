from __future__ import annotations

from sqlalchemy import Column, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped

from src.kernel.persistence.base import Base
from src.kernel.persistence.masking import masked_repr


class SystemCredentialModel(Base):
    __tablename__ = "grape_t_system_credentials"
    id: Mapped[str] = Column("id", String(36), primary_key=True)
    scope_type: Mapped[str] = Column("scope_type", String(16), nullable=False, default="system")
    scope_id: Mapped[str] = Column("scope_id", String(64), nullable=False, default="")
    cred_type: Mapped[str] = Column("cred_type", String(64), nullable=False)
    value: Mapped[str] = Column("value", Text, nullable=False)
    created_at: Mapped[str] = Column("created_at", Text, nullable=False, default="")
    updated_at: Mapped[str] = Column("updated_at", Text, nullable=False, default="")

    __table_args__ = (
        UniqueConstraint("scope_type", "scope_id", "cred_type",
                         name="uq_sc_scope_cred"),
        {"extend_existing": True},
    )

    def __repr__(self):
        return masked_repr(self)
