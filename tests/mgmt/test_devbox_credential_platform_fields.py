import base64 as _b64
import json
import os
import uuid

os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      _b64.urlsafe_b64encode(bytes(range(32))).decode())

import pytest
from fastapi import HTTPException


@pytest.fixture()
def devbox_enabled():
    from src.domains.runtime.agents.sandbox import backends as _b
    orig = os.environ.get("GRAPESANDBOX_DISABLED_PLATFORMS")
    os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = ""
    _b.reload_registries()
    yield
    if orig is None:
        os.environ.pop("GRAPESANDBOX_DISABLED_PLATFORMS", None)
    else:
        os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = orig
    _b.reload_registries()


def _user():
    return {"id": 9901, "username": "dbx-cred-tester", "role": "user"}


def _body(name, **kw):
    from src.domains.mgmt.routes.settings import RuntimeCredBody
    base = {"name": name, "scope": "user", "cred_type": "sandbox", "platform": "devbox"}
    base.update(kw)
    return RuntimeCredBody(**base)


def _provider_extra(cred_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT extra_config, platform FROM grape_t_sandbox_provider_config "
            "WHERE runtime_credential_id=?", (cred_id,))
        row = c.fetchone()
    if not row:
        return {}, None
    raw = row[0]
    extra = json.loads(raw) if isinstance(raw, str) else (raw or {})
    return (extra or {}), row[1]


def _cleanup(cred_id, name):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?", (cred_id,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        db.commit()


class TestDevboxCredentialPlatformFields:

    def test_devbox_gateway_url_optional_succeeds(self, devbox_enabled):
        from src.domains.mgmt.routes.settings import create_runtime_credential
        name = f"dbx-noopt-{uuid.uuid4().hex[:6]}"
        resp = create_runtime_credential(
            _body(name, platform_endpoint="https://devbox.example.com"),
            user=_user())
        try:
            assert str(resp.get("token") or "").startswith("rta_")
            extra, platform = _provider_extra(resp["id"])
            assert platform == "devbox"
            assert extra == {}, "empty extra_config must be stored as-is, no defaults"
        finally:
            _cleanup(resp["id"], name)

    def test_devbox_extra_config_lands_in_provider_row(self, devbox_enabled):
        from src.domains.mgmt.routes.settings import create_runtime_credential
        name = f"dbx-ok-{uuid.uuid4().hex[:6]}"
        resp = create_runtime_credential(
            _body(name,
                  platform_endpoint="https://devbox.example.com",
                  platform_api_key="sk-dbx-test",
                  platform_extra_config={
                      "relay_key_id": "rk-fields-test",
                      "gateway_url": "https://t1-12345.devbox-s2.hwtunnel.com",
                      "gateway_ip": "10.0.0.9",
                      "gateway_skip_tls_verify": True,
                  }),
            user=_user())
        try:
            assert str(resp.get("token") or "").startswith("rta_")
            extra, platform = _provider_extra(resp["id"])
            assert platform == "devbox"
            assert extra.get("gateway_url") == "https://t1-12345.devbox-s2.hwtunnel.com"
            assert extra.get("gateway_ip") == "10.0.0.9"
            assert extra.get("gateway_skip_tls_verify") is True
            assert "ssl_cert" not in extra
        finally:
            _cleanup(resp["id"], name)

    def test_cubesandbox_cert_lands_as_ssl_cert_content(self, devbox_enabled):
        from src.domains.mgmt.routes.settings import create_runtime_credential
        name = f"cube-cert-{uuid.uuid4().hex[:6]}"
        pem = "-----BEGIN CERTIFICATE-----\nMIIB...\n-----END CERTIFICATE-----"
        resp = create_runtime_credential(
            _body(name, platform="cubesandbox",
                  platform_endpoint="https://cube.example.com",
                  platform_extra_config={"ssl_cert_content": pem, "bogus": "x"}),
            user=_user())
        try:
            extra, platform = _provider_extra(resp["id"])
            assert platform == "cubesandbox"
            assert extra.get("ssl_cert_content") == pem
            assert "bogus" not in extra, "unknown extra_config key must be filtered by adapter"
            assert "ssl_cert" not in extra
        finally:
            _cleanup(resp["id"], name)

    def test_devbox_relay_key_archive_survives_validation(self, devbox_enabled):
        from src.domains.mgmt.routes.settings import create_runtime_credential
        from src.domains.runtime.public import get_adapter
        adapter = get_adapter("devbox")
        assert adapter is not None, "devbox adapter must be registered"
        out = adapter.validate_extra_config(
            {"relay_key_id": "k-123", "relay_key_name": "grape-u-20261202",
             "gateway_url": "https://t1-1.devbox-s2.hwtunnel.com", "bogus": "x"})
        assert out.get("relay_key_id") == "k-123"
        assert out.get("relay_key_name") == "grape-u-20261202"
        assert "bogus" not in out
        name = f"dbx-relay-{uuid.uuid4().hex[:6]}"
        resp = create_runtime_credential(
            _body(name,
                  platform_endpoint="https://devbox.example.com",
                  platform_api_key="sk-dbx-relay",
                  platform_extra_config={"relay_key_id": "k-456",
                                         "relay_key_name": "grape-relay-test"}),
            user=_user())
        try:
            extra, platform = _provider_extra(resp["id"])
            assert platform == "devbox"
            assert extra.get("relay_key_id") == "k-456"
            assert extra.get("relay_key_name") == "grape-relay-test"
        finally:
            _cleanup(resp["id"], name)

    def test_revoke_relay_cleanup_owner_passthrough_signature(self):
        import inspect
        from src.domains.mgmt.routes import settings as _s, devbox as _d
        sig = inspect.signature(_d.revoke_relay_key_for_credential)
        assert "owner_name" in sig.parameters
        impl_src = inspect.getsource(_s._revoke_runtime_credential_impl)
        assert "_row_owner_name" in impl_src, "impl must capture owner before purge"
        for frag in ("_sb_revoke_cleanup(cid, _row_owner_name)",):
            assert frag in impl_src
        cleanup_src = inspect.getsource(_s._sb_revoke_cleanup)
        assert "revoke_relay_key_for_credential(cid, owner_name)" in cleanup_src
        assert "runtime_credential_owner_name" in inspect.getsource(_d._owner_aks_for_cleanup)

    def test_relay_delete_key_uses_delete_verb(self, monkeypatch):
        from src.domains.mgmt.routes import devbox as _d
        calls = []
        def _fake(method, path, ak, sk, body=None):
            calls.append((method, path))
            return {}
        monkeypatch.setattr(_d, "_relay_request", _fake)
        assert _d._relay_delete_key("AK", "SK", "kid-1") is True
        assert calls == [("DELETE", "/open-api-public/v1/relay/api-keys/kid-1")], calls

    def test_devbox_409_gate_reads_runtime_domain(self, devbox_enabled):
        import inspect
        from src.domains.mgmt.routes.devbox import (
            _existing_auto_credential, _existing_auto_credential_info, _owner_aks_for_cleanup)
        from src.domains.mgmt.routes.settings import create_runtime_credential
        assert "session_manager" not in inspect.getsource(_owner_aks_for_cleanup)
        gate_src = inspect.getsource(_existing_auto_credential_info)
        assert "active_sandbox_credential_ids" in gate_src, "gate must read via runtime.public"
        assert "FROM runtime_credentials" not in gate_src, "gate must not query runtime_credentials directly"
        assert "_existing_auto_credential_info(owner_name)[0]" in inspect.getsource(_existing_auto_credential), \
            "409 gate must delegate to the unique implementation, not re-implement the query"
        name_manual = f"dbx-manual-{uuid.uuid4().hex[:6]}"
        resp_m = create_runtime_credential(
            _body(name_manual, platform_endpoint="https://devbox.example.com",
                  platform_api_key="sk-legacy",
                  platform_extra_config={"relay_key_id": "rk-legacy"}), user=_user())
        try:
            from src.kernel.session_manager import db as _db, db_lock as _db_lock
            with _db_lock:
                _c = _db.cursor()
                _c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config='{}' "
                           "WHERE runtime_credential_id=?", (resp_m["id"],))
                _db.commit()
            assert _existing_auto_credential(_user()["username"]) is None, \
                "manual devbox credential (no relay archive) must not trip the gate"
        finally:
            _cleanup(resp_m["id"], name_manual)
        name_auto = f"dbx-auto-{uuid.uuid4().hex[:6]}"
        resp_a = create_runtime_credential(
            _body(name_auto, platform_endpoint="https://devbox.example.com",
                  platform_api_key="sk-auto",
                  platform_extra_config={"relay_key_id": "k-gate", "relay_key_name": name_auto}),
            user=_user())
        try:
            hit = _existing_auto_credential(_user()["username"])
            assert hit == resp_a["id"], "auto credential (relay archive) must trip the gate"
        finally:
            _cleanup(resp_a["id"], name_auto)
        assert _existing_auto_credential(_user()["username"]) is None, "gate must open after revoke"

    def test_devbox_bool_wrong_type_rejected(self, devbox_enabled):
        from src.domains.mgmt.routes.settings import create_runtime_credential
        name = f"dbx-bool-{uuid.uuid4().hex[:6]}"
        with pytest.raises(HTTPException) as ei:
            create_runtime_credential(
                _body(name,
                      platform_endpoint="https://devbox.example.com",
                      platform_extra_config={
                          "gateway_url": "https://t1-1.devbox-s2.hwtunnel.com",
                          "gateway_skip_tls_verify": "yes",
                      }),
                user=_user())
        assert ei.value.status_code == 400
