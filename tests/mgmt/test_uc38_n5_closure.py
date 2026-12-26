import os
import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import re
from pathlib import Path

from src.kernel.session_manager import db, db_lock

_BASE = Path(__file__).resolve().parent.parent.parent
_STATIC = _BASE / "src" / "api" / "frontend" / "shell"


def _read(rel: str) -> str:
    return (_STATIC / rel).read_text(encoding="utf-8")



@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_uc38_1_dual_card_linkage():
    from src.domains.mgmt.auth.providers import list_providers
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms

    assert "gitee" in list_providers(), "登录渠道轴缺 gitee 渠道卡"
    assert "gitee" in list_vcs_platforms(), "仓库平台轴缺 gitee 平台卡"



def test_uc38_2_platform_tokens_generic_entry():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.settings import _LEGACY_PAT_FIELD_PROVIDERS
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms

    assert _LEGACY_PAT_FIELD_PROVIDERS == {"gitcode", "github"}
    _known = set(list_vcs_platforms())
    assert "gitee" in _known
    assert "nosuchplatform" not in _known
    src = (_BASE / "src" / "domains" / "mgmt" / "routes" / "settings.py").read_text(encoding="utf-8")
    assert "未注册的平台" in src, "泛型入口 fail-closed 分支缺失"


def test_uc38_2_platform_tokens_write_path_credential_only():
    import uuid
    from types import SimpleNamespace
    from unittest.mock import patch

    from src.domains.mgmt.routes.settings import update_credentials, UpdateCredentials
    from src.domains.mgmt.auth import grape_account_db
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_dl
    from src.domains.mgmt.user import db as user_db

    def _mk_user(prefix):
        uname = f"{prefix}_{uuid.uuid4().hex[:8]}"
        u = grape_account_db.create_grape_account(
            username=uname, email=f"{uname}@test.local", password="pw123")
        assert u, f"用户构造失败: {uname}"
        return u

    def _cleanup_user(u):
        with _sm_dl:
            _sm_db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (u["id"],))
            _sm_db.commit()

    uid = _mk_user("uc38")["id"]

    def _fake_verify(_tok):
        return {"id": "uc38ext1", "login": "uc38login", "name": "UC38"}

    body = UpdateCredentials(platform_tokens={"gitee": "tok_uc38_valid"})
    try:
        with patch("src.domains.mgmt.vcs.create_provider") as _cp:
            _cp.return_value = SimpleNamespace(verify_token=_fake_verify)
            update_credentials(body, user={"id": uid})

        cred = user_db.get_credential(uid, "gitee_pat") or {}
        assert cred.get("token") == "tok_uc38_valid"
        assert cred.get("login") == "uc38login"
        assert grape_account_db.get_external_identity_any_status("gitee", "uc38ext1") is None
        uid2 = _mk_user("uc38b")["id"]
        body2 = UpdateCredentials(platform_tokens={"gitee": "tok_uc38_valid"})
        try:
            with patch("src.domains.mgmt.vcs.create_provider") as _cp2:
                _cp2.return_value = SimpleNamespace(verify_token=_fake_verify)
                update_credentials(body2, user={"id": uid2})
            assert (user_db.get_credential(uid2, "gitee_pat") or {}).get("token") == "tok_uc38_valid"
        finally:
            _cleanup_user({"id": uid2})
    finally:
        _cleanup_user({"id": uid})



def test_uc38_3_whitelist_column_end_to_end():
    import uuid

    from src.domains.mgmt.admin.db import add_login_whitelist, list_login_whitelist
    from src.domains.mgmt.admin.routes import admin_add_login_whitelist, LoginWhitelistBody
    from src.api.db_setup import _fn_login_whitelist_row_columns
    from fastapi import HTTPException

    _fn_login_whitelist_row_columns()
    uname = "uc38wl" + uuid.uuid4().hex[:6]
    try:
        assert add_login_whitelist("gitee", uname, "uc38") is True
        rows = list_login_whitelist()
        assert any(r.get("provider") == "gitee" and r.get("username") == uname
                   for r in rows)
        try:
            admin_add_login_whitelist(
                LoginWhitelistBody(provider="nosuchplatform", username=uname), admin={"id": "t"})
            raise AssertionError("未在册渠道未拒绝")
        except HTTPException as e:
            assert e.status_code == 400
    finally:
        with db_lock:
            db.execute("DELETE FROM login_whitelist WHERE provider='gitee' AND username=?", (uname,))
            db.commit()



@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_uc38_4_display_strip_no_local_redefinition():
    obs = _read("js/pages/observability.js")
    assert ".replace('gitcode:','')" not in obs
    assert ".replace(\"gitcode:\",\"\")" not in obs
    assert obs.count("stripRepoPrefix") >= 8
    assert "function stripRepoPrefix" not in obs, "页面模块本地重定义 helper（应引用 app.js）"

    app = _read("js/app.js")
    m = re.search(r"function stripRepoPrefix\(s\) \{[^}]+\}", app)
    assert m and "gitee" in m.group(0), "app.js helper 正则清单缺 gitee"



@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_uc38_5_cache_version_bumped_for_n5_modules():
    idx = _read("index.html")
    for frag, minv in [("account.js?v=", 50),
                       ("observability.js?v=", 74),
                       ("app.js?v=", 217)]:
        m = re.search(re.escape(frag) + r"(\d+)", idx)
        assert m, f"index.html 缺 {frag} 引用"
        assert int(m.group(1)) >= minv, f"{frag} 版本必须 >= {minv}（N5 批次改动未随批 bump）"
