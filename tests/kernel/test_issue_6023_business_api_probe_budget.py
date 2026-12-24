"""Issue #6023：业务 API 注入守护在公网基址上稳定判定可达性。

背景：旧实现用 1s 串行共享预算（health → openapi → issues）且失败一律 ERROR，
公网 TLS + 网关往返常超出预算，导致守护恒判不可达、1 小时 18 条 ERROR 刷屏。

覆盖：
- 默认探测预算 ≥3s，慢 TLS/网关往返不再误判不可达；
- 默认链路不依赖 `/openapi.json`，`/api/health` 2xx 即短路；
- 失败默认 WARNING 且含候选基址/阶段/耗时/错误类型，同基址连续 N 次失败才 ERROR；
- debug/诊断可按耗时区分 timeout 与 unreachable（地址误配）；
- 同一 trace 多次构建复用结果、不重复输出失败日志；
- admin 前端误配仍被明确报错（#3766 保护不丢失）。
"""
import logging
from unittest.mock import patch

from src.kernel import prompt_builder as pb

ADMIN_FRONT = "https://admin.grape.example.com"
BIZ = "https://api.grape.example.com"


def _clear():
    pb._clear_business_probe_cache()


def _resolve_with_failing_stages(runtime_id=7, explicit=ADMIN_FRONT,
                                 public=BIZ, server=BIZ, worker=BIZ):
    """用真实链路（只把网络原语判失败）走一遍 _resolve_business_base。"""
    _clear()
    with patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
               return_value=explicit), \
         patch("src.domains.mgmt.user.db.get_business_api_url",
               return_value=public), \
         patch("src.domains.mgmt.user.db.get_server_base_url",
               return_value=server), \
         patch("src.domains.mgmt.user.db.get_worker_connect_url",
               return_value=worker), \
         patch.object(pb, "_runtime_is_local", return_value=False), \
         patch.object(pb, "_local_business_base",
                      return_value="http://127.0.0.1:8081"), \
         patch.object(pb, "_probe_health", return_value=False), \
         patch.object(pb, "_probe_business_issues", return_value=False):
        return pb._resolve_business_base(runtime_id)


class TestProbeBudget:
    def test_default_budget_covers_public_tls_roundtrip(self):
        assert pb._BUSINESS_PROBE_DEFAULT_TIMEOUT >= 3.0

    def test_slow_public_health_hands_over_to_issues_stage(self):
        """慢于 health 阶段预算的 TLS/网关往返：判定权交给 issues 阶段，仍判可达。

        #7602 分阶段预算后，health 不再独占共享预算——需要更长往返的候选由
        issues 阶段（保底 ≥ budget/2）确认，因此慢链路仍不会被误判不可达。
        """
        _clear()
        seen = {}

        def slow_health(base_url, timeout):
            seen["health"] = timeout
            return timeout >= 1.2

        def reachable_issues(base_url, timeout):
            seen["issues"] = timeout
            return True

        try:
            with patch.object(pb, "_probe_health", side_effect=slow_health), \
                 patch.object(pb, "_probe_business_issues", side_effect=reachable_issues):
                assert pb._probe_business_api(BIZ) is True
            assert seen["health"] <= pb._HEALTH_STAGE_BUDGET_CAP
            assert seen["issues"] >= pb._business_probe_timeout() / 2
        finally:
            _clear()

    def test_old_one_second_budget_would_misjudge_slow_probe(self):
        """对照：把预算压回旧 1s 时，同一慢探针会被判不可达（回归锚点）。"""
        _clear()

        def slow_health(base_url, timeout):
            return timeout >= 1.2

        try:
            with patch.object(pb, "_business_probe_timeout", return_value=1.0), \
                 patch.object(pb, "_probe_health", side_effect=slow_health), \
                 patch.object(pb, "_probe_business_issues", return_value=False):
                assert pb._probe_business_api(BIZ) is False
        finally:
            _clear()


class TestDefaultProbeChain:
    def test_default_chain_skips_openapi_family(self):
        """默认链路不探 /openapi.json，health 失败直接兜底 /api/issues/mine。"""
        _clear()
        try:
            with patch.object(pb, "_probe_health", return_value=False), \
                 patch.object(pb, "_probe_openapi_family") as openapi, \
                 patch.object(pb, "_probe_business_issues", return_value=True) as issues:
                assert pb._probe_business_api(BIZ) is True
            openapi.assert_not_called()
            issues.assert_called_once()
        finally:
            _clear()

    def test_health_2xx_short_circuits_issues(self):
        _clear()
        try:
            with patch.object(pb, "_probe_health", return_value=True), \
                 patch.object(pb, "_probe_business_issues") as issues:
                assert pb._probe_business_api(BIZ) is True
            issues.assert_not_called()
        finally:
            _clear()

    def test_probe_detail_records_stage_and_elapsed(self):
        _clear()
        try:
            with patch.object(pb, "_probe_health", return_value=False), \
                 patch.object(pb, "_probe_business_issues", return_value=False):
                assert pb._probe_business_api(BIZ) is False
            detail = pb._probe_detail(BIZ)
            stages = [s["stage"] for s in detail.get("stages") or []]
            assert stages == ["health", "issues"]
            assert detail.get("elapsed_ms", -1) >= 0
            assert all("elapsed_ms" in s for s in detail["stages"])
        finally:
            _clear()


class TestFailureLogging:
    def test_failure_logs_structured_fields_and_returns_degraded(self, caplog):
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                url, source = _resolve_with_failing_stages()
        finally:
            _clear()
        assert url == ""
        assert source == "degraded"
        text = caplog.text
        assert "business API injection guard failed" in text
        assert "Issue #3766" in text
        assert ADMIN_FRONT in text
        assert "stages=[" in text
        assert "health=" in text and "issues=" in text
        assert "ms)" in text
        assert any(r.levelno == logging.ERROR for r in caplog.records)

    def test_consecutive_failures_escalate_to_error(self, caplog):
        _clear()
        try:
            with patch.object(pb, "_probe_health", return_value=False), \
                 patch.object(pb, "_probe_business_issues", return_value=False), \
                 patch.object(pb, "_business_probe_timeout", return_value=3.0):
                threshold = pb._business_probe_fail_threshold()
                for _ in range(threshold):
                    with pb._business_probe_lock:
                        pb._business_probe_cache.pop(ADMIN_FRONT, None)
                    pb._probe_business_api(ADMIN_FRONT)
                assert pb._probe_fail_streak(ADMIN_FRONT) == threshold
                with caplog.at_level(logging.WARNING, logger="devops-bot"), \
                     patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                           return_value=ADMIN_FRONT), \
                     patch("src.domains.mgmt.user.db.get_business_api_url",
                           return_value=BIZ), \
                     patch("src.domains.mgmt.user.db.get_server_base_url",
                           return_value=BIZ), \
                     patch("src.domains.mgmt.user.db.get_worker_connect_url",
                           return_value=BIZ), \
                     patch.object(pb, "_runtime_is_local", return_value=False):
                    pb._resolve_business_base(7)
            assert any(r.levelno == logging.ERROR for r in caplog.records)
            assert "fail_streak=" in caplog.text
        finally:
            _clear()

    def test_same_trace_does_not_repeat_failure_log(self, caplog):
        _clear()
        try:
            with patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                       return_value=""), \
                 patch("src.domains.mgmt.user.db.get_business_api_url",
                       return_value=BIZ), \
                 patch("src.domains.mgmt.user.db.get_server_base_url",
                       return_value=BIZ), \
                 patch("src.domains.mgmt.user.db.get_worker_connect_url",
                       return_value=BIZ), \
                 patch.object(pb, "_runtime_is_local", return_value=False), \
                 patch.object(pb, "_probe_business_api", return_value=False):
                with caplog.at_level(logging.WARNING, logger="devops-bot"):
                    pb._resolve_business_base(7)
                    pb._resolve_business_base(7)
            count = sum(1 for r in caplog.records
                        if "business API injection guard failed" in r.getMessage())
            assert count == 1
        finally:
            _clear()


class TestErrorClassification:
    def test_budget_exhaustion_is_timeout(self):
        assert pb._classify_probe_error(3.0, 3.0) == "timeout"

    def test_fast_rejection_is_connect_error(self):
        assert pb._classify_probe_error(0.01, 3.0) == "connect_error"

    def test_status_code_is_specific(self):
        assert pb._classify_probe_error(0.01, 3.0, status=301) == "http_301"
        assert pb._classify_probe_error(0.01, 3.0, status=403) == "http_403"
        assert pb._classify_probe_error(0.01, 3.0, status=404) == "http_404"