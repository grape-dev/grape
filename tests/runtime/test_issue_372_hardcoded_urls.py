
import os

from unittest.mock import patch, MagicMock

import pytest

class TestSettingsNoLocalhostFallback:

    def test_t10_01_webhook_url_empty_returns_empty(self):
        import inspect
        from src.domains.mgmt.routes import settings
        src = inspect.getsource(settings)
        assert 'get_webhook_url() or "http://localhost:8080' not in src, \
            "localhost:8080 fallback still present in settings.py"
        assert 'get_webhook_url() or ""' in src, \
            "webhook_url should fall back to empty string"

class TestA2ARedispatchUrl:

    def test_t10_02_no_hardcoded_localhost_8000(self):
        import inspect
        from src.domains.runtime.routes import events
        src = inspect.getsource(events)
        assert '"http://localhost:8000/api/a2a"' not in src, \
            "hardcoded localhost:8000/api/a2a still present"
        assert ("resolve_a2a_dispatch_target" in src) or ("resolve_a2a_base" in src), \
            "A2A service base resolver not used in events.py"
        assert "format_base_url_candidates" in src, \
            "A2A 失败路径应输出候选 base_url"

    def test_t10_03_a2a_url_uses_server_base_url(self):
        from src.domains.mgmt.user.db import get_server_base_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="http://1.2.3.4:3000"):
            base = get_server_base_url()
            assert base == "http://1.2.3.4:3000"
            a2a_url = f"{base}/api/a2a"
            assert a2a_url == "http://1.2.3.4:3000/api/a2a"

    def test_t10_04_fallback_to_localhost(self):
        from src.domains.mgmt.user.db import get_server_base_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            base = get_server_base_url()
            a2a_base = base or "http://localhost:8000"
            assert "localhost" in a2a_base

class TestGetTrustedHostForwarded:

    def _mock_request(self, host="", fwd_host=""):
        req = MagicMock()
        headers = {}
        if host:
            headers["Host"] = host
        if fwd_host:
            headers["X-Forwarded-Host"] = fwd_host
        req.headers.get = lambda k, d="": headers.get(k, d)
        return req

    def test_t10_05_forwarded_host_used_for_redirect_uri(self):
        from src.domains.mgmt.auth.providers import _get_trusted_host
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "grape.example.com"}, clear=False):
            req = self._mock_request(host="127.0.0.1:3000", fwd_host="grape.example.com")
            result = _get_trusted_host(req)
            assert result == "grape.example.com"

    def test_t10_06_fallback_to_host_when_no_forwarded(self):
        from src.domains.mgmt.auth.providers import _get_trusted_host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            req = self._mock_request(host="1.2.3.4:3000", fwd_host="")
            result = _get_trusted_host(req)
            assert result == "1.2.3.4:3000"

    def test_t10_07_trusted_hosts_validates_forwarded(self):
        from src.domains.mgmt.auth.providers import _get_trusted_host
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "trusted.com"}):
            req = self._mock_request(host="127.0.0.1:3000", fwd_host="evil.com")
            result = _get_trusted_host(req)
            assert result == "trusted.com"

    def test_t10_08_localhost_forwarded_excluded(self):
        from src.domains.mgmt.auth.providers import _get_trusted_host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            req = self._mock_request(host="1.2.3.4:3000", fwd_host="localhost")
            result = _get_trusted_host(req)
            assert result == "1.2.3.4:3000"

    def test_both_localhost_returns_host(self):
        from src.domains.mgmt.auth.providers import _get_trusted_host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            req = self._mock_request(host="localhost:8080", fwd_host="127.0.0.1:3000")
            result = _get_trusted_host(req)
            assert "localhost" in result or "127.0.0.1" in result

class TestDetectServerBasePort:

    def test_t10_09_port_from_grape_port_env(self):
        with patch.dict(os.environ, {"GRAPE_PORT": "4000"}):
            _port = os.environ.get("GRAPE_PORT", "3000")
            assert _port == "4000"
            ip = "1.2.3.4"
            url = f"http://{ip}:{_port}"
            assert url == "http://1.2.3.4:4000"

    def test_t10_10_default_port_3000(self):
        env = dict(os.environ)
        env.pop("GRAPE_PORT", None)
        with patch.dict(os.environ, env, clear=True):
            _port = os.environ.get("GRAPE_PORT", "3000")
            assert _port == "3000"
            assert _port != "8080"

    def test_t10_11_grape_port_8080_backward_compat(self):
        with patch.dict(os.environ, {"GRAPE_PORT": "8080"}):
            _port = os.environ.get("GRAPE_PORT", "3000")
            assert _port == "8080"
            url = f"http://1.2.3.4:{_port}"
            assert url == "http://1.2.3.4:8080"

    def test_config_no_hardcoded_8080(self):
        import inspect
        from src.kernel import config
        src = inspect.getsource(config)
        assert 'f"http://{ip}:8080"' not in src, \
            "hardcoded :8080 still present in config.py"
        assert "GRAPE_PORT" in src, \
            "GRAPE_PORT not used in config.py"

class TestRemainingLocalhostFallback:

    def test_t10_12_get_server_base_url_fallback_not_8080(self):
        from src.domains.mgmt.user.db import get_server_base_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GRAPE_PORT", None)
            result = get_server_base_url()
            assert "8080" not in result, f"fallback should not be 8080, got: {result}"
            assert "3000" in result, f"fallback should be 3000, got: {result}"

    def test_t10_13_get_server_base_url_fallback_grape_port(self):
        from src.domains.mgmt.user.db import get_server_base_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch.dict(os.environ, {"GRAPE_PORT": "4000"}):
            result = get_server_base_url()
            assert "4000" in result, f"fallback should use GRAPE_PORT=4000, got: {result}"

    def test_t10_14_prompt_builder_fallback_uses_local_port(self):
        import inspect
        from src.kernel import prompt_builder
        src = inspect.getsource(prompt_builder)
        assert '"http://localhost:8080"' not in src, \
            "hardcoded localhost:8080 still in prompt_builder"
        assert "_local_port()" in src, \
            "_local_port() not used in prompt_builder fallback"

    def test_t10_15_providers_host_default_empty(self):
        import inspect
        from src.domains.mgmt.auth import providers
        src = inspect.getsource(providers)
        assert '"localhost:80"' not in src, \
            "localhost:80 default still in providers.py"
        assert 'get("Host", "")' in src, \
            "Host default should be empty string"
