import contextlib
import hashlib
import secrets

import pytest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock


def _make_token(name: str, scope: str = "global", owner_name: str = "",
                owner_id: str = "") -> str:
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope, owner_name, owner_id) "
            "VALUES (?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, scope, owner_name, owner_id))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    _sql = (
        "DELETE FROM agent_tasks WHERE id LIKE 't4422-%'",
        "DELETE FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b4422-%')",
        "DELETE FROM agent_runtimes WHERE id IN (SELECT runtime_id FROM agent_tasks WHERE id LIKE 't4422-%')",
        "DELETE FROM agent_runtimes WHERE name LIKE 'b4422-legacy%'",
        "DELETE FROM runtime_credentials WHERE name LIKE 'b4422-%'",
    )
    def _run():
        with db_lock:
            for s in _sql:
                try:
                    db.cursor().execute(s)
                except Exception:
                    pass
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


def _register(client, token, device="b4422-dev"):
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": device, "runtimes": [{"name": "opencode"}]})
    assert r.status_code == 200, r.text
    return r.json()["runtimes"][0]["id"]


def _insert_task(task_id, runtime_id, account, user_id, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "account, user_id, repo_key) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, runtime_id, "p", status, account, user_id,
             "gitcode:b4422/demo"))
        db.commit()


def _insert_legacy_runtime(host_name="b4422-legacy-host") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
            "status, host_name) VALUES (0, 'b4422-legacy-engine', 'b4422-legacy', 1, "
            "'online', ?)",
            (host_name,))
        db.commit()
        return c.lastrowid


def _env(client, task_id, token):
    return client.get(f"/api/runtime/tasks/{task_id}/env",
                      headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def world(client):
    w = {"client": client}
    w["alice"] = _make_token("b4422-alice", "user", "alice4422", "1001")
    w["alice2"] = _make_token("b4422-alice-2", "user", "alice4422", "1001")
    w["bob"] = _make_token("b4422-bob", "user", "bob4422", "2002")
    w["g1"] = _make_token("b4422-g1", "global")
    w["g2"] = _make_token("b4422-g2", "global")
    w["rt_alice"] = _register(client, w["alice"], "b4422-dev-alice")
    w["rt_bob"] = _register(client, w["bob"], "b4422-dev-bob")
    w["rt_g1"] = _register(client, w["g1"], "b4422-dev-g1")
    return w


class TestEnvAccessDenyBranches:
    def test_cross_account_denied_and_no_env_keys(self, world):
        _insert_task("t4422-1", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-1", world["bob"])
        assert r.status_code == 404
        body = r.json()
        assert body == {"detail": "not found"}
        flat = str(body)
        for key in ("env", "AK", "SECRET", "TOKEN", "credential", "owner"):
            assert key.lower() not in flat.lower()

    def test_cross_runtime_denied(self, world):
        _insert_task("t4422-2", world["rt_g1"], "alice4422", "1001")
        r = _env(world["client"], "t4422-2", world["g2"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_task_not_found_404(self, world):
        r = _env(world["client"], "t4422-missing", world["alice"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_revoked_credential_401(self, world, client):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET status='revoked' WHERE name='b4422-alice'")
            db.commit()
        r = _env(world["client"], "t4422-any", world["alice"])
        assert r.status_code == 401

    def test_invalid_token_401(self, world):
        r = _env(world["client"], "t4422-1", "rta_not-a-real-credential")
        assert r.status_code == 401


class TestEnvAccessAllowPaths:
    def test_owner_runtime_credential_200(self, world):
        _insert_task("t4422-3", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-3", world["alice"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert "env" in body and isinstance(body["env"], dict)

    def test_same_account_multi_device_allowed(self, world):
        _insert_task("t4422-4", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-4", world["alice2"])
        assert r.status_code == 200, r.text
        assert "env" in r.json()

    def test_legacy_runtime_owner_fallback_allowed_and_counted(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET credential_id=0 WHERE id=?",
                      (world["rt_alice"],))
            db.commit()
        _insert_task("t4422-5", world["rt_alice"], "alice4422", "1001")
        from src.domains.runtime import task_access as ta
        with pytest.MonkeyPatch.context() as mp:
            legacy_calls = []
            mp.setattr(ta, "_inc_legacy", lambda: legacy_calls.append(1))
            r = _env(world["client"], "t4422-5", world["alice2"])
        assert r.status_code == 200, r.text
        assert legacy_calls, "legacy_runtime 放行路径应计数"

    def test_legacy_runtime_cross_account_still_denied(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET credential_id=0 WHERE id=?",
                      (world["rt_bob"],))
            db.commit()
        _insert_task("t4422-6", world["rt_bob"], "bob4422", "2002")
        r = _env(world["client"], "t4422-6", world["alice"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}


class TestSameCaliberEndpoints:

    def test_state_cross_account_404(self, world):
        _insert_task("t4422-s1", world["rt_alice"], "alice4422", "1001")
        r = world["client"].get("/api/runtime/tasks/t4422-s1/state",
                                headers={"Authorization": f"Bearer {world['bob']}"})
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_complete_cross_credential_404(self, world):
        _insert_task("t4422-s2", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s2/complete",
                                 headers={"Authorization": f"Bearer {world['g2']}"},
                                 json={"result_text": "hi", "exit_code": 0})
        assert r.status_code == 404

    def test_fail_cross_credential_404(self, world):
        _insert_task("t4422-s3", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s3/fail",
                                 headers={"Authorization": f"Bearer {world['g2']}"},
                                 json={"error": "x"})
        assert r.status_code == 404

    def test_messages_cross_credential_404(self, world):
        _insert_task("t4422-s4", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s4/messages",
                                 headers={"Authorization": f"Bearer {world['bob']}"},
                                 json={"messages": [{"x": 1}]})
        assert r.status_code == 404

    def test_start_requeue_progress_usage_cross_credential_404(self, world):
        _insert_task("t4422-s5", world["rt_alice"], "alice4422", "1001")
        h = {"Authorization": f"Bearer {world['g2']}"}
        for method, path, payload in (
            ("post", "/api/runtime/tasks/t4422-s5/start", None),
            ("post", "/api/runtime/tasks/t4422-s5/requeue", None),
            ("post", "/api/runtime/tasks/t4422-s5/progress", {"summary": "s"}),
            ("post", "/api/runtime/tasks/t4422-s5/usage", {"provider": "p"}),
        ):
            r = world["client"].request(method, path, headers=h, json=payload)
            assert r.status_code == 404, (path, r.status_code, r.text)

    def test_normal_path_endpoints_still_work(self, world):
        _insert_task("t4422-s6", world["rt_alice"], "alice4422", "1001")
        h = {"Authorization": f"Bearer {world['alice']}"}
        r = world["client"].get("/api/runtime/tasks/t4422-s6/state", headers=h)
        assert r.status_code == 200 and r.json()["status"] == "running"
        r = world["client"].post("/api/runtime/tasks/t4422-s6/start", headers=h)
        assert r.status_code == 200
        r = world["client"].post("/api/runtime/tasks/t4422-s6/progress", headers=h,
                                 json={"summary": "s", "step": 1, "total": 2})
        assert r.status_code == 200


class TestDenyObservability:
    def test_deny_logs_warning_with_reason_and_counts(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-o1", world["rt_alice"], "alice4422", "1001")
        warnings = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta.log, "warning",
                       lambda msg, *a, **k: warnings.append(str(msg)))
            denied = []
            mp.setattr(ta, "_inc_denied", lambda reason: denied.append(reason))
            r = _env(world["client"], "t4422-o1", world["bob"])
        assert r.status_code == 404
        assert denied == ["cross_account"]
        assert warnings and "cross_account" in warnings[0]
        assert "t4422-o1" in warnings[0]

    def test_cross_runtime_reason_counts(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-o2", world["rt_g1"], "alice4422", "1001")
        denied = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_denied", lambda reason: denied.append(reason))
            r = _env(world["client"], "t4422-o2", world["g2"])
        assert r.status_code == 404
        assert denied == ["cross_runtime"]

    def test_counter_installable_into_obs_registry(self):
        from src.domains.runtime import task_access as ta
        from prometheus_client import CollectorRegistry

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_INSTALLS", [])
            fresh = CollectorRegistry()
            assert ta._install(fresh) is True
            assert ta._install(fresh) is False

    def test_metric_names_carry_grape_prefix(self):
        from prometheus_client import CollectorRegistry

        from src.domains.runtime import task_access as ta
        assert ta.DENIED_METRIC == "grape_runtime_task_access_denied_total"
        assert ta.LEGACY_METRIC == "grape_runtime_task_access_legacy_runtime_total"
        fresh = CollectorRegistry()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_INSTALLS", [])
            ta._install(fresh)
        _names = {m.name for m in fresh.collect()}
        assert ta.DENIED_METRIC[: -len("_total")] in _names
        assert ta.LEGACY_METRIC[: -len("_total")] in _names


class TestV2EndpointAccessOrder:

    def test_v2_cross_credential_404_before_uid_mismatch(self, world):
        _insert_task("t4422-v2a", world["rt_alice"], "alice4422", "1001")
        h = {"Authorization": f"Bearer {world['g2']}"}
        for method, path, payload in (
            ("post", "/api/runtime/tasks/t4422-v2a/complete-v2",
             {"result_text": "x", "exit_code": 0, "engine_uid": "someone-else-uid"}),
            ("post", "/api/runtime/tasks/t4422-v2a/fail-v2",
             {"error": "x", "engine_uid": "someone-else-uid"}),
            ("post", "/api/runtime/tasks/t4422-v2a/progress-v2",
             {"summary": "s", "engine_uid": "someone-else-uid"}),
        ):
            r = world["client"].request(method, path, headers=h, json=payload)
            assert r.status_code == 404, (path, r.status_code, r.text)
            assert r.json() == {"detail": "not found"}
            assert "engine_uid" not in r.text and "TASK_ENGINE_UID_MISMATCH" not in r.text

    def test_v2_task_not_found_same_shape(self, world):
        h = {"Authorization": f"Bearer {world['g2']}"}
        r = world["client"].post("/api/runtime/tasks/t4422-v2missing/complete-v2",
                                  headers=h, json={"result_text": "x", "engine_uid": "u"})
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_v2_owner_credential_uid_mismatch_still_403(self, world):
        _insert_task("t4422-v2b", world["rt_g1"], "alice4422", "1001")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET engine_uid='real-engine-uid' "
                      "WHERE id='t4422-v2b'")
            db.commit()
        r = world["client"].post(
            "/api/runtime/tasks/t4422-v2b/complete-v2",
            headers={"Authorization": f"Bearer {world['g1']}"},
            json={"result_text": "x", "exit_code": 0, "engine_uid": "someone-else-uid"})
        assert r.status_code == 403
        assert "TASK_ENGINE_UID_MISMATCH" in r.text


class TestLegacyRule4ScopeCaliber:

    def test_legacy_runtime_global_scope_owner_allowed_and_counted(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET owner_name='alice4422' "
                      "WHERE name='b4422-g1'")
            db.commit()
        _rid = _insert_legacy_runtime()
        _insert_task("t4422-l1", _rid, "alice4422", "1001")
        from src.domains.runtime import task_access as ta
        with pytest.MonkeyPatch.context() as mp:
            legacy_calls = []
            mp.setattr(ta, "_inc_legacy", lambda: legacy_calls.append(1))
            r = _env(world["client"], "t4422-l1", world["g1"])
        assert r.status_code == 200, r.text
        assert legacy_calls, "global scope legacy owner 退化放行应计数"

    def test_legacy_runtime_global_scope_cross_account_denied(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET owner_name='alice4422' "
                      "WHERE name='b4422-g1'")
            db.commit()
        _rid = _insert_legacy_runtime("b4422-legacy-host2")
        _insert_task("t4422-l2", _rid, "bob4422", "2002")
        r = _env(world["client"], "t4422-l2", world["g1"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_non_legacy_global_scope_still_cross_runtime_denied(self, world):
        _insert_task("t4422-l3", world["rt_g1"], "alice4422", "1001")
        r = _env(world["client"], "t4422-l3", world["g2"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}


class TestA3ReadCursorOffGlobalLock:

    def test_uses_read_cursor_when_lock_free(self):
        from unittest import mock

        import src.kernel.db_registry as dbreg
        from src.domains.runtime import task_access as ta

        calls = {"read": 0, "cursor": 0, "lock_entered": 0}
        real_lock = dbreg.db_lock_held

        @contextlib.contextmanager
        def fake_read(domain):
            calls["read"] += 1
            yield _FakeCursor()

        @contextlib.contextmanager
        def fake_cursor(domain, write=False):
            calls["cursor"] += 1
            yield _FakeCursor()

        def fake_held():
            return False

        class _FakeCursor:
            def execute(self, sql, params=()):
                self._last = (sql, params)

            def fetchone(self):
                return None

        with mock.patch.object(dbreg, "read_cursor_for", fake_read), \
             mock.patch.object(dbreg, "cursor_for", fake_cursor), \
             mock.patch.object(dbreg, "db_lock_held", fake_held), \
             mock.patch.object(ta, "_deny", side_effect=HTTPException(status_code=404)):
            with pytest.raises(HTTPException) as ei:
                ta.ensure_task_access("t4422-nope", 1)
        assert ei.value.status_code == 404
        assert calls["read"] == 1, "lock-free path must route through read_cursor_for"
        assert calls["cursor"] == 0, "lock-free path must not fall back to cursor_for"
        assert calls["lock_entered"] == 0

    def test_falls_back_to_cursor_for_when_lock_held(self):
        from unittest import mock

        import src.kernel.db_registry as dbreg
        from src.domains.runtime import task_access as ta

        calls = {"read": 0, "cursor": 0}

        @contextlib.contextmanager
        def fake_read(domain):
            calls["read"] += 1
            yield _FakeCursor()

        @contextlib.contextmanager
        def fake_cursor(domain, write=False):
            calls["cursor"] += 1
            yield _FakeCursor()

        class _FakeCursor:
            def execute(self, sql, params=()):
                pass

            def fetchone(self):
                return None

        def fake_held():
            return True

        with mock.patch.object(dbreg, "read_cursor_for", fake_read), \
             mock.patch.object(dbreg, "cursor_for", fake_cursor), \
             mock.patch.object(dbreg, "db_lock_held", fake_held), \
             mock.patch.object(ta, "_deny", side_effect=HTTPException(status_code=404)):
            with pytest.raises(HTTPException):
                ta.ensure_task_access("t4422-nope", 1)
        assert calls["cursor"] == 1, "locked caller must fall back to cursor_for"
        assert calls["read"] == 0, "locked caller must not use the lock-free read path"


class TestGlobalCredIssuanceClosed:

    def test_global_scope_rejected_for_normal_user(self):
        from src.domains.mgmt.routes import settings as st

        class _B:
            name = "g4422"
            scope = "global"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        with pytest.raises(HTTPException) as ei:
            st.create_runtime_credential(_B(), user={"username": "u4422", "org_id": ""})
        assert ei.value.status_code == 403
        assert "admin console" in str(ei.value.detail)

    def test_admin_identity_gates_global_and_only_global(self):
        from src.domains.mgmt.routes import settings as st

        class _B:
            name = "g4422-admin"
            scope = "global"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        admin_user = {"username": "admin4422", "token_type": "admin", "org_id": ""}
        raised = None
        out = None
        try:
            out = st.create_runtime_credential(_B(), user=admin_user)
        except HTTPException as e:
            raised = e
        assert not (isinstance(raised, HTTPException) and raised.status_code == 403
                    and "admin console" in str(raised.detail)), "admin must pass the global gate"
        assert out and out.get("token", "").startswith("rta_") and int(out.get("id") or 0) > 0
        from src.kernel import session_manager as _sm2
        with _sm2.db_lock:
            c = _sm2.db.cursor()
            c.execute("SELECT owner_name FROM runtime_credentials WHERE id=?", (out["id"],))
            row = c.fetchone()
        assert row and str(row[0]).startswith("admin:"), f"admin-issued owner must carry the admin: prefix, got {row!r}"

        class _B2:
            name = "g4422-admin-user"
            scope = "user"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        with pytest.raises(HTTPException) as ei2:
            st.create_runtime_credential(_B2(), user=admin_user)
        assert ei2.value.status_code == 403
        assert "only issue global" in str(ei2.value.detail)


class TestM6LegacyMetricCountsOnlyTrueLegacyRows:

    def test_dangling_runtime_ref_allows_owner_but_not_counted(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-m6", 987654321, "alice4422", "1001")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_legacy", lambda: pytest.fail("legacy must NOT increment for dangling runtime refs"))
            r = _env(world["client"], "t4422-m6", world["alice"])
        assert r.status_code == 200, (r.status_code, r.text)

    def test_true_legacy_row_still_counted(self, world):
        counted = []
        from src.domains.runtime import task_access as ta
        _rid = _insert_legacy_runtime("b4422-legacy-m6")
        _insert_task("t4422-m6b", _rid, "alice4422", "1001")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_legacy", lambda: counted.append(1))
            r = _env(world["client"], "t4422-m6b", world["alice"])
        assert r.status_code == 200
        assert counted == [1], "true legacy rows must still be counted"


class TestN1OrgContextRestored:

    def test_dependency_routes_org_context_and_admin(self):
        import src.api.deps as deps

        class _Req:
            headers = {"X-Org-ID": "org-4422"}

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(deps, "get_current_user_or_api_key_or_admin",
                       lambda req: {"id": "7", "username": "u4422", "token_type": "jwt"})
            mp.setattr("src.api.org_context.resolve_org_context", lambda req, uid: "org-4422")
            mp.setattr("src.domains.mgmt.user.org_db.get_member_role", lambda uid, oid: "member")
            u = deps.require_org_member_or_admin(_Req())
        assert u["org_id"] == "org-4422"
        assert u["org_role"] == "member"

        calls = {"org_resolve": 0}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(deps, "get_current_user_or_api_key_or_admin",
                       lambda req: {"id": "9", "username": "console-admin", "token_type": "admin"})
            def _boom(req, uid):
                calls["org_resolve"] += 1
                raise AssertionError("admin must not hit org resolution")
            mp.setattr("src.api.org_context.resolve_org_context", _boom)
            u2 = deps.require_org_member_or_admin(_Req())
        assert u2["org_id"] == "" and u2["org_role"] == "admin"
        assert calls["org_resolve"] == 0

    def test_create_persists_org_id_from_dependency(self, world):
        from src.domains.mgmt.routes import settings as st
        from src.kernel import session_manager as _sm

        class _B:
            name = "g4422-org-user"
            scope = "user"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        user = {"username": "alice4422", "org_id": "org-4422"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("src.domains.mgmt.user.org_db.is_org_personal", lambda oid: False)
            out = st.create_runtime_credential(_B(), user=user)
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT org_id FROM runtime_credentials WHERE name=?", ("g4422-org-user",))
            row = c.fetchone()
        assert row and row[0] == "org-4422", f"org_id must persist as the dependency-resolved org, got {row!r}"
