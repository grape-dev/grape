import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.routes import repos as repos_mod

UID = 4962013
ORG_A = "org-4962-a"
ORG_B = "org-4962-b"


def _repo(name):
    return {"repo_key": f"gitcode:me/{name}", "full_name": f"me/{name}",
            "owner": "me", "name": name, "description": "", "is_admin": True}


def _seed():
    with db_lock:
        c = db.cursor()
        for n, org in (("iso-a", ORG_A), ("iso-b", ORG_B)):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (f"gitcode:me/{n}",))
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                      "webhook_id, org_id, host_status, webhook_url) VALUES (?,?,?,?,?,?,?,?)",
                      (f"gitcode:me/{n}", "me", n, f"me/{n}", 0, org, "", ""))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        for n in ("iso-a", "iso-b"):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (f"gitcode:me/{n}",))
        db.commit()


def test_member_list_respects_org_scope():
    _seed()
    try:
        repos = [_repo("iso-a"), _repo("iso-b")]
        only_a = repos_mod._filter_repos(UID, repos, org_id=ORG_A)
        assert [r["repo_key"] for r in only_a] == ["gitcode:me/iso-a"], \
            "团队组织上下文下不得返回其它组织的仓库（组织隔离原语义）"
        only_b = repos_mod._filter_repos(UID, repos, org_id=ORG_B)
        assert [r["repo_key"] for r in only_b] == ["gitcode:me/iso-b"]
        both = repos_mod._filter_repos(UID, repos, org_id="")
        assert len(both) == 2
    finally:
        _clean()


def test_repo_list_requests_still_send_org_header():
    api_js = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "api.js")
    src = open(api_js, encoding="utf-8").read()
    assert "_isAccountWidePath" not in src, "已还原：不应存在「仓库清单一律不带组织头」的规则"
    assert "localStorage.getItem('current_org_id')" in src
    assert "X-Org-ID" in src
    assert "_isRepoListPath" not in src, "不得再保留「空列表不带组织头重取」的特例"
