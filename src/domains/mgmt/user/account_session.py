from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy.orm import sessionmaker


@contextmanager
def account_session():
    from src.kernel.persistence.engine import get_domain_engine

    factory = sessionmaker(bind=get_domain_engine("mgmt"), expire_on_commit=False, future=True)
    session = factory()
    try:
        yield session
    finally:
        session.close()
