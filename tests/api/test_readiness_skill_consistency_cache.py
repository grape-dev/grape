"""readiness 的 skill 一致性聚合按窗口缓存，避免每个探针周期都扫 agent_tasks.result_text。

口径：
- TTL 窗口内重复调用只查一次（readyz 自带 3s 整响应缓存，但探针持续轮询仍会周期重算）
- TTL=0 关闭缓存
- 查询失败（status=unknown）不缓存，下一轮仍能自愈
- engine.aggregate_skill_consistency 本身保持直查（门禁口径不能被进程内缓存冻结）
"""
import inspect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def _patch_aggregate(monkeypatch, bucket, status="ok"):
    import src.domains.runtime.engine.health as EH

    def _fake(days=7):
        bucket.append(int(days))
        return {"name": "skill_consistency", "status": status,
                "refused_recent": 0, "window_days": int(days), "detail": ""}

    monkeypatch.setattr(EH, "aggregate_skill_consistency", _fake)


def setup_function(_fn=None):
    import src.api.health_endpoints as HE
    HE._SKILL_CONSISTENCY_CACHE.clear()


def teardown_function(_fn=None):
    import src.api.health_endpoints as HE
    HE._SKILL_CONSISTENCY_CACHE.clear()


def test_repeated_calls_within_ttl_query_once(monkeypatch):
    from src.api.health_endpoints import _skill_consistency_agg_cached
    bucket = []
    _patch_aggregate(monkeypatch, bucket)
    first = _skill_consistency_agg_cached()
    second = _skill_consistency_agg_cached()
    assert len(bucket) == 1
    assert first == second
    assert first["name"] == "skill_consistency"


def test_ttl_zero_disables_cache(monkeypatch):
    import src.api.health_endpoints as HE

    bucket = []
    _patch_aggregate(monkeypatch, bucket)
    monkeypatch.setattr(HE, "_SKILL_CONSISTENCY_TTL", 0.0)
    HE._skill_consistency_agg_cached()
    HE._skill_consistency_agg_cached()
    assert len(bucket) == 2


def test_window_days_cached_separately(monkeypatch):
    from src.api.health_endpoints import _skill_consistency_agg_cached
    bucket = []
    _patch_aggregate(monkeypatch, bucket)
    _skill_consistency_agg_cached(7)
    _skill_consistency_agg_cached(1)
    assert bucket == [7, 1]


def test_unknown_result_is_not_cached(monkeypatch):
    from src.api.health_endpoints import _skill_consistency_agg_cached
    bucket = []
    _patch_aggregate(monkeypatch, bucket, status="unknown")
    first = _skill_consistency_agg_cached()
    assert first["status"] == "unknown"
    _skill_consistency_agg_cached()
    assert len(bucket) == 2


def test_expired_entry_is_requeried(monkeypatch):
    import src.api.health_endpoints as HE

    bucket = []
    _patch_aggregate(monkeypatch, bucket)
    HE._SKILL_CONSISTENCY_CACHE[3] = (0.0, {"name": "skill_consistency", "status": "ok",
                                         "refused_recent": 0, "window_days": 3, "detail": ""})
    HE._skill_consistency_agg_cached(3)
    assert bucket == [3]


def test_engine_aggregate_stays_uncached():
    """上游锁定：engine 级聚合不得缓存（本改动只缓调用点）。"""
    import src.domains.runtime.engine.health as EH
    src = inspect.getsource(EH.aggregate_skill_consistency)
    assert "_SKILL_CONSISTENCY_CACHE" not in src