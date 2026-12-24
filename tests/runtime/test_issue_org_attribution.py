"""需求归属 org 修复测试（issue-244-org-attribution-fix-design.md 方案 B/D）。

背景：#244 issue.org_id 被「请求上下文 user.org_id」写坏（32，他人个人组织），
与仓库托管 org（2）不一致 → 需求中心按 org 隔离过滤后不可见。
修复：repo 关联需求的 org 唯一权威 = `managed_repos.org_id`，拒绝任何调用方/请求 org 写入。
"""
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
        # 兼容无 org_id 列的旧库（正常由 db_setup 迁移补齐）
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
    """D3/K4 裁定后的口径锁（00-overview.md「K4：删除 get_user_by_gitcode_id
    登录身份兜底」+ 10-usecases S1「登录身份不参与取凭据」+ S5 结构守卫
    「_get_gitcode_credential_by_gitcode_id 全仓零残留」）。

    旧行为（按登录账号 gitcode_id 在 user_credentials 跨 user_id 全局匹配
    旧凭据）已被用户裁定删除——本类由「锁旧行为」重写为「锁新口径」：
    K4 兜底函数不存在 + 登录身份不再参与取凭据。
    """

    def test_k4_fallback_symbol_removed(self):
        from src.api import deps
        assert not hasattr(deps, "_get_gitcode_credential_by_gitcode_id"), \
            "D3/K4：gitcode_id 登录身份兜底必须保持删除（S5 结构守卫口径）"

    def test_login_identity_not_consulted_for_repo_credential(self):
        """登录账号(2)下无 ei token 时，即使 user_id(7) 存在同 gitcode_id 的
        旧凭据，也不得跨 user_id 借用（K4 兜底删除后的行为锁）。"""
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
            # 登录账号下无凭据 → 空 token；绝不命中旧 user_id(7) 的凭据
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
        assert ic._resolve_issue_org_id(REPO, explicit_org=31) == ""  # 哨兵 0 → ''

    def test_org_level_future_uses_explicit(self):
        assert ic._resolve_issue_org_id("", explicit_org=31) == 31

    def test_org_level_future_zero(self):
        assert ic._resolve_issue_org_id("", explicit_org=0) in ("", 0, "0")  # 哨兵 0 → ''（ic 透传/str 化中间态，消费侧批次统一）


class TestGetUserIdByGitcodePrefersLoginAccount:
    """unified_user_mapping 存在新旧双 id 时，必须优先返回登录账号(grape_accounts) id。"""

    def test_prefers_grape_accounts_id(self):
        _clean()
        with db_lock:
            c = db.cursor()
            # 双映射：新(登录)id=2 与 遗留 id=7
            for uid in (2, 7):
                c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='Jason7602' AND user_id=?", (uid,))
                c.execute("INSERT INTO unified_user_mapping (user_id, gitcode_user) VALUES (?,?)", (uid, "Jason7602"))
            # grape_accounts 有登录账号 Jason7602=2
            c.execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
            c.execute("INSERT INTO grape_accounts (id, username, password_hash, token_version) VALUES (2,'Jason7602','x',0)")
            db.commit()
        assert ic._get_user_id_by_gitcode("Jason7602") in ("2", 2), "必须返回登录账号 id（grape_accounts），而非遗留映射 id（D105 str 化后 '2'）"
        # 清理
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='Jason7602'")
            db.cursor().execute("DELETE FROM grape_accounts WHERE id=2 OR username='Jason7602'")
            db.commit()


class TestEnsureIssueTaskOrgAuthority:
    def test_writes_repo_org_not_passed_org(self):
        """#244 等价：即便调用方传入错误的 org（99），落库 org 仍 = 仓库托管 org（7）。"""
        _seed_repo(REPO, org=7)
        tid = ic.ensure_issue_task(REPO, 5, "t", org_id=99)
        assert _issue_org(5) in ("7", 7), "repo 关联需求 org 必须 = managed_repos.org_id（str 保值；merged issue.org_id 列 INTEGER 亲和读回 int）"

    def test_repo_without_managed_org_writes_zero(self):
        _seed_repo(REPO_NOORG, org=0)
        ic.ensure_issue_task(REPO_NOORG, 6, "t", org_id=0)
        assert _issue_org(6, REPO_NOORG) in ("", 0, "0")  # 哨兵归零（ic 写 0 原样落库，读侧 TEXT 亲和 '0'）

    def test_reuse_path_corrects_existing_wrong_org(self):
        """复用路径：已有卡 org 错（非仓库 org）→ ensure 时校准回仓库 org。"""
        _seed_repo(REPO, org=7)
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO, "#8", "vod", "vod")  # 建档（ensure_row）
        with db_lock:
            db.cursor().execute("UPDATE issue SET org_id=32 WHERE repo_key=? AND issue_number=?",
                                (REPO, 8))
            db.commit()
        assert _issue_org(8) in ("32", 32)
        ic.ensure_issue_task(REPO, 8, "t", org_id=0)
        assert _issue_org(8) in ("7", 7), "ensure 复用时应校准回仓库 org（str 保值；INTEGER 亲和列读回 int）"