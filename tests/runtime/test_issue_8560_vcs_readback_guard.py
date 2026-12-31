from __future__ import annotations

import time

import pytest


RK = "gitcode:org/issue8560vcs"


class _FakeProvider:
    def __init__(self, token="tok"):
        self.token = token
        self.probes = 0

    def bot_token(self, repo_key):
        self.probes += 1
        return self.token

    def user_token(self, username, user_id):
        return ""


def _fake_modules():
    return {p: _FakeProvider() for p in ("gitcode", "github", "gitee", "gitlab")}


def _clear_caches():
    from src.domains.runtime.vcs import api_client
    api_client.clear_issue_readback_cache()
    api_client.clear_ref_404_neg_cache()


@pytest.fixture(autouse=True)
def _clean_caches():
    _clear_caches()
    yield
    _clear_caches()


def test_readback_positive_cache_reuses_result_within_ttl(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import git_repo_support as grs

    modules = _fake_modules()
    calls = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        calls.append({"provider": provider, "timeout": timeout})
        return {"id": 88, "number": 11, "state": "opened",
                "labels": [{"name": "bug"}], "priority": 2,
                "issue_type": "Task-任务"}

    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")

    for _ in range(10):
        out = ri._issue_vcs_readback(f"gitcode:org", "repo", "11", {})
        assert out == {"state": "opened", "labels": [{"name": "bug"}],
                       "priority": 2, "issue_type": "Task-任务"}
    assert len(calls) == 1, f"TTL 内 10 次打开详情外部 VCS 调用应 <=1 次，实际 {len(calls)}"


def test_readback_cache_expires_after_ttl(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import api_client
    from src.domains.runtime.vcs import git_repo_support as grs

    modules = _fake_modules()
    calls = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        calls.append(1)
        return {"id": 1, "number": 11, "state": f"opened-{len(calls)}", "labels": []}

    monkeypatch.setenv("GRAPE_VCS_ISSUE_READBACK_TTL_SECONDS", "0.05")
    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")

    assert api_client.issue_readback_cache_ttl() == 0.05
    first = ri._issue_vcs_readback("gitcode:org", "repo", "11", {})
    assert first["state"] == "opened-1" and len(calls) == 1
    time.sleep(0.1)
    second = ri._issue_vcs_readback("gitcode:org", "repo", "11", {})
    assert second["state"] == "opened-2" and len(calls) == 2


def test_readback_cache_invalidation_by_write(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import api_client
    from src.domains.runtime.vcs import git_repo_support as grs

    modules = _fake_modules()
    calls = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        calls.append(1)
        return {"id": 1, "number": 11, "state": f"state-{len(calls)}", "labels": []}

    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")

    assert ri._issue_vcs_readback("gitcode:org", "repo", "11", {})["state"] == "state-1"
    api_client.invalidate_issue_readback("gitcode:org/repo", 11)
    assert ri._issue_vcs_readback("gitcode:org", "repo", "11", {})["state"] == "state-2"
    assert len(calls) == 2


def test_readback_only_queries_bound_provider_and_keeps_404_negcache(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import git_repo_support as grs
    from src.domains.runtime.vcs import api_client
    from src.kernel import repo_key as rk_mod
    from fastapi import HTTPException

    modules = _fake_modules()
    probed = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        probed.append(provider)
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Not Found"})

    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")
    monkeypatch.setattr(rk_mod, "provider_for_repo", lambda *a, **k: "gitcode")

    out1 = ri._issue_vcs_readback("org", "repo", "42", {})
    assert out1 == {"state": "", "labels": [], "priority": None, "issue_type": ""}
    assert probed == ["gitcode"], f"只应向仓库绑定 provider 发起请求: {probed}"

    probed.clear()
    out2 = ri._issue_vcs_readback("org", "repo", "42", {})
    assert out2 == out1
    assert probed == [], "404 负缓存 TTL 内不得再次探测上游"
    assert api_client.get_cached_ref_404("gitcode:org/repo", "42") is not None


def test_readback_bound_provider_error_does_not_fallback_to_others(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import git_repo_support as grs

    modules = _fake_modules()
    probed = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        probed.append(provider)
        if provider == "gitcode":
            raise RuntimeError("boom")
        return {"id": 1, "number": 5, "state": "closed", "labels": []}

    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")

    out = ri._issue_vcs_readback("org", "repo", "5", {})
    assert probed == ["gitcode"], f"禁止跨平台串行兜底: {probed}"
    assert out == {"state": "", "labels": [], "priority": None, "issue_type": ""}


def test_readback_timeout_default_and_provider_forwarding(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import git_repo_support as grs

    modules = _fake_modules()
    seen = []

    def fake_req(provider, method, url, token, body=None, timeout=None):
        seen.append(timeout)
        return {"id": 1, "number": 1, "state": "opened", "labels": []}

    monkeypatch.delenv("GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS", raising=False)
    assert ri._vcs_issue_readback_timeout_seconds() == 2.0
    monkeypatch.setattr(grs, "_PROVIDER_MODULES", modules)
    monkeypatch.setattr(grs, "_vcs_req", fake_req)
    monkeypatch.setattr(grs, "_vcs_url",
                        lambda owner, repo, sub, params=None, provider="": f"https://x/{owner}/{repo}{sub}")
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")

    ri._issue_vcs_readback("gitcode:org", "repo", "1", {})
    assert seen == [2.0], f"单次外部请求应带默认 2s 超时: {seen}"

    _clear_caches()
    monkeypatch.setenv("GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS", "0.5")
    assert ri._vcs_issue_readback_timeout_seconds() == 0.5
    ri._issue_vcs_readback("gitcode:org", "repo", "2", {})
    assert seen == [2.0, 0.5]


def test_cached_readback_skips_worker_thread(monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.vcs import api_client
    from src.kernel.repo_key import to_repo_key

    api_client.remember_issue_readback(
        to_repo_key("gitcode:org/repo", provider="gitcode"), "11",
        {"provider": "gitcode", "issue": {"state": "opened", "labels": []}})
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")

    def _no_thread(*a, **k):
        raise AssertionError("cache hit must not start a worker thread")

    monkeypatch.setattr(ri._th_cache, "Thread", _no_thread)
    out = ri._issue_vcs_readback("gitcode:org", "repo", "11", {})
    assert out["state"] == "opened"


def test_presence_timeout_budget_covers_vcs_fallback(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS", "0.2")
    calls = []
    monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda *a, **k: time.sleep(1.5))
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
        lambda *a, **k: calls.append(k) or ("unknown", {}))

    started = time.monotonic()
    out = ri._resolve_issue_presence(
        "gitcode:org", "repo", [RK], "85", {}, stage_map={}, status_map={}, group_map={})
    elapsed = time.monotonic() - started
    assert elapsed < 0.8, f"presence 查询应受 2s 预算约束，实际 {elapsed:.2f}s"
    assert out["state"] == "unknown"
    assert calls == [], f"预算耗尽后不得再发起第二轮 VCS 请求: {calls}"


def test_presence_fallback_uses_remaining_budget(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS", "2.0")
    calls = []
    monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
        lambda *a, **k: calls.append(k) or ("missing", {}))

    out = ri._resolve_issue_presence(
        "gitcode:org", "repo", [RK], "86", {}, stage_map={}, status_map={}, group_map={})
    assert out["state"] == "missing"
    assert len(calls) == 1
    timeout = calls[0].get("timeout")
    assert timeout is not None and 0 < timeout <= 2.0


def test_copy_issue_readback_deep_copies_labels():
    from src.domains.runtime.vcs import api_client

    api_client.remember_issue_readback(
        "gitcode:org/repo", "11",
        {"provider": "gitcode",
         "issue": {"state": "opened", "labels": [{"name": "bug"}]}})
    first = api_client.get_cached_issue_readback("gitcode:org/repo", "11")
    first["issue"]["labels"].append({"name": "mutated"})
    first["issue"]["labels"][0]["name"] = "changed"
    second = api_client.get_cached_issue_readback("gitcode:org/repo", "11")
    assert second["issue"]["labels"] == [{"name": "bug"}]


def _patch_detail(monkeypatch, ri, number="85"):
    import src.domains.runtime.pipeline_status as ps

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [RK])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {
        str(number): {"stage": "coding", "internal_id": None, "title": "t", "issue_id": f"#{number}"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {str(number): []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {str(number): "t"})
    monkeypatch.setattr(ri, "_resolve_issue_presence", lambda *a, **k: {
        "state": "exists", "vcs": None, "synced": False, "source": "ledger", "vcs_provider": ""})
    monkeypatch.setattr(ri, "_get_external_sync_status", lambda *a: None)
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda *a, **k: {"85": [{"id": 1}]})
    monkeypatch.setattr(ri, "_review_point_readonly", lambda *a, **k: {"status": "", "references": ""})
    monkeypatch.setattr(ri, "_pipeline_readout", lambda *a, **k: {
        "issue": {}, "summary": "", "status": "unknown", "segments": [],
        "seq_sources": [], "seq_source": "live", "as_of": "", "latest_seq": 0})
    monkeypatch.setattr(ri, "_issue_internal_id_by_number", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_status_by_id", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_sync_fields", lambda *a, **k: {
        "vcs_check": "ok", "vcs_exists": True, "vcs_checked_at": ""})
    monkeypatch.setattr(ri, "_attach_person_nicknames", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_attach_detail_readout", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_attach_issue_visible_skipped", lambda *a, **k: None)
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("coding", ""))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda *a, **k: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)


def test_detail_slow_vcs_still_returns_200_with_degraded_fields(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    _patch_detail(monkeypatch, ri)
    monkeypatch.setenv("GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS", "0.2")
    monkeypatch.setattr(ri, "_bound_vcs_provider", lambda owner, repo: "gitcode")
    monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda *a, **k: time.sleep(1.5))

    started = time.monotonic()
    out = ri.get_issue_detail("org", "issue8560vcs", "85", user={"id": 1, "auth_type": "jwt"})
    elapsed = time.monotonic() - started
    assert elapsed < 0.8, f"详情应被 2s 回读预算截断，实际 {elapsed:.2f}s"
    assert out["state"] == "" and out["labels"] == []
    assert out["priority"] is None and out["issue_type"] == ""
    assert "events" in out and "pipeline" in out
    assert out["attachments_count"] == 1


def test_vcs_lookup_pool_size_default_when_unset(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.delenv("GRAPE_VCS_LOOKUP_POOL_SIZE", raising=False)
    assert ri._vcs_lookup_pool_size() is None


def test_vcs_lookup_pool_size_valid_override(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "8")
    assert ri._vcs_lookup_pool_size() == 8


def test_vcs_lookup_pool_size_non_int_falls_back(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "abc")
    assert ri._vcs_lookup_pool_size() is None


def test_vcs_lookup_pool_size_zero_falls_back(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "0")
    assert ri._vcs_lookup_pool_size() is None


def test_vcs_lookup_pool_size_negative_falls_back(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "-1")
    assert ri._vcs_lookup_pool_size() is None


def test_vcs_lookup_pool_size_over_max_clamped(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "100")
    assert ri._vcs_lookup_pool_size() == 32


def test_vcs_lookup_pool_size_at_max(monkeypatch):
    from src.domains.runtime.routes import issues as ri

    monkeypatch.setenv("GRAPE_VCS_LOOKUP_POOL_SIZE", "32")
    assert ri._vcs_lookup_pool_size() == 32
