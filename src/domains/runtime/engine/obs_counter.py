from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def register(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as obs_public
    registry = obs_public.prometheus_registry()
    existing = getattr(registry, anchor, None)
    if existing is not None:
        return existing
    from prometheus_client import Counter
    counter = Counter(name, doc, labels or [], registry=registry)
    try:
        setattr(registry, anchor, counter)
    except Exception as e:
        log.debug(f"prometheus counter anchor {anchor} not cached: {type(e).__name__}: {e}")
    return counter


def increment(counter, **labels) -> None:
    if counter is None:
        return
    try:
        counter.labels(**labels).inc()
    except Exception as e:
        log.debug(f"prometheus counter increment skipped: {type(e).__name__}: {e}")
