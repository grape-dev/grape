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
        have_rc = bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='grape_t_repo_credentials'"
        ).fetchone())
        for rk in (RK_IN_SCOPE, RK_OUT_SCOPE):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
            if have_rc:
                c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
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


def test_bot_credential_bulk_matches_single_lookup_for_rc_only_key():
    """Issue #7863：不在 managed_repos 但在 rc 有 bot 行的 key，bulk 与单条同口径。"""
    from src.domains.mgmt.user import db as user_db

    rk_rc_only = "gitcode:i7863/rconly"
    rk_host = "gitcode:i7863/rchost"
    try:
        with db_lock:
            c = db.cursor()
            for rk in (rk_rc_only, rk_host):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
                c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            from src.domains.mgmt.user.db import (
                _upsert_repo_credential, add_managed_repo)
            _upsert_repo_credential(c, rk_rc_only, "bot", "tok-rc-only")
            _upsert_repo_credential(c, rk_host, "bot", "tok-host-rc")
            add_managed_repo(rk_host, "i7863", "rchost", webhook_id=0,
                             host_user_id="u-i7863-rchost")
            db.commit()

        keys = [rk_rc_only, rk_host]
        single = {rk: user_db.repo_has_bot_credential(rk) for rk in keys}
        bulk = user_db.repo_has_bot_credential_bulk(keys)

        assert single[rk_rc_only] is True
        assert bulk[rk_rc_only] is True
        assert bulk[rk_rc_only] == single[rk_rc_only]
        # 路径 B 仓库无仓库级 bot token：即使 rc 有行也跳过（同单条口径）
        assert single[rk_host] is False
        assert bulk[rk_host] is False
        assert bulk[rk_host] == single[rk_host]
    finally:
        with db_lock:
            c = db.cursor()
            for rk in (rk_rc_only, rk_host):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
                c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()


class _TrackingCursor:
    def __init__(self, inner):
        self._inner = inner
        self.closed = False
        self.queries = []

    def execute(self, *args, **kwargs):
        self.queries.append(str(args[0]) if args else "")
        return self._inner.execute(*args, **kwargs)

    def fetchone(self):
        return self._inner.fetchone()

    def fetchall(self):
        return self._inner.fetchall()

    def close(self):
        self.closed = True
        return self._inner.close()

    def __getattr__(self, item):
        return getattr(self._inner, item)


def test_get_credential_closes_cursor_on_non_read_only_path(monkeypatch):
    """Issue #7863：非 read_only 分支走 db_lock 后必须显式关闭 cursor。"""
    from src.domains.mgmt.user import db as user_db

    uid = "u-i7863-cur"
    tracked = []

    def _make_tracked_cursor():
        tc = _TrackingCursor(db.cursor())
        tracked.append(tc)
        return tc

    assert user_db.set_credential(uid, "gitcode", {"token": "tok-cur"}, kind="pat") is True
    try:
        monkeypatch.setattr(user_db._mg_db, "cursor", _make_tracked_cursor)
        got = user_db.get_credential(uid, "gitcode", kind="pat", read_only=False)
        assert got == {"token": "tok-cur"}
        cred_cursors = [t for t in tracked if any(
            "FROM user_credentials" in q for q in t.queries)]
        assert cred_cursors, "non read_only path must read user_credentials via a cursor"
        assert all(t.closed for t in cred_cursors), "credential cursor must be closed"
    finally:
        monkeypatch.undo()
        user_db.delete_credential(uid, "gitcode", kind="pat")


def test_push_credential_health_bulk_prefetches_targets_once(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import credential_health
    from src.domains.mgmt.user import db as user_db

    host_key = "gitcode:i7863/bulkhost"
    bot_key = "gitcode:i7863/bulkbot"
    keys = [host_key, bot_key]
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "CREATE TABLE IF NOT EXISTS grape_t_repo_credentials "
                "(id TEXT, repo_key TEXT, cred_type TEXT, value TEXT, updated_at TEXT)")
            for rk in keys:
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?, ?)",
                      (host_key, bot_key))
            from src.domains.mgmt.user.db import add_managed_repo, _encrypt_repo_secret
            add_managed_repo(host_key, "i7863", "bulkhost", webhook_id=1,
                             host_user_id="u-i7863-bulk")
            add_managed_repo(bot_key, "i7863", "bulkbot", webhook_id=1,
                             bot_gitcode_token=_encrypt_repo_secret("tok-bulk"))
            db.commit()

        from src.domains.mgmt import public as mgmt_public

        calls = []
        real_targets = mgmt_public.repo_credential_targets_map

        def _targets(ks):
            calls.append(list(ks))
            return real_targets(ks)

        def _forbidden_target(repo_key):
            raise AssertionError(f"bulk projection must not read target per repo: {repo_key}")

        def _forbidden_single(repo_key):
            raise AssertionError(f"bulk projection must not read bot credential per repo: {repo_key}")

        monkeypatch.setattr(mgmt_public, "repo_credential_targets_map", _targets)
        monkeypatch.setattr(credential_health, "_target", _forbidden_target)
        monkeypatch.setattr(user_db, "repo_has_bot_credential", _forbidden_single)
        monkeypatch.setattr(repos_route, "_member_org_ids", lambda uid: set())

        out = credential_health.push_credential_health_bulk(keys)

        assert calls == [keys]
        assert set(out) == set(keys)
        assert out[host_key]["push_credential_source"] == "host_pat"
        assert out[bot_key]["push_credential_source"] == "repo_bot"
    finally:
        with db_lock:
            c = db.cursor()
            for rk in keys:
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?, ?)",
                      (host_key, bot_key))
            db.commit()


def test_managed_repo_credential_states_reads_rc_scoped_to_requested_keys(monkeypatch):
    from src.domains.insight import public as insight_public
    from src.domains.mgmt.user import db as user_db

    in_key = "gitcode:i7863/statein"
    out_key = "gitcode:i7863/stateout"
    try:
        with db_lock:
            c = db.cursor()
            for rk in (in_key, out_key):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?, ?)",
                      (in_key, out_key))
            for rk in (in_key, out_key):
                owner, name = rk.split(":", 1)[1].split("/")
                c.execute(
                    "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                    "webhook_id, webhook_secret) VALUES (?,?,?,?,?,?)",
                    (rk, owner, name, f"{owner}/{name}", 123, "secret"))
            db.commit()

        seen = {}

        def _values_map(keys, cred_type):
            seen[cred_type] = list(keys)
            return {in_key: "enc-bot"} if cred_type == "bot" else {}

        def _forbidden_full_table(*args, **kwargs):
            raise AssertionError("scoped state lookup must not scan all repo credentials")

        monkeypatch.setattr(insight_public, "repo_credential_values_map", _values_map)
        monkeypatch.setattr(insight_public, "repo_keys_with_nonempty_credential",
                            _forbidden_full_table)

        states = user_db.managed_repo_credential_states([in_key])

        assert seen == {"bot": [in_key], "webhook": [in_key]}
        assert set(states) == {in_key}
        assert states[in_key]["has_push"] is True
        assert states[in_key]["complete"] is True
    finally:
        with db_lock:
            c = db.cursor()
            for rk in (in_key, out_key):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?, ?)",
                      (in_key, out_key))
            db.commit()


def test_configured_from_row_uses_row_ciphertext_and_falls_back_only_when_empty(monkeypatch):
    from src.domains.mgmt.auth import credential_source
    from src.domains.mgmt.auth.credential_crypto import encrypt

    def _forbidden_configured(provider):
        raise AssertionError("row ciphertext must not trigger per-provider credential lookup")

    monkeypatch.setattr(credential_source.provider_credentials, "configured",
                        _forbidden_configured)

    assert credential_source.configured_from_row(
        "gitcode", encrypt("cid"), encrypt("sec")) is True
    assert credential_source.configured_from_row("gitcode", encrypt("cid"), "") is True
    assert credential_source.configured_from_row("gitcode", "", encrypt("sec")) is False
    assert credential_source.configured_from_row(
        "gitcode", "missing-kid:AAAAAAAAAAAAAAAA:BBBBBBBBBB", encrypt("sec")) is False

    monkeypatch.setattr(credential_source.provider_credentials, "configured",
                        lambda provider: provider == "huawei")
    assert credential_source.configured_from_row("huawei", "", "") is True
    assert credential_source.configured_from_row("gitcode", "", "") is False


def test_repos_sync_parallel_preserves_provider_order(monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import org_db

    user = {"id": "u-i7863-sync", "username": "u-i7863", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[require_org_member] = lambda: user
    monkeypatch.setattr(repos_route, "_repo_listable_providers", lambda: ["gitcode", "github"])
    monkeypatch.setattr(repos_route, "_platform_links_read", lambda uid: [
        {"provider": "gitcode", "token_usable": True},
        {"provider": "github", "token_usable": True},
    ])
    monkeypatch.setattr(repos_route, "_save_synced_repos", lambda *a, **k: None)
    monkeypatch.setattr(repos_route, "_filter_repos", lambda uid, repos, **k: repos)
    monkeypatch.setattr(org_db, "is_org_personal_read", lambda org_id: True)

    def _fetch(user_obj, provider, fn):
        if provider == "gitcode":
            time.sleep(0.1)
        return [{"repo_key": f"{provider}:u-i7863/{provider}",
                 "full_name": f"u-i7863/{provider}", "owner": "u-i7863",
                 "name": provider, "is_admin": True}]

    monkeypatch.setattr(repos_route, "with_oauth_token", _fetch)
    try:
        r = TestClient(app).post("/api/repos/sync")
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 200, r.text
    assert [x["repo_key"] for x in r.json()["repos"]] == [
        "gitcode:u-i7863/gitcode", "github:u-i7863/github"]


def test_repos_sync_fatal_error_uses_provider_order(monkeypatch):
    import time

    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import org_db

    user = {"id": "u-i7863-fatal", "username": "u-i7863", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[require_org_member] = lambda: user
    monkeypatch.setattr(repos_route, "_repo_listable_providers", lambda: ["gitcode", "github"])
    monkeypatch.setattr(repos_route, "_platform_links_read", lambda uid: [
        {"provider": "gitcode", "token_usable": True},
        {"provider": "github", "token_usable": True},
    ])
    monkeypatch.setattr(repos_route, "_save_synced_repos", lambda *a, **k: None)
    monkeypatch.setattr(repos_route, "_filter_repos", lambda uid, repos, **k: repos)
    monkeypatch.setattr(org_db, "is_org_personal_read", lambda org_id: True)

    def _fetch(user_obj, provider, fn):
        if provider == "gitcode":
            time.sleep(0.1)
        raise HTTPException(status_code=500, detail={"message": f"{provider}-boom"})

    monkeypatch.setattr(repos_route, "with_oauth_token", _fetch)
    try:
        r = TestClient(app).post("/api/repos/sync")
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 500, r.text
    assert r.json()["detail"]["message"] == "gitcode-boom"
