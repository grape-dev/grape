"""Issue #6536：业务 API 注入守护探测指标、启动期采样与判定口径。

覆盖：
- 指标的 reachable / unreachable / skipped / guard_off 与 fallback 计数；
- 启动期采样的可达结果命中长 TTL 缓存，不可达结果保留普通 TTL；
- guard=off 与 STARTUP_TTL=0 时不发起启动探测；
- 三条判定口径：慢 TLS 在预算内判可达、301/404 HTML 判不可达、401 JSON 判可达。
"""
from unittest.mock import patch

import pytest
from prometheus_client import CollectorRegistry

from src.kernel import business_api_probe_metrics as bm
from src.kernel import prompt_builder as pb

ADMIN_FRONT = "https://admin.grape.example.com"
BIZ = "https://api.grape.example.com"


def _clear():
    pb._clear_business_probe_cache()


def _patch_candidates(explicit=ADMIN_FRONT, public=BIZ, server=BIZ, worker=""):
    return (
        patch("src.domains.mgmt.user.db.get_business_api_url_explicit", return_value=explicit),
        patch("src.domains.mgmt.user.db.get_business_api_url", return_value=public),
        patch("src.domains.mgmt.user.db.get_server_base_url", return_value=server),
        patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=worker),
        patch.object(pb, "_runtime_is_local", return_value=False),
        patch.object(pb, "_local_business_base", return_value="http://127.0.0.1:8081"),
    )


def _resolve_with(health=False, issues=False, **candidates):
    patches = _patch_candidates(**candidates)
    for p in patches:
        p.start()
    try:
        with patch.object(pb, "_probe_health", return_value=health), \
             patch.object(pb, "_probe_business_issues", return_value=issues):
            return pb._resolve_business_base(7)
    finally:
        for p in reversed(patches):
            p.stop()
        _clear()


@pytest.fixture()
def registry():
    reg = CollectorRegistry()
    bm.install(reg)
    _clear()
    yield reg
    _clear()


def _value(reg, name, **labels):
    return reg.get_sample_value(name, labels) or 0.0


class TestProbeMetrics:
    def test_reachable_candidate_is_counted(self, registry):
        url, source = _resolve_with(health=True)
        assert (url, source) == (ADMIN_FRONT, "explicit_config")
        assert _value(registry, "grape_business_api_probe_total",
                      outcome=bm.OUTCOME_REACHABLE, source="explicit_config") == 1.0
        # 已命中后 server_base_url 候选不再探测，记 skipped。
        assert _value(registry, "grape_business_api_probe_total",
                      outcome=bm.OUTCOME_SKIPPED, source="server_base_url") == 1.0

    def test_unreachable_candidates_and_fallback_are_counted(self, registry):
        url, source = _resolve_with(health=False, issues=False)
        assert source == "degraded"
        assert url == ""
        assert _value(registry, "grape_business_api_probe_total",
                      outcome=bm.OUTCOME_UNREACHABLE, source="explicit_config") == 1.0
        assert _value(registry, "grape_business_api_probe_total",
                      outcome=bm.OUTCOME_UNREACHABLE, source="server_base_url") == 1.0
        assert _value(registry, "grape_business_api_guard_fallback_total",
                      reason=bm.REASON_DEGRADED) == 1.0
        assert _value(registry, "grape_business_api_guard_fallback_total",
                      reason=bm.REASON_UNREACHABLE_FALLBACK) == 0.0

    def test_guard_off_is_counted(self, registry, monkeypatch):
        monkeypatch.setenv("GRAPE_BUSINESS_API_GUARD", "off")
        with patch.object(pb, "_probe_business_api") as probe:
            url, source = _resolve_with(explicit=ADMIN_FRONT)
            probe.assert_not_called()
        assert (url, source) == (ADMIN_FRONT, "explicit_config")
        assert _value(registry, "grape_business_api_probe_total",
                      outcome=bm.OUTCOME_GUARD_OFF, source="explicit_config") == 1.0


class TestStartupSampling:
    def test_guard_off_skips_startup_probe(self, monkeypatch):
        monkeypatch.setenv("GRAPE_BUSINESS_API_GUARD", "off")
        with patch.object(pb, "_probe_business_api") as probe:
            assert pb.startup_sample_business_probe(7) == 0
            probe.assert_not_called()

    def test_startup_ttl_zero_disables_sampling(self, monkeypatch):
        monkeypatch.setenv("GRAPE_BUSINESS_API_PROBE_STARTUP_TTL", "0")
        with patch.object(pb, "_probe_business_api") as probe:
            assert pb.startup_sample_business_probe(7) == 0
            probe.assert_not_called()

    def test_unreachable_startup_result_keeps_normal_ttl(self, monkeypatch):
        monkeypatch.setenv("GRAPE_BUSINESS_API_PROBE_STARTUP_TTL", "600")
        patches = _patch_candidates()
        for p in patches:
            p.start()
        try:
            with patch.object(pb, "_probe_health", return_value=False), \
                 patch.object(pb, "_probe_business_issues", return_value=False):
                assert pb.startup_sample_business_probe(7) == 2
                rec = pb._business_probe_cache[ADMIN_FRONT]
                assert rec[1] is False
                assert rec[3] == pb._business_probe_ttl()
                assert rec[3] < pb._business_probe_startup_ttl()
        finally:
            for p in reversed(patches):
                p.stop()
            _clear()

    def test_startup_sample_reuses_long_ttl_cache(self, monkeypatch):
        monkeypatch.setenv("GRAPE_BUSINESS_API_PROBE_STARTUP_TTL", "600")
        calls = {"health": 0}

        def health(_base, _timeout):
            calls["health"] += 1
            return True

        patches = _patch_candidates()
        for p in patches:
            p.start()
        try:
            with patch.object(pb, "_probe_health", side_effect=health), \
                 patch.object(pb, "_probe_business_issues", return_value=False):
                assert pb.startup_sample_business_probe(7) == 1
                first = calls["health"]
                # 任务期再次求值同一基址：命中启动长缓存，不再触发网络探测。
                url, source = pb._resolve_business_base(7)
                assert (url, source) == (ADMIN_FRONT, "explicit_config")
                assert calls["health"] == first
                rec = pb._business_probe_cache[ADMIN_FRONT]
                assert rec[3] == pb._business_probe_startup_ttl()
                assert rec[3] > pb._business_probe_ttl()
        finally:
            for p in reversed(patches):
                p.stop()
            _clear()


class TestJudgementRules:
    def test_slow_tls_hands_over_to_issues_stage(self):
        """慢于 health 阶段预算的 TLS 往返由 issues 阶段确认，仍判可达（#7602）。"""
        _clear()

        def slow_health(_base, timeout):
            return timeout >= 1.2

        try:
            with patch.object(pb, "_probe_health", side_effect=slow_health), \
                 patch.object(pb, "_probe_business_issues", return_value=True):
                assert pb._probe_business_api(BIZ) is True
        finally:
            _clear()

    def test_301_and_404_html_is_unreachable(self):
        for status, payload in ((301, None), (404, {"detail": "Not Found"})):
            with patch.object(pb, "_http_json_status", return_value=(status, payload)):
                assert not pb._probe_business_issues(ADMIN_FRONT, 0.2), status

    def test_401_json_is_reachable(self):
        with patch.object(pb, "_http_json_status",
                          return_value=(401, {"detail": {"auth_code": "MISSING_TOKEN"}})):
            assert pb._probe_business_issues(BIZ, 0.2)
