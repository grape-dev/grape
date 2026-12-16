"""recent_models 进程级缓存的行为分支。

缓存只喂一个展示字段，但它的键与返回值都容易静默出错：键做成「可见引擎集合」时，分页与
筛选各自 miss 一次，缓存形同不存在；返回值不隔离时，调用方改一下就把别人看到的数据改掉；
TTL 判定写反会永远返回陈旧值。这些都不抛异常，所以这里断言「聚合被调用了几次」与「返回值
是否与缓存共享对象」，而不是断言响应文案。
"""

import pytest

from src.domains.mgmt.routes import settings as mgmt_settings


@pytest.fixture()
def fake_aggregate(monkeypatch):
    """让聚合走 fallback 路径，并记录每次被查的引擎集合。"""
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

    # 同一页的子集：全部命中，不再聚合
    sub = mgmt_settings._recent_models_by_runtime([21, 22])
    assert fake_aggregate["n"] == 1
    assert sorted(sub) == [21, 22]

    # 翻到下一页只多一个新引擎：只查缺的那一个，且命中与未命中都要出现在返回里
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
    assert mgmt_settings._recent_models_by_runtime(None) == {}  # type: ignore[arg-type]
    assert fake_aggregate["n"] == 0