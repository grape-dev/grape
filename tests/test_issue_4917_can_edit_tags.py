"""Issue #4917：角色标签修改权限能力位（can_edit_tags）权限矩阵与读写同源回归。

矩阵（与 PUT /runtime/runtimes/{id}/tags 写鉴权一致）：
- 本机直连（credential_id=0）→ 任意登录用户 true
- 平台管理员 → true
- 凭据 owner_name 与当前 username 等值（忽略大小写）→ true
- 凭据所属 org 的成员角色 owner/admin → true
- 其余（其他登录用户、org member）→ false

读写同源：GET /api/settings/agent-runtimes 列表/详情逐条下发 can_edit_tags，
写依赖 `_check_runtime_owner_or_admin` 复用同一纯判定，不得出现第二套口径。
"""
import hashlib
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import (require_org_member, user_can_edit_runtime_tags,
                          _check_runtime_owner_or_admin)
from src.kernel.session_manager import db, db_lock

PREFIX = "ce4917-"


def _mk_cred(owner_name, org_id="", scope="global"):
    with db_lock:
        c = db.cursor()
        token = "rta_" + secrets.token_urlsafe(24)
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, device_name, scope, owner_id, owner_name, status, org_id) "
            "VALUES (?,?,?,?,?,?,'active',?)",
            (hashlib.sha256(token.encode()).hexdigest(), PREFIX + "cred-" + secrets.token_hex(4),
             PREFIX + "dev", scope, "9100", owner_name, org_id))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_runtime(name, cid=0, scope="global", owner_id="9100"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes "
            "(name, display_name, credential_id, status, healthy, installed, scope, owner_id) "
            "VALUES (?,?,?,'online',1,1,?,?)",
            (PREFIX + name, PREFIX + name, cid, scope, owner_id))
        rid = c.lastrowid
        db.commit()
        return rid


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute(
            "DELETE FROM agent_runtimes WHERE credential_id IN "
            "(SELECT id FROM runtime_credentials WHERE name LIKE ?)", (PREFIX + "%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (PREFIX + "%",))
        db.commit()


@pytest.fixture(autouse=True)
def _cleanup():
    _clean()
    yield
    _clean()
    app.dependency_overrides.pop(require_org_member, None)


def test_pure_matrix_local_and_platform_admin():
    assert user_can_edit_runtime_tags({"id": 1, "username": "mallory"}, 0) is True
    assert user_can_edit_runtime_tags(
        {"id": 1, "username": "mallory", "is_platform_admin": True}, 42,
        owner_name="someone-else") is True


def test_pure_matrix_credential_owner_case_insensitive():
    user = {"id": 1, "username": "Alice"}
    assert user_can_edit_runtime_tags(user, 42, owner_name="alice") is True
    assert user_can_edit_runtime_tags(user, 42, owner_name="ALICE") is True
    assert user_can_edit_runtime_tags(user, 42, owner_name="bob") is False


def test_pure_matrix_credential_org_roles(monkeypatch):
    import src.domains.mgmt.user.org_db as org_db
    monkeypatch.setattr(org_db, "get_member_role",
                        lambda uid, org_id: "admin" if org_id == "org-admin" else "member")
    user = {"id": 7, "username": "member-user"}
    assert user_can_edit_runtime_tags(user, 42, owner_name="other", org_id="org-admin") is True
    assert user_can_edit_runtime_tags(user, 42, owner_name="other", org_id="org-member") is False
    # 预解析的 org_role 优先，不再重复查询
    assert user_can_edit_runtime_tags(
        user, 42, owner_name="other", org_id="org-x", org_role="owner") is True


def test_write_dependency_uses_same_pure_judgment(monkeypatch):
    """写依赖与读能力位必须同源（源码级 + 行为级）。"""
    import inspect
    from src.domains.runtime import public as rt_public

    assert "user_can_edit_runtime_tags" in inspect.getsource(_check_runtime_owner_or_admin)

    def _read_one(name, params):
        if name == "runtime_credential_ref_any":
            return (42,)
        if name == "runtime_credential_owner_org_any":
            return ("alice", "")
        raise AssertionError(name)

    monkeypatch.setattr(rt_public, "read_one_any", _read_one)
    user = {"id": 1, "username": "ALICE"}
    assert _check_runtime_owner_or_admin(7, user) is user

    with pytest.raises(Exception) as exc:
        _check_runtime_owner_or_admin(7, {"id": 2, "username": "mallory"})
    assert getattr(exc.value, "status_code", None) == 403


def _client_as(user):
    app.dependency_overrides[require_org_member] = lambda: user
    return TestClient(app)


def test_list_and_detail_emit_can_edit_tags():
    """列表/详情逐条下发 can_edit_tags；本机、owner、组织管理员 true，其他人 false。"""
    from src.domains.mgmt.user.org_db import add_org_member, create_org

    user = {"id": 4917, "username": "me", "auth_type": "jwt"}
    local_rid = _mk_runtime("local", owner_id="")

    mine_cid = _mk_cred("me")
    mine_rid = _mk_runtime("mine", cid=mine_cid)

    other_cid = _mk_cred("other")
    other_rid = _mk_runtime("other", cid=other_cid)

    org = create_org(PREFIX + "org-" + secrets.token_hex(3),
                     PREFIX + "org-" + secrets.token_hex(3), "9100", description="")
    org_id = str(org["id"])
    add_org_member(org_id, 4917, role="admin")
    org_admin_cid = _mk_cred("other2", org_id=org_id)
    org_admin_rid = _mk_runtime("org-admin", cid=org_admin_cid)

    org_member = create_org(PREFIX + "orgm-" + secrets.token_hex(3),
                            PREFIX + "orgm-" + secrets.token_hex(3), "9100", description="")
    orgm_id = str(org_member["id"])
    add_org_member(orgm_id, 4917, role="member")
    org_member_cid = _mk_cred("other3", org_id=orgm_id)
    org_member_rid = _mk_runtime("org-member", cid=org_member_cid)

    client = _client_as(user)
    r = client.get("/api/settings/agent-runtimes?page=1&page_size=0")
    assert r.status_code == 200, r.text
    by_id = {rt["id"]: rt for rt in r.json()["runtimes"]}
    assert by_id[local_rid]["can_edit_tags"] is True
    assert by_id[mine_rid]["can_edit_tags"] is True
    assert by_id[other_rid]["can_edit_tags"] is False
    assert by_id[org_admin_rid]["can_edit_tags"] is True
    assert by_id[org_member_rid]["can_edit_tags"] is False

    d = client.get(f"/api/settings/agent-runtimes/{other_rid}")
    assert d.status_code == 200, d.text
    assert d.json()["can_edit_tags"] is False

# ── 前端置灰/提示回归（源级 + i18n 双包）─────────────────────────────────

FE = Path(__file__).resolve().parent.parent / "src" / "api" / "frontend"
VUE = FE / "app" / "src" / "views" / "RuntimesView.vue"
ZH_RUNTIMES = FE / "shell" / "locales" / "zh" / "runtimes.json"
EN_RUNTIMES = FE / "shell" / "locales" / "en" / "runtimes.json"


def _fn_body(src, name):
    """按大括号配对抽取函数体（避免正则被嵌套块截断）。"""
    i = src.index("function " + name + "(")
    start = src.index("{", i)
    depth = 0
    for j in range(start, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start + 1:j]
    raise AssertionError(name + " 括号不闭合")


def test_frontend_gates_tags_edit_by_can_edit_tags():
    import re
    src = VUE.read_text(encoding="utf-8")

    body = _fn_body(src, "canEditTags")
    assert "rt.can_edit_tags === true" in body, "canEditTags 必须只认服务端 true，缺省 false"

    body = _fn_body(src, "edTagDisabled")
    assert "if (!canEditTags(engineDetail.value)) return true" in body, \
        "无权限时复选框必须置灰"

    assert re.search(r":disabled=\"!canEditTags\(engineDetail\)\"", src), "保存标签按钮必须置灰"
    assert re.search(r":title=\"canEditTags\(engineDetail\) \? '' : t\('label\.tags_no_permission'\)\"", src), \
        "置灰提示必须挂 label 容器 / 保存按钮"
    assert "'rtv-ed-taglbl-disabled': !canEditTags(engineDetail)" in src, "无权限需带禁用光标样式"

    body = _fn_body(src, "saveEngineTags")
    assert "if (!canEditTags(rt))" in body, "saveEngineTags 入口必须拦截无权限保存"
    assert body.index("if (!canEditTags(rt))") < body.index("API()"), \
        "无权限返回必须早于任何 API 调用（不得发起 PUT /tags）"


def test_i18n_permission_hint_both_packs():
    import json
    zh = json.loads(ZH_RUNTIMES.read_text(encoding="utf-8"))
    en = json.loads(EN_RUNTIMES.read_text(encoding="utf-8"))
    assert zh["label"]["tags_no_permission"], "zh 缺少 label.tags_no_permission"
    assert en["label"]["tags_no_permission"], "en 缺少 label.tags_no_permission"
    assert zh["toast"]["tags_no_permission"], "zh 缺少 toast.tags_no_permission"
    assert en["toast"]["tags_no_permission"], "en 缺少 toast.tags_no_permission"
    assert "权限不足" in zh["label"]["tags_no_permission"]


def test_list_can_edit_tags_recognizes_platform_admin():
    admin = {"id": 9917, "username": "ops-admin", "auth_type": "jwt", "is_platform_admin": True}
    other_cid = _mk_cred("someone")
    rid = _mk_runtime("admin-view", cid=other_cid)
    client = _client_as(admin)
    r = client.get("/api/settings/agent-runtimes?page=1&page_size=0")
    assert r.status_code == 200, r.text
    row = {rt["id"]: rt for rt in r.json()["runtimes"]}[rid]
    assert row["can_edit_tags"] is True
