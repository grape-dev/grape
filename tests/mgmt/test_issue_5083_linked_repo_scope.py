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
        if created:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _seed_scene():
    _seed_managed(RK, name="linked5083")
    _seed_user_repo(RK, name="linked5083")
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
        self.a2a_tail_template = None
        self.evaluation_type = None
        self.linked_repos = linked_repos or []


def _save(linked_repos, org_id=None):
    from src.domains.mgmt.routes.scenes import save_advanced_options
    user = {"id": USER_ID, "auth_type": "jwt"}
    if org_id:
        user["org_id"] = org_id
    return save_advanced_options(
        SCENE_ID, _Body("main", [], linked_repos), user=user, repo=REPO_PARAM)


def _put_route(headers, linked_repos, org_id=None):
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
    from fastapi.testclient import TestClient
    from src.api.main import app
    h = dict(headers)
    if org_id:
        h["X-Org-ID"] = org_id
    client = TestClient(app)
    return client.put(
        f"/api/scenes/{SCENE_ID}",
        params={"repo": REPO_PARAM},
        json={"nodes": [{"id": "coding", "tag": "coding", "enabled": False}],
              "linked_repos": linked_repos},
        headers=h)


def _read_linked():
    from src.domains.mgmt.routes.scenes import get_advanced_options
    d = get_advanced_options(SCENE_ID, user={"id": USER_ID}, repo=REPO_PARAM)
    return d["linked_repos"]


def test_unmanaged_repo_can_be_linked_and_echoed():
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _save([{"repo_key": UNMANAGED, "branch": "dev"}])
    assert _read_linked() == [{"repo_key": UNMANAGED, "branch": "dev"}]


def test_hosted_repo_behaviour_unchanged():
    _seed_scene()
    _seed_managed(HOSTED, name="hosted5083")
    _seed_user_repo(HOSTED, name="hosted5083")
    _save([{"repo_key": HOSTED, "branch": "release"}])
    assert _read_linked() == [{"repo_key": HOSTED, "branch": "release"}]


def test_bare_repo_key_accepted_for_operable_repo():
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    _save([{"repo_key": "org/unmanaged5083", "branch": "main"}])
    assert _read_linked() == [{"repo_key": "org/unmanaged5083", "branch": "main"}]


def test_forbidden_repo_rejected():
    _seed_scene()
    with pytest.raises(HTTPException) as ei:
        _save([{"repo_key": FORBIDDEN, "branch": "main"}])
    assert ei.value.status_code == 403


def test_cross_org_isolation_enforced():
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
    _seed_scene()
    _seed_user_repo(RK, name="linked5083", user_id=route_user["id"])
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
    _seed_managed(RK, name="linked5083")
    _seed_user_repo(RK, name="linked5083", user_id=route_user["id"])
    _seed_org(ORG_A)
    _seed_org(ORG_B)
    _seed_member(ORG_A, route_user["id"])
    _seed_member(ORG_B, route_user["id"])
    _seed_managed(CROSS_ORG, name="crossorg5083", org_id=ORG_A)
    _seed_user_repo(CROSS_ORG, name="crossorg5083", user_id=route_user["id"])


def test_route_create_scene_cross_org_isolation(route_user):
    _seed_cross_org(route_user)

    r = _post_scene_route(route_user["headers"],
                          [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert r.status_code == 403, r.text

    r = _post_scene_route(route_user["headers"],
                          [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 200, r.text


def test_route_update_scene_cross_org_isolation(route_user):
    _seed_scene()
    _seed_user_repo(RK, name="linked5083", user_id=route_user["id"])
    _seed_cross_org(route_user)

    r = _put_scene_route(route_user["headers"],
                         [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_B)
    assert r.status_code == 403, r.text

    r = _put_scene_route(route_user["headers"],
                         [{"repo_key": CROSS_ORG, "branch": "main"}], org_id=ORG_A)
    assert r.status_code == 200, r.text


def test_route_create_update_session_token_rejected(route_user):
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
    rows = [{"repo_key": HIDDEN_PLATFORM}, {"repo_key": UNMANAGED}]
    out = _drop_broken_platform_rows(rows, ())
    assert [r["repo_key"] for r in out] == [UNMANAGED]


def test_cross_platform_prefixed_key_requires_exact_match():
    _seed_scene()
    _seed_user_repo(CROSS_PLATFORM, name="plat5083")
    with pytest.raises(HTTPException) as ei:
        _save([{"repo_key": "github:org/plat5083", "branch": "main"}])
    assert ei.value.status_code == 403
    _save([{"repo_key": "org/plat5083", "branch": "main"}])
    assert _read_linked() == [{"repo_key": "org/plat5083", "branch": "main"}]


def test_linked_repo_limit_still_five():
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
    _seed_managed(RK, name="linked5083")
    _seed_user_repo(RK, name="linked5083", user_id=user_id)
    body = CreateSceneRequest(
        name="s5083-create",
        nodes=[SceneNodeInput(id="coding", tag="coding", enabled=False)],
        linked_repos=linked_repos)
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
    _seed_user_repo(RK, name="linked5083", user_id=user_id)
    body = UpdateSceneRequest(
        nodes=[SceneNodeInput(id="coding", tag="coding", enabled=False)],
        linked_repos=linked_repos)
    return update_scene(
        SCENE_ID, body, user={"id": user_id, "username": "t5083"}, repo=REPO_PARAM)


def _read_linked_column():
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    scene = _query_scene_by_id(SCENE_ID, repo_key=RK) or {}
    return scene.get("linked_repos") or []


def test_create_scene_validates_linked_repo_access():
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
    repos = []
    for i in range(6):
        rk = f"gitcode:org/limit5083-{i}"
        _seed_user_repo(rk, name=f"limit5083-{i}")
        repos.append({"repo_key": rk, "branch": "main"})
    with pytest.raises(HTTPException) as ei:
        _create(repos)
    assert ei.value.status_code == 400


def test_update_scene_validates_linked_repo_access():
    _seed_scene()
    _seed_user_repo(UNMANAGED, name="unmanaged5083")
    with pytest.raises(HTTPException) as ei:
        _update([{"repo_key": FORBIDDEN, "branch": "main"}])
    assert ei.value.status_code == 403

    _update([{"repo_key": UNMANAGED, "branch": "release"}])
    assert _read_linked_column() == [{"repo_key": UNMANAGED, "branch": "release"}]


def test_update_scene_linked_repo_none_keeps_existing():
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
    assert out["hostedLabel"] == "org/a (linked_repo_hosted)"
    assert out["unmanagedLabel"] == "org/b (linked_repo_unmanaged)"
    assert out["hostedFlag"] is True
    assert out["webhookMissingIsHosted"] is True
    assert out["webhookMissingLabel"] == "org/c (linked_repo_hosted)"


def test_frontend_linked_repo_branch_fallback_behaviour():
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
    assert out["unmanagedBranches"] == [{"name": "main"}]
    assert out["unmanagedBranch"] == "main"
    assert out["unmanagedToast"] == "linked_repo_branch_fallback"
    assert out["managedBranches"] == []
    assert out["managedToast"] == ""
    assert out["notReadyBranches"] == []
    assert out["notReadyToast"] == ""
    assert out["noOptionBranches"] == []


def test_frontend_view_uses_helpers_and_awaits_options():
    src = _frontend_view_source()
    assert "from '../lib/linked-repo.js'" in src
    assert "Promise.all([reposReq, optionsReq])" in src
    assert "linkedRepoOptionsReady" in src
    assert "linkedRepoBranchFallback(linkedRepoOptionsReady.value, opt)" in src


def test_frontend_create_scene_avoids_duplicate_on_adv_failure():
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
    assert out["payload"]["linked_repos"] == [{"repo_key": "gitee:org/x", "branch": "dev"}]
    assert out["payload"]["scope"] == "repo"
    assert out["payload"]["pr_subscription_enabled"] is True
    assert out["okNav"] == {"view": "dash", "sceneId": ""}
    assert out["failNav"] == {"view": "scene-detail-local", "sceneId": "scene-5083"}


def test_frontend_view_wires_create_helpers_to_prevent_duplicate():
    src = _frontend_view_source()
    assert "sceneCreatePayload({" in src
    assert "linkedRepos: lr" in src
    assert "sceneCreateDoneTarget(r.scene_id, false)" in src
    assert "sceneCreateDoneTarget(r.scene_id, true)" in src


class TestLinkedReposAuditTrail:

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
