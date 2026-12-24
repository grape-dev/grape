import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import src.domains.insight.routes.health as H


def _patch_aggregate(monkeypatch, counter):
    import src.domains.runtime.public as RP

    def _fake(days=7):
        counter.append(days)
        return {"name": "skill_consistency", "status": "warn",
                "refused_recent": 1, "window_days": days, "detail": "x"}

    monkeypatch.setattr(RP, "aggregate_skill_consistency", _fake)


def test_second_call_hits_cache(monkeypatch):
    calls = []
    _patch_aggregate(monkeypatch, calls)
    H._SKILL_CONSISTENCY_CACHE.clear()
    monkeypatch.setattr(H, "_SKILL_CONSISTENCY_TTL", 60.0)
    first = H._skill_consistency_aggregate_cached()
    second = H._skill_consistency_aggregate_cached()
    assert len(calls) == 1
    assert first == second
    assert second["refused_recent"] == 1


def test_ttl_zero_always_queries(monkeypatch):
    calls = []
    _patch_aggregate(monkeypatch, calls)
    H._SKILL_CONSISTENCY_CACHE.clear()
    monkeypatch.setattr(H, "_SKILL_CONSISTENCY_TTL", 0.0)
    H._skill_consistency_aggregate_cached()
    H._skill_consistency_aggregate_cached()
    assert len(calls) == 2


def test_cache_keyed_by_window(monkeypatch):
    calls = []
    _patch_aggregate(monkeypatch, calls)
    H._SKILL_CONSISTENCY_CACHE.clear()
    monkeypatch.setattr(H, "_SKILL_CONSISTENCY_TTL", 60.0)
    H._skill_consistency_aggregate_cached(7)
    H._skill_consistency_aggregate_cached(1)
    assert calls == [7, 1]


def test_engine_aggregate_is_not_cached():
    import inspect

    import src.domains.runtime.engine.health as EH
    src = inspect.getsource(EH.aggregate_skill_consistency)
    assert "_SKILL_CONSISTENCY_CACHE" not in src
