from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy.orm import Session, sessionmaker

from src.kernel.persistence.engine import get_domain_engine, get_engine


@contextmanager
def uow(domain: str | None = None) -> "Iterator[Session]":
    bind = get_domain_engine(domain) if domain else get_engine()
    factory = sessionmaker(bind=bind, expire_on_commit=True, future=True)
    session = factory()
    _info = getattr(session, "info", None)
    if domain and _info is not None:
        _info["domain"] = (domain or "").strip().lower() or None
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
