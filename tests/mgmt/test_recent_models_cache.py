
import pytest

from src.domains.mgmt.routes import settings as mgmt_settings


@pytest.fixture()
def fake_aggregate(monkeypatch):
    calls = {"n": 0, "ids": []}

    def _fake(ids):
        calls["n"] += 1
        calls["ids"].append(sorted(ids))
        return [(rid, "gpt-x", "gpt-x", 3, "2026-12-16T00:00:00Z") for rid in ids]

    def _no_provider(_name):
        raise RuntimeError("no provider in tests")

    monkeypatch.setattr("src.kernel.gsb.provider.get_service", _no_provider)
    monkeypatch.setattr("src.domains.insight.public.aggregate_llm_usage", _fake)
    monkeypatch.setattr(mgmt_settings, "_recent_models_cache", {})
    return calls


def test_ttl_within_window_serves_from_cache(fake_aggregate):
    first = mgmt_settings._recent_models_by_runtime([11])
    second = mgmt_settings._recent_models_by_runtime([11])
    assert fake_aggregate["n"] == 1
    assert first == second


def test_subset_request_reuses_per_engine_entries(fake_aggregate):
    first = mgmt_settings._recent_models_by_runtime([21, 22, 23])
    assert fake_aggregate["n"] == 1
    assert sorted(first) == [21, 22, 23]

    sub = mgmt_settings._recent_models_by_runtime([21, 22])
    assert fake_aggregate["n"] == 1
    assert sorted(sub) == [21, 22]

    mixed = mgmt_settings._recent_models_by_runtime([21, 22, 24])
    assert fake_aggregate["n"] == 2
    assert fake_aggregate["ids"][-1] == [24]
    assert sorted(mixed) == [21, 22, 24]
    assert all(mixed[_rid] for _rid in (21, 22, 24))


def test_expired_entry_is_recomputed(fake_aggregate):
    import time as _time

    mgmt_settings._recent_models_by_runtime([12])
    assert fake_aggregate["n"] == 1
    _ts, val = mgmt_settings._recent_models_cache[12]
    mgmt_settings._recent_models_cache[12] = (
        _time.time() - mgmt_settings._RECENT_MODELS_TTL - 1, val)
    mgmt_settings._recent_models_by_runtime([12])
    assert fake_aggregate["n"] == 2


def test_hit_returns_isolated_copy(fake_aggregate):
    out = mgmt_settings._recent_models_by_runtime([13])
    out[13][0]["count"] = 999
    out[13].append({"model": "injected"})

    again = mgmt_settings._recent_models_by_runtime([13])
    assert fake_aggregate["n"] == 1
    assert again[13][0]["count"] == 3
    assert [r["model"] for r in again[13]] == ["gpt-x"]


def test_engine_without_usage_is_cached_as_empty(fake_aggregate, monkeypatch):
    monkeypatch.setattr("src.domains.insight.public.aggregate_llm_usage", lambda ids: [])
    assert mgmt_settings._recent_models_by_runtime([31]) == {31: []}
    assert mgmt_settings._recent_models_by_runtime([31]) == {31: []}
    assert mgmt_settings._recent_models_cache[31][1] == []


def test_cache_capacity_clear(fake_aggregate):
    import time as _time

    for i in range(mgmt_settings._RECENT_MODELS_CACHE_MAX + 1):
        mgmt_settings._recent_models_cache[10_000 + i] = (_time.time(), {})
    mgmt_settings._recent_models_by_runtime([14])
    assert len(mgmt_settings._recent_models_cache) <= 2
    assert 14 in mgmt_settings._recent_models_cache


def test_empty_input_bypasses_cache(fake_aggregate):
    assert mgmt_settings._recent_models_by_runtime([]) == {}
    assert mgmt_settings._recent_models_by_runtime(None) == {}
    assert fake_aggregate["n"] == 0
