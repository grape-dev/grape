"""recent_models 进程级缓存的四条行为分支。

缓存只喂一个展示字段，但它的键是「可见引擎集合」：键算错会串号、返回值不隔离会让调用方
改坏其它用户看到的数据、TTL 判定写反会永远返回陈旧值，这几种失败都不会报错。所以这里
直接断言「聚合被调用了几次」与「返回值是否与缓存共享可变对象」，而不是断言响应文案。
"""

import pytest

from src.domains.mgmt.routes import settings as mgmt_settings


@pytest.fixture()
def fake_aggregate(monkeypatch):
    """让聚合走 fallback 路径，并记录调用次数。"""
    calls = {"n": 0, "ids": []}

    def _fake(ids):
        calls["n"] += 1
        calls["ids"].append(list(ids))
        return [(ids[0], "gpt-x", "gpt-x", 3, "2026-12-16T00:00:00Z")]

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


def test_expired_entry_is_recomputed(fake_aggregate):
    import time as _time

    mgmt_settings._recent_models_by_runtime([12])
    assert fake_aggregate["n"] == 1
    key = tuple([12])
    _ts, val = mgmt_settings._recent_models_cache[key]
    mgmt_settings._recent_models_cache[key] = (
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


def test_cache_capacity_clear(fake_aggregate):
    import time as _time

    for i in range(mgmt_settings._RECENT_MODELS_CACHE_MAX + 1):
        mgmt_settings._recent_models_cache[("filler", i)] = (_time.time(), {})
    mgmt_settings._recent_models_by_runtime([14])
    assert len(mgmt_settings._recent_models_cache) <= 2
    assert tuple([14]) in mgmt_settings._recent_models_cache


def test_empty_input_bypasses_cache(fake_aggregate):
    assert mgmt_settings._recent_models_by_runtime([]) == {}
    assert mgmt_settings._recent_models_by_runtime(None) == {}  # type: ignore[arg-type]
    assert fake_aggregate["n"] == 0