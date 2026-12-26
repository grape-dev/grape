import pytest


def _seed(conn, rows):
    cur = conn.cursor()
    cur.execute("DELETE FROM agent_runtimes")
    cur.execute("DELETE FROM runtime_credentials")
    for i, (uname, scope, repo_key) in enumerate([("alice", "user", ""),
                                                   ("bob", "repo", "gitcode:owner/myrepo"),
                                                   ("carol", "user", "")], start=101):
        cur.execute(
            "INSERT INTO runtime_credentials (id, name, token_hash, scope, owner_name, owner_id, repo_key, org_id) "
            "VALUES (?,?,?,?,?,?,?,?)", (i, f"cred-{uname}", f"hash-{i}", scope, uname, "", repo_key if scope == "repo" else "", 0))
    for name, scope, owner_id, cred_id, repo_key, org_id, status in rows:
        cur.execute(
            "INSERT INTO agent_runtimes (name, display_name, host_name, scope, owner_id, "
            "credential_id, repo_key, org_id, status, installed) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (name, name, name + "-host", scope, owner_id, cred_id, repo_key, org_id, status))
    conn.commit()


def _call(repo="", user=None):
    from src.domains.runtime.routes.runtime import runtime_engine_onboarding
    u = user or {"username": "dave", "id": 999, "org_id": 0}
    return runtime_engine_onboarding(repo=repo, user=u)


@pytest.fixture()
def real_db(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    import src.domains.mgmt.user.db as db_mod
    import src.domains.runtime.agents.executor as executor_mod
    from unittest.mock import patch
    _seed(db, [])
    with patch.object(db_mod, "get_server_base_url", return_value="https://test-base"), \
         patch.object(executor_mod, "discover_backends",
                      return_value=[{"name": n, "installed": False, "cli_path": "", "pip_package": ""}
                                    for n in ("opencode", "hermes")]):
        yield db


class TestOnboardingSqlColumns:
    def test_no_engines_needs_worker_true(self, real_db):
        _seed(real_db, [])
        r = _call()
        assert r["needs_worker"] is True
        assert r["remote_engines"] == []

    def test_online_global_engine_no_misreport(self, real_db):
        _seed(real_db, [("opencode", "global", "", 0, "", 0, "online")])
        r = _call()
        assert r["needs_worker"] is False, "有在线引擎仍误报 needs_worker（列名/JOIN 错误）"
        assert len(r["remote_engines"]) == 1
        assert r["remote_engines"][0]["device_name"] == "opencode-host"

    def test_own_user_scope_engine_counts(self, real_db):
        _seed(real_db, [("hermes", "user", "999", 101, "", 0, "online")])
        r = _call(user={"username": "dave", "id": 999, "org_id": 0})
        assert r["needs_worker"] is False

    def test_own_repo_worker_via_credentials_join(self, real_db):
        _seed(real_db, [("opencode", "repo", "gitcode:owner/myrepo", 102, "gitcode:owner/myrepo", 0, "online")])
        r_bob = _call(repo="gitcode:owner/myrepo", user={"username": "bob", "id": 7, "org_id": 0})
        assert r_bob["needs_worker"] is False, "本人 repo worker（经凭据 JOIN）应计入"
        r_dave = _call(repo="gitcode:owner/myrepo", user={"username": "dave", "id": 999, "org_id": 0})
        assert r_dave["needs_worker"] is True, "他人 repo worker 不计入本人判定"

    def test_others_private_engine_not_shared(self, real_db):
        _seed(real_db, [("codex", "user", "777", 101, "", 0, "online")])
        r = _call(user={"username": "dave", "id": 999, "org_id": 0})
        assert r["needs_worker"] is True

    def test_org_isolation(self, real_db):
        _seed(real_db, [("opencode", "global", "", 0, "", 5, "online")])
        r = _call(user={"username": "dave", "id": 999, "org_id": 3})
        assert r["needs_worker"] is True, "跨组织 global 引擎不应免本组织提示"
        assert r["remote_engines"] == [], "跨组织引擎不得出现在展示列表"

    def test_offline_engine_does_not_count(self, real_db):
        _seed(real_db, [("opencode", "global", "", 0, "", 0, "offline")])
        r = _call()
        assert r["needs_worker"] is True

    def test_username_join_case_insensitive(self, real_db):
        from unittest.mock import patch
        import src.domains.mgmt.user.db as db_mod
        import src.domains.runtime.agents.executor as executor_mod
        cur = real_db.cursor()
        cur.execute("DELETE FROM agent_runtimes"); cur.execute("DELETE FROM runtime_credentials")
        cur.execute("INSERT INTO runtime_credentials (id, name, token_hash, scope, owner_name, owner_id, repo_key, org_id) VALUES (301,'cred-x','hx','repo','Alice','','gitcode:owner/r',0)")
        cur.execute("INSERT INTO agent_runtimes (name, display_name, host_name, scope, owner_id, credential_id, repo_key, org_id, status, installed) VALUES ('opencode','opencode','h','repo','gitcode:owner/r',301,'gitcode:owner/r',0,'online',0)")
        real_db.commit()
        with patch.object(db_mod, "get_server_base_url", return_value="https://t"), \
             patch.object(executor_mod, "discover_backends", return_value=[]):
            from src.domains.runtime.routes.runtime import runtime_engine_onboarding
            r = runtime_engine_onboarding(repo="gitcode:owner/r", user={"username": "alice", "id": 55, "org_id": 0})
        assert r["needs_worker"] is False, "凭据 owner_name 大小写差异不应漏命中（误报）"
