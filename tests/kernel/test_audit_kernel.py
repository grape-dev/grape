"""审计内核规则：写路由分类、只读 POST 豁免、脱敏与关联摘要。"""
import importlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.kernel.audit.kinds import classify
from src.kernel.audit.mask import mask_body, mask_payload, mask_text, subject_ref
from src.kernel.audit.middleware import AuditMiddleware, build_route_map
from src.kernel.audit.model import Actor
from src.kernel.audit.skip import resolve, resolve_operation


def test_awaiting_input_is_not_query():
    assert classify("POST", "/api/issues/{issue_id}/awaiting-input",
                    "issue_awaiting_input") != "query"


def test_readonly_post_skip_registry():
    assert resolve("plugin_market_validate", "", "", method="POST")
    assert resolve("runtime_events_search_internal", "", "", method="POST")


class _Writer:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


def _audited_post(path, payload):
    app = FastAPI()

    @app.post(path)
    async def handler(body: dict):
        return {"ok": True}

    writer = _Writer()
    app.add_middleware(
        AuditMiddleware,
        writer=writer,
        route_map=build_route_map(app),
        actor_resolver=lambda scope: Actor(id="", type="system"),
        repo_key_resolver=lambda scope: "",
        domain_resolver=lambda scope: "insight",
    )
    with TestClient(app) as client:
        response = client.post(path, json=payload)
    assert response.status_code == 200
    assert len(writer.events) == 1
    return writer.events[0]


def test_data_plane_ingest_body_not_captured():
    payload = {
        "records": [{"msg": "Bearer tk_hidden alice@example.com"}],
        "device_id": "dev-secret-123",
        "props": {"email": "alice@example.com", "secret": "tok-hidden"},
    }
    for path in ("/api/obs/logs/ingest", "/api/track/collect", "/api/runtime/traces"):
        event = _audited_post(path, payload)
        detail = event.detail or {}
        assert "req" not in detail and "resp" not in detail
        blob = json.dumps(detail, ensure_ascii=False, default=str)
        assert "tk_hidden" not in blob
        assert "alice@example.com" not in blob
        assert "dev-secret-123" not in blob


def test_regular_write_body_is_captured_and_masked():
    event = _audited_post("/api/normal-write", {
        "password": "secret-password",
        "title": "hello",
    })
    detail = event.detail or {}
    assert detail.get("req")
    blob = json.dumps(detail, ensure_ascii=False, default=str)
    assert "secret-password" not in blob


def test_write_routes_are_not_skipped():
    assert not resolve("runtime_register", "", "", route="/api/runtime/register", method="POST")
    assert not resolve("", "", "", route="/api/runtime/heartbeat", method="POST")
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
        "msg": "Bearer tk_hidden mail alice@example.com",
        "props": {"email": "alice@example.com"},
        "device_id": "dev-secret-123",
        "user_id": "u-123",
        "client_ip": "203.0.113.9",
    }, hmac_secret=b"audit-test")
    assert masked["password"] == "[REDACTED]"
    assert masked["email"] == "a***@example.com"
    assert "private body" not in str(masked["body"])
    assert "tk_hidden" not in str(masked["msg"])
    assert "alice@example.com" not in str(masked["props"])
    assert "dev-secret-123" not in str(masked["device_id"])
    assert masked["user_id"].startswith("enc:v2:")
    assert "u-123" not in str(masked["user_id"])
    assert masked["client_ip"].startswith("enc:v2:")
    assert "203.0.113.9" not in str(masked["client_ip"])


def test_ip_mask_and_pseudonym_ref():
    from src.kernel.audit.privacy import ip_ref, mask_ip

    assert mask_ip("203.0.113.9") == "203.0.113.*"
    assert mask_ip("2001:db8:abcd:1234::1") == "2001:0db8:abcd::/48"
    assert mask_ip("203.0.113.*") == "203.0.113.*"
    ref = ip_ref("203.0.113.9")
    assert ref and len(ref) == 32
    assert ref == ip_ref("203.0.113.9")
    assert "203.0.113.9" not in ref


def test_ip_mask_derives_groups_from_prefix(monkeypatch):
    from src.kernel.audit import privacy

    monkeypatch.setattr(privacy, "IPV4_MASK_PREFIX", 32)
    monkeypatch.setattr(privacy, "IPV6_MASK_PREFIX", 64)
    assert privacy.mask_ip("203.0.113.9") == "203.0.113.9"
    assert privacy.mask_ip("2001:db8:abcd:1234::1") == "2001:0db8:abcd:1234::/64"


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
