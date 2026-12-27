from src.kernel.session_manager import db, db_lock
from src.domains.runtime import issues_center as ic

REPO = "s104sen:repo"


def _seed_repo(repo_key: str, org):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,?)",
            (repo_key, "test", repo_key.split("/")[-1], repo_key.split(":")[1], org))
        db.commit()


def teardown_function():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        db.commit()


def test_s104a_repo_int_zero_sentinel():
    _seed_repo(REPO, 0)
    assert ic._resolve_issue_org_id(REPO, explicit_org=31) == ""


def test_s104b_repo_string_zero_sentinel():
    _seed_repo(REPO, "0")
    assert ic._resolve_issue_org_id(REPO, explicit_org=31) == ""


def test_s104c_repo_real_org_preserved():
    _seed_repo(REPO, 7)
    assert ic._resolve_issue_org_id(REPO, explicit_org=31) == "7"


def test_s104d_repo_unmanaged_empty():
    assert ic._resolve_issue_org_id("s104sen:nope", explicit_org=31) == ""


def test_s104e_explicit_passthrough_no_sentinel():
    assert ic._resolve_issue_org_id("", explicit_org=31) == 31
    assert ic._resolve_issue_org_id("", explicit_org=0) == ""
    assert ic._resolve_issue_org_id("", explicit_org="") == ""
