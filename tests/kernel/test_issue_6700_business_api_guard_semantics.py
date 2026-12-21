"""Issue #6700：业务 API 注入守护的去重键、degraded 回退与失败判据。

现场：每任务一条 ERROR（1 小时 80 条，fail_streak=665）。根因是失败日志去重键
带 runtime_id（跨任务恒失效）、全候选失败仍回退到刚被拒的候选（no-op），以及
失败判据只有 timeout/unreachable，读不出 403/301→404。

覆盖：
- 同一基址跨不同 runtime_id 在窗口内只输出一条失败日志；
- 全部候选失败返回 ``("", "degraded")``，注入侧拿到空基址而非被拒候选；
- 探测明细带 ``http_301/403/404`` 与 ``connect_error``；
- 首次失败 ERROR、持续失败 WARNING、跨过升级阈值再 ERROR 一次。
"""
import logging
from unittest.mock import patch

import pytest

from src.kernel import business_api_probe_metrics as bm
from src.kernel import prompt_builder as pb

ADMIN_FRONT = "https://admin.grape.example.com"
BIZ = "https://api.grape.example.com"


def _patches(explicit=ADMIN_FRONT, public=ADMIN_FRONT, server=BIZ):
    return (
        patch("src.domains.mgmt.user.db.get_business_api_url_explicit", return_value=explicit),
        patch("src.domains.mgmt.user.db.get_business_api_url", return_value=public),
        patch("src.domains.mgmt.user.db.get_server_base_url", return_value=server),
        patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=""),
        patch.object(pb, "_runtime_is_local", return_value=False),
        patch.object(pb, "_local_business_base", return_value="http://127.0.0.1:8081"),
    )


def _resolve_once(runtime_id, probe):
    """走一次 _resolve_business_base，不清理去重/计数状态（跨窗口场景用）。"""
    patches = _patches()
    for p in patches:
        p.start()
    try:
        with patch.object(pb, "_probe_business_api", side_effect=probe):
            return pb._resolve_business_base(runtime_id)
    finally:
        for p in reversed(patches):
            p.stop()


def _guard_failure_logs(caplog):
    return [r for r in caplog.records
            if "business API injection guard failed" in r.getMessage()]


def _degraded_task_env():
    """派发侧在全部候选失败时产出的任务 env（空业务基址 + degraded 标记）。"""
    patches = _patches()
    for p in patches:
        p.start()
    try:
        with patch.object(pb, "_probe_business_api", return_value=False), \
             patch.object(pb, "_resolve_server_url",
                          return_value="https://worker.grape.example.com"):
            return pb.resolve_task_server_env(7)
    finally:
        for p in reversed(patches):
            p.stop()


@pytest.fixture(autouse=True)
def _clean_state():
    pb._clear_business_probe_cache()
    yield
    pb._clear_business_probe_cache()


class TestCrossRuntimeDedupe:
    def test_same_base_different_runtime_logs_once(self, caplog):
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            for runtime_id in (11, 22, 33):
                _resolve_once(runtime_id, lambda _u: False)
        assert len(_guard_failure_logs(caplog)) == 1

    def test_next_window_logs_again(self, caplog):
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            _resolve_once(11, lambda _u: False)
            pb._guard_log_deduper.reset()
            _resolve_once(11, lambda _u: False)
        assert len(_guard_failure_logs(caplog)) == 2


class TestDegradedFallback:
    def test_all_candidates_failed_returns_degraded_not_rejected_base(self):
        url, source = _resolve_once(7, lambda _u: False)
        assert (url, source) == ("", "degraded")

    def test_degraded_is_counted_with_matching_reason(self):
        from prometheus_client import CollectorRegistry
        reg = CollectorRegistry()
        old = (bm._PROBE, bm._FALLBACK, bm._INSTALL_REGISTRY)
        bm._PROBE = bm._FALLBACK = bm._INSTALL_REGISTRY = None
        try:
            bm.install(reg)
            _resolve_once(7, lambda _u: False)
            degraded = reg.get_sample_value(
                "grape_business_api_guard_fallback_total",
                {"reason": bm.REASON_DEGRADED})
            stale = reg.get_sample_value(
                "grape_business_api_guard_fallback_total",
                {"reason": bm.REASON_UNREACHABLE_FALLBACK})
            assert degraded == 1.0
            assert not stale
        finally:
            bm._PROBE, bm._FALLBACK, bm._INSTALL_REGISTRY = old

    def test_task_env_injects_empty_server_url_when_degraded(self):
        env = _degraded_task_env()
        assert env["GRAPE_SERVER_URL"] == ""
        assert env[pb.SERVER_URL_DEGRADED_ENV] == "1"

    def test_degraded_env_is_not_backfilled_by_fallback(self):
        from src.kernel.prompt_builder import ensure_task_business_base_env
        env = _degraded_task_env()
        ok, message = ensure_task_business_base_env(
            env, fallback="https://worker.grape.example.com", where="cloud_worker")
        assert ok is False
        assert pb.SERVER_URL_DEGRADED_CODE in message
        assert env["GRAPE_SERVER_URL"] == ""

    def test_local_worker_override_keeps_degraded_base_empty(self):
        from src.domains.runtime.engine.agent import _apply_local_worker_base_override
        env = _degraded_task_env()
        task = {"server_url": "http://127.0.0.1:8083"}
        _apply_local_worker_base_override(env, task, "http://127.0.0.1:8083")
        assert env["GRAPE_SERVER_URL"] == ""
        assert env[pb.SERVER_URL_DEGRADED_ENV] == "1"

    def test_checked_segment_dedupes_shared_origin(self, caplog):
        shared = "https://gw.grape.example.com"
        patches = (
            patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                  return_value=shared + "/admin"),
            patch("src.domains.mgmt.user.db.get_business_api_url",
                  return_value=shared + "/admin"),
            patch("src.domains.mgmt.user.db.get_server_base_url",
                  return_value=shared + "/api"),
            patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=""),
            patch.object(pb, "_runtime_is_local", return_value=False),
        )
        for p in patches:
            p.start()
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"), \
                 patch.object(pb, "_probe_business_api", return_value=False):
                pb._resolve_business_base(7)
        finally:
            for p in reversed(patches):
                p.stop()
        message = _guard_failure_logs(caplog)[-1].getMessage()
        checked = message.split("checked: ", 1)[1].split("; ", 1)[0]
        assert checked.count(shared) == 1


class TestProbeClassification:
    def _detail_for(self, status, payload):
        pb._clear_business_probe_cache()
        with patch.object(pb, "_http_json_status", return_value=(status, payload)):
            assert not pb._probe_business_api(BIZ)
        return pb._probe_detail(BIZ)

    def test_http_status_codes_are_readable(self):
        assert self._detail_for(301, None)["stages"][0]["error_type"] == "http_301"
        assert self._detail_for(403, None)["stages"][0]["error_type"] == "http_403"
        assert self._detail_for(404, {"detail": "Not Found"})["stages"][0]["error_type"] == "http_404"

    def test_403_non_json_is_attributed_denied(self):
        detail = self._detail_for(403, "<html>forbidden by rule</html>")
        assert detail["attribution"] == "denied"
        assert "health=http_403/denied" in pb._format_probe_stages(detail)

    def test_no_response_fast_failure_is_connect_error(self):
        detail = self._detail_for(0, None)
        assert detail["stages"][0]["error_type"] == "connect_error"


class TestLogEscalation:
    def test_first_is_error_then_warning_then_one_escalation(self, caplog):
        threshold = pb._business_probe_fail_threshold()
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            levels = []
            for streak in range(1, threshold + 3):
                pb._guard_log_deduper.reset()
                target = ADMIN_FRONT
                pb._business_probe_fail_streak[target] = streak
                _resolve_once(7, lambda _u: False)
                levels.append(_guard_failure_logs(caplog)[-1].levelno)
        assert levels[0] == logging.ERROR
        assert levels[1] == logging.WARNING
        assert levels[threshold - 1] == logging.ERROR
        assert levels[-1] == logging.WARNING

    def test_recovery_allows_same_chain_to_escalate_again(self, caplog):
        """链恢复后清掉升级状态，同链二次连续失败到阈值必须再次升 ERROR。"""
        threshold = pb._business_probe_fail_threshold()
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            pb._business_probe_fail_streak[ADMIN_FRONT] = threshold
            _resolve_once(7, lambda _u: False)
            assert _guard_failure_logs(caplog)[-1].levelno == logging.ERROR

            _resolve_once(7, lambda _u: True)

            pb._guard_log_deduper.reset()
            pb._business_probe_fail_streak[ADMIN_FRONT] = threshold
            _resolve_once(7, lambda _u: False)
            assert _guard_failure_logs(caplog)[-1].levelno == logging.ERROR

    def test_chain_switch_prunes_stale_escalation_state(self, caplog):
        """配置切走再切回旧链，旧链升级状态已被修剪，仍可再次升 ERROR。"""
        threshold = pb._business_probe_fail_threshold()
        chain_a = "https://a.grape.example.com"
        chain_b = "https://b.grape.example.com"

        def resolve_with(explicit):
            patches = (
                patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                      return_value=explicit),
                patch("src.domains.mgmt.user.db.get_business_api_url",
                      return_value=explicit),
                patch("src.domains.mgmt.user.db.get_server_base_url",
                      return_value=explicit),
                patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=""),
                patch.object(pb, "_runtime_is_local", return_value=False),
            )
            for p in patches:
                p.start()
            try:
                with patch.object(pb, "_probe_business_api", return_value=False):
                    return pb._resolve_business_base(7)
            finally:
                for p in reversed(patches):
                    p.stop()

        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            pb._business_probe_fail_streak[chain_a] = threshold
            resolve_with(chain_a)
            assert _guard_failure_logs(caplog)[-1].levelno == logging.ERROR

            pb._guard_log_deduper.reset()
            pb._business_probe_fail_streak[chain_b] = threshold
            resolve_with(chain_b)
            assert not any(chain_a in k for k in pb._business_probe_error_announced)

            pb._guard_log_deduper.reset()
            pb._business_probe_fail_streak[chain_a] = threshold
            resolve_with(chain_a)
            assert _guard_failure_logs(caplog)[-1].levelno == logging.ERROR
