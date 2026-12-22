"""Issue #7632：默认组织场景的归属判定（四态锁定）。

不是 VCS 第三档的路径——仓在平台里登记过归属时，判定完全走平台自己的权限，不碰上游：

- A  托管行 ``org_id`` 已填 + 调用者是该组织 owner      → 放行
- A2 托管行 ``org_id`` 已填 + 调用者只是该组织普通成员  → 拒绝
- B  ``organization.org_repo_key`` 指向本仓 + 该组织 owner → 放行
- C  只有相同的 VCS owner 名空间，行/组织都没登记本仓   → 无归属证据（回落第三档）
- C2 个人组织的载体仓 owner 是个人账号                  → 同样不是证据

C/C2 是危险方向：把名空间当证据，等于任何组织 admin 都能接管一个从没登记给它的仓。
复审定稿「宁可少放不可错放」，这两条用例把口径钉死。
"""
import pytest


ORG_X = "i7632org-x"
ORG_P = "i7632org-p"


def _exec(sql, args=()):
    from src.domains.mgmt.user import org_db
    with org_db.db_lock:
        c = org_db.db.cursor()
        c.execute(sql, args)
        org_db.db.commit()


def _clean():
    """只清本文件写入的行；清理失败直接上抛（不吞异常、不整表 DELETE）。"""
    _exec("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:i7632org/%'")
    _exec("DELETE FROM org_member WHERE org_id IN (?,?)", (ORG_X, ORG_P))
    _exec("DELETE FROM organization WHERE id IN (?,?)", (ORG_X, ORG_P))


@pytest.fixture(autouse=True)
def _env():
    from src.domains.mgmt.routes import repos as R
    try:
        _clean()
        _exec("INSERT INTO organization (id,name,slug,owner_id,org_repo_key,"
              "org_repo_provider,org_repo_owner,org_repo_name) VALUES (?,?,?,?,?,?,?,?)",
              (ORG_X, "X 组", "i7632org-x-slug", "user-a",
               "gitcode:i7632org/carrier", "gitcode", "i7632org", "carrier"))
        _exec("INSERT INTO org_member (org_id,user_id,role) VALUES (?,?,?)",
              (ORG_X, "user-a", "owner"))
        _exec("INSERT INTO org_member (org_id,user_id,role) VALUES (?,?,?)",
              (ORG_X, "user-b", "member"))
        yield R
    finally:
        _clean()


USER_A = {"id": "user-a", "username": "a"}
USER_B = {"id": "user-b", "username": "b"}


def _seed_row(repo_key, org_id):
    _exec("INSERT INTO managed_repos (repo_key,repo_owner,repo_name,full_name,"
          "host_user_id,org_id,host_status) VALUES (?,?,?,?,?,?,?)",
          (repo_key, "i7632org", repo_key.split("/")[-1],
           repo_key.split(":")[-1], "user-z", org_id, "webhook_missing"))


def test_A_row_org_id_filled_owner_allowed(_env):
    _seed_row("gitcode:i7632org/other", ORG_X)
    rec = _env._recorded_ownership(USER_A, "gitcode:i7632org/other")
    assert rec["ok"] and rec["cands"] == [ORG_X] and rec["is_org_admin"] is True


def test_A2_row_org_id_filled_member_denied(_env):
    _seed_row("gitcode:i7632org/other", ORG_X)
    rec = _env._recorded_ownership(USER_B, "gitcode:i7632org/other")
    assert rec["cands"] == [ORG_X] and rec["is_org_admin"] is False


def test_B_org_repo_key_exact_hit(_env):
    rec = _env._recorded_ownership(USER_A, "gitcode:i7632org/carrier")
    assert rec["cands"] == [ORG_X] and rec["is_org_admin"] is True


def test_C_other_repo_in_same_namespace_has_no_evidence(_env):
    """名空间（同 VCS owner）不算归属证据——否则任一组织 admin 都能接管不归它的仓。"""
    rec = _env._recorded_ownership(USER_A, "gitcode:i7632org/some-other")
    assert rec["cands"] == [] and rec["is_org_admin"] is False


def test_C2_personal_org_namespace_is_not_evidence(_env):
    """个人组织的载体仓 owner 是个人账号，更不能凭 owner 名下所有仓认领。"""
    _exec("INSERT INTO organization (id,name,slug,owner_id,is_personal,org_repo_key,"
          "org_repo_provider,org_repo_owner,org_repo_name) VALUES (?,?,?,?,?,?,?,?,?)",
          (ORG_P, "个人", "i7632org-p-slug", "user-a", 1,
           "gitcode:user-a/dotfiles", "gitcode", "user-a", "dotfiles"))
    _exec("INSERT INTO org_member (org_id,user_id,role) VALUES (?,?,?)",
          (ORG_P, "user-a", "admin"))
    rec = _env._recorded_ownership(USER_A, "gitcode:user-a/other-repo")
    assert rec["cands"] == [] and rec["is_org_admin"] is False


def test_D_no_org_at_all_is_no_evidence(_env):
    """完全没有组织记录（真孤儿行）：无候选、非组织管理员，由调用方决定是否走第三档。"""
    rec = _env._recorded_ownership(USER_A, "gitcode:i7632org/not-registered")
    assert rec["ok"] is True and rec["cands"] == [] and rec["is_org_admin"] is False


def test_E_caller_without_id_is_not_decidable(_env):
    """调用者没有可用 id（装配/系统路径）：标不可判定，不触发任何上游探测（复审 CS3-08）。"""
    rec = _env._recorded_ownership({"id": ""}, "gitcode:i7632org/other")
    assert rec["ok"] is False
