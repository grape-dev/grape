import pytest

HOSTED = "gitcode:grape-dev/grape"


def _team_user():
    return {"id": 8006, "username": "obs8006", "gitcode_id": "g8006", "org_id": "36"}


def _personal_user():
    return {"id": 8006, "username": "obs8006", "gitcode_id": "g8006", "org_id": ""}


def test_team_org_hosted_repo_visible_when_projection_fails(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [{"repo_key": "gitcode:grape-dev/other"}])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("projection failed")))
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [{"repo_key": HOSTED}])

    assert ov.visible_repo_keys(_team_user()) == [HOSTED]


def test_lock_timeout_visible_lookup_is_not_empty_scope(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: (_ for _ in ()).throw(LockAcquireTimeout(5.0, 5.0)))
    with pytest.raises(LockAcquireTimeout):
        ov.visible_repo_keys(_team_user())


def test_personal_scope_uses_cache_keys_without_list_projection(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: True)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [{"repo_key": HOSTED}])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: (_ for _ in ()).throw(AssertionError("list projection must not run in personal scope")))
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [])
    monkeypatch.setattr(mgmt_public, "list_owned_managed_repos", lambda names: [])

    assert ov.visible_repo_keys(_personal_user()) == [HOSTED]


def test_runtime_history_returns_200_for_hosted_repo_page_request(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.insight.observability import overview as ov
    from src.domains.insight.observability import rollup
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [{"repo_key": "gitcode:grape-dev/other"}])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("projection failed")))
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [{"repo_key": HOSTED}])
    monkeypatch.setattr(rt_public, "runtime_credentials_visible_rows", lambda **k: [])
    monkeypatch.setattr(rollup, "runtime_history", lambda ids, range_str="6h": {
        "range": range_str, "bucket_seconds": 300, "buckets": [], "series": {},
    })

    app.dependency_overrides[require_org_member] = lambda: _team_user()
    try:
        with TestClient(app) as cli:
            r = cli.get(
                "/api/obs/runtimes/history",
                params={"range": "6h", "repo": "grape-dev/grape"},
                headers={"X-Org-ID": "36", "X-Repo-Key": HOSTED},
            )
            assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(require_org_member, None)


def test_runtime_history_keeps_404_for_unauthorized_repo(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: [])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [])

    app.dependency_overrides[require_org_member] = lambda: _team_user()
    try:
        with TestClient(app) as cli:
            r = cli.get(
                "/api/obs/runtimes/history",
                params={"range": "6h", "repo": "grape-dev/grape"},
                headers={"X-Org-ID": "36", "X-Repo-Key": HOSTED},
            )
            assert r.status_code == 404, r.text
            assert r.json()["detail"]["message"] == "repo not found"
    finally:
        app.dependency_overrides.pop(require_org_member, None)

def test_personal_scope_lock_timeout_propagates(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: (_ for _ in ()).throw(LockAcquireTimeout(5.0, 5.0)))

    with pytest.raises(LockAcquireTimeout):
        ov.visible_repo_keys(_team_user())


def test_org_filter_join_lock_timeout_propagates(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [{"repo_key": HOSTED}])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: (_ for _ in ()).throw(LockAcquireTimeout(5.0, 5.0)))

    with pytest.raises(LockAcquireTimeout):
        ov.visible_repo_keys(_team_user())


def test_org_managed_fallback_lock_timeout_propagates(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda *a, **k: (_ for _ in ()).throw(LockAcquireTimeout(5.0, 5.0)))

    with pytest.raises(LockAcquireTimeout):
        ov.visible_repo_keys(_team_user())


def test_personal_owned_fallback_lock_timeout_propagates(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: True)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda *a, **k: [])
    monkeypatch.setattr(mgmt_public, "list_owned_managed_repos", lambda names: (_ for _ in ()).throw(LockAcquireTimeout(5.0, 5.0)))

    with pytest.raises(LockAcquireTimeout):
        ov.visible_repo_keys(_personal_user())


def test_mgmt_visibility_lock_timeout_is_not_swallowed(monkeypatch):
    from src.domains.mgmt import repo_visibility as rv
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db
    from src.kernel import db_registry
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    def timeout(*args, **kwargs):
        raise LockAcquireTimeout(5.0, 5.0)

    monkeypatch.setattr(rv, "_mgmt_cursor", timeout)
    for call in (
        lambda: rv.member_org_ids("1"),
        lambda: rv.org_managed_repos("1", "36"),
        lambda: rv.repo_readable_by_membership("1", HOSTED),
        lambda: rv.has_user_repo_relation("1", HOSTED),
    ):
        with pytest.raises(LockAcquireTimeout):
            call()

    monkeypatch.setattr(user_db, "get_user_repos", timeout)
    with pytest.raises(LockAcquireTimeout):
        rv.visible_repo_keys("1", "36")

    monkeypatch.setattr(db_registry, "cursor_for", timeout)
    with pytest.raises(LockAcquireTimeout):
        repos_route._member_org_ids("1")


def test_team_org_hosted_repo_visible_when_cache_empty(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [{"repo_key": HOSTED}])

    assert ov.visible_repo_keys(_team_user()) == [HOSTED]


def test_team_scope_skips_org_managed_fallback_after_projection_success(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [{"repo_key": HOSTED}])
    monkeypatch.setattr(mgmt_public, "_filter_repos", lambda *a, **k: [{"repo_key": HOSTED}])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fallback must not run after projection success")))

    assert ov.visible_repo_keys(_team_user()) == [HOSTED]


def test_runtime_history_returns_200_for_hosted_repo_with_empty_cache(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.insight.observability import overview as ov
    from src.domains.insight.observability import rollup
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "org_managed_repos", lambda uid, org="": [{"repo_key": HOSTED}])
    monkeypatch.setattr(rt_public, "runtime_credentials_visible_rows", lambda **k: [])
    monkeypatch.setattr(rollup, "runtime_history", lambda ids, range_str="6h": {
        "range": range_str, "bucket_seconds": 300, "buckets": [], "series": {},
    })

    app.dependency_overrides[require_org_member] = lambda: _team_user()
    try:
        with TestClient(app) as cli:
            r = cli.get(
                "/api/obs/runtimes/history",
                params={"range": "6h", "repo": "grape-dev/grape"},
                headers={"X-Org-ID": "36", "X-Repo-Key": HOSTED},
            )
            assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(require_org_member, None)


def test_lock_timeout_propagates_as_503_on_observability_routes(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.insight.observability import overview as ov
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    def timeout(user):
        raise LockAcquireTimeout(5.0, 5.0)

    monkeypatch.setattr(ov, "visible_repo_keys", timeout)
    paths = [
        ("/api/obs/overview", {"range": "24h"}),
        ("/api/obs/runtimes/history", {"range": "6h", "repo": "grape-dev/grape"}),
        ("/api/obs/tokens/engines", {"range": "24h", "repo": "grape-dev/grape"}),
        ("/api/obs/tokens/tasks", {"range": "24h", "repo": "grape-dev/grape"}),
        ("/api/obs/tokens/issues/1/stages", {"range": "24h", "repo": "grape-dev/grape"}),
        ("/api/obs/tokens/stages", {"range": "24h", "repo": "grape-dev/grape"}),
        ("/api/obs/plugin-calls/summary", {"repo": "grape-dev/grape"}),
        ("/api/obs/plugin-calls", {"repo": "grape-dev/grape"}),
        ("/api/obs/plugin-coverage", {"repo": "grape-dev/grape"}),
        ("/api/obs/sandbox-setup", {}),
        ("/api/obs/sandbox-resource", {}),
    ]

    app.dependency_overrides[require_org_member] = lambda: _team_user()
    try:
        with TestClient(app) as cli:
            for path, params in paths:
                r = cli.get(path, params=params, headers={"X-Org-ID": "36", "X-Repo-Key": HOSTED})
                assert r.status_code == 503, f"{path}: {r.status_code} {r.text}"
                body = r.json()
                assert body["reason"] == "db_lock_acquire_timeout", path
                assert body["retryable"] is True, path
    finally:
        app.dependency_overrides.pop(require_org_member, None)


def test_list_owned_managed_repos_lock_timeout_is_not_swallowed(monkeypatch):
    from src.domains.mgmt.user import db as user_db
    from src.kernel.db_lock_metrics import LockAcquireTimeout

    class _TimeoutLock:
        def __enter__(self):
            raise LockAcquireTimeout(5.0, 5.0)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(user_db, "db_lock", _TimeoutLock())

    with pytest.raises(LockAcquireTimeout):
        user_db.list_owned_managed_repos(["obs8006"])
