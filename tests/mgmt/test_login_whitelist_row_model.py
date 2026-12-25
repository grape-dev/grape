import os
import sys
import json
from pathlib import Path

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user.db import set_meta_value
from src.kernel.config import is_user_allowed, invalidate_login_whitelist_cache


def _wl_enable(on: bool = True):
    set_meta_value("login_whitelist_enabled", "true" if on else "false")
    invalidate_login_whitelist_cache()


def _clear():
    with db_lock:
        db.execute("DELETE FROM login_whitelist WHERE id > 0")
        db.commit()


def _add_row(provider: str, username: str, remark: str = ""):
    with db_lock:
        db.execute(
            "INSERT OR IGNORE INTO login_whitelist (provider, username, remark) VALUES (?,?,?)",
            (provider, username, remark))
        db.commit()


def _add_legacy_col(col: str, username: str, remark: str = ""):
    with db_lock:
        db.execute(
            f"INSERT OR IGNORE INTO login_whitelist ({col}, remark) VALUES (?,?)",
            (username, remark))
        db.commit()



def test_login_whitelist_row_dual_read():
    _clear()
    _wl_enable(True)
    _add_legacy_col("gitcode_username", "alice", "legacy")
    _add_row("gitee", "bob")
    try:
        assert is_user_allowed("gitcode", "alice") is True
        assert is_user_allowed("gitee", "bob") is True
        assert is_user_allowed("github", "alice") is False
        assert is_user_allowed("gitcode", "bob") is False
    finally:
        _wl_enable(False)
        _clear()



def test_login_whitelist_add_all_channels():
    from src.domains.mgmt.admin import db as admin_db
    from src.domains.mgmt.admin.routes import admin_add_login_whitelist, LoginWhitelistBody
    from src.domains.mgmt.auth.providers import list_providers
    from fastapi import HTTPException
    import inspect

    assert "gitee" in list_providers()
    _clear()
    assert admin_db.add_login_whitelist("gitee", "s2_user") is True
    entries = admin_db.list_login_whitelist()
    hit = [e for e in entries if e["provider"] == "gitee" and e["username"] == "s2_user"]
    assert hit and hit[0]["legacy"] is False
    src = inspect.getsource(admin_add_login_whitelist)
    assert "get_platform_card" not in src, "POST /whitelist 残留跨域 VCS 卡判定（S2 回潮）"
    body = LoginWhitelistBody(provider="nosuchchannel", username="x")
    try:
        admin_add_login_whitelist(body, admin={"id": "t"})
        raise AssertionError("未在册渠道未拒绝")
    except HTTPException as e:
        assert e.status_code == 400
    try:
        _clear()
        body = LoginWhitelistBody(provider="gitlab", username="x")
        admin_add_login_whitelist(body, admin={"id": "t"})
        raise AssertionError("gitlab 有 VCS 卡但无渠道卡——必须 400（渠道轴）")
    except HTTPException as e:
        assert e.status_code == 400



def test_login_whitelist_row_check():
    _clear()
    _wl_enable(True)
    _add_row("gitee", "bob")
    try:
        assert is_user_allowed("gitee", "bob") is True
        assert is_user_allowed("gitcode", "bob") is False
    finally:
        _wl_enable(False)
        _clear()



def test_login_whitelist_no_bypass():
    _clear()
    _wl_enable(True)
    _add_row("gitcode", "someone")
    try:
        assert is_user_allowed("gitcode", "someone") is True
        assert is_user_allowed("hwcloud", "someone") is False
    finally:
        _wl_enable(False)
        _clear()



def test_login_whitelist_ci_unique():
    from src.domains.mgmt.admin.db import add_login_whitelist
    _clear()
    _wl_enable(True)
    try:
        assert add_login_whitelist("gitcode", "Bob") is True
        assert add_login_whitelist("gitcode", "bob") is False
        assert is_user_allowed("gitcode", "bob") is True
        assert is_user_allowed("gitcode", "Bob") is True
    finally:
        _wl_enable(False)
        _clear()



def test_login_whitelist_empty_denies_all():
    _clear()
    _wl_enable(True)
    try:
        assert is_user_allowed("gitcode", "anyone") is False
        assert is_user_allowed("hwcloud", "anyone") is False
    finally:
        _wl_enable(False)
        _clear()


def test_login_whitelist_empty_warn_banner():
    view = (SRC_ROOT / "api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert 'v-if="loginWlEnabled === \'1\' && !loginWl.length"' in view
    assert "login_whitelist.empty_warn" in view
    assert ".card.card-warn" in view
    for lang in ("zh", "en"):
        loc = json.loads(
            (SRC_ROOT / f"api/frontend/shell/locales/{lang}/admin.json").read_text(encoding="utf-8")
        )
        assert loc["login_whitelist"].get("empty_warn")
        assert loc["login_whitelist"].get("no_providers")



def test_login_whitelist_admin_ui():
    view = (SRC_ROOT / "api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    i = view.index("login_whitelist.title")
    block = view[i:view.index("<!-- ===== pwd modal ===== -->", i)]
    assert 'value="gitcode"' not in block and 'value="github"' not in block
    assert 'v-for="p in lwProviders"' in block
    assert "col_gitcode" not in block and "col_github" not in block
    assert "col_provider" in block and "col_username" in block
    assert "providerLabel(w.provider)" in block
    assert "w.legacy" in block
    assert "'?provider='" in view
    assert "lwProviders.value = d.providers" in view
    assert "login_whitelist.empty_warn" in view
    import re as _re

    html = (SRC_ROOT / "api/frontend/shell/admin.html").read_text(encoding="utf-8")
    _m = _re.search(r"admin-view\.js\?v=(\d+)", html)
    assert _m, "admin-view.js 版本号缺失/格式漂移"
    assert int(_m.group(1)) >= 18, "admin-view.js 版本号回退/未 bump"



def test_login_whitelist_rename_sync():
    from src.domains.mgmt.auth.grape_account_db import sync_external_login_on_rename
    _clear()
    _add_row("gitcode", "old_login", "s8_new")
    _add_legacy_col("gitcode_username", "old_login", "s8_legacy")
    try:
        sync_external_login_on_rename(0, "gitcode", "new_login", "old_login")
        with db_lock:
            row_new = db.execute(
                "SELECT username FROM login_whitelist WHERE remark='s8_new'").fetchone()
            row_legacy = db.execute(
                "SELECT gitcode_username FROM login_whitelist WHERE remark='s8_legacy'").fetchone()
        assert row_new and row_new[0] == "new_login"
        assert row_legacy and row_legacy[0] == "new_login"
    finally:
        _clear()



def test_login_whitelist_retired_symbols():
    import src.kernel.config as cfg
    assert not hasattr(cfg, "is_gitcode_user_allowed")
    assert not hasattr(cfg, "is_github_user_allowed")
    import inspect
    sig = inspect.signature(cfg.is_user_allowed)
    assert list(sig.parameters) == ["provider", "login"]



def test_login_whitelist_guard():
    offenders_field = []
    offenders_gate = []
    for p in SRC_ROOT.rglob("*.py"):
        s = p.read_text(encoding="utf-8")
        if '.get("whitelist_column"' in s or "'whitelist_column'" in s \
                or '"whitelist_column":' in s or "'whitelist_column':" in s:
            offenders_field.append(str(p.relative_to(REPO_ROOT)))
        if "def admin_add_login_whitelist" in s:
            import re
            m = re.search(r"def admin_add_login_whitelist.*?(?=\n@router|\ndef )", s, re.S)
            if m and "get_platform_card" in m.group(0):
                offenders_gate.append(str(p.relative_to(REPO_ROOT)))
    assert not offenders_field, f"whitelist_column 残留读取/声明点: {offenders_field}"
    assert not offenders_gate, f"POST /whitelist 跨域 VCS 判定回潮: {offenders_gate}"



def test_login_whitelist_delete_scoped():
    from src.domains.mgmt.admin.db import add_login_whitelist, delete_login_whitelist, list_login_whitelist
    _clear()
    with db_lock:
        db.execute(
            "INSERT INTO login_whitelist (gitcode_username, github_username, remark) "
            "VALUES ('alice', 'alice', 's11')")
        row_id = db.execute(
            "SELECT id FROM login_whitelist WHERE remark='s11'").fetchone()[0]
        db.commit()
    assert delete_login_whitelist(row_id, provider="gitcode") is True
    with db_lock:
        row = db.execute(
            "SELECT gitcode_username, github_username FROM login_whitelist WHERE id=?",
            (row_id,)).fetchone()
    assert row is not None
    assert (row[0] or "") == "" and row[1] == "alice"
    assert delete_login_whitelist(row_id, provider="github") is True
    with db_lock:
        gone = db.execute("SELECT id FROM login_whitelist WHERE id=?", (row_id,)).fetchone()
    assert gone is None
    assert add_login_whitelist("gitee", "s11_user") is True
    wid = [e["id"] for e in list_login_whitelist()
           if e["provider"] == "gitee" and e["username"] == "s11_user"][0]
    assert delete_login_whitelist(wid, provider="gitee") is True
    assert not [e for e in list_login_whitelist() if e["id"] == wid]
    _add_legacy_col("gitcode_username", "legacy_view_user", "s11b")
    assert add_login_whitelist("gitee", "row_view_user") is True
    entries = list_login_whitelist()
    lv = [e for e in entries if e["username"] == "legacy_view_user"]
    rv = [e for e in entries if e["username"] == "row_view_user"]
    assert lv and lv[0]["legacy"] is True and lv[0]["provider"] == "gitcode"
    assert rv and rv[0]["legacy"] is False
    _clear()
