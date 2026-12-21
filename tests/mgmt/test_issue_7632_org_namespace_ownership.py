"""临时探针：默认组织场景下归属判定是否被误伤（用完即删）。

场景：
A. managed_repos.org_id 已填 → 该组织 owner/admin 放行（第①档）
B. organization.org_repo_key 精确指向本仓 → 该组织 owner/admin 放行（第②档）
C. 平台组织存在，本仓只是该组织的**名空间下另一个仓**（org_repo_key 指向 grape）→ ?
D. 完全没有组织记录 → 第三档上游探测（默认 require_admin）
"""
import pytest


def _wk():
    from src.domains.mgmt.user import db as mdb
    return mdb


def _exec(sql, args=()):
    from src.domains.mgmt.user import org_db
    with org_db.db_lock:
        c = org_db.db.cursor()
        c.execute(sql, args)
        org_db.db.commit()


def _clean():
    for t in ("managed_repos", "org_member", "organization"):
        try:
            _exec(f"DELETE FROM {t} WHERE 1=1")
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _env():
    from src.domains.mgmt.routes import repos as R
    _clean()
    _exec("INSERT INTO organization (id,name,slug,owner_id,org_repo_key,org_repo_provider,org_repo_owner,org_repo_name)"
          " VALUES ('org-x','X 组','x-group','user-a','gitcode:grape-dev/grape','gitcode','grape-dev','grape')")
    _exec("INSERT INTO org_member (org_id,user_id,role) VALUES ('org-x','user-a','owner')")
    _exec("INSERT INTO org_member (org_id,user_id,role) VALUES ('org-x','user-b','member')")
    yield R
    _clean()


USER_A = {"id": "user-a", "username": "a"}
USER_B = {"id": "user-b", "username": "b"}


def test_A_row_org_id_filled_owner_allowed(_env):
    _exec("INSERT INTO managed_repos (repo_key,repo_owner,repo_name,full_name,host_user_id,org_id,host_status)"
          " VALUES ('gitcode:grape-dev/other','grape-dev','other','grape-dev/other','user-z','org-x','webhook_ok')")
    rec = _env._recorded_ownership(USER_A, "gitcode:grape-dev/other")
    assert rec["ok"] and rec["cands"] == ["org-x"] and rec["is_org_admin"] is True


def test_A2_row_org_id_filled_member_denied(_env):
    _exec("INSERT INTO managed_repos (repo_key,repo_owner,repo_name,full_name,host_user_id,org_id,host_status)"
          " VALUES ('gitcode:grape-dev/other','grape-dev','other','grape-dev/other','user-z','org-x','webhook_ok')")
    rec = _env._recorded_ownership(USER_B, "gitcode:grape-dev/other")
    assert rec["cands"] == ["org-x"] and rec["is_org_admin"] is False


def test_B_org_repo_key_exact_hit(_env):
    rec = _env._recorded_ownership(USER_A, "gitcode:grape-dev/grape")
    assert rec["cands"] == ["org-x"] and rec["is_org_admin"] is True


def test_C_other_repo_in_same_namespace_has_no_evidence(_env):
    """名空间（同 VCS owner）**不算**归属证据——复审定稿：宁可少放不可错放。

    载体仓只登记了组织自己的那一个仓；名空间下的其它仓要么靠行内 org_id，要么走
    第三档上游判定。否则任一组织的 admin 都能接管一个本不归它的仓。
    """
    rec = _env._recorded_ownership(USER_A, "gitcode:grape-dev/some-other")
    assert rec["cands"] == [] and rec["is_org_admin"] is False


def test_C2_personal_org_namespace_is_not_evidence(_env):
    """个人组织的载体仓 owner 是个人账号，更不能凭 owner 名下所有仓认领。"""
    _exec("INSERT INTO organization (id,name,slug,owner_id,is_personal,org_repo_key,org_repo_provider,org_repo_owner,org_repo_name)"
          " VALUES ('org-p','个人','personal-p','user-a',1,'gitcode:user-a/dotfiles','gitcode','user-a','dotfiles')")
    _exec("INSERT INTO org_member (org_id,user_id,role) VALUES ('org-p','user-a','admin')")
    rec = _env._recorded_ownership(USER_A, "gitcode:user-a/other-repo")
    assert rec["cands"] == [] and rec["is_org_admin"] is False