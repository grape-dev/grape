"""[DevBox 对接 · 平台差异字段] 生成沙箱凭据表单按所选平台 ui_schema 收集
platform_extra_config（cubesandbox: ssl_cert_content；devbox: gateway_url/
gateway_ip/gateway_skip_tls_verify）——后端生成前按 adapter 校验（required/
已知键过滤）并写 Provider extra_config。

回归锚点：
- 旧通道 platform_ssl_cert_pem 把证书写进 extra_config["ssl_cert"]，adapter
  validate_extra_config 不认该键静默丢弃——证书从未生效（本批修复）。
- devbox gateway_url 在 ui_schema 声明 required=True → 生成缺字段须 fail-fast
  400，不造"有凭据无平台"孤儿凭据。
- 未知键必须被 adapter 过滤（不落库）。
"""
import base64 as _b64
import json
import os
import uuid

# 测试用合成密钥（32 bytes，非真实 secret；同 test_devbox_credential_route.py）
os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      _b64.urlsafe_b64encode(bytes(range(32))).decode())

import pytest
from fastapi import HTTPException


@pytest.fixture()
def devbox_enabled():
    """保险网：显式清空 GRAPESANDBOX_DISABLED_PLATFORMS（devbox 12-02 已默认上架，
    此处防部署环境显式下架干扰本套件）+ 清 registry lru_cache；用例后还原环境并再次
    清缓存，避免 devbox 泄漏进同进程其他断言平台清单的套件。"""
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
        """gateway_url 非必填（SDK 数据面回落 connect 返回的 domain；生产 E2E
        即凭据 21 Provider extra_config={} 全链跑通）——缺字段不拦、凭据+Provider 正常生成"""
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
        """devbox 差异字段整体落 Provider extra_config（bool true 保留）"""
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
            # 旧死键不得出现
            assert "ssl_cert" not in extra
        finally:
            _cleanup(resp["id"], name)

    def test_cubesandbox_cert_lands_as_ssl_cert_content(self, devbox_enabled):
        """cube 证书经 schema 字段 ssl_cert_content 生效（回归：旧 ssl_cert 键被
        validate_extra_config 静默丢弃、从未生效）+ 未知键过滤"""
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
        """[回收链回归 12-02] 第四卡自动换发档案 relay_key_id/relay_key_name 必须经
        validate_extra_config 白名单落进 Provider extra_config——曾经两键不在
        _PROVIDER_FIELDS 被静默丢弃（Provider extra_config={}），吊销链
        revoke_relay_key_for_credential 恒拿不到 key_id，relay Key 永不回收（配额泄漏）。
        前端 isAutoDevbox 判定（详情/编辑隐藏托管字段）同样读该键。"""
        from src.domains.mgmt.routes.settings import create_runtime_credential
        from src.domains.runtime.public import get_adapter
        # 直接验证 adapter 白名单（最小锚点）
        adapter = get_adapter("devbox")
        assert adapter is not None, "devbox adapter must be registered"
        out = adapter.validate_extra_config(
            {"relay_key_id": "k-123", "relay_key_name": "grape-u-20261202",
             "gateway_url": "https://t1-1.devbox-s2.hwtunnel.com", "bogus": "x"})
        assert out.get("relay_key_id") == "k-123"
        assert out.get("relay_key_name") == "grape-u-20261202"
        assert "bogus" not in out
        # 全链：生成凭据后档案确实落在 Provider 行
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
        """[次序回归 12-02] 吊销主流程 purge 凭据行先于沙箱级联——relay 回收钩子
        反查 owner 必空（生产实测：档案读到、key_name 有、owner 反查失败 → 回收降级）。
        修复=owner 由 impl 在 purge 前捕获显式传入。源级守卫：签名链必须带 owner_name
        且 impl 从凭据行捕获（防将来再被"简化"回单参形态）。"""
        import inspect
        from src.domains.mgmt.routes import settings as _s, devbox as _d
        # 钩子签名带 owner_name
        sig = inspect.signature(_d.revoke_relay_key_for_credential)
        assert "owner_name" in sig.parameters
        # impl 在 purge 前捕获 owner 并传入级联（两条调用路径都带参）
        impl_src = inspect.getsource(_s._revoke_runtime_credential_impl)
        assert "_row_owner_name" in impl_src, "impl must capture owner before purge"
        for frag in ("_sb_revoke_cleanup(cid, _row_owner_name)",):
            assert frag in impl_src
        cleanup_src = inspect.getsource(_s._sb_revoke_cleanup)
        assert "revoke_relay_key_for_credential(cid, owner_name)" in cleanup_src
        # 兜底反查仍在（行存在时可命中）
        assert "runtime_credential_owner_name" in inspect.getsource(_d._owner_aks_for_cleanup)

    def test_relay_delete_key_uses_delete_verb(self, monkeypatch):
        """[回收链回归 12-02] relay 删除动词：原实现 POST /relay/api-keys/{id} →
        APIGW.0101（API 不存在），回收恒失败（生产实测两枚 Key 泄漏后手动 DELETE
        核实真动词）。mock _relay_request 断言方法+路径，不真调平台。"""
        from src.domains.mgmt.routes import devbox as _d
        calls = []
        def _fake(method, path, ak, sk, body=None):
            calls.append((method, path))
            return {}
        monkeypatch.setattr(_d, "_relay_request", _fake)
        assert _d._relay_delete_key("AK", "SK", "kid-1") is True
        assert calls == [("DELETE", "/open-api-public/v1/relay/api-keys/kid-1")], calls

    def test_devbox_409_gate_reads_runtime_domain(self, devbox_enabled):
        """[跨域+闸门语义回归 12-02] 每用户一枚**自动换发**凭据上限闸：
        - 跨域：runtime_credentials 归 runtime 域，devbox 路由（mgmt 进程）旧实现用
          session_manager 直查——三库拓扑下查的是 mgmt 库空影表，闸门永不命中
          （生产实测 zjj 连发三枚、relay Key 配额泄漏）。
        - 语义：闸门只限自动换发凭据（Provider extra_config 带 relay_key_id）；
          手动填外部 Key 的 devbox 凭据不受限（否则老用户永远生成不了自动凭据）。
        行为断言（单库拓扑）+ 源级守卫（闸门读 runtime.public，D37 手法）。"""
        import inspect
        from src.domains.mgmt.routes.devbox import (
            _existing_auto_credential, _existing_auto_credential_info, _owner_aks_for_cleanup)
        from src.domains.mgmt.routes.settings import create_runtime_credential
        # 源级守卫：owner 反查不得再直连本进程主库（跨域空影表根因）；闸门读 runtime.public
        # [12-03] 查询实现在 _existing_auto_credential_info（409 闸门薄壳委托它），
        # 守卫指唯一实现；薄壳本身断言委托关系防再分叉。
        assert "session_manager" not in inspect.getsource(_owner_aks_for_cleanup)
        gate_src = inspect.getsource(_existing_auto_credential_info)
        assert "active_sandbox_credential_ids" in gate_src, "gate must read via runtime.public"
        assert "FROM runtime_credentials" not in gate_src, "gate must not query runtime_credentials directly"
        assert "_existing_auto_credential_info(owner_name)[0]" in inspect.getsource(_existing_auto_credential), \
            "409 gate must delegate to the unique implementation, not re-implement the query"
        # 行为①：只有无 relay 档案的存量 Provider → 闸门放行。
        # 新 API 已禁止 personal/repo 手填 key（P1-7），这里先建自动凭据再清掉
        # relay 档案，复现历史手填/演示 Provider 的数据形态，保住闸门判据断言。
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
        # 行为②：自动凭据（带 relay 档案）→ 闸门命中；吊销（删行）后放行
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
        """schema 类型校验透传：bool 字段传字符串 → ValueError → 400"""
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
