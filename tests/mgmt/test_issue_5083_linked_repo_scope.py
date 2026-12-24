# -*- coding: utf-8 -*-
"""Issue #5083：「项目场景-关联仓库」选择面拓展为全量可操作仓库。

覆盖：
  - 未托管仓库（不在 managed_repos）可直接保存关联；
  - 已托管仓库关联行为不回归；
  - 跨组织隔离：他组织托管的仓库保存关联被 403 拒绝，同组织可保存；
  - 跨平台越权：带平台前缀的 repo_key 精确匹配，历史裸键按候选集匹配；
  - {repo_key, branch} 结构保留、5 个上限不变；
  - 前端关联仓库纯函数（回显规范化 / 托管标识）的行为测试。
"""
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/linked5083"
REPO_PARAM = "org/linked5083"
SCENE_ID = "s5083"
USER_ID = "950831"

HOSTED = "gitcode:org/hosted5083"
UNMANAGED = "gitcode:org/unmanaged5083"
FORBIDDEN = "gitcode:org/forbidden5083"
CROSS_ORG = "gitcode:org/crossorg5083"
CROSS_PLATFORM = "gitcode:org/plat5083"
HIDDEN_PLATFORM = "github:org/hidden5083"

ORG_A = "org5083a"
ORG_B = "org5083b"

ALL_REPO_KEYS = (RK, HOSTED, UNMANAGED, FORBIDDEN, CROSS_ORG, CROSS_PLATFORM, HIDDEN_PLATFORM)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def _wipe():
    with db_lock:
        c = db.cursor()
        for rk in ALL_REPO_KEYS:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE_ID,))
        c.execute("DELETE FROM org_member WHERE org_id IN (?,?)", (ORG_A, ORG_B))
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (ORG_A, ORG_B))
        c.execute("DELETE FROM session_api_tokens WHERE session_key=?", ("sess-5083-route",))
        db.commit()


@pytest.fixture(scope="module")
def route_user():
    """真实账号 + JWT：路由级用例必须经 require_org_member 解析组织上下文。"""
    from src.domains.mgmt.auth.grape_account_db import (
        create_grape_account, get_grape_account_by_username,
    )
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    acc = create_grape_account("t5083route", "", "pw5083")
    created = bool(acc)
    if not acc:
        acc = get_grape_account_by_username("t5083route")
    uid = str(acc["id"])
    headers = {"Authorization": "Bearer " + create_access_token(uid, acc["username"])}
    yield {"id": uid, "headers": headers}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key=?", ("sess-5083-route",))
        c.execute("DELETE FROM org_member WHERE user_id=?", (uid,))
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        # 复用同名既有账号时只清测试数据，不删账号本身。
        if created:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _seed_scene():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,?,?)",
            (SCENE_ID, "Linked Scope", RK, "[]", 1, "{}"))
        db.commit()


def _seed_user_repo(repo_key, owner="org", name="repo", user_id=USER_ID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO user_repos "
            "(user_id, repo_key, owner, name, is_admin, is_join) VALUES (?,?,?,?,1,1)",
            (user_id, repo_key, owner, name))
        db.commit()


def _seed_member(org_id, user_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO org_member (org_id, user_id, role) VALUES (?,?,'owner')",
            (org_id, user_id))
        db.commit()


def _seed_managed(repo_key, owner="org", name="repo", org_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,?)",
            (repo_key, owner, name, name, org_id))
        db.commit()


def _seed_org(org_id, personal=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal) "
            "VALUES (?,?,?,?,?)",
            (org_id, org_id, org_id, USER_ID, personal))
        db.commit()


class _Body:
    def __init__(self, work_branch="main", custom_fields=None, linked_repos=None):
        self.work_branch = work_branch
        self.custom_fields = custom_fields or []
        self.linked_repos = linked_repos or []


def _save(linked_repos, org_id=None):
    from src.domains.mgmt.routes.scenes import save_advanced_options
    user = {"id": USER_ID, "auth_type": "jwt"}
    if org_id:
        user["org_id"] = org_id
    return save_advanced_options(
        SCENE_ID, _Body("main", [], linked_repos), user=user, repo=REPO_PARAM)


def _put_route(headers, linked_repos, org_id=None):
    """路由级 PUT：经 TestClient 走真实依赖链（require_org_member 解析 X-Org-ID）。"""
    from fastapi.testclient import TestClient
    from src.api.main import app
    h = dict(headers)
    if org_id:
        h["X-Org-ID"] = org_id
    client = TestClient(app)
    return client.put(
        f"/api/scenes/{SCENE_ID}/advanced-options",
        params={"repo": REPO_PARAM},
        json={"work_branch": "main", "custom_fields": [], "linked_repos": linked_repos},
        headers=h)


def _post_scene_route(headers, linked_repos, org_id=None):
    """路由级 POST /scenes：create 路径同样经 require_org_member 注入组织上下文。"""
    from fastapi.testclient import TestClient
    from src.api.main import app
    h = dict(headers)
    if org_id:
        h["X-Org-ID"] = org_id
    client = TestClient(app)
    return client.post(
        "/api/scenes",
        params={"repo": REPO_PARAM},
        json={"name": "s5083-route-create",
              "nodes": [{"id": "coding", "tag": "coding", "enabled": False}],
              "linked_repos": linked_repos},
        headers=h)


def _put_scene_route(headers, linked_repos, org_id=None):
    """路由级 PUT /scenes/{id}：update 路径同样经 require_org_member 注入组织上下文。"""
    from fastapi.testclient import TestClient
    from src.api.main import app
    h = dict(headers)
    if org_id:
        h["X-Org-ID"] = org_id
    client = TestClient(app)
    return client.put(
        f"/api/scenes/{SCENE_ID}",
        params={"repo": REPO_PARAM},
        json={"nodes": [{"id": "coding", "tag": "coding"}], "linked_repos": linked_repos},
        headers=h)


def _read_linked():
    from src.domains.mgmt.routes.scenes import get_advanced_options
    d = get_advanced_options(SCENE_ID, user={"id": USER_ID}, repo=REPO_PARAM)
    return d["linked_repos"]


def test_unmanaged_repo_can_be_linked_and_echoed():
    """未托管仓库（仅 user_repos 有记录）可保存并正确回显。"""
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _save([{"repo_key": UNMANAGED, "branch": "dev"}])
    assert _read_linked() == [{"repo_key": UNMANAGED, "branch": "dev"}]


def test_hosted_repo_behaviour_unchanged():
    """已托管仓库关联、分支保存行为不回归。"""
    _seed_scene()
    _seed_managed(HOSTED, name="hosted5083")
    _seed_user_repo(HOSTED, name="hosted5083")
    _save([{"repo_key": HOSTED, "branch": "release"}])
    assert _read_linked() == [{"repo_key": HOSTED, "branch": "release"}]


def test_bare_repo_key_accepted_for_operable_repo():
    """历史裸 repo_key（无平台前缀）按候选集匹配，仍可保存。"""
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _save([{"repo_key": "org/unmanaged5083", "branch": "main"}])
    assert _read_linked() == [{"repo_key": "org/unmanaged5083", "branch": "main"}]


def test_forbidden_repo_rejected():
    """不在可操作集合内的仓库被 403 拒绝。"""
    _seed_scene()
    with pytest.raises(HTTPException) as ei:
        _save([{"repo_key": FORBIDDEN, "branch": "main"}])
    assert ei.value.status_code == 403


def test_cross_org_isolation_enforced():
    """跨组织隔离：他组织托管的仓库被拒绝，同组织可保存。"""
    _seed_scene()
    _seed_org(ORG_A)
    _seed_org(ORG_B)
    _seed_managed(CROSS_ORG, name="crossorg5083", org_id=ORG_A)
    _seed_user_repo(CROSS_ORG, name="crossorg5083")

    with pytest.raises(HTTPException) as ei:
        _save([{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert ei.value.status_code == 403

    _save([{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert _read_linked() == [{"repo_key": CROSS_ORG, "branch": "main"}]


def test_route_cross_org_isolation_enforced(route_user):
    """路由级（TestClient + X-Org-ID）：他组织托管仓库 403，同组织 200。

    覆盖 require_org_member 注入 org_id 的真实链路——若依赖被回退，本用例会转红。
    """
    _seed_scene()
    _seed_org(ORG_A)
    _seed_org(ORG_B)
    _seed_member(ORG_A, route_user["id"])
    _seed_member(ORG_B, route_user["id"])
    _seed_managed(CROSS_ORG, name="crossorg5083", org_id=ORG_A)
    _seed_user_repo(CROSS_ORG, name="crossorg5083", user_id=route_user["id"])

    r = _put_route(route_user["headers"],
                   [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert r.status_code == 403, r.text

    r = _put_route(route_user["headers"],
                   [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 200, r.text


def test_route_session_token_rejected(route_user):
    """路由级令牌作用域：tk_ 会话令牌仍被 PUT 拒绝（user_only 契约不回退）。"""
    from src.kernel.auth_sdk import auth_token
    _seed_scene()
    _seed_org(ORG_A)
    _seed_member(ORG_A, route_user["id"])
    _seed_user_repo(UNMANAGED, name="unmanaged5083", user_id=route_user["id"])
    tk = auth_token.issue_session_token(
        session_key="sess-5083-route", repo_key=RK, agent_type="chat",
        user_id=route_user["id"])
    r = _put_route({"Authorization": "Bearer " + tk},
                   [{"repo_key": UNMANAGED, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 403, r.text


def _seed_cross_org(route_user):
    _seed_org(ORG_A)
    _seed_org(ORG_B)
    _seed_member(ORG_A, route_user["id"])
    _seed_member(ORG_B, route_user["id"])
    _seed_managed(CROSS_ORG, name="crossorg5083", org_id=ORG_A)
    _seed_user_repo(CROSS_ORG, name="crossorg5083", user_id=route_user["id"])


def test_route_create_scene_cross_org_isolation(route_user):
    """路由级 create（POST /scenes + X-Org-ID）：他组织托管仓库 403，同组织 200。

    防回归：create 若回退为不解析组织上下文的依赖，用例会转红。
    """
    _seed_cross_org(route_user)

    r = _post_scene_route(route_user["headers"],
                          [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert r.status_code == 403, r.text

    r = _post_scene_route(route_user["headers"],
                          [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 200, r.text


def test_route_update_scene_cross_org_isolation(route_user):
    """路由级 update（PUT /scenes/{id} + X-Org-ID）：他组织托管仓库 403，同组织 200。"""
    _seed_scene()
    _seed_cross_org(route_user)

    r = _put_scene_route(route_user["headers"],
                         [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert r.status_code == 403, r.text

    r = _put_scene_route(route_user["headers"],
                         [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 200, r.text


def test_route_create_update_session_token_rejected(route_user):
    """create/update 的 user_only 契约不回退：tk_ 会话令牌仍 403。"""
    from src.kernel.auth_sdk import auth_token
    _seed_scene()
    _seed_org(ORG_A)
    _seed_member(ORG_A, route_user["id"])
    _seed_user_repo(UNMANAGED, name="unmanaged5083", user_id=route_user["id"])
    tk = auth_token.issue_session_token(
        session_key="sess-5083-route", repo_key=RK, agent_type="chat",
        user_id=route_user["id"])
    h = {"Authorization": "Bearer " + tk}
    payload = [{"repo_key": UNMANAGED, "branch": "main"}]
    assert _post_scene_route(h, payload, org_id=ORG_A).status_code == 403
    assert _put_scene_route(h, payload, org_id=ORG_A).status_code == 403


def test_operable_repo_keys_and_member_align_on_platform_visibility(monkeypatch):
    """operable_repo_keys 与 member 共用可见性过滤：禁用平台仓库两边都不可见。"""
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _seed_user_repo(HIDDEN_PLATFORM, owner="org", name="hidden5083")
    import src.domains.platform.public as _platform_public
    _real = _platform_public.is_platform_visible

    def _fake(provider):
        return False if provider == "github" else _real(provider)

    monkeypatch.setattr(_platform_public, "is_platform_visible", _fake)
    from src.domains.mgmt.routes.repos import (
        _drop_broken_platform_rows, operable_repo_keys,
    )
    keys = operable_repo_keys({"id": USER_ID})
    assert UNMANAGED in keys
    assert HIDDEN_PLATFORM not in keys
    # member 返回路径复用的同一过滤器也必须剔除该行（下拉不可见 → 保存不会 403）
    rows = [{"repo_key": HIDDEN_PLATFORM}, {"repo_key": UNMANAGED}]
    out = _drop_broken_platform_rows(rows, ())
    assert [r["repo_key"] for r in out] == [UNMANAGED]


def test_cross_platform_prefixed_key_requires_exact_match():
    """带前缀键精确匹配：仅他平台同名仓库授权时不得放行；裸键仍按候选集。"""
    _seed_scene()
    _seed_user_repo(CROSS_PLATFORM, name="plat5083")
    with pytest.raises(HTTPException) as ei:
        _save([{"repo_key": "github:org/plat5083", "branch": "main"}])
    assert ei.value.status_code == 403
    _save([{"repo_key": "org/plat5083", "branch": "main"}])
    assert _read_linked() == [{"repo_key": "org/plat5083", "branch": "main"}]


def test_linked_repo_limit_still_five():
    """关联仓库上限 5 个保持不变（超过仍 400）。"""
    _seed_scene()
    repos = []
    for i in range(6):
        rk = f"gitcode:org/limit5083-{i}"
        _seed_user_repo(rk, name=f"limit5083-{i}")
        repos.append({"repo_key": rk, "branch": "main"})
    with pytest.raises(HTTPException) as ei:
        _save(repos)
    assert ei.value.status_code == 400


def _create(linked_repos, user_id=USER_ID):
    from src.domains.mgmt.routes import scenes as _scenes
    from src.domains.mgmt.routes.scenes import (
        CreateSceneRequest, SceneNodeInput, create_scene,
    )
    body = CreateSceneRequest(
        name="s5083-create",
        nodes=[SceneNodeInput(id="coding", tag="coding", skill="")],
        linked_repos=linked_repos)
    # 本用例只验证 linked_repos 权限校验；隔离 Issue #4443 的池能力探针（与关联仓库无关）。
    _orig = _scenes._validate_scene_pool_capability
    _scenes._validate_scene_pool_capability = lambda *a, **k: None
    try:
        return create_scene(
            body, user={"id": user_id, "username": "t5083"}, repo=REPO_PARAM)
    finally:
        _scenes._validate_scene_pool_capability = _orig


def _update(linked_repos, user_id=USER_ID):
    from src.domains.mgmt.routes.scenes import (
        SceneNodeInput, UpdateSceneRequest, update_scene,
    )
    body = UpdateSceneRequest(
        nodes=[SceneNodeInput(id="coding", tag="coding", skill="")],
        linked_repos=linked_repos)
    return update_scene(
        SCENE_ID, body, user={"id": user_id, "username": "t5083"}, repo=REPO_PARAM)


def _read_linked_column():
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    scene = _query_scene_by_id(SCENE_ID, repo_key=RK) or {}
    return scene.get("linked_repos") or []


def test_create_scene_validates_linked_repo_access():
    """创建路径（POST /scenes）同样按可操作集合校验，不能绕过 advanced-options 403。"""
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    created = _create([{"repo_key": UNMANAGED, "branch": "dev"}])
    scene_id = created["scene_id"]
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    scene = _query_scene_by_id(scene_id, repo_key=RK) or {}
    assert scene.get("linked_repos") == [{"repo_key": UNMANAGED, "branch": "dev"}]

    with pytest.raises(HTTPException) as ei:
        _create([{"repo_key": FORBIDDEN, "branch": "main"}])
    assert ei.value.status_code == 403


def test_create_scene_linked_repo_limit():
    """创建路径同样执行 5 个上限。"""
    repos = []
    for i in range(6):
        rk = f"gitcode:org/limit5083-{i}"
        _seed_user_repo(rk, name=f"limit5083-{i}")
        repos.append({"repo_key": rk, "branch": "main"})
    with pytest.raises(HTTPException) as ei:
        _create(repos)
    assert ei.value.status_code == 400


def test_update_scene_validates_linked_repo_access():
    """更新路径（PUT /scenes/{id}）同样校验：无权限 403，可操作集合可保存。"""
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    with pytest.raises(HTTPException) as ei:
        _update([{"repo_key": FORBIDDEN, "branch": "main"}])
    assert ei.value.status_code == 403

    _update([{"repo_key": UNMANAGED, "branch": "release"}])
    assert _read_linked_column() == [{"repo_key": UNMANAGED, "branch": "release"}]


def test_update_scene_linked_repo_none_keeps_existing():
    """linked_repos=None 表示不更新，不触发校验也不覆盖已有配置。"""
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _update([{"repo_key": UNMANAGED, "branch": "main"}])
    _update(None)
    assert _read_linked_column() == [{"repo_key": UNMANAGED, "branch": "main"}]


def _frontend_view_source():
    path = os.path.join(
        os.path.dirname(__file__), "..", "..",
        "src", "api", "frontend", "app", "src", "views", "DashboardView.vue")
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_frontend_linked_repo_helpers_behaviour(tmp_path):
    """前端关联仓库纯函数行为：历史裸键规范化、带前缀键仅精确匹配、托管标识以 in_managed 为准。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    lib = os.path.join(
        os.path.dirname(__file__), "..", "..",
        "src", "api", "frontend", "app", "src", "lib", "linked-repo.js")
    lib_url = "file://" + os.path.abspath(lib)
    script = """
import {
  linkedRepoDisplayName,
  linkedRepoIsHosted,
  linkedRepoOptionFor,
  normalizeLinkedRepoKey,
} from %s;
const opts = [
  { repo_key: 'gitcode:org/a', full_name: 'org/a', is_hosted: true },
  { repo_key: 'gitcode:org/b', full_name: 'org/b', is_hosted: false },
];
const out = {
  exact: (linkedRepoOptionFor('gitcode:org/b', opts) || {}).repo_key || '',
  bareUnique: (linkedRepoOptionFor('org/b', opts) || {}).repo_key || '',
  prefixedCross: (linkedRepoOptionFor('github:org/a', opts) || {}).repo_key || '',
  bareNorm: normalizeLinkedRepoKey('org/b', opts),
  unknownNorm: normalizeLinkedRepoKey('org/z', opts),
  hostedLabel: linkedRepoDisplayName(opts[0], function (k) { return k }),
  unmanagedLabel: linkedRepoDisplayName(opts[1], function (k) { return k }),
  hostedFlag: linkedRepoIsHosted(opts[0]),
  webhookMissingIsHosted: linkedRepoIsHosted(
    { repo_key: 'gitcode:org/c', in_managed: true, is_hosted: false }),
  webhookMissingLabel: linkedRepoDisplayName(
    { repo_key: 'gitcode:org/c', full_name: 'org/c', in_managed: true, is_hosted: false },
    function (k) { return k }),
};
console.log(JSON.stringify(out));
""" % json.dumps(lib_url)
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    assert out["exact"] == "gitcode:org/b"
    assert out["bareUnique"] == "gitcode:org/b"
    assert out["prefixedCross"] == ""
    assert out["bareNorm"] == "gitcode:org/b"
    assert out["unknownNorm"] == "org/z"
    # 括号用 ASCII（locale 中立），避免英文 locale 出现中文全角括号
    assert out["hostedLabel"] == "org/a (linked_repo_hosted)"
    assert out["unmanagedLabel"] == "org/b (linked_repo_unmanaged)"
    assert out["hostedFlag"] is True
    assert out["webhookMissingIsHosted"] is True
    assert out["webhookMissingLabel"] == "org/c (linked_repo_hosted)"


def test_frontend_linked_repo_branch_fallback_behaviour():
    """分支接口失败降级行为：未托管选项 + 选项就绪 → toast 提示 + 分支降级 main。

    Acceptance 6 要求覆盖分支降级；这里直接驱动视图所用的纯函数，
    断言返回状态（不抛错即不阻断保存主流程）。
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    lib = os.path.join(
        os.path.dirname(__file__), "..", "..",
        "src", "api", "frontend", "app", "src", "lib", "linked-repo.js")
    lib_url = "file://" + os.path.abspath(lib)
    script = """
import { linkedRepoBranchFallback } from %s;
const unmanaged = { repo_key: 'gitee:org/u', full_name: 'org/u', in_managed: false };
const managed = { repo_key: 'gitcode:org/m', full_name: 'org/m', in_managed: true };
const unmanagedReady = linkedRepoBranchFallback(true, unmanaged);
const managedReady = linkedRepoBranchFallback(true, managed);
const unmanagedNotReady = linkedRepoBranchFallback(false, unmanaged);
const noOption = linkedRepoBranchFallback(true, null);
console.log(JSON.stringify({
  unmanagedBranches: unmanagedReady.branches,
  unmanagedBranch: unmanagedReady.fallbackBranch,
  unmanagedToast: unmanagedReady.toastKey,
  managedBranches: managedReady.branches,
  managedToast: managedReady.toastKey,
  notReadyBranches: unmanagedNotReady.branches,
  notReadyToast: unmanagedNotReady.toastKey,
  noOptionBranches: noOption.branches,
}));
""" % json.dumps(lib_url)
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    # 未托管 + 选项就绪：降级 main 并提示
    assert out["unmanagedBranches"] == [{"name": "main"}]
    assert out["unmanagedBranch"] == "main"
    assert out["unmanagedToast"] == "linked_repo_branch_fallback"
    # 已托管：不降级、不提示（避免误伤）
    assert out["managedBranches"] == []
    assert out["managedToast"] == ""
    # 选项未就绪 / 无选项：静默清空，不误判未托管
    assert out["notReadyBranches"] == []
    assert out["notReadyToast"] == ""
    assert out["noOptionBranches"] == []


def test_frontend_view_uses_helpers_and_awaits_options():
    """视图接线：使用行为已测的纯函数，且选项列表就绪后才回填关联仓库。"""
    src = _frontend_view_source()
    assert "from '../lib/linked-repo.js'" in src
    assert "Promise.all([reposReq, optionsReq])" in src
    # 选项就绪闸门：未就绪不得按「未托管」降级/提示
    assert "linkedRepoOptionsReady" in src
    # 分支降级决策收敛到已做行为级测试的纯函数
    assert "linkedRepoBranchFallback(linkedRepoOptionsReady.value, opt)" in src


def test_frontend_create_scene_avoids_duplicate_on_adv_failure():
    """创建失败不重复建场景（P2）：linked_repos 随 create 提交；高级选项失败跳已建场景。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    lib = os.path.join(
        os.path.dirname(__file__), "..", "..",
        "src", "api", "frontend", "app", "src", "lib", "linked-repo.js")
    lib_url = "file://" + os.path.abspath(lib)
    script = """
import { sceneCreatePayload, sceneCreateDoneTarget } from %s;
const payload = sceneCreatePayload({
  name: 's5083', description: 'desc', nodes: [{ id: 'coding' }], icon: '📦',
  prSubscriptionEnabled: true,
  linkedRepos: [{ repo_key: 'gitee:org/x', branch: 'dev' }],
});
console.log(JSON.stringify({
  payload: payload,
  okNav: sceneCreateDoneTarget('scene-5083', true),
  failNav: sceneCreateDoneTarget('scene-5083', false),
}));
""" % json.dumps(lib_url)
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    # linked_repos 必须随 create 一次提交，失败即整体失败，不产生孤儿场景
    assert out["payload"]["linked_repos"] == [{"repo_key": "gitee:org/x", "branch": "dev"}]
    assert out["payload"]["scope"] == "repo"
    assert out["payload"]["pr_subscription_enabled"] is True
    # 高级选项成功回列表；失败跳已创建场景详情，禁止停留新建页重试再 POST
    assert out["okNav"] == {"view": "dash", "sceneId": ""}
    assert out["failNav"] == {"view": "scene-detail-local", "sceneId": "scene-5083"}


def test_frontend_view_wires_create_helpers_to_prevent_duplicate():
    """视图接线：create 请求带 linked_repos，高级选项失败按已建场景 id 跳转。"""
    src = _frontend_view_source()
    assert "sceneCreatePayload({" in src
    assert "linkedRepos: lr" in src
    assert "sceneCreateDoneTarget(r.scene_id, false)" in src
    assert "sceneCreateDoneTarget(r.scene_id, true)" in src


class TestLinkedReposAuditTrail:
    """MR !3108 架构复审 C-2：linked_repos 是授权面写操作，create/update/advanced-options
    三条成功写入路径必须落 scene_linked_repos_set 审计行（与 scene_pin/scene_copy 同口径）。"""

    def _rows(self, scene_id, action):
        with db_lock:
            rows = db.cursor().execute(
                "SELECT detail FROM audit_logs WHERE event_type='scene_linked_repos_set' "
                "AND detail LIKE ?", (f"%{scene_id}%",)).fetchall()
        out = []
        for (d,) in rows:
            j = json.loads(d)
            if j.get("action") == action:
                out.append(j)
        return out

    def _clear(self):
        with db_lock:
            db.cursor().execute(
                "DELETE FROM audit_logs WHERE event_type='scene_linked_repos_set'")
            db.commit()

    def test_create_scene_with_linked_repos_writes_audit(self):
        self._clear()
        _seed_user_repo(UNMANAGED, name="unmanaged5083")
        try:
            resp = _create([{"repo_key": UNMANAGED, "branch": "main"}])
            rows = self._rows(resp["scene_id"], "create")
            assert len(rows) == 1, (
                "create 带 linked_repos 必须写 scene_linked_repos_set 审计行（MR !3108 C-2）")
            assert rows[0]["repo_key"] == RK
            assert rows[0]["linked_repo_count"] == 1
            assert rows[0]["linked_repo_keys"] == [UNMANAGED]
        finally:
            self._clear()

    def test_update_scene_with_linked_repos_writes_audit(self):
        self._clear()
        _seed_scene()
        _seed_user_repo(UNMANAGED, name="unmanaged5083")
        try:
            _update([{"repo_key": UNMANAGED, "branch": "main"}])
            rows = self._rows(SCENE_ID, "update")
            assert len(rows) == 1, (
                "update 带 linked_repos 必须写 scene_linked_repos_set 审计行（MR !3108 C-2）")
            assert rows[0]["scene_id"] == SCENE_ID
            assert rows[0]["linked_repo_keys"] == [UNMANAGED]
        finally:
            self._clear()
