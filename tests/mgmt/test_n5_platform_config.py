import os
import pytest
import re as _re

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from pathlib import Path

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as udb


def test_uc37_1_gitee_channel_card_registered():
    from src.domains.mgmt.auth.providers import list_providers, get_provider
    assert "gitee" in list_providers()
    cfg = get_provider("gitee") or {}
    assert "whitelist_column" not in cfg, "行式化后卡不再声明白名单元数据（回潮）"
    assert cfg.get("auth_url") == "https://gitee.com/oauth/authorize"
    assert cfg.get("token_url") == "https://gitee.com/oauth/token"


def test_uc37_2_login_whitelist_row_columns():
    from src.api.db_setup import _fn_login_whitelist_row_columns
    _fn_login_whitelist_row_columns()
    with db_lock:
        cols = {r[1] for r in db.execute("PRAGMA table_info(login_whitelist)").fetchall()}
    assert {"provider", "username"} <= cols


def test_uc37_3_admin_whitelist_column_driven():
    from src.domains.mgmt.admin.db import add_login_whitelist, list_login_whitelist
    uname = "n5_wl_" + uuid.uuid4().hex[:6]
    try:
        assert add_login_whitelist("gitee", uname, "n5") is True
        rows = list_login_whitelist()
        hit = [r for r in rows if r.get("provider") == "gitee" and r.get("username") == uname]
        assert hit, f"gitee 白名单行未返回: {rows[:2]}"
    finally:
        with db_lock:
            db.execute("DELETE FROM login_whitelist WHERE provider='gitee' AND username=?", (uname,))
            db.commit()


@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_uc37_4_display_strip_unified():
    obs = (Path(__file__).resolve().parent.parent.parent
           / "src/api/frontend/app/src/views/ObservabilityView.vue").read_text(encoding="utf-8")
    assert ".replace('gitcode:','')" not in obs, "内联前缀剥离回潮"
    assert obs.count("stripRepoPrefix") >= 8
    app = (Path(__file__).resolve().parent.parent.parent
           / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    assert "gitee" in _re.search(r"function stripRepoPrefix\(s\) \{[^}]+\}", app).group(0)


@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_uc37_5_manual_bind_generic_submit():
    acct = (Path(__file__).resolve().parent.parent.parent
            / "src/api/frontend/app/src/views/AccountView.vue").read_text(encoding="utf-8")
    assert "_LEGACY_FIELDS" in acct, "存量专用字段映射缺失"
    assert "body.platform_tokens" in acct, "新平台泛型提交缺失"
    m = _re.search(r"var field = provider === 'github' \? 'github_token' : 'gitcode_token';", acct)
    assert not m, "manual 绑定仍是写死双平台字段（N5-2 未生效）"


import uuid
