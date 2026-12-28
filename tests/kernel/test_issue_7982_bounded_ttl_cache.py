from __future__ import annotations

from src.kernel.ttl_cache import BoundedTTLCache


def test_bounded_ttl_cache_evicts_oldest_and_expires():
    now = [100.0]
    cache = BoundedTTLCache(max_entries=1, ttl=2.0, clock=lambda: now[0])
    cache.set("a", 1)
    now[0] = 101.0
    cache.set("b", 2)
    assert len(cache) == 1
    assert cache.get("a") is None
    assert cache.get("b") == 2
    now[0] = 103.5
    assert cache.get("b") is None
    assert len(cache) == 0
