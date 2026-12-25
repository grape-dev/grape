"""Issue #6672：业务 API 探测 403 归因、回退去重、degraded 标记与 60s 采样。

背景：边缘 nginx 对 worker 出口的 /api/health、/api/issues/mine 返回 403
`access forbidden by rule`（HTML 规则拒绝页）。覆盖：
- 403 HTML → `denied`，404/3xx/HTML → `frontend_takeover`（探测明细分别标注）；
- `_resolve_business_base` 回退目标不与被拒（denied）候选重复；
- 全部候选被拒 → 返回 degraded 标记（不注入被拒基址）；
- guard 失败日志按基址 60s 固定窗口采样（跨 runtime 折叠，消除刷屏）。
"""
import logging
from unittest.mock import patch

from src.kernel import prompt_builder as pb

EDGE = "https://www.grapedev.example.cn"
BIZ = "https://api.grape.example.com"


def _clear():
    pb._clear_business_probe_cache()


class TestProbeAttribution:
    def test_403_html_attributed_denied(self):
        """边缘 403 规则拒绝页（非 JSON）→ denied。"""
        _clear()
        try:
            with patch.object(pb, "_http_json_status", return_value=(403, None)):
                assert pb._probe_business_api(EDGE) is False
            detail = pb._probe_detail(EDGE)
            assert detail.get("attribution") == "denied"
            stages = {s["stage"]: s for s in detail.get("stages") or []}
            assert stages["health"].get("attribution") == "denied"
            assert stages["issues"].get("attribution") == "denied"
        finally:
            _clear()

    def test_404_and_redirect_attributed_frontend_takeover(self):
        """404 / 301 / 200-HTML → frontend_takeover（#3766 前端接管语义）。"""
        _clear()
        try:
            for status, payload in ((404, {"detail": "Not Found"}), (301, None), (200, None)):
                _clear()
                with patch.object(pb, "_http_json_status",
                                  return_value=(status, payload)):
                    assert pb._probe_business_api(EDGE) is False, status
                detail = pb._probe_detail(EDGE)
                assert detail.get("attribution") == "frontend_takeover", status
        finally:
            _clear()

    def test_403_auth_challenge_json_still_reachable(self):
        """403 + JSON 鉴权结构仍是业务端点（可达），不落 denied。"""
        _clear()
        try:
            with patch.object(pb, "_http_json_status",
                              return_value=(403, {"error_code": "FORBIDDEN"})):
                assert pb._probe_business_api(BIZ) is True
        finally:
            _clear()


class TestResolveFallbackSkipsDenied:
    def _resolve(self, detail_for, runtime_id=7, explicit=EDGE, server=BIZ):
        _clear()
        with patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                   return_value=explicit), \
             patch("src.domains.mgmt.user.db.get_business_api_url",
                   return_value=explicit), \
             patch("src.domains.mgmt.user.db.get_server_base_url",
                   return_value=server), \
             patch("src.domains.mgmt.user.db.get_worker_connect_url",
                   return_value=server), \
             patch.object(pb, "_runtime_is_local", return_value=False), \
             patch.object(pb, "_local_business_base",
                          return_value="http://127.0.0.1:8081"), \
             patch.object(pb, "_probe_business_api", side_effect=lambda u: False), \
             patch.object(pb, "_probe_detail", side_effect=detail_for):
            return pb._resolve_business_base(runtime_id)

    def test_fallback_target_is_not_the_denied_candidate(self):
        """显式候选被 403 拒 → 回退目标必须是未被拒的候选（不再 no-op）。"""
        try:
            url, source = self._resolve(lambda u: {"attribution": "denied"} if u == EDGE else {})
            assert url == BIZ
            assert source == "unreachable_fallback"
        finally:
            _clear()

    def test_all_candidates_denied_returns_degraded_marker(self):
        """全部候选被 403 拒 → 返回 degraded 标记，不注入被拒基址。"""
        try:
            with patch.object(pb, "_business_api_guard_mode", return_value="warn"):
                url, source = self._resolve(lambda u: {"attribution": "denied"})
            assert url == ""
            assert source == "degraded"
        finally:
            _clear()

    def test_degraded_logs_guard_failure_with_denied_attribution(self, caplog):
        try:
            with patch.object(pb, "_business_api_guard_mode", return_value="warn"), \
                 caplog.at_level(logging.WARNING, logger="devops-bot"):
                self._resolve(lambda u: {"attribution": "denied"})
            assert "business API injection guard failed" in caplog.text
            assert "denied" in caplog.text
        finally:
            _clear()


class TestGuardLogWindowSampling:
    def test_same_base_one_log_across_runtunes(self, caplog):
        """同一基址的 guard 失败日志按 60s 窗口采样：跨 runtime_id 只输出一条。"""
        try:
            with patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                      return_value=""), \
                 patch("src.domains.mgmt.user.db.get_business_api_url",
                       return_value=EDGE), \
                 patch("src.domains.mgmt.user.db.get_server_base_url",
                       return_value=EDGE), \
                 patch("src.domains.mgmt.user.db.get_worker_connect_url",
                       return_value=EDGE), \
                 patch.object(pb, "_runtime_is_local", return_value=False), \
                 patch.object(pb, "_local_business_base",
                              return_value="http://127.0.0.1:8081"), \
                 patch.object(pb, "_probe_business_api", side_effect=lambda u: False), \
                 caplog.at_level(logging.WARNING, logger="devops-bot"):
                pb._resolve_business_base(7)
                pb._resolve_business_base(8)
            count = sum(1 for r in caplog.records
                        if "business API injection guard failed" in r.getMessage())
            assert count == 1
        finally:
            _clear()

    def test_guard_log_uses_window_deduper_60s(self):
        """采样实现必须是 log_dedupe.WindowDeduper，窗口 60s（Issue #6672 复用）。"""
        deduper = pb._guard_log_deduper
        assert deduper.window_seconds == 60.0
        first = deduper.note("probe:k")
        second = deduper.note("probe:k")
        assert first.emit_full and not second.emit_full
        deduper.reset("probe:k")
