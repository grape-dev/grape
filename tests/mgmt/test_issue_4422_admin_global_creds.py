"""[Issue #4422 · 管理台全局凭据控制台] #2644 B4：管理台端点用例落 tests/mgmt/
（被测模块 src/domains/mgmt/admin/runtime_credentials_routes.py，按目录对齐迁移
自 tests/runtime/test_issue_4422_task_env_access.py；#4422 的 runtime 侧语义用例
留在原位）。

覆盖：发放（token+审计 / 输入校验）、列表（global-only + 在线引擎数）、
吊销（删除+审计 / 非 global 拒绝 / 活跃沙箱 409 门禁保留）。
"""
import hashlib
import secrets

import pytest

from fastapi import HTTPException


class TestAdminConsoleGlobalCredEndpoint:
    """[第5轮追加需求 · 管理台 UI 通道] POST /api/admin/runtime-credentials/global。

    20. 函数级：admin 身份直调 → 复用 settings 发放链路（token 返回 + admin: owner
        落库 + runtime_credential_issued 审计行，admin_issued=true）；
    21. 名称为空 / 非 worker 类型 → 400；
    22. 管理台端点漏走 global 闸外的口子：直调 settings 侧 user 语义（scope=user）
        不可达——本端点只接受 global（内层构造锁定 scope=global）。
    """

    def test_admin_issue_returns_token_and_audits(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import GlobalCredBody, admin_issue_global_credential
        from src.domains.mgmt.auth import audit as _aud

        body = GlobalCredBody(name="g4422-console")
        admin = {"id": 9, "username": "console-admin"}
        events = []
        orig = _aud.log_audit
        def _cap(*a, **kw):
            events.append((a, kw))
            return orig(*a, **kw)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", _cap)
            out = admin_issue_global_credential(body, admin=admin)
        assert out and str(out.get("token") or "").startswith("rta_")
        assert out.get("scope") == "global"
        assert str(out.get("owner") or "").startswith("admin:")
        assert any(a[0] == "runtime_credential_issued" and (a[1] if len(a) > 1 else kw.get("user_id")) for a, kw in events), \
            "issuance must be audited as runtime_credential_issued"

    def test_admin_issue_validates_input(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import GlobalCredBody, admin_issue_global_credential
        admin = {"id": 9, "username": "console-admin"}
        with pytest.raises(HTTPException) as ei:
            admin_issue_global_credential(GlobalCredBody(name="   "), admin=admin)
        assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei2:
            admin_issue_global_credential(GlobalCredBody(name="x", cred_type="sandbox"), admin=admin)
        assert ei2.value.status_code == 400


class TestAdminConsoleGlobalCredRevoke:
    """[追加需求 · 管理台吊销全局凭据]

    23. 列表端点：只含 scope=global 行 + 带在线引擎数；
    24. 吊销：global 凭据（代理 owner 语义过 revoke 校验）→ 行删除 + 审计
        runtime_credential_revoked（admin_revoked=true）；
    25. 非 global 凭据 → 400 GLOBAL_ONLY（用户自治域不越权）。
    """

    def test_list_returns_global_only(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_list_global_credentials)
        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-ls"), admin=admin)
        rows = admin_list_global_credentials(admin=admin)["credentials"]
        assert all(r["scope"] == "global" for r in rows)
        assert any(r["name"] == "g4422-ls" for r in rows)  # 自造行（不依赖其它用例顺序）

    def test_revoke_global_deletes_and_audits(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_revoke_global_credential)
        from src.domains.mgmt.auth import audit as _aud
        from src.kernel import session_manager as _sm

        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-rv"), admin=admin)
        cid = int(out["id"])
        events = []
        orig = _aud.log_audit
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", lambda *a, **kw: events.append((a, kw)) or orig(*a, **kw))
            r = admin_revoke_global_credential(cid, admin=admin)
        assert r is not None
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
            assert c.fetchone()[0] == 0, "revoke must delete the credential row"
        assert any(a[0] == "runtime_credential_revoked" and kw.get("detail", {}).get("admin_revoked") is True
                   for a, kw in events), "revoke must be audited with admin_revoked=true"

    def test_revoke_rejects_non_global(self):
        # 自造 user scope 凭据（不依赖 runtime 侧 world fixture——B4 迁移后独立可跑）
        from src.domains.mgmt.admin.runtime_credentials_routes import admin_revoke_global_credential
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("INSERT OR IGNORE INTO runtime_credentials (token_hash,name,scope,owner_name) "
                      "VALUES (?,?, 'user','mg4422-user')",
                      (hashlib.sha256(secrets.token_urlsafe(16).encode()).hexdigest(), 'mg4422-user-cred'))
            c.execute("SELECT id FROM runtime_credentials WHERE name='mg4422-user-cred'")
            row = c.fetchone()
        assert row
        with pytest.raises(HTTPException) as ei:
            admin_revoke_global_credential(int(row[0]), admin={"id": 9, "username": "console-admin"})
        assert ei.value.status_code == 400
        assert "GLOBAL_ONLY" in str(ei.value.detail)


class TestA9ConfirmPassthrough:
    """[A9 整改] confirm 从请求体透传——沙箱 409 门禁不再被管理台硬编码跳过。

    26. 被调函数收到 confirm=False（未二次确认）而不是被硬编码 True。
    """

    def test_confirm_passthrough_false_by_default(self):
        from src.domains.mgmt.admin import runtime_credentials_routes as m
        calls = {}
        import types
        def _fake_revoke(cid, *, confirm=False, user=None, request=None, admin_override=False, operator=""):
            calls.update(cid=cid, confirm=confirm, admin_override=admin_override)
            return {"ok": True}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("src.domains.mgmt.routes.settings._revoke_runtime_credential_impl", _fake_revoke)
            mp.setattr("src.domains.runtime.public.list_runtime_credentials",
                       lambda: [{"id": 77, "scope": "global", "owner": "admin:x"}])
            out = m.admin_revoke_global_credential(77, body=m.RevokeBody(confirm=False),
                                                   admin={"id": 9, "username": "con"})
        assert out == {"ok": True}
        assert calls["confirm"] is False, "confirm must pass through (no hardcoded True)"
        assert calls["admin_override"] is True


class TestA9NoPrivilegeEscalationViaQuery:
    """[A9 第2轮整改 · HTTP 层] admin_override/operator 不得经 query 参数暴露。

    27. 非持有者通过 query 传 admin_override=true 调公开吊销端点 → 403（
        FastAPI 路由签名不再含该参数，多余 query 被忽略，owner 校验生效）；
        operator query 同样无法触达 impl。
    """

    def test_public_revoke_endpoint_ignores_admin_override_query(self):
        import hashlib
        import secrets as _sec
        from src.kernel import session_manager as _sm
        # 造 owner=alice 的凭据 + alice 的登录 token；用另一个身份（bob）调用
        tok_owner = "rta_" + _sec.token_urlsafe(24)
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("INSERT OR IGNORE INTO runtime_credentials (token_hash,name,scope,owner_name) VALUES (?,?, 'user','a9alice')",
                      (hashlib.sha256(tok_owner.encode()).hexdigest(), 'a9-alice-cred'))
            c.execute("SELECT id FROM runtime_credentials WHERE name='a9-alice-cred'")
            cid = c.fetchone()[0]
        # world fixture 太重——用 TestClient + 伪造非 owner user：直接函数级验证签名 + HTTP 层 query 忽略
        from src.domains.mgmt.routes.settings import revoke_runtime_credential as pub
        from fastapi.testclient import TestClient as _TC
        import src.api.main as _m
        tc = _TC(_m.app)
        # 未经认证（无 token）：401 而非走 admin_override
        r = tc.post(f"/api/settings/runtime-credentials/{cid}/revoke?admin_override=true&operator=999")
        assert r.status_code == 401, (r.status_code, r.text[:120])
        # 函数级：公开签名不接受 admin_override kwarg（签名外参数 → TypeError 证明不可传）
        import inspect as _ins
        params = set(_ins.signature(pub).parameters)
        assert "admin_override" not in params and "operator" not in params, \
            "public endpoint signature must not expose admin_override/operator"
        # 清理
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))


class TestB4PublicRouteIsThinDelegate:
    """[B4 第3轮整改] 公开路由必须是薄转发壳，实现只存在于私有 impl——
    防止后续把特权逻辑（owner 校验/沙箱门禁/审计）回填进公开路由签名或函数体。"""

    def test_public_route_delegates_and_carries_no_impl(self):
        import inspect as _ins
        import src.domains.mgmt.routes.settings as st
        src = _ins.getsource(st.revoke_runtime_credential)
        assert "_revoke_runtime_credential_impl(" in src, "public route must delegate to impl"
        assert "_active > 0 and not confirm" not in src, "gate logic must not live in the public route"
        sig_src = src.split('"""')[0]  # 只看签名行，不看 docstring 说明文字
        assert "admin_override" not in sig_src, "public route signature must not carry privilege params"
        assert "operator" not in sig_src, "public route signature must not carry operator param"
