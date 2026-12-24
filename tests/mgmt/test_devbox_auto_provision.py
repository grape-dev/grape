"""[DevBox 第四卡 12-02] AK/SK 自动换发链路测试。

relay 调用全 mock（不依赖外网/AK/SK 真值）；核心锁四件事：
- admin 未配置 devbox_relay_url → 404（功能关闭）
- 已有 active devbox 凭据 → 409 先查后签（零 relay 调用）
- 回滚防泄漏：落库失败 → mgmt 立即删 relay Key；[P1-2] 探活失败（已下沉
  Worker）→ Worker 回报 invalid 只落状态、默认保 Key 档案，回收留给显式吊销/换发
- 吊销回收：extra 带 relay_key_id 才回收，成功带 cleanup_url
"""
import json

import pytest
from fastapi import HTTPException


def _user():
    return {"id": "u-dbx-1", "username": "dbx-tester", "role": "user"}


class _RelayMock:
    """记录调用并按需回放 relay 响应。"""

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
        if "/relay/api-keys/" in path:  # delete
            return {}
        raise RuntimeError(f"unexpected relay call {method} {path}")


@pytest.fixture()
def devbox_enabled(monkeypatch):
    from src.domains.mgmt.user import db as user_db
    monkeypatch.setattr(user_db, "get_meta_value", lambda k: "https://relay.test" if k == "devbox_relay_url" else "")
    yield monkeypatch


class TestDevboxAutoProvision:

    def test_disabled_when_admin_not_configured(self):
        """admin 未配置 → 404 功能关闭"""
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
        """已有 active devbox 凭据 → 409 且零 relay 调用（先查后签）"""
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
        """[二期 12-05] 池可用门 mock：status 端点新增 auto_install_available。"""
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "install_pool_available", lambda: True)
        yield

    def test_status_none_when_no_existing(self, devbox_enabled, monkeypatch, pool_ok):
        """[已生成态 12-03] 无凭据 → exists=False（第四卡回生成表单视图）+
        [二期] auto_install_available=true（池有机 → 一键安装按钮）"""
        from src.domains.mgmt.routes import devbox
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (None, ""))
        r = devbox.devbox_credential_status(user=_user())
        assert r == {"exists": False, "credential": None,
                     "auto_install_available": True}

    def test_status_pool_unavailable_flag(self, devbox_enabled, monkeypatch):
        """[二期 12-05] 池查询失败/无机 → auto_install_available=False 降级不抛。"""
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "install_pool_available",
                            lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setattr(devbox, "_existing_auto_credential_info",
                            lambda o: (None, ""))
        r = devbox.devbox_credential_status(user=_user())
        assert r["auto_install_available"] is False

    def test_status_returns_brief_without_secret(self, devbox_enabled, monkeypatch, pool_ok):
        """[已生成态 12-03] 已有凭据 → id/name/scope，不回 token/AK/SK；
        [延迟校验 12-22] 同响应带 validation_* 派生态（读 Provider 校验状态）；
        [二期 12-05] 同响应带 auto_install_available。"""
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
        """brief 点查异常 → 仍 exists=True（凭据在），name 降级为空不 500"""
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
        """admin 未配置 relay → 404（与 POST 同口径门控）"""
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: 42)
        with pytest.raises(HTTPException) as ei:
            devbox.devbox_credential_status(user=_user())
        assert ei.value.status_code == 404

    def test_quota_exceeded_returns_actionable_409(self, devbox_enabled, monkeypatch):
        """[配额适配 12-03 / 换发限额 12-22] 平台超额回 error_code=13002
        → 转成可行动的 409 ``credential_quota_exceeded``（去 DevBox 控制台清理），
        不能落通用 502「请稍后重试」——配额满重试无意义。"""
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
        """[接口日志/未绑定变量修正 12-08] HTTPError 且响应体可解析为 JSON 时，
        错误码分支必须拿到 HTTP 状态（_status 在 try 前初始化/HTTPError 分支赋值），
        不能因未绑定变量抛 UnboundLocalError 退化成 500。用桩 urlopen 抛
        HTTPError(400, fp={error_code:13002}) 复现上一轮线上缺陷。"""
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
        """AK/SK 未配置 → 400（不触 relay）"""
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
        """签发成功、探活失败（Worker 回报 invalid）→ 只落 invalid，保 Key 档案。

        [延迟校验 12-22] 探活已下沉 Worker（mgmt 零直连，文档 §10.22.0）：
        - 创建链路不得实例化/调用 DevBoxAdapter（探活不在控制面）；
        [P1-2] Worker 回报 invalid 默认**不永久删** relay Key：删掉 Key 会让
        「revoke 成功 + mint 失败」后的重试永远被 409 reissue_requires_revoke 堵住；
        回收改由显式吊销/换发执行（删除成功才清档案）。
        """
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
        # 单库测试拓扑可能残留同 owner 的凭据行：候选扫描固定为空，锁定「首次签发」路径。
        monkeypatch.setattr(devbox._cred_src, "credential_candidates",
                            lambda *a, **k: [])
        # 落库/入队/安装不在本用例射程：mock 掉避免真实写库与顺序耦合。
        monkeypatch.setattr(settings, "create_runtime_credential",
                            lambda body, user: {"id": 7, "provider_id": "p-7",
                                                "token": "rta_x", "name": "n",
                                                "scope": "user"})
        monkeypatch.setattr(devbox, "_queue_credential_validation",
                            lambda provider_id, credential_id, created_by="": {
                                "status": "pending", "job_id": "job-x",
                                "queued": True, "reason": "queued"})
        monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

        # 控制面一旦实例化/调用 DevBoxAdapter 即记录（探活必须由 Worker 执行）。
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

        # [P1-2] Worker 回报探活失败（invalid）→ 只落 invalid/disabled，默认保留
        # relay Key 档案：删 Key 会让「revoke 成功 + mint 失败」后的重试无路可走
        # （旧 Key 已不存在、档案还在 → 409 reissue_requires_revoke）。
        monkeypatch.setattr(_audit, "log_audit", lambda *a, **k: None)

        class _MgmtCursor:
            rowcount = 1

            def execute(self, *a):
                pass

            def fetchone(self):
                # 生产 SELECT 取 7 列（provider_validation.apply_result）：
                # validation_status, enabled, runtime_credential_id, platform,
                # endpoint, api_key_enc, extra_config
                return ("pending", 1, 7, "devbox",
                        "https://devbox.example", None,
                        json.dumps({"relay_key_id": "rk-1"}))

        class _MgmtCtx:
            def __enter__(self):
                return _MgmtCursor()

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(db_registry, "cursor_for", lambda *a, **k: _MgmtCtx())
        # 平台清理处理器：本用例只验证「默认不回收」，用桩回答「有档案」。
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
        """[CS3-04] 凭据落库抛 409 时回滚已签发 relay Key 并原样抛出 409，
        不得改写为 500「请重试」——否则用户做无效重试且丢失冲突原因。"""
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import settings
        relay = _RelayMock()
        monkeypatch.setattr(devbox, "_relay_request", relay)
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        # 单库测试拓扑可能残留同 owner 的候选凭据：固定为空，锁定「首次签发」路径，
        # 否则解析器会复用既有 Key 而不触发落库失败。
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
        """admin 配置后 flag=True"""
        from src.domains.mgmt.routes import devbox
        assert devbox.devbox_auto_provision_enabled() is True


class TestRelayKeyRevoke:

    def test_revoke_recycles_key_with_archive(self, devbox_enabled, monkeypatch):
        """extra 带 relay_key_id → 吊销回收成功，返回 cleanup_url"""
        from src.domains.mgmt.routes import devbox
        import src.domains.mgmt.routes.devbox as _m
        # Provider 行带档案
        class _Cur:
            def __init__(self, rows): self._rows = rows; self.i = 0
            def execute(self, *a): pass
            def fetchone(self):
                row = self._rows[self.i] if self.i < len(self._rows) else None
                self.i += 1
                return row
        import src.kernel.session_manager as sm
        rows = [
            ("prov-rk-9", "primary"),  # provider_workers mapping（新口径优先）
            (json.dumps({"relay_key_id": "rk-9", "relay_key_name": "grape-zjj-1"}),),
            (77, json.dumps({"relay_key_id": "rk-9",
                             "relay_key_name": "grape-zjj-1"})),  # reclaim 回写取行
        ]
        class _Db:
            def cursor(self): return _Cur(rows)
            def commit(self): pass
        monkeypatch.setattr(sm, "db", _Db(), raising=False)
        monkeypatch.setattr(sm, "db_lock", type("L", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(), raising=False)
        relay = _RelayMock()
        monkeypatch.setattr(_m, "_relay_request", relay)
        # AK/SK 解析路径直接 mock（真实走 account 解析链）。
        # [次序修复 12-02] _owner_aks_for_cleanup 增加 owner_name 第二参
        # （purge 后反查必空，调用方先捕获显式传入），mock 须双参兜底。
        monkeypatch.setattr(_m, "_owner_aks_for_cleanup",
                            lambda cid, owner_name="": ("ak", "sk"))
        out = devbox.revoke_relay_key_for_credential(77)
        assert out and out["status"] == "ok"
        assert out["key_name"] == "grape-zjj-1"
        assert out["cleanup_url"].startswith("https://relay.test/space/devbox/apikey")
        # 回收动词是 DELETE（[动词修复 12-02]：POST → APIGW.0101）
        assert ("DELETE", "/open-api-public/v1/relay/api-keys/rk-9") in relay.calls

    def test_revoke_skips_manual_credentials(self, devbox_enabled, monkeypatch):
        """extra 无 relay_key_id（手动凭据）→ 不回收（None）"""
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
    """[二期 12-05] 第四卡轮询端点：owner 视角最新安装记录生命周期态。"""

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
        """pending→dispatched→succeeded 轮询视角：非终态不带 failure_reason，
        host 名 join 可见；只有该 owner 自己的记录可见。"""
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
        assert rec["failure_reason"] == ""  # 非终态不带失败原因

    def test_terminal_failed_carries_reason(self, devbox_enabled):
        from src.domains.mgmt.routes import devbox
        hid = self._seed_record("other-user", 1, "succeeded")  # 他人记录（不可见）
        rid = self._seed_record("dbx-tester", 1, "failed", reason="install script exit 1")
        r = devbox.devbox_credentials_install_status(user=_user())
        rec = r["record"]
        assert rec["id"] == rid and rec["status"] == "failed"
        assert rec["failure_reason"] == "install script exit 1"
        assert hid != rid


class TestDevboxApiUrlOverride:
    """[devbox_api_url 12-09] 管理面端点 meta 覆盖生效：admin 配了就走覆盖值，
    未配置回落生产常量（QA 复审补齐面的生效用例）。

    [延迟校验 12-22] mgmt 不再自己探活：端点覆盖值随凭据落库写进 Provider
    ``endpoint``，Worker 探活读同一端点——这里锁「覆盖值到达落库入参」。
    """

    def test_meta_override_reaches_probe_cfg(self, monkeypatch, devbox_enabled):
        """admin 配置 devbox_api_url → 落库 Provider endpoint 用覆盖值
        （Worker 探活读该端点，不落生产常量）。"""
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.routes import settings
        from src.domains.mgmt.routes import install as _ir
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value",
                            lambda k: "https://devbox.test" if k == "devbox_api_url" else "https://relay.test" if k == "devbox_relay_url" else "")
        _seen = {}
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        # 单库测试拓扑可能残留同 owner 的候选凭据：固定为空，锁定「首次签发」路径。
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
        # 落库侧 mock 掉避免真实写库；捕获的 platform_endpoint 即证覆盖值生效。
        monkeypatch.setattr(settings, "create_runtime_credential", _create)

        devbox.create_devbox_credential(
            devbox.DevBoxAutoCredBody(name="t"), user=_user())
        assert _seen.get("api_url") == "https://devbox.test"

    def test_unset_falls_back_to_prod_constant(self, monkeypatch):
        from src.domains.mgmt.routes import devbox
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_meta_value", lambda k: "")
        assert devbox._devbox_api_url() == devbox._DEVBOX_API_URL
