import inspect
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import require_admin, require_org_member


def _client(user):
    app.dependency_overrides[require_admin] = lambda: user
    app.dependency_overrides[require_org_member] = lambda: user
    return TestClient(app)


def _cleanup():
    app.dependency_overrides.pop(require_admin, None)
    app.dependency_overrides.pop(require_org_member, None)


def test_agent_identity_inventory_blocked_and_repair_endpoints(monkeypatch):
    from src.domains.mgmt.user import repo_manager, db as user_db
    from src.domains.mgmt.routes import repos as repos_mod

    inv = [{"repo_key": "gitee:acme/web", "repo_owner": "acme",
            "repo_name": "web", "host_user_id": 3, "agent_identity": "owner"}]
    blocked = [{"repo_key": "gitee:acme/web", "reason": "bot_permission_required"}]
    repair_calls = []

    monkeypatch.setattr(repo_manager, "inventory_owner_fallback_repos",
                        lambda provider: inv if provider == "gitee" else [])
    monkeypatch.setattr(user_db, "get_path_b_blocked_repos",
                        lambda *a, **kw: blocked)
    def _repair(provider, dry_run=True, **kw):
        repair_calls.append((provider, dry_run))
        return {"mode": "dry-run" if dry_run else "execute", "provider": provider,
                "scanned": 1, "repaired": [], "fallback": blocked}
    monkeypatch.setattr(repo_manager, "repair_owner_fallback_repos", _repair)

    client = _client({"id": "admin-1", "username": "admin", "role": "admin",
                      "is_admin": True, "org_id": ""})
    try:
        r = client.get("/api/repos/agent-identity/inventory?provider=gitee")
        assert r.status_code == 200 and r.json()["count"] == 1
        r = client.get("/api/repos/agent-identity/blocked?provider=gitee&offset=0&limit=10")
        assert r.status_code == 200 and r.json()["blocked_repos"] == blocked
        r = client.post("/api/repos/agent-identity/repair",
                        json={"provider": "gitee", "dry_run": True})
        assert r.status_code == 200 and r.json()["mode"] == "dry-run"
        assert repair_calls == [("gitee", True)]
    finally:
        _cleanup()

    src = inspect.getsource(repos_mod.host_repo)
    assert "agent_identity=_gh_agent_identity" not in src


def test_add_managed_repo_preserves_host_and_secret_when_extra_column_unknown():
    from src.domains.mgmt.user import db as udb
    rk = "github:gh-extra-probe/repo"
    try:
        udb.add_managed_repo(rk, "gh-extra-probe", "repo",
                             host_user_id="77", webhook_secret="secret-probe",
                             unknown_extra_col="x")
        with udb.db_lock:
            c = udb._mg_db.cursor()
            row = c.execute(
                "SELECT host_user_id, webhook_secret FROM managed_repos WHERE repo_key=?",
                (rk,)).fetchone()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            udb._mg_db.commit()
        assert row and str(row[0]) == "77"
        assert row[1]
    finally:
        with udb.db_lock:
            c = udb._mg_db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            udb._mg_db.commit()
