"""Issue #7863：仓库列表装配只处理本次列表涉及的仓库（禁止全表/逐仓 N+1）。"""
import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_IN_SCOPE = "gitcode:i7863/inscope"
RK_OUT_SCOPE = "gitcode:i7863/outscope"


def _cleanup():
    with db_lock:
        c = db.cursor()
        for rk in (RK_IN_SCOPE, RK_OUT_SCOPE):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
        db.commit()


def test_filter_repos_only_assembles_repos_in_the_list(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.user import credential_health

    _cleanup()
    try:
        for rk in (RK_IN_SCOPE, RK_OUT_SCOPE):
            owner, name = rk.split(":", 1)[1].split("/")
            assert user_db.add_managed_repo(rk, owner, name, webhook_id=0)
        with db_lock:
            db.commit()

        seen_cred = {}
        seen_health = {}

        def _cred(keys):
            seen_cred["keys"] = list(keys)
            return {}

        def _health(keys):
            seen_health["keys"] = list(keys)
            return {}

        monkeypatch.setattr(user_db, "get_user_repo_favorites", lambda uid: {})
        monkeypatch.setattr(user_db, "get_user_repo_group_assignments", lambda uid: {})
        monkeypatch.setattr(user_db, "get_user_repo_groups_map", lambda uid: {})
        monkeypatch.setattr(user_db, "managed_repo_credential_states", _cred)
        monkeypatch.setattr(user_db, "get_webhook_url", lambda: "")
        monkeypatch.setattr(credential_health, "push_credential_health_bulk", _health)
        monkeypatch.setattr(repos_route, "_member_org_ids", lambda uid: set())

        rows = repos_route._filter_repos(
            1, [{"repo_key": RK_IN_SCOPE, "full_name": "i7863/inscope",
                 "owner": "i7863", "name": "inscope", "is_admin": True}])

        assert [r["repo_key"] for r in rows] == [RK_IN_SCOPE]
        assert seen_cred["keys"] == [RK_IN_SCOPE]
        assert seen_health["keys"] == [RK_IN_SCOPE]
        assert RK_OUT_SCOPE not in seen_cred["keys"]
    finally:
        _cleanup()


def test_bot_credential_bulk_matches_single_lookup():
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.user.db import _encrypt_repo_secret

    _cleanup()
    try:
        assert user_db.add_managed_repo(RK_IN_SCOPE, "i7863", "inscope", webhook_id=0)
        assert user_db.add_managed_repo(RK_OUT_SCOPE, "i7863", "outscope",
                                        host_user_id=0, webhook_id=0)
        with db_lock:
            c = db.cursor()
            c.execute(
                "CREATE TABLE IF NOT EXISTS grape_t_repo_credentials "
                "(id TEXT, repo_key TEXT, cred_type TEXT, value TEXT, updated_at TEXT)")
            have_col = "bot_gitcode_token" in {
                r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
            if not have_col:
                c.execute("ALTER TABLE managed_repos ADD COLUMN bot_gitcode_token TEXT DEFAULT ''")
            c.execute("UPDATE managed_repos SET bot_gitcode_token=? WHERE repo_key=?",
                      (_encrypt_repo_secret("tok-bulk"), RK_IN_SCOPE))
            from src.domains.mgmt.user.db import _upsert_repo_credential
            _upsert_repo_credential(c, RK_OUT_SCOPE, "bot", "tok-rc")
            db.commit()

        keys = [RK_IN_SCOPE, RK_OUT_SCOPE]
        bulk = user_db.repo_has_bot_credential_bulk(keys)
        for rk in keys:
            assert bulk[rk] == user_db.repo_has_bot_credential(rk)
        assert bulk[RK_IN_SCOPE] is True
        assert bulk[RK_OUT_SCOPE] is True
    finally:
        _cleanup()
