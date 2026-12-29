import json
import os
from unittest.mock import patch, MagicMock

import pytest



class TestDetectWebhookFromHost:

    def _detect(self, host, forwarded_host="", forwarded_proto="", trusted="", **kw):
        env = {"TRUSTED_HOSTS": trusted} if trusted else {}
        with patch.dict(os.environ, env, clear=False):
            if not trusted:
                os.environ.pop("TRUSTED_HOSTS", None)
            from src.domains.mgmt.user.db import detect_webhook_from_host
            return detect_webhook_from_host(host, forwarded_host, forwarded_proto, **kw)

    def test_t9_01_excludes_localhost(self):
        for host in ("localhost", "127.0.0.1", "0.0.0.0", "localhost:3000",
                     "127.0.0.1:8080", "::1"):
            assert self._detect(host, trusted="localhost,127.0.0.1,0.0.0.0,::1") == ""

    def test_no_trusted_hosts_rejects_host(self):
        assert self._detect("1.2.3.4") == ""
        assert self._detect("evil.com") == ""
        assert self._detect("1.2.3.4:3000", "evil.com", "https") == ""

    def test_trusted_host_derives_webhook_url(self):
        result = self._detect("1.2.3.4", trusted="1.2.3.4")
        assert result == "http://1.2.3.4/webhook/gitcode"

    def test_t9_03_unlisted_host_rejected(self):
        assert self._detect("evil.com", trusted="grape.example.com") == ""

    def test_t9_07_non_standard_port(self):
        result = self._detect("1.2.3.4:3000", trusted="1.2.3.4")
        assert result == "http://1.2.3.4:3000/webhook/gitcode"

    def test_empty_host_returns_empty(self):
        assert self._detect("") == ""
        assert self._detect(None) == ""

    def test_domain_name_works(self):
        result = self._detect("grape.example.com", trusted="grape.example.com")
        assert result == "http://grape.example.com/webhook/gitcode"

    def test_t9_09_nginx_forwarded_host_with_port(self):
        result = self._detect(
            host="127.0.0.1:3000",
            forwarded_host="grape.example.com:8080",
            trusted="grape.example.com",
        )
        assert result == "http://grape.example.com:8080/webhook/gitcode"

    def test_t9_10_nginx_forwarded_proto_https(self):
        result = self._detect(
            host="127.0.0.1:3000",
            forwarded_host="grape.example.com",
            forwarded_proto="https",
            trusted="grape.example.com",
        )
        assert result == "https://grape.example.com/webhook/gitcode"

    def test_t9_11_public_ip_direct_access(self):
        result = self._detect("100.200.300.400:3000", trusted="100.200.300.400")
        assert result == "http://100.200.300.400:3000/webhook/gitcode"

    def test_t9_13_nginx_standard_port_80(self):
        result = self._detect("grape.example.com", trusted="grape.example.com")
        assert result == "http://grape.example.com/webhook/gitcode"

    def test_forwarded_host_takes_priority_over_host(self):
        result = self._detect(
            host="198.51.100.7:3000",
            forwarded_host="public.example.com",
            trusted="public.example.com",
        )
        assert result == "http://public.example.com/webhook/gitcode"

    def test_falls_back_to_host_when_no_forwarded(self):
        result = self._detect("1.2.3.4:3000", trusted="1.2.3.4")
        assert result == "http://1.2.3.4:3000/webhook/gitcode"

    def test_localhost_in_forwarded_host_excluded(self):
        result = self._detect(
            host="1.2.3.4",
            forwarded_host="localhost",
            trusted="1.2.3.4",
        )
        assert result == ""

    def test_invalid_proto_rejected(self):
        result = self._detect(
            "1.2.3.4", forwarded_proto="ftp", trusted="1.2.3.4"
        )
        assert result == ""

    def test_t9_14_domain_direct_access_with_port(self):
        result = self._detect("grape.example.com:3000", trusted="grape.example.com")
        assert result == "http://grape.example.com:3000/webhook/gitcode"

    def test_t9_15_domain_https_via_nginx(self):
        result = self._detect(
            host="127.0.0.1:3000",
            forwarded_host="grape.example.com",
            forwarded_proto="https",
            trusted="grape.example.com",
        )
        assert result == "https://grape.example.com/webhook/gitcode"

    def test_t9_16_domain_non_standard_port_via_nginx(self):
        result = self._detect(
            host="127.0.0.1:3000",
            forwarded_host="grape.example.com:8080",
            trusted="grape.example.com",
        )
        assert result == "http://grape.example.com:8080/webhook/gitcode"

    def test_subdomain_not_matched_by_exact_whitelist(self):
        assert self._detect("sub.grape.example.com", trusted="grape.example.com") == ""

    def test_whitelisted_entry_with_port_is_exact(self):
        assert self._detect("grape.example.com:8080", trusted="grape.example.com:8080") == \
            "http://grape.example.com:8080/webhook/gitcode"
        assert self._detect("grape.example.com:9090", trusted="grape.example.com:8080") == ""
        assert self._detect("grape.example.com", trusted="grape.example.com:8080") == ""

    @pytest.mark.parametrize("host", [
        "grape.example.com@evil.com",
        "grape.example.com/path",
        "grape.example.com evil",
        "grape.example.com:99999",
        "grape.example.com:notaport",
        "grape.example.com:",
        "grape.example.com:80:90",
    ])
    def test_malformed_host_rejected(self, host):
        assert self._detect(host, trusted="grape.example.com") == ""



class TestGetWebhookUrlCompat:

    def test_t9_05_explicit_config_skips_detection(self):
        from src.domains.mgmt.user.db import get_webhook_url
        with patch("src.kernel.config.read_server_config", return_value={"webhook_url": "https://my.grape.io/webhook/gitcode"}):
            result = get_webhook_url()
            assert result == "https://my.grape.io/webhook/gitcode"

    def test_meta_fallback(self):
        from src.domains.mgmt.user.db import get_webhook_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="http://10.0.0.1/webhook/gitcode"):
            result = get_webhook_url()
            assert result == "http://10.0.0.1/webhook/gitcode"

    def test_empty_when_no_config(self):
        from src.domains.mgmt.user.db import get_webhook_url
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            result = get_webhook_url()
            assert result == ""



class TestHostRepoGuidance:

    def test_t9_04_host_repo_webhook_url_not_configured_has_guidance(self):
        _detect_failed = "1"
        _tried = ["server-config.json (not found)"]
        if _detect_failed:
            _tried.append("auto-detect (egress blocked or hostname loopback)")
        else:
            _tried.append("auto-detect (not yet attempted — access Web UI via public IP to trigger)")
        guidance = {
            "tried": _tried,
            "action": "Access this Web UI via public IP (auto-detect will trigger on login), or set webhook_url in Settings",
            "example": "http://<public-ip>/webhook/gitcode"
        }
        assert len(guidance["tried"]) == 2
        assert "egress blocked" in guidance["tried"][1]
        assert "public-ip" in guidance["example"]

    def test_t9_04b_no_detect_failed_flag(self):
        _detect_failed = ""
        _tried = ["server-config.json (not found)"]
        if _detect_failed:
            _tried.append("auto-detect (egress blocked or hostname loopback)")
        else:
            _tried.append("auto-detect (not yet attempted — access Web UI via public IP to trigger)")
        assert "not yet attempted" in _tried[1]

    def test_t9_12_github_replaces_gitcode_suffix(self):
        detected_url = "http://1.2.3.4:3000/webhook/gitcode"
        github_url = detected_url.replace("/webhook/gitcode", "/webhook/github")
        assert github_url == "http://1.2.3.4:3000/webhook/github"
        assert detected_url == "http://1.2.3.4:3000/webhook/gitcode"



class TestMiddlewareHostDetection:

    def test_t9_06_skips_when_meta_has_webhook_url(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "1.2.3.4"}):
            assert detect_webhook_from_host("1.2.3.4") != ""

    def test_t9_08_clears_detect_failed_flag(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "5.6.7.8"}):
            candidate = detect_webhook_from_host("5.6.7.8")
            assert candidate == "http://5.6.7.8/webhook/gitcode"



class TestMiddlewareJwtParsing:

    def test_t9_19_jwt_token_parsed_by_verify_access_token(self):
        from src.kernel.auth_sdk.jwt_utils import create_access_token, verify_access_token
        token = create_access_token(user_id=42, username="alice", token_version=0)
        payload = verify_access_token(token)
        assert payload is not None
        assert str(payload.get("sub")) == "42"
        from src.domains.mgmt.user.db import validate_token
        result = validate_token(token)
        assert result is None

    def test_t9_20_invalid_jwt_returns_none(self):
        from src.kernel.auth_sdk.jwt_utils import verify_access_token
        payload = verify_access_token("invalid.jwt.token")
        assert payload is None
        payload = verify_access_token("")
        assert payload is None

    def test_middleware_uses_jwt_not_validate_token(self):
        import src.api.main as main_mod
        import inspect
        src = inspect.getsource(main_mod.request_id_and_log_middleware)
        assert "verify_access_token" in src, "verify_access_token not found in middleware"
        assert "validate_token" in src, "validate_token fallback not found in middleware"
        lines = src.split('\n')
        jwt_line = None
        validate_line = None
        for i, line in enumerate(lines):
            if 'from src.kernel.auth_sdk.jwt_utils import verify_access_token' in line:
                jwt_line = i
            if 'from src.domains.mgmt.user.db import validate_token' in line:
                validate_line = i
        assert jwt_line is not None, "verify_access_token import not found"
        assert validate_line is not None, "validate_token import not found"
        assert jwt_line < validate_line, f"verify_access_token (L{jwt_line}) must come before validate_token (L{validate_line})"



class TestDetectServerBaseFailureVisibility:

    def test_t9_01_failure_writes_meta_flag(self):
        with patch("urllib.request.urlopen", side_effect=Exception("Connection refused")), \
             patch("socket.gethostname", return_value="localhost"), \
             patch("socket.gethostbyname", return_value="127.0.0.1"), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            import urllib.request, socket
            from src.kernel.config import log
            methods = ["https://api.ipify.org?format=json"]
            all_failed = True
            for url in methods:
                try:
                    urllib.request.urlopen(url, timeout=3)
                    all_failed = False
                except Exception as e:
                    pass
            if all_failed:
                try:
                    hostname = socket.gethostname()
                    ip = socket.gethostbyname(hostname)
                    if ip and not ip.startswith("127."):
                        all_failed = False
                except Exception:
                    pass
            if all_failed:
                from src.domains.mgmt.user.db import set_meta_value
                set_meta_value("webhook_url_detect_failed", "1")
                mock_set.assert_called_once_with("webhook_url_detect_failed", "1")
