from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator


@contextmanager
def cursor(domain: str) -> Iterator[Any]:
    if domain not in ("mgmt", "runtime", "insight"):
        raise ValueError(f"unknown domain: {domain}")
    from src.kernel import db_registry

    if db_registry.uses_own_dsn(domain):
        with db_registry.cursor(domain) as c:
            yield c
        return

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        yield db.cursor()
