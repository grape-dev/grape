"""审计内核规则：写路由分类、只读 POST 豁免、脱敏与关联摘要。"""
import importlib

from src.kernel.audit.kinds import classify
from src.kernel.audit.mask import mask_body, mask_payload, mask_text, subject_ref
from src.kernel.audit.skip import resolve, resolve_operation


def test_awaiting_input_is_not_query():
    assert classify("POST", "/api/issues/{issue_id}/awaiting-input",
                    "issue_awaiting_input") != "query"


def test_readonly_post_skip_registry():
    assert resolve("plugin_market_validate", "", "", method="POST")
    assert resolve("runtime_events_search_internal", "", "", method="POST")


def test_route_skip_does_not_override_explicit_audited():
    assert resolve("runtime_register", "", "", route="/api/runtime/register", method="POST")
    assert not resolve_operation("runtime_register", "", "")


def test_a2a_base_sha_resolve_is_not_skipped():
    assert not resolve("a2a_base_sha_resolve", "src.domains.runtime.routes.webhook",
                       "a2a_base_sha_resolve_endpoint",
                       route="/api/a2a/base-sha/resolve", method="POST")


def test_mask_payload_redacts_secrets_and_pii():
    masked = mask_payload({
        "password": "secret-value",
        "email": "alice@example.com",
        "body": "private body",
        "user_id": "u-123",
        "client_ip": "203.0.113.9",
    }, hmac_secret=b"audit-test")
    assert masked["password"] == "[REDACTED]"
    assert masked["email"] == "a***@example.com"
    assert "private body" not in str(masked["body"])
    assert masked["user_id"].startswith("enc:v2:")
    assert "u-123" not in str(masked["user_id"])
    assert masked["client_ip"].startswith("enc:v2:")
    assert "203.0.113.9" not in str(masked["client_ip"])


def test_mask_text_and_body_redact_free_text_ip():
    text = mask_text("client 203.0.113.9 called /api")
    assert "203.0.113.9" not in text
    body = mask_body("client 198.51.100.8 called /api")
    assert "198.51.100.8" not in str(body)


def test_subject_ref_is_deterministic_hmac():
    first = subject_ref("User@Example.com", b"secret-a")
    assert first == subject_ref("user@example.com", b"secret-a")
    assert first != subject_ref("user@example.com", b"secret-b")


def test_bad_numeric_env_falls_back_without_import_error(monkeypatch):
    from src.kernel.audit import config

    monkeypatch.setenv("GRAPE_AUDIT_REQUEST_CAPTURE_BYTES", "8192bytes")
    reloaded = importlib.reload(config)
    assert reloaded.REQUEST_CAPTURE_BYTES == 8192
