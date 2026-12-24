import logging
import os
from unittest.mock import patch

import pytest

ADMIN_FRONT = "https://admin.grape.example.com"
BIZ = "https://api.grape.example.com"


class TestBusinessIssuesProbe:
    def test_accepts_auth_challenge_from_business_api(self):
        from src import prompt_builder
        with patch.object(prompt_builder, "_http_json_status",
                          return_value=(401, {"detail": {"auth_code": "MISSING_TOKEN"}})):
            assert prompt_builder._probe_business_issues(BIZ, 0.2)
        with patch.object(prompt_builder, "_http_json_status",
                          return_value=(403, {"error_code": "FORBIDDEN"})):
            assert prompt_builder._probe_business_issues(BIZ, 0.2)

    def test_accepts_2xx_json(self):
        from src import prompt_builder
        with patch.object(prompt_builder, "_http_json_status",
                          return_value=(200, {"data": []})):
            assert prompt_builder._probe_business_issues(BIZ, 0.2)

    def test_rejects_admin_frontend_redirect_and_404(self):
        from src import prompt_builder
        for status, payload in ((301, None), (302, None), (404, {"detail": "Not Found"}),
                                (405, None), (500, None), (200, None)):
            with patch.object(prompt_builder, "_http_json_status",
                              return_value=(status, payload)):
                assert not prompt_builder._probe_business_issues(ADMIN_FRONT, 0.2), status

    def test_probe_business_api_uses_issues_as_last_resort(self):
        from src import prompt_builder
        prompt_builder._clear_business_probe_cache()
        try:
            with patch.object(prompt_builder, "_probe_health", return_value=False), \
                 patch.object(prompt_builder, "_probe_openapi_family", return_value=False), \
                 patch.object(prompt_builder, "_probe_business_issues",
                              return_value=True) as issues:
                assert prompt_builder._probe_business_api(BIZ) is True
            issues.assert_called_once()
        finally:
            prompt_builder._clear_business_probe_cache()

    def test_probes_registered_mine_endpoint(self):
        from src import prompt_builder
        with patch.object(prompt_builder, "_http_json_status",
                          return_value=(401, {"detail": "missing token"})) as status:
            assert prompt_builder._probe_business_issues(BIZ, 0.2)
        assert status.call_args.args[0] == BIZ + "/api/issues/mine"

    def test_probe_path_is_registered_by_business_router(self):
        from src import prompt_builder
        from src.domains.runtime.routes.issues import router
        paths = {getattr(r, "path", "") for r in router.routes}
        assert prompt_builder._BUSINESS_ISSUES_PROBE_PATH == "/api/issues/mine"
        assert prompt_builder._BUSINESS_ISSUES_PROBE_PATH in paths
        assert "/api/issues" not in paths


def _resolve(probe, explicit=ADMIN_FRONT, public=BIZ, local=False,
             server=BIZ, worker=BIZ, runtime_id=7, guard=""):
    from src import prompt_builder
    prompt_builder._clear_business_probe_cache()
    old = os.environ.pop(prompt_builder._BUSINESS_API_GUARD_ENV, None)
    if guard:
        os.environ[prompt_builder._BUSINESS_API_GUARD_ENV] = guard
    try:
        with patch("src.domains.mgmt.user.db.get_business_api_url_explicit",
                   return_value=explicit), \
             patch("src.domains.mgmt.user.db.get_business_api_url",
                   return_value=public), \
             patch("src.domains.mgmt.user.db.get_server_base_url",
                   return_value=server), \
             patch("src.domains.mgmt.user.db.get_worker_connect_url",
                   return_value=worker), \
             patch.object(prompt_builder, "_runtime_is_local", return_value=local), \
             patch.object(prompt_builder, "_local_business_base",
                          return_value="http://127.0.0.1:8081"), \
             patch.object(prompt_builder, "_probe_business_api", side_effect=probe) as pr:
            result = prompt_builder._resolve_business_base(runtime_id)
        return result, pr
    finally:
        prompt_builder._clear_business_probe_cache()
        if guard:
            os.environ.pop(prompt_builder._BUSINESS_API_GUARD_ENV, None)
        if old is not None:
            os.environ[prompt_builder._BUSINESS_API_GUARD_ENV] = old


class TestResolveBusinessBaseGuard:
    def test_admin_frontend_explicit_falls_back_to_reachable_business_base(self):
        (url, source), probe = _resolve(lambda u: u == BIZ)
        assert url == BIZ
        assert source == "server_base_url"
        assert probe.call_count == 2

    def test_explicit_admin_frontend_falls_back_to_real_server_base_url_contract(self):
        (url, source), probe = _resolve(
            lambda u: u == BIZ, explicit=ADMIN_FRONT, public=ADMIN_FRONT,
            server=BIZ, worker=BIZ, local=False)
        assert url == BIZ
        assert source == "server_base_url"
        probed = [c.args[0] for c in probe.call_args_list]
        assert probed[0] == ADMIN_FRONT
        assert BIZ in probed

    def test_candidate_chain_keeps_server_base_url_when_public_equals_explicit(self):
        from src import prompt_builder
        with patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=BIZ), \
             patch.object(prompt_builder, "_runtime_is_local", return_value=False), \
             patch.object(prompt_builder, "_local_business_base",
                          return_value="http://127.0.0.1:8081"):
            chain, local = prompt_builder._business_candidate_chain(7, ADMIN_FRONT, BIZ)
        assert local is False
        assert (ADMIN_FRONT, "explicit_config") in chain
        assert (BIZ, "server_base_url") in chain

    def test_all_candidates_unreachable_returns_degraded(self, caplog):
        (url, source), _ = _resolve(lambda u: False, guard="warn")
        assert url == ""
        assert source == "degraded"

    def test_all_candidates_unreachable_logs_alert(self, caplog):
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            (_url, source), _ = _resolve(lambda u: False, guard="warn")
        assert source == "degraded"
        assert "business API injection guard failed" in caplog.text
        assert "Issue #3766" in caplog.text
        assert any(r.levelno == logging.ERROR for r in caplog.records)

    def test_strict_mode_blocks_injection_without_reachable_candidate(self):
        from src import prompt_builder
        with pytest.raises(prompt_builder.BusinessApiGuardError):
            _resolve(lambda u: False, guard="strict")

    def test_guard_off_restores_legacy_explicit_priority(self):
        (url, source), probe = _resolve(lambda u: False, guard="off")
        assert url == ADMIN_FRONT
        assert source == "explicit_config"
        probe.assert_not_called()

    def test_remote_runtime_never_falls_back_to_loopback(self):
        def only_loopback(url):
            return url.startswith("http://127.0.0.1")

        (url, source), probe = _resolve(only_loopback, public=ADMIN_FRONT,
                                        server=ADMIN_FRONT, worker=ADMIN_FRONT,
                                        local=False)
        assert url == ""
        assert source == "degraded"
        probed = [c.args[0] for c in probe.call_args_list]
        assert all(not u.startswith("http://127.0.0.1") for u in probed)

    def test_local_runtime_can_use_loopback_business_port(self):
        (url, source), _probe = _resolve(
            lambda u: u == "http://127.0.0.1:8081", local=True)
        assert url == "http://127.0.0.1:8081"
        assert source == "local_business_port"
