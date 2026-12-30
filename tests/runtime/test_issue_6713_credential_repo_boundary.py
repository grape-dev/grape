"""Issue #6713：多仓凭据的授权边界与显式主仓库语义（Spec v3）。

覆盖：
1) 绑定仓库只校验可见 + 托管：跨项目/跨组织、个人空间混团队仓均成功；
2) repo_filter 分支先校验调用方成员资格（非成员凭 repo 参数不可见）；
3) SQL 可见性 repo_key/owner_id 分支只认 scope='repo'；
4) 显式 primary_repo_key 归一（不依赖输入顺序、保留原主仓、越界回落排序首个）；
5) 主仓变更同步引擎注册行（agent_runtimes.repo_key/owner_id）；
6) repo-options 按各仓所属组织跨项目分组、bound 标注、视图过滤；
7) user scope 仍 owner-only；绑定仓成员（非 owner）可用。
"""
import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as rtp
from src.domains.mgmt.routes.settings import (
    _assert_caller_owns_repos,
    _make_visible_credential_fn,
    runtime_credential_repo_options,
    change_credential_scope,
    create_runtime_credential,
    update_credential_repos,
    list_runtime_credentials as list_credentials,
    CredReposBody,
    CredScopeBody,
    RuntimeCredBody,
)

_PREFIX = "t6713-"


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id IN "
                      "(SELECT id FROM runtime_credentials WHERE name LIKE ?)", (_PREFIX + "%",))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + "%",))
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (_PREFIX + "%",))
            # 平台前缀不固定：本套件同时登记 gitcode 与 github 的同名仓
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE ?", ("%" + _PREFIX + "%",))
            c.execute("DELETE FROM organization WHERE id LIKE ?", (_PREFIX + "%",))
            c.execute("DELETE FROM user_repos WHERE user_id IN "
                      "(SELECT id FROM grape_accounts WHERE username LIKE ?)", (_PREFIX + "%",))
            c.execute("DELETE FROM grape_accounts WHERE username LIKE ?", (_PREFIX + "%",))
            db.commit()

    _purge()
    yield
    _purge()


def _seed_user(suffix, repos):
    uid = _PREFIX + "u-" + suffix
    username = _PREFIX + suffix
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_accounts "
            "(id, username, email, password_hash, status) VALUES (?,?,?,?,1)",
            (uid, username, username + "@example.test", ""),
        )
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        for repo in repos:
            key = repo if ":" in repo else "gitcode:" + repo
            c.execute("INSERT INTO user_repos (user_id, repo_key, is_join) VALUES (?,?,1)",
                      (uid, key))
            full = key.split(":", 1)[-1]
            owner, name = full.split("/", 1)
            c.execute("INSERT OR IGNORE INTO managed_repos "
                      "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,'')",
                      (key, owner, name, full))
        db.commit()
    return {"id": uid, "username": username, "auth_type": "jwt", "org_id": ""}


def _seed_org(org_id, name):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal) "
                  "VALUES (?,?,?,?,0)", (org_id, name, org_id, ""))
        db.commit()


def _seed_personal_org(org_id, name, owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal) "
                  "VALUES (?,?,?,?,1)", (org_id, name, org_id, owner_id))
        db.commit()


def _seed_managed(repo_key, org_id=""):
    full = repo_key.split(":", 1)[-1]
    owner, name = full.split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,?)",
                  (repo_key, owner, name, full, org_id))
        db.commit()


def _mk_cred(suffix, scope="repo", owner_id="", owner_name="alice",
             repo_key="", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(name, device_name, scope, owner_id, owner_name, repo_key, token_hash, "
            "cred_type, platform, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_PREFIX + suffix, "dev-" + suffix, scope, owner_id, owner_name,
             repo_key, "h" + suffix, "pat", "gitcode", status),
        )
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_engine(suffix, credential_id):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (name, status, credential_id, healthy, installed) "
                  "VALUES (?,?,?,?,?)", (_PREFIX + suffix, "online", int(credential_id), 1, 1))
        rid = int(c.lastrowid)
        db.commit()
    return rid


def _cred_row(cid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT repo_key, owner_id, scope FROM runtime_credentials WHERE id=?", (cid,))
        return c.fetchone()


def _cred_org(cid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT org_id FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
        return (row[0] or "") if row else None


def _engine_repo(cid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT repo_key, owner_id FROM agent_runtimes WHERE credential_id=?", (cid,))
        return c.fetchone()


# ── 1. 可见 + 托管校验（跨项目/跨组织合法） ─────────────────────────────────
def test_assert_allows_cross_project_binding():
    _seed_org(_PREFIX + "org-a", "A")
    _seed_org(_PREFIX + "org-b", "B")
    _seed_managed("gitcode:" + _PREFIX + "a/r1", _PREFIX + "org-a")
    _seed_managed("gitcode:" + _PREFIX + "b/r1", _PREFIX + "org-b")
    user = _seed_user("cross", [_PREFIX + "a/r1", _PREFIX + "b/r1"])
    _assert_caller_owns_repos(
        user, ["gitcode:" + _PREFIX + "a/r1", "gitcode:" + _PREFIX + "b/r1"])


def test_assert_allows_same_project_multi_repo():
    _seed_org(_PREFIX + "org-s", "S")
    _seed_managed("gitcode:" + _PREFIX + "s/r1", _PREFIX + "org-s")
    _seed_managed("gitcode:" + _PREFIX + "s/r2", _PREFIX + "org-s")
    user = _seed_user("same", [_PREFIX + "s/r1", _PREFIX + "s/r2"])
    _assert_caller_owns_repos(
        user, ["gitcode:" + _PREFIX + "s/r1", "gitcode:" + _PREFIX + "s/r2"])


def test_assert_unassigned_orgs_do_not_block():
    user = _seed_user("unassigned", [_PREFIX + "u/r1", _PREFIX + "u/r2"])
    _assert_caller_owns_repos(
        user, ["gitcode:" + _PREFIX + "u/r1", "gitcode:" + _PREFIX + "u/r2"])


def test_assert_still_rejects_invisible_repo():
    user = _seed_user("visible", [_PREFIX + "v/r1"])
    with pytest.raises(HTTPException) as ei:
        _assert_caller_owns_repos(user, ["gitcode:" + _PREFIX + "v/other"])
    assert ei.value.status_code == 403


def test_assert_fails_closed_when_managed_lookup_errors(monkeypatch):
    user = _seed_user("lookup-fail", [_PREFIX + "lf/r1"])
    monkeypatch.setattr(
        "src.domains.mgmt.public.managed_repo_keys_lookup", lambda keys: None
    )
    with pytest.raises(HTTPException) as ei:
        _assert_caller_owns_repos(user, ["gitcode:" + _PREFIX + "lf/r1"])
    assert ei.value.status_code == 503
    assert ei.value.detail.get("error_code") == "managed_repo_lookup_failed"


# ── 2. repo_filter 成员资格 ─────────────────────────────────────────────────
def test_repo_filter_outsider_cannot_see_bound_credential():
    vis = _make_visible_credential_fn("outsider", set(), repo_filter=_PREFIX + "f/a")
    assert vis(1, "repo", "owner", _PREFIX + "f/a", _PREFIX + "f/a", ["gitcode:" + _PREFIX + "f/a"]) is False


def test_repo_filter_owner_still_sees():
    vis = _make_visible_credential_fn("owner", set(), repo_filter=_PREFIX + "f/a")
    assert vis(1, "repo", "owner", _PREFIX + "f/a", _PREFIX + "f/a", ["gitcode:" + _PREFIX + "f/a"]) is True


def test_repo_filter_member_requires_bound_repo():
    vis = _make_visible_credential_fn("member", {_PREFIX + "f/x"}, repo_filter=_PREFIX + "f/x")
    assert vis(1, "repo", "owner", _PREFIX + "f/a", _PREFIX + "f/a", ["gitcode:" + _PREFIX + "f/a"]) is False


def test_repo_filter_member_of_bound_repo_sees():
    vis = _make_visible_credential_fn("member", {_PREFIX + "f/a"}, repo_filter=_PREFIX + "f/a")
    assert vis(1, "repo", "owner", _PREFIX + "f/a", _PREFIX + "f/a", ["gitcode:" + _PREFIX + "f/a"]) is True


def test_bound_repo_member_sees_without_project_membership():
    # 绑定仓成员（非 owner）只看绑定集合与仓库成员资格，不要求同项目/同组织。
    vis = _make_visible_credential_fn("member", {_PREFIX + "f/a"})
    assert vis(1, "repo", "owner", _PREFIX + "f/a", "gitcode:" + _PREFIX + "f/a") is True


def test_user_scope_stays_owner_only():
    vis = _make_visible_credential_fn("member", {_PREFIX + "f/a"})
    assert vis(1, "user", "owner", "", "") is False
    assert vis(1, "user", "member", "", "") is True


# ── 3. SQL 可见性只认 scope='repo' ──────────────────────────────────────────
def test_sql_visibility_ignores_repo_key_on_non_repo_scope():
    user_cred = _mk_cred("sql-user", scope="user", owner_name="someone",
                         repo_key="gitcode:" + _PREFIX + "q/a")
    ok = _mk_cred("sql-repo", scope="repo", owner_id=_PREFIX + "q/a",
                  repo_key="gitcode:" + _PREFIX + "q/a")
    visible = rtp.credential_ids_visible(uname="bob", repo_keys=[_PREFIX + "q/a"])
    assert ok in visible
    assert user_cred not in visible


# ── 4. 显式主仓库归一 ───────────────────────────────────────────────────────
def test_create_explicit_primary_reorders_without_input_order(monkeypatch):
    user = _seed_user("prim", [_PREFIX + "p/a", _PREFIX + "p/b"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "prim", scope="repo",
                        repo_keys=[_PREFIX + "p/a", _PREFIX + "p/b"],
                        primary_repo_key=_PREFIX + "p/b"), user=user)
    cid = int(resp["id"])
    assert rtp.credential_repo_keys(cid) == ["gitcode:" + _PREFIX + "p/b",
                                             "gitcode:" + _PREFIX + "p/a"]
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "p/b"


def test_create_primary_unknown_falls_back_to_sorted_first(monkeypatch):
    user = _seed_user("prim-fb", [_PREFIX + "pf/b", _PREFIX + "pf/a"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "prim-fb", scope="repo",
                        repo_keys=[_PREFIX + "pf/b", _PREFIX + "pf/a"],
                        primary_repo_key=_PREFIX + "pf/none"), user=user)
    cid = int(resp["id"])
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "pf/a"


def test_prefixed_primary_exact_miss_keeps_platform_line():
    """带前缀的显式主仓精确未命中时不得退到裸名比较（审查 Consider）。

    集合里只有另一平台的同名仓时，裸名回退会把主仓挂到错的平台行；
    精确未命中即交回排序兜底。
    """
    from src.domains.mgmt.routes.settings import _order_repo_keys_by_primary
    keys = ["github:" + _PREFIX + "same/repo", "gitcode:" + _PREFIX + "other/repo"]
    out = _order_repo_keys_by_primary(keys, primary_repo_key="gitlab:" + _PREFIX + "same/repo")
    assert out[0] == "gitcode:" + _PREFIX + "other/repo", (
        "带前缀主仓未精确命中集合时必须落排序兜底，"
        "而不是借裸名同源命中另一平台的同名仓")
    out_hit = _order_repo_keys_by_primary(keys, primary_repo_key="github:" + _PREFIX + "same/repo")
    assert out_hit[0] == "github:" + _PREFIX + "same/repo", "精确命中时主仓语义保持"


def test_scope_change_preserves_old_primary():
    user = _seed_user("scope-keep", [_PREFIX + "s1/a", _PREFIX + "s1/b"])
    cid = _mk_cred("scope-keep", scope="repo", owner_id=_PREFIX + "s1/a",
                   repo_key="gitcode:" + _PREFIX + "s1/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "s1/a"], scope="repo")
    change_credential_scope(
        str(cid), CredScopeBody(scope="repo",
                                repo_keys=[_PREFIX + "s1/b", _PREFIX + "s1/a"]), user=user)
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "s1/a"


def test_scope_change_explicit_primary():
    user = _seed_user("scope-new", [_PREFIX + "s2/a", _PREFIX + "s2/b"])
    cid = _mk_cred("scope-new", scope="repo", owner_id=_PREFIX + "s2/a",
                   repo_key="gitcode:" + _PREFIX + "s2/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "s2/a"], scope="repo")
    change_credential_scope(
        str(cid), CredScopeBody(scope="repo",
                                repo_keys=[_PREFIX + "s2/a", _PREFIX + "s2/b"],
                                primary_repo_key=_PREFIX + "s2/b"), user=user)
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "s2/b"


# ── 5. 全量替换 + 引擎注册行同步 + 跨项目拒绝 ──────────────────────────────
def test_update_repos_primary_change_syncs_engine_row():
    user = _seed_user("eng", [_PREFIX + "e/a", _PREFIX + "e/b"])
    cid = _mk_cred("eng", scope="repo", owner_id=_PREFIX + "e/a",
                   repo_key="gitcode:" + _PREFIX + "e/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "e/a"], scope="repo")
    _mk_engine("eng", cid)
    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[_PREFIX + "e/a", _PREFIX + "e/b"],
                                primary_repo_key=_PREFIX + "e/b"), user=user)
    assert out["repo_key"] == "gitcode:" + _PREFIX + "e/b"
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "e/b"
    assert _engine_repo(cid) == ("gitcode:" + _PREFIX + "e/b", "gitcode:" + _PREFIX + "e/b")


def test_update_repos_removed_primary_falls_back_to_sorted():
    user = _seed_user("eng-rm", [_PREFIX + "r/a", _PREFIX + "r/b", _PREFIX + "r/c"])
    cid = _mk_cred("eng-rm", scope="repo", owner_id=_PREFIX + "r/a",
                   repo_key="gitcode:" + _PREFIX + "r/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "r/a"], scope="repo")
    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[_PREFIX + "r/c", _PREFIX + "r/b"]), user=user)
    assert out["repo_key"] == "gitcode:" + _PREFIX + "r/b"


def test_update_repos_allows_cross_project():
    _seed_org(_PREFIX + "org-x", "X")
    _seed_org(_PREFIX + "org-y", "Y")
    _seed_managed("gitcode:" + _PREFIX + "x/a", _PREFIX + "org-x")
    _seed_managed("gitcode:" + _PREFIX + "y/a", _PREFIX + "org-y")
    user = _seed_user("eng-cross", [_PREFIX + "x/a", _PREFIX + "y/a"])
    cid = _mk_cred("eng-cross", scope="repo", owner_id=_PREFIX + "x/a",
                   repo_key="gitcode:" + _PREFIX + "x/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "x/a"], scope="repo")
    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[_PREFIX + "x/a", _PREFIX + "y/a"]), user=user)
    assert set(out["repo_keys"]) == {"gitcode:" + _PREFIX + "x/a", "gitcode:" + _PREFIX + "y/a"}


def test_create_allows_cross_project(monkeypatch):
    _seed_org(_PREFIX + "org-c", "C")
    _seed_org(_PREFIX + "org-d", "D")
    _seed_managed("gitcode:" + _PREFIX + "c/a", _PREFIX + "org-c")
    _seed_managed("gitcode:" + _PREFIX + "d/a", _PREFIX + "org-d")
    user = _seed_user("create-cross", [_PREFIX + "c/a", _PREFIX + "d/a"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "create-cross", scope="repo",
                        repo_keys=[_PREFIX + "c/a", _PREFIX + "d/a"]), user=user)
    cid = int(resp["id"])
    assert set(rtp.credential_repo_keys(cid)) == {
        "gitcode:" + _PREFIX + "c/a", "gitcode:" + _PREFIX + "d/a"}


def test_legacy_single_repo_primary_stays_stable():
    user = _seed_user("legacy", [_PREFIX + "l/a"])
    cid = _mk_cred("legacy", scope="repo", owner_id=_PREFIX + "l/a",
                   repo_key="gitcode:" + _PREFIX + "l/a", owner_name=user["username"])
    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[_PREFIX + "l/a"]), user=user)
    assert out["repo_keys"] == ["gitcode:" + _PREFIX + "l/a"]
    assert _cred_row(cid)[0] == "gitcode:" + _PREFIX + "l/a"


# ── 6. repo-options ─────────────────────────────────────────────────────────
def test_repo_options_groups_by_project_and_marks_bound():
    _seed_org(_PREFIX + "org-g1", "G1")
    _seed_org(_PREFIX + "org-g2", "G2")
    _seed_managed("gitcode:" + _PREFIX + "g1/a", _PREFIX + "org-g1")
    _seed_managed("gitcode:" + _PREFIX + "g1/b", _PREFIX + "org-g1")
    _seed_managed("gitcode:" + _PREFIX + "g2/a", _PREFIX + "org-g2")
    user = _seed_user("options", [_PREFIX + "g1/a", _PREFIX + "g1/b", _PREFIX + "g2/a"])
    cid = _mk_cred("options", scope="repo", owner_id=_PREFIX + "g1/a",
                   repo_key="gitcode:" + _PREFIX + "g1/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "g1/a"], scope="repo")

    out = runtime_credential_repo_options(org_id="", project_id="", cid=str(cid), user=user)
    projects = {p["project_id"]: p for p in out["projects"]}
    assert _PREFIX + "org-g1" in projects
    assert _PREFIX + "org-g2" in projects
    g1 = {r["repo_key"]: r for r in projects[_PREFIX + "org-g1"]["repos"]}
    assert g1["gitcode:" + _PREFIX + "g1/a"]["bound"] is True
    assert g1["gitcode:" + _PREFIX + "g1/b"]["bound"] is False


def test_repo_options_filters_by_project():
    _seed_org(_PREFIX + "org-f1", "F1")
    _seed_org(_PREFIX + "org-f2", "F2")
    _seed_managed("gitcode:" + _PREFIX + "f1/a", _PREFIX + "org-f1")
    _seed_managed("gitcode:" + _PREFIX + "f2/a", _PREFIX + "org-f2")
    user = _seed_user("options-filter", [_PREFIX + "f1/a", _PREFIX + "f2/a"])
    out = runtime_credential_repo_options(
        org_id="", project_id=_PREFIX + "org-f2", cid="", user=user)
    assert [p["project_id"] for p in out["projects"]] == [_PREFIX + "org-f2"]
    assert out["projects"][0]["repos"][0]["repo_key"] == "gitcode:" + _PREFIX + "f2/a"


def test_repo_options_groups_personal_space_with_empty_org():
    porg = _PREFIX + "porg-opt"
    team = _PREFIX + "org-opt"
    _seed_personal_org(porg, "P-OPT")
    _seed_org(team, "TeamOpt")
    _seed_managed("gitcode:" + _PREFIX + "optp/a", "")
    _seed_managed("gitcode:" + _PREFIX + "optt/a", team)
    user = _seed_user("options-personal", [_PREFIX + "optp/a", _PREFIX + "optt/a"])
    user["org_id"] = porg
    # 个人视图是选择入口，返回跨项目候选；个人仓归 org_id='' 组。
    out = runtime_credential_repo_options(org_id=porg, project_id="", cid="", user=user)
    projects = {p["project_id"]: p for p in out["projects"]}
    assert "" in projects
    assert projects[""]["project_name"] == ""
    assert [r["repo_key"] for r in projects[""]["repos"]] == ["gitcode:" + _PREFIX + "optp/a"]
    assert team in projects


def test_repo_options_personal_group_carries_sentinel_flag():
    """个人空间分组必须带 is_personal=True（项目侧 False）。

    个人空间分组的 project_id 是空串，与前端「全部项目」选项的 value 撞车；
    没有该标志时前端无法把「个人空间」映射成独立哨兵，选它等同不过滤。
    """
    porg = _PREFIX + "porg-sent"
    team = _PREFIX + "org-sent"
    _seed_personal_org(porg, "P-SENT")
    _seed_org(team, "TeamSent")
    _seed_managed("gitcode:" + _PREFIX + "sentp/a", "")
    _seed_managed("gitcode:" + _PREFIX + "sentt/a", team)
    user = _seed_user("options-sentinel", [_PREFIX + "sentp/a", _PREFIX + "sentt/a"])
    user["org_id"] = porg
    out = runtime_credential_repo_options(org_id=porg, project_id="", cid="", user=user)
    projects = {p["project_id"]: p for p in out["projects"]}
    assert projects[""]["is_personal"] is True
    assert projects[""]["repos"], "个人空间分组必须真实列出无项目仓库"
    assert projects[team]["is_personal"] is False

def test_create_team_org_allows_repo_from_other_project_as_primary(monkeypatch):
    _seed_org(_PREFIX + "org-team", "Team")
    _seed_org(_PREFIX + "org-other", "Other")
    _seed_managed("gitcode:" + _PREFIX + "tm/a", _PREFIX + "org-team")
    _seed_managed("gitcode:" + _PREFIX + "ot/a", _PREFIX + "org-other")
    user = _seed_user("team", [_PREFIX + "tm/a", _PREFIX + "ot/a"])
    user["org_id"] = _PREFIX + "org-team"
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "team-cross", scope="repo",
                        repo_keys=[_PREFIX + "tm/a", _PREFIX + "ot/a"],
                        primary_repo_key=_PREFIX + "ot/a"), user=user)
    assert _cred_row(int(resp["id"]))[0] == "gitcode:" + _PREFIX + "ot/a"


def test_update_repos_allows_repo_outside_credential_org():
    _seed_org(_PREFIX + "org-keep", "Keep")
    _seed_org(_PREFIX + "org-move", "Move")
    _seed_managed("gitcode:" + _PREFIX + "kp/a", _PREFIX + "org-keep")
    _seed_managed("gitcode:" + _PREFIX + "mv/a", _PREFIX + "org-move")
    user = _seed_user("update-proj", [_PREFIX + "kp/a", _PREFIX + "mv/a"])
    cid = _mk_cred("update-proj", scope="repo", owner_id=_PREFIX + "kp/a",
                   repo_key="gitcode:" + _PREFIX + "kp/a", owner_name=user["username"])
    rtp.set_credential_repos(cid, [_PREFIX + "kp/a"], scope="repo")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET org_id=? WHERE id=?",
                  (_PREFIX + "org-keep", cid))
        db.commit()
    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[_PREFIX + "mv/a"],
                                primary_repo_key=_PREFIX + "mv/a"), user=user)
    assert out["repo_keys"] == ["gitcode:" + _PREFIX + "mv/a"]
    # 默认仓变更后兼容列 org_id 跟随默认仓所属组织
    assert _cred_org(cid) == _PREFIX + "org-move"


# ── 7. 个人默认项目（个人组织）场景 ─────────────────────────────────────────
def test_create_user_scope_in_personal_org_keeps_empty_sentinel(monkeypatch):
    porg = _PREFIX + "porg-u"
    _seed_personal_org(porg, "P-U")
    user = _seed_user("p-user-scope", [])
    user["org_id"] = porg
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "p-user", scope="user"), user=user)
    assert _cred_org(int(resp["id"])) == ""


def test_create_repo_scope_in_personal_org_takes_repo_org(monkeypatch):
    # 个人默认项目下创建 repo 凭据：org 以仓库所属组织为准，不再一律写 ''。
    porg = _PREFIX + "porg-r"
    _seed_personal_org(porg, "P-R")
    _seed_managed("gitcode:" + _PREFIX + "pr/a", porg)
    user = _seed_user("p-repo-scope", [_PREFIX + "pr/a"])
    user["org_id"] = porg
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "p-repo", scope="repo",
                        repo_keys=[_PREFIX + "pr/a"]), user=user)
    assert _cred_org(int(resp["id"])) == porg


def test_create_personal_view_allows_mixing_personal_and_team(monkeypatch):
    porg = _PREFIX + "porg-mix"
    team = _PREFIX + "org-mix"
    _seed_personal_org(porg, "P-MIX")
    _seed_org(team, "TeamMix")
    _seed_managed("gitcode:" + _PREFIX + "mixp/a", "")          # 个人空间（未归属）
    _seed_managed("gitcode:" + _PREFIX + "mixt/a", team)         # 团队项目
    user = _seed_user("p-mix", [_PREFIX + "mixp/a", _PREFIX + "mixt/a"])
    user["org_id"] = porg
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "p-mix", scope="repo",
                        repo_keys=[_PREFIX + "mixp/a", _PREFIX + "mixt/a"]), user=user)
    assert set(rtp.credential_repo_keys(int(resp["id"]))) == {
        "gitcode:" + _PREFIX + "mixp/a", "gitcode:" + _PREFIX + "mixt/a"}


def test_create_and_scope_change_share_repo_org(monkeypatch):
    team = _PREFIX + "org-share"
    _seed_org(team, "Share")
    _seed_managed("gitcode:" + _PREFIX + "share/a", team)
    user = _seed_user("share", [_PREFIX + "share/a"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "share", scope="repo",
                        repo_keys=[_PREFIX + "share/a"]), user=user)
    cid = int(resp["id"])
    created_org = _cred_org(cid)
    assert created_org == team

    # 切到 user 再切回同一 team 仓库：org 必须回到同一团队组织（同一 resolver）。
    change_credential_scope(str(cid), CredScopeBody(scope="user"), user=user)
    change_credential_scope(
        str(cid), CredScopeBody(scope="repo", repo_keys=[_PREFIX + "share/a"]), user=user)
    assert _cred_org(cid) == created_org


def test_repo_scope_visibility_stable_across_personal_and_team_view(monkeypatch):
    team = _PREFIX + "org-vis"
    _seed_org(team, "Vis")
    _seed_managed("gitcode:" + _PREFIX + "vis/a", team)
    user = _seed_user("vis", [_PREFIX + "vis/a"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready", lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "vis", scope="repo",
                        repo_keys=[_PREFIX + "vis/a"]), user=user)
    cid = int(resp["id"])
    # repo scope 的 org 固定为团队组织：个人视图（返回全部）与团队视图都能看到，
    # 不因入口把 org 写成 '' 而在团队视图消失。
    personal_view = {c["id"] for c in rtp.list_runtime_credentials("", personal_org=True)}
    team_view = {c["id"] for c in rtp.list_runtime_credentials(team, personal_org=False)}
    assert cid in personal_view
    assert cid in team_view


def test_credential_read_path_keeps_platform_prefix_for_same_name_repos():
    """同名仓跨平台并存：写响应与列表读口都必须带平台前缀。

    选择器/解绑以 repo_key 作标识；读口把前缀剥成裸名后，两行同名仓在 UI 上
    无法区分，提交裸名会被 `_resolve_repo_key` 按默认前缀解析到另一个平台。
    """
    gitcode_key = "gitcode:" + _PREFIX + "dup/r"
    github_key = "github:" + _PREFIX + "dup/r"
    user = _seed_user("dup", [gitcode_key, github_key])
    cid = _mk_cred("dup", scope="repo", owner_id=gitcode_key,
                   repo_key=gitcode_key, owner_name=user["username"])
    rtp.set_credential_repos(cid, [gitcode_key], scope="repo")

    out = update_credential_repos(
        str(cid), CredReposBody(repo_keys=[github_key, gitcode_key]), user=user)
    assert set(out["repo_keys"]) == {gitcode_key, github_key}

    listed = [c for c in list_credentials(user)["credentials"] if c["id"] == cid][0]
    assert set(listed["repo_keys"]) == {gitcode_key, github_key}
    assert listed["repo_key"] == gitcode_key


def test_device_card_carries_bound_set_with_platform_prefix():
    """设备卡片必须下发完整绑定集合（带前缀），否则多仓凭据在卡片上只剩主仓 chip。

    卡片是增删仓库的唯一入口：只给主仓时选择器无从回显集合，绑定过的仓永远不可见。
    """
    key_a = "gitcode:" + _PREFIX + "card/a"
    key_b = "gitcode:" + _PREFIX + "card/b"
    for k in (key_a, key_b):
        _seed_managed(k, "")
    user = _seed_user("card", [key_a, key_b])
    cid = _mk_cred("card", scope="repo", owner_id=key_a, repo_key=key_a,
                   owner_name=user["username"])
    rtp.set_credential_repos(cid, [key_a, key_b], scope="repo")
    _mk_engine("card", cid)

    from src.domains.mgmt.routes.settings import get_runtime_devices

    payload = get_runtime_devices(user=user, page=1, page_size=100)
    card = next(d for d in payload["devices"] if str(d.get("credential_id")) == str(cid))
    assert card["repo_key"] == key_a
    assert set(card["repo_keys"]) == {key_a, key_b}
