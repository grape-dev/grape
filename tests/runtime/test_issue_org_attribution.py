import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import issues_center as ic


REPO = "gitcode:test/orgrepo"
REPO_NOORG = "gitcode:test/noorgrepo"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?)", (REPO, REPO_NOORG))
        c.execute("DELETE FROM issue WHERE repo_key IN (?,?)", (REPO, REPO_NOORG))
        c.execute("DELETE FROM issue_state WHERE repo_key IN (?,?)", (REPO, REPO_NOORG))
        c.execute("DELETE FROM events WHERE repo_key IN (?,?)", (REPO, REPO_NOORG))
        c.execute("DELETE FROM agent_tasks WHERE repo_key IN (?,?)", (REPO, REPO_NOORG))
        db.commit()


def _seed_repo(repo_key: str, org: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        cols = [r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()]
        if "org_id" not in cols:
            c.execute("ALTER TABLE managed_repos ADD COLUMN org_id INTEGER DEFAULT 0")
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,?)",
            (repo_key, "test", repo_key.split("/")[-1], repo_key.split(":")[1], org))
        db.commit()


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _issue_org(issue_number: int, repo_key: str = REPO) -> int:
    with db_lock:
        row = db.cursor().execute(
            "SELECT org_id FROM issue WHERE repo_key=? AND issue_number=?",
            (repo_key, issue_number)).fetchone()
        return row[0] if row else None


class TestGetGitcodeCredByGitcodeId:

    def test_k4_fallback_symbol_removed(self):
        from src.api import deps
        assert not hasattr(deps, "_get_gitcode_credential_by_gitcode_id"), \
            "D3/K4：gitcode_id 登录身份兜底必须保持删除（S5 结构守卫口径）"

    def test_login_identity_not_consulted_for_repo_credential(self):
        import json as _json
        _clean()
        gid = "000-guid-jason"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
            c.execute("INSERT INTO grape_accounts (id, username, password_hash, token_version) VALUES (2,'Jason7602','x',0)")
            c.execute("DELETE FROM external_identities WHERE grape_user_id=2 AND provider='gitcode'")
            c.execute("DELETE FROM user_credentials WHERE provider='gitcode_oauth' AND user_id IN ('2','7',2,7)")
            c.execute("INSERT INTO user_credentials (user_id, provider, config_json) VALUES (7,'gitcode_oauth',?)",
                      (_json.dumps({"gitcode_id": gid, "access_token": "LIVE-TOKEN", "token_expires_at": 0}),))
            db.commit()
        try:
            from src.api import deps
            assert deps.get_user_token_with_refresh("Jason7602", user_id="2") == "", \
                "K4 兜底已删：登录身份不得参与取凭据（跨 user_id 借用旧行为回潮）"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM external_identities WHERE grape_user_id=2 AND provider='gitcode'")
                c.execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
                c.execute("DELETE FROM user_credentials WHERE provider='gitcode_oauth' AND user_id IN ('2','7',2,7)")
                db.commit()


class TestResolveIssueOrgId:
    def test_repo_authority_over_explicit(self):
        _seed_repo(REPO, org=7)
        assert ic._resolve_issue_org_id(REPO, explicit_org=999) == "7", "repo 关联必须仓库 org 权威（D105 第三批 org_id str，'7' 保值）"

    def test_repo_no_managed_org_zero(self):
        _seed_repo(REPO, org=0)
        assert ic._resolve_issue_org_id(REPO, explicit_org=31) == ""

    def test_org_level_future_uses_explicit(self):
        assert ic._resolve_issue_org_id("", explicit_org=31) == 31

    def test_org_level_future_zero(self):
        assert ic._resolve_issue_org_id("", explicit_org=0) in ("", 0, "0")


class TestGetUserIdByGitcodePrefersLoginAccount:

    def test_prefers_grape_accounts_id(self):
        _clean()
        with db_lock:
            c = db.cursor()
            for uid in (2, 7):
                c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='Jason7602' AND user_id=?", (uid,))
                c.execute("INSERT INTO unified_user_mapping (user_id, gitcode_user) VALUES (?,?)", (uid, "Jason7602"))
            c.execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
            c.execute("INSERT INTO grape_accounts (id, username, password_hash, token_version) VALUES (2,'Jason7602','x',0)")
            db.commit()
        assert ic._get_user_id_by_gitcode("Jason7602") in ("2", 2), "必须返回登录账号 id（grape_accounts），而非遗留映射 id（D105 str 化后 '2'）"
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='Jason7602'")
            db.cursor().execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
            db.commit()


class TestEnsureIssueTaskOrgAuthority:
    def test_writes_repo_org_not_passed_org(self):
        _seed_repo(REPO, org=7)
        tid = ic.ensure_issue_task(REPO, 5, "t", org_id=99)
        assert _issue_org(5) in ("7", 7), "repo 关联需求 org 必须 = managed_repos.org_id（str 保值；merged issue.org_id 列 INTEGER 亲和读回 int）"

    def test_repo_without_managed_org_writes_zero(self):
        _seed_repo(REPO_NOORG, org=0)
        ic.ensure_issue_task(REPO_NOORG, 6, "t", org_id=0)
        assert _issue_org(6, REPO_NOORG) in ("", 0, "0")

    def test_reuse_path_corrects_existing_wrong_org(self):
        _seed_repo(REPO, org=7)
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO, "#8", "vod", "vod")
        with db_lock:
            db.cursor().execute("UPDATE issue SET org_id=32 WHERE repo_key=? AND issue_number=?",
                                (REPO, 8))
            db.commit()
        assert _issue_org(8) in ("32", 32)
        ic.ensure_issue_task(REPO, 8, "t", org_id=0)
        assert _issue_org(8) in ("7", 7), "ensure 复用时应校准回仓库 org（str 保值；INTEGER 亲和列读回 int）"
