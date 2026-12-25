import json

import pytest
from fastapi import HTTPException


def _user():
    return {"id": "u-dbx-1", "username": "dbx-tester", "role": "user"}


class _RelayMock:

    def __init__(self, mint_result=None, fail_mint=False):
        self.calls = []
        self.mint_result = mint_result or {
            "api_key": "devbox_testkey123", "id": "rk-1",
            "name": "grape-x", "mask": "devbox_te..."}
        self.fail_mint = fail_mint

    def __call__(self, method, path, ak, sk, body=None):
        self.calls.append((method, path))
        if self.fail_mint:
            raise HTTPException(status_code=502, detail={"code": 502, "message": "relay down"})
        if path.endswith("/relay/api-key") and method == "POST":
            return dict(self.mint_result)
        if "/relay/api-keys/" in path:
            return {}
        raise RuntimeError(f"unexpected relay call {method} {path}")


@pytest.fixture()
def devbox_enabled(monkeypatch):
    from src.domains.mgmt.user import db as user_db
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "https://relay.test" if k == "devbox_relay_url" else "")
    yield monkeypatch


class TestDevboxAutoProvision:

    def test_disabled_when_admin_not_configured(self):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db
        orig = user_db.get_meta_value
        user_db.get_meta_value = lambda k: ""
        try:
            with pytest.raises(HTTPException) as ei:
                devbox._relay_base()
            assert ei.value.status_code == 404
            assert devbox.devbox_auto_provision_enabled() is False
        finally:
            user_db.get_meta_value = orig

    def test_limit_one_blocks_before_mint(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        relay = _RelayMock()
        monkeypatch.setattr(devbox, "_relay_request", relay)
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: 42)
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        with pytest.raises(HTTPException) as ei:
            devbox.create_devbox_credential(
                devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert ei.value.status_code == 409
        assert relay.calls == [], "limit rejection must not consume relay quota"

    @pytest.fixture()
    def pool_ok(self, monkeypatch):
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "install_pool_available", lambda: True)
        yield

    def test_status_none_when_no_existing(self, devbox_enabled, monkeypatch, pool_ok):
        from src.domains.mgmt.routes import devbox
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (None, ""))
        r = devbox.devbox_credential_status(user=_user())
        assert r == {"exists": False, "credential": None,
                     "auto_install_available": True}

    def test_status_pool_unavailable_flag(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "install_pool_available",
                            lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (None, ""))
        r = devbox.devbox_credential_status(user=_user())
        assert r["auto_install_available"] is False

    def test_status_returns_brief_without_secret(self, devbox_enabled, monkeypatch, pool_ok):
        from src.domains.mgmt.routes import devbox
        from src.domains.runtime import public as rt_public
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (42, "grape-x-1203"))
        monkeypatch.setattr(rt_public, "read_one_any",
                            lambda name, params=(): ("grape-x", "user"))
        monkeypatch.setattr(devbox, "_provider_validation_for_credential",
                            lambda cid: {"validation_status": "invalid",
                                         "validation_error": "401 Unauthorized",
                                         "effective_state": "blocked_invalid_credential",
                                         "reason": "CREDENTIAL_INVALID"})
        r = devbox.devbox_credential_status(user=_user())
        assert r == {"exists": True, "credential": {
            "id": 42, "name": "grape-x", "scope": "user",
            "relay_key_name": "grape-x-1203",
            "validation_status": "invalid",
            "validation_error": "401 Unauthorized",
            "validation_effective_state": "blocked_invalid_credential",
            "validation_reason": "CREDENTIAL_INVALID"},
            "auto_install_available": True}
        assert "token" not in r["credential"] and "api_key" not in r["credential"]

    def test_status_brief_read_failure_degrades_name(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.runtime import public as rt_public

        def _boom(name, params=()):
            raise RuntimeError("db down")
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (42, "k-name"))
        monkeypatch.setattr(rt_public, "read_one_any", _boom)
        r = devbox.devbox_credential_status(user=_user())
        assert r["exists"] is True
        assert r["credential"]["id"] == 42
        assert r["credential"]["name"] == ""
        assert r["credential"]["relay_key_name"] == "k-name"

    def test_status_disabled_when_admin_not_configured(self, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: 42)
        with pytest.raises(HTTPException) as ei:
            devbox.devbox_credential_status(user=_user())
        assert ei.value.status_code == 404

    def test_quota_exceeded_returns_actionable_409(self, devbox_enabled, monkeypatch):
        import io
        import urllib.request as _ur
        from src.domains.mgmt.routes import devbox

        class _Resp(io.BytesIO):
            pass
        _body = (b'{"result":null,"error_code":"13002",'
                 b'"error_msg":"API key limit exceeded for this scope"}')
        monkeypatch.setattr(_ur, "urlopen",
                            lambda req, timeout=None: _Resp(_body))
        with pytest.raises(HTTPException) as ei:
            devbox._relay_request("POST", "/open-api-public/v1/relay/api-key",
                                  "ak", "sk", body={"name": "x", "scope": "devbox"})
        assert ei.value.status_code == 409
        assert ei.value.detail["reason"] == "credential_quota_exceeded"
        msg = ei.value.detail["message"]
        assert "上限" in msg and "API Key 控制台" in msg
        assert ei.value.detail["console_url"] == \
            "https://devstation.connect.huaweicloud.com/space/devbox/apikey"
        assert "请稍后重试" not in msg

    def test_http_error_with_json_body_maps_error_code(self, devbox_enabled, monkeypatch):
        import io
        import urllib.request as _ur
        import urllib.error as _ue
        from src.domains.mgmt.routes import devbox

        _body = (b'{"result":null,"error_code":"13002",'
                 b'"error_msg":"API key limit exceeded for this scope"}')

        def _raise(req, timeout=None):
            raise _ue.HTTPError(req.full_url, 400, "Bad Request", {},
                                io.BytesIO(_body))

        monkeypatch.setattr(_ur, "urlopen", _raise)
        with pytest.raises(HTTPException) as ei:
            devbox._relay_request("POST", "/open-api-public/v1/relay/api-key",
                                  "ak", "sk", body={"name": "x", "scope": "devbox"})
        assert ei.value.status_code == 409
        assert ei.value.detail["reason"] == "credential_quota_exceeded"
        assert "上限" in ei.value.detail["message"]

    def test_missing_aksk_400(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db

        def _no_cred(uid, provider, kind="", diagnostics=None):
            return None
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(user_db, "get_credential", _no_cred)
        with pytest.raises(HTTPException) as ei:
            devbox.create_devbox_credential(
                devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert ei.value.status_code == 400

    def test_probe_failure_keeps_relay_key_for_explicit_reclaim(self, devbox_enabled, monkeypatch):
        import sys
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import settings
        from src.domains.mgmt.routes import install as _ir
        from src.domains.mgmt import provider_validation as pv
        from src.domains.mgmt.auth import audit as _audit
        import src.kernel.db_registry as db_registry

        relay = _RelayMock()
        monkeypatch.setattr(devbox, "_relay_request", relay)
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(devbox._cred_src, "credential_candidates",
                            lambda *a, **k: [])
        monkeypatch.setattr(settings, "create_runtime_credential",
                            lambda body, user: {"id": 7, "provider_id": "p-7",
                                                "token": "rta_x", "name": "n",
                                                "scope": "user"})
        monkeypatch.setattr(devbox, "_queue_credential_validation",
                            lambda provider_id, credential_id, created_by="": {
                                "status": "pending", "job_id": "job-x",
                                "queued": True, "reason": "queued"})
        monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

        probed = []

        class _BoomAdapter:
            def list_templates(self, cfg):
                probed.append(cfg)
                raise RuntimeError("connect timeout")
        monkeypatch.setitem(sys.modules,
                            "src.domains.runtime.agents.sandbox.backends.devbox",
                            type(sys)("devbox-fake"))
        fake_mod = sys.modules["src.domains.runtime.agents.sandbox.backends.devbox"]
        fake_mod.DevBoxAdapter = _BoomAdapter

        out = devbox.create_devbox_credential(
            devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert out["id"] == 7 and out["validation_status"] == "pending"
        assert probed == [], "探活必须由 Worker 执行，mgmt 不得直连沙箱管理面"
        assert relay.calls == [("POST", "/open-api-public/v1/relay/api-key")], \
            "提交阶段只允许签发一次，不得在 mgmt 侧探活"

        monkeypatch.setattr(_audit, "log_audit", lambda *a, **k: None)

        class _MgmtCursor:
            rowcount = 1

            def execute(self, *a):
                pass

            def fetchone(self):
                return ("pending", 1, 7, "devbox",
                        "https://devbox.example", None,
                        json.dumps({"relay_key_id": "rk-1"}))

        class _MgmtCtx:
            def __enter__(self):
                return _MgmtCursor()

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(db_registry, "cursor_for", lambda *a, **k: _MgmtCtx())
        monkeypatch.setitem(
            pv._CLEANUP_HANDLERS, "devbox",
            lambda credential_id, *, reclaim: {"status": "retained"})

        res = pv.apply_result("p-7", ok=False, error="connect timeout", source="worker")
        assert res["status"] == "invalid"
        assert res.get("relay_cleanup") is None
        assert res.get("relay_key_retained") is True
        assert ("DELETE", "/open-api-public/v1/relay/api-keys/rk-1") not in relay.calls, \
            "invalid 默认不得永久删 relay Key（显式吊销/换发才回收）"

    def test_credential_create_failure_preserves_status(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import settings
        relay = _RelayMock()
        monkeypatch.setattr(devbox, "_relay_request", relay)
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(devbox._cred_src, "credential_candidates",
                            lambda *a, **k: [])

        class _OkAdapter:
            def list_templates(self, cfg):
                return []
        import sys
        monkeypatch.setitem(sys.modules, "src.domains.runtime.agents.sandbox.backends.devbox",
                            type(sys)("devbox-fake"))
        sys.modules["src.domains.runtime.agents.sandbox.backends.devbox"].DevBoxAdapter = _OkAdapter

        def _conflict(*a, **k):
            raise HTTPException(status_code=409, detail={"code": 409, "message": "duplicate"})
        monkeypatch.setattr(settings, "create_runtime_credential", _conflict)

        with pytest.raises(HTTPException) as ei:
            devbox.create_devbox_credential(
                devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert ei.value.status_code == 409
        assert ei.value.detail["message"] == "duplicate"
        assert ("DELETE", "/open-api-public/v1/relay/api-keys/rk-1") in relay.calls, \
            "credential create failure must roll back the minted relay key"

    def test_feature_flag_gated_by_meta(self, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        assert devbox.devbox_auto_provision_enabled() is True


class TestRelayKeyRevoke:

    def test_revoke_recycles_key_with_archive(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        import src.domains.mgmt.routes.devbox as _m
        class _Cur:
            def __init__(self, rows): self._rows = rows; self.i = 0
            def execute(self, *a): pass
            def fetchone(self):
                row = self._rows[self.i] if self.i < len(self._rows) else None
                self.i += 1
                return row
        import src.kernel.session_manager as sm
        rows = [
            ("prov-rk-9", "primary"),
            (json.dumps({"relay_key_id": "rk-9", "relay_key_name": "grape-zjj-1"}),),
            (77, json.dumps({"relay_key_id": "rk-9",
                             "relay_key_name": "grape-zjj-1"})),
        ]
        class _Db:
            def cursor(self): return _Cur(rows)
            def commit(self): pass
        monkeypatch.setattr(sm, "db", _Db(), raising=False)
        monkeypatch.setattr(sm, "db_lock", type("L", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(), raising=False)
        relay = _RelayMock()
        monkeypatch.setattr(_m, "_relay_request", relay)
        monkeypatch.setattr(_m, "_owner_aks_for_cleanup",
                            lambda cid, owner_name="": ("ak", "sk"))
        out = devbox.revoke_relay_key_for_credential(77)
        assert out and out["status"] == "ok"
        assert out["key_name"] == "grape-zjj-1"
        assert out["cleanup_url"].startswith("https://relay.test/space/devbox/apikey")
        assert ("DELETE", "/open-api-public/v1/relay/api-keys/rk-9") in relay.calls

    def test_revoke_skips_manual_credentials(self, devbox_enabled, monkeypatch):
        from src.domains.mgmt.routes import devbox
        import src.kernel.session_manager as sm

        class _Cur:
            def __init__(self):
                self._rows = [("prov-rk-78", "primary"),
                              (json.dumps({"ssl_cert_content": "x"}),)]
                self.i = 0
            def execute(self, *a): pass
            def fetchone(self):
                row = self._rows[self.i] if self.i < len(self._rows) else None
                self.i += 1
                return row
        class _Db:
            def cursor(self): return _Cur()
            def commit(self): pass
        monkeypatch.setattr(sm, "db", _Db(), raising=False)
        monkeypatch.setattr(sm, "db_lock", type("L", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(), raising=False)
        assert devbox.revoke_relay_key_for_credential(78) is None


class TestDevboxInstallStatus:

    def _seed_record(self, owner, host_id, status, reason="", device=""):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            from src.kernel.id_gen import uuid7_str as _u7
            rid = _u7()
            c.execute("INSERT INTO grape_t_install_records "
                      "(id, owner_name, host_id, credential_id, token_cipher, device_name, "
                      "status, failure_reason) VALUES (?,?,?,?,?,?,?,?)",
                      (rid, owner, host_id, 1, "x", device, status, reason))
            db.commit()
        return rid

    def _cleanup(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_install_records")
            c.execute("DELETE FROM grape_t_install_hosts")
            db.commit()

    @pytest.fixture(autouse=True)
    def _clean(self):
        self._cleanup()
        yield
        self._cleanup()

    def test_no_record(self, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        r = devbox.devbox_credentials_install_status(user=_user())
        assert r == {"record": None}

    def test_latest_record_lifecycle(self, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            from src.kernel.id_gen import uuid7_str as _u7
            hid = _u7()
            c.execute("INSERT INTO grape_t_install_hosts "
                      "(id, name, credential_id, max_instances, enabled, current_instances) "
                      "VALUES (?, 'pool-h1', 1, 10, 1, 0)", (hid,))
            db.commit()
        rid = self._seed_record("dbx-tester", hid, "dispatched")
        r = devbox.devbox_credentials_install_status(user=_user())
        rec = r["record"]
        assert rec["id"] == rid and rec["status"] == "dispatched"
        assert rec["host_name"] == "pool-h1"
        assert rec["failure_reason"] == ""

    def test_terminal_failed_carries_reason(self, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        hid = self._seed_record("other-user", 1, "succeeded")
        rid = self._seed_record("dbx-tester", 1, "failed", reason="install script exit 1")
        r = devbox.devbox_credentials_install_status(user=_user())
        rec = r["record"]
        assert rec["id"] == rid and rec["status"] == "failed"
        assert rec["failure_reason"] == "install script exit 1"
        assert hid != rid


class TestDevboxApiUrlOverride:

    def test_meta_override_reaches_probe_cfg(self, monkeypatch, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import settings
        from src.domains.mgmt.routes import install as _ir
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value",
                            lambda k: "https://devbox.test" if k == "devbox_api_url" else "https://relay.test" if k == "devbox_relay_url" else "")
        _seen = {}
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(devbox._cred_src, "credential_candidates",
                            lambda *a, **k: [])
        monkeypatch.setattr(devbox, "_relay_request", _RelayMock())
        monkeypatch.setattr(devbox, "_queue_credential_validation",
                            lambda provider_id, credential_id, created_by="": {
                                "status": "pending", "job_id": "job-x",
                                "queued": True, "reason": "queued"})
        monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

        def _create(body, user):
            _seen["api_url"] = body.platform_endpoint
            return {"id": 1, "provider_id": "p-1", "token": "rta_x",
                    "name": body.name, "scope": body.scope}
        monkeypatch.setattr(settings, "create_runtime_credential", _create)

        devbox.create_devbox_credential(
            devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert _seen.get("api_url") == "https://devbox.test"

    def test_unset_falls_back_to_prod_constant(self, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
        assert devbox._devbox_api_url() == devbox._DEVBOX_API_URL
