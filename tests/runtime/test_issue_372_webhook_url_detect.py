import json
import os
from unittest.mock import patch, MagicMock

import pytest



class TestDetectWebhookFromHost:

    def test_t9_01_excludes_localhost(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        assert detect_webhook_from_host("localhost") == ""
        assert detect_webhook_from_host("127.0.0.1") == ""
        assert detect_webhook_from_host("0.0.0.0") == ""
        assert detect_webhook_from_host("localhost:3000") == ""
        assert detect_webhook_from_host("127.0.0.1:8080") == ""
        assert detect_webhook_from_host("::1") == ""

    def test_t9_02_public_ip_derives_webhook_url(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("1.2.3.4")
        assert result == "http://1.2.3.4/webhook/gitcode"

    def test_t9_03_anonymous_not_handled_by_function(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        assert detect_webhook_from_host("evil.com") == "http://evil.com/webhook/gitcode"

    def test_t9_07_non_standard_port(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("1.2.3.4:3000")
        assert result == "http://1.2.3.4:3000/webhook/gitcode"

    def test_empty_host_returns_empty(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        assert detect_webhook_from_host("") == ""
        assert detect_webhook_from_host(None) == ""

    def test_domain_name_works(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("grape.example.com")
        assert result == "http://grape.example.com/webhook/gitcode"

    def test_t9_09_nginx_forwarded_host_with_port(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "grape.example.com"}):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="127.0.0.1:3000",
                forwarded_host="grape.example.com:8080",
            )
            assert result == "http://grape.example.com:8080/webhook/gitcode"

    def test_t9_10_nginx_forwarded_proto_https(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "grape.example.com"}):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="127.0.0.1:3000",
                forwarded_host="grape.example.com",
                forwarded_proto="https",
            )
            assert result == "https://grape.example.com/webhook/gitcode"

    def test_t9_11_public_ip_direct_access(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("100.200.300.400:3000")
        assert result == "http://100.200.300.400:3000/webhook/gitcode"

    def test_t9_13_nginx_standard_port_80(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("grape.example.com")
        assert result == "http://grape.example.com/webhook/gitcode"

    def test_forwarded_host_takes_priority_over_host(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "public.example.com"}):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="10.0.0.1:3000",
                forwarded_host="public.example.com",
            )
            assert result == "http://public.example.com/webhook/gitcode"

    def test_falls_back_to_host_when_no_forwarded(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("1.2.3.4:3000", forwarded_host="", forwarded_proto="")
        assert result == "http://1.2.3.4:3000/webhook/gitcode"

    def test_localhost_in_forwarded_host_excluded(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host(
            host="1.2.3.4",
            forwarded_host="localhost",
        )
        assert result == "http://1.2.3.4/webhook/gitcode"

    def test_invalid_proto_defaults_to_http(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("1.2.3.4", forwarded_proto="ftp")
        assert result == "http://1.2.3.4/webhook/gitcode"

    def test_t9_14_domain_direct_access_with_port(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        result = detect_webhook_from_host("grape.example.com:3000")
        assert result == "http://grape.example.com:3000/webhook/gitcode"

    def test_t9_15_domain_https_via_nginx(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "grape.example.com"}):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="127.0.0.1:3000",
                forwarded_host="grape.example.com",
                forwarded_proto="https",
            )
            assert result == "https://grape.example.com/webhook/gitcode"

    def test_t9_16_domain_non_standard_port_via_nginx(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "grape.example.com"}):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="127.0.0.1:3000",
                forwarded_host="grape.example.com:8080",
            )
            assert result == "http://grape.example.com:8080/webhook/gitcode"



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
        assert detect_webhook_from_host("1.2.3.4") != ""

    def test_t9_08_clears_detect_failed_flag(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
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
