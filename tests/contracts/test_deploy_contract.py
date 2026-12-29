import os
from unittest.mock import patch, MagicMock

import pytest


class TestC2TrustedHosts:
    def test_c2_no_forwarded_host_without_whitelist(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            r = detect_webhook_from_host("1.2.3.4:3000", "evil.com", "http")
            assert r == "http://1.2.3.4:3000/webhook/gitcode", \
                "C2: X-Forwarded-Host 在未设白名单时被采信（伪造风险）"

    def test_c2c_known_proto_gap(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            r = detect_webhook_from_host("1.2.3.4:3000", "evil.com", "https")
            assert r == "https://1.2.3.4:3000/webhook/gitcode"

    def test_c2b_whitelist_enables_forwarded_host(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "example.com"}):
            r = detect_webhook_from_host("internal:3000", "x.example.com", "https")
            assert r == "https://x.example.com/webhook/gitcode"
            r2 = detect_webhook_from_host("internal:3000", "evil.com", "https")
            assert r2 == "", "C2b: 白名单外 forwarded host 应被拒绝"


class TestC3AdminDefaultPassword:
    def test_c3_default_password_admin123(self):
        from src.domains.mgmt.admin import db as admin_db
        src_text = _read_src(admin_db.__file__)
        assert 'DEFAULT_ADMIN_PASSWORD = "admin123"' in src_text, \
            "C3: 默认密码常量不在（行为变更？更新契约）"

    def test_c3b_env_overrides_default(self):
        import src.api.db_setup as ds
        src_text = _read_src(ds.__file__)
        assert 'os.environ.get("GRAPE_ADMIN_PASSWORD") or _DEFAULT_ADMIN_PASSWORD' in src_text, \
            "C3b: env 优先序被改（行为变更？更新契约）"


class TestC4EmailDegradation:
    def test_c4_send_code_degrades_gracefully(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.grape_auth import register_send_code
        from src.domains.mgmt.auth import email_service
        body = MagicMock()
        body.email = "u@example.com"
        body.username = "alice"
        request = MagicMock()
        with patch.object(email_service, "is_email_configured", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth._get_client_ip", return_value="1.2.3.4"):
            with pytest.raises(HTTPException) as ei:
                register_send_code(body, request)
        assert ei.value.status_code == 503
        assert ei.value.detail.get("error_code") == "EMAIL_NOT_CONFIGURED"
        assert "not configured" in ei.value.detail.get("message", "").lower()

    def test_c4b_verify_creates_account_without_email(self):
        from src.domains.mgmt.routes import grape_auth
        src_text = _read_src(grape_auth.__file__)
        assert "email_configured = is_email_configured()" in src_text


class TestC5InstallScriptServer:
    def test_c5_placeholder_server_in_script(self):
        import pathlib
        p = pathlib.Path(__file__).parent.parent.parent / "scripts" / "install-worker.sh"
        assert p.is_file(), "C5: install-worker.sh 丢失"
        content = p.read_text(encoding="utf-8")
        assert 'SERVER="https://grape.example.com"' in content

    def test_c5b_ui_command_injects_real_server(self):
        import pathlib, inspect
        rt = __import__("src.domains.runtime.routes.runtime", fromlist=["runtime_engine_onboarding"])
        src = inspect.getsource(rt.runtime_engine_onboarding)
        assert "--server {base}" in src or "--server' +" in src or "--server " in src, \
            "C5b: 生成的安装命令缺 --server 显式代入"


def _read_src(path) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()
