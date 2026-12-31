"""Issue #7540 regression guards for provider-config, IM status, autopilot,
credential binding and template gate contracts."""
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import src.kernel.session_manager as sm
from src.domains.mgmt import public as mgmt_public


@pytest.fixture()
def temp_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE grape_t_sandbox_provider_config ("
        "id TEXT PRIMARY KEY, platform TEXT, endpoint TEXT, api_key_enc TEXT, "
        "extra_config TEXT, enabled INTEGER DEFAULT 1, max_sandboxes INTEGER DEFAULT 10, "
        "runtime_credential_id INTEGER NOT NULL DEFAULT 0, updated_by TEXT, "
        "provider_uid TEXT DEFAULT '', created_at TEXT, updated_at TEXT, "
        "validation_status TEXT DEFAULT '')"
    )
    conn.execute(
        "CREATE TABLE grape_t_sandbox_provider_workers ("
        "id TEXT PRIMARY KEY, provider_id TEXT, credential_id INTEGER)"
    )
    conn.execute(
        "CREATE TABLE grape_t_sandbox_templates ("
        "id TEXT PRIMARY KEY, name TEXT, provider_id TEXT, template_id TEXT, alias TEXT, "
        "description TEXT, enabled INTEGER DEFAULT 1, engines TEXT DEFAULT '', "
        "last_check_status TEXT DEFAULT '', created_by TEXT, created_at TEXT, updated_at TEXT, "
        "source TEXT DEFAULT 'manual', review_status TEXT DEFAULT 'published', "
        "visibility TEXT DEFAULT 'global', source_status TEXT DEFAULT 'unknown', "
        "template_uid TEXT, missing_since TEXT, last_check_error TEXT, last_check_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE grape_t_engine_template_binding ("
        "id TEXT PRIMARY KEY, provider_id TEXT, template_id TEXT, engine_type TEXT, "
        "status TEXT DEFAULT 'active', updated_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE grape_t_channel_installation ("
        "id TEXT PRIMARY KEY, channel_type TEXT, scope TEXT, owner_user_id TEXT, "
        "repo_key TEXT, config TEXT DEFAULT '{}', config_fingerprint TEXT DEFAULT '', "
        "status TEXT DEFAULT 'active', legacy_app_id TEXT, updated_at TEXT DEFAULT '')"
    )
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    yield conn
    conn.close()


def test_provider_config_reads_and_writes_work_on_single_db(temp_db):
    assert mgmt_public.sandbox_provider_by_credential(7) == ()
    assert mgmt_public.sandbox_providers_by_credential(7) == []
    assert mgmt_public.sandbox_provider_capacity_config("p1") == {
        "max": 0, "enabled": False, "configured": False}
    assert mgmt_public.sandbox_template_id("p1", "t1") == ""
    assert mgmt_public.sandbox_template_row("p1", "t1") == ()

    assert mgmt_public.insert_sandbox_provider(
        "p1", "devbox", "https://e", "enc", "{}", 1, 5, "u", 7) == 1
    assert mgmt_public.update_sandbox_provider(
        "p1", "https://e2", "enc2", '{"a":1}', "u") == 1
    assert mgmt_public.sandbox_provider_by_credential(7)[0] == "p1"
    assert mgmt_public.sandbox_provider_capacity_config("p1")["max"] == 5
    assert mgmt_public.insert_sandbox_template(
        "tid", "t1", "p1", "tpl1", "alias", "desc", 1, "u", "now") == 1
    assert mgmt_public.sandbox_template_id("p1", "tpl1") == "tid"
    assert mgmt_public.sandbox_template_row("p1", "tpl1")[0] == "tid"


@pytest.mark.parametrize("uid", ["1234", "550e8400-e29b-41d4-a716-446655440000"])
def test_im_installation_status_accepts_numeric_and_uuid_owner(temp_db, monkeypatch, uid):
    from src.domains.mgmt.routes import im as im_route

    inst_id = f"inst-{uid}"
    temp_db.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, status) "
        "VALUES (?,?,?,?,?,?)",
        (inst_id, "feishu", "user", uid, "", "active"))
    temp_db.commit()
    monkeypatch.setattr(im_route, "_audit_im", lambda *a, **k: None)

    out = im_route.im_set_installation_status(
        inst_id, im_route.InstallationStatusBody(status="disabled"),
        SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")),
        user={"id": uid, "username": "u"})
    assert out["status"] == "disabled"
    assert temp_db.execute(
        "SELECT status FROM grape_t_channel_installation WHERE id=?", (inst_id,)
    ).fetchone()[0] == "disabled"

    with pytest.raises(HTTPException) as ei:
        im_route.im_set_installation_status(
            inst_id, im_route.InstallationStatusBody(status="active"),
            SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")),
            user={"id": "other-user", "username": "o"})
    assert ei.value.status_code == 403


def test_executions_filter_by_missing_task_returns_rows_instead_of_404(monkeypatch):
    from src.domains.mgmt.routes import autopilot as ap

    monkeypatch.setattr(ap, "_check_task_access",
                        lambda *a, **k: (_ for _ in ()).throw(
                            HTTPException(status_code=404, detail={"code": 404})))
    monkeypatch.setattr(ap._rt_ap, "list_autopilot_executions",
                        lambda *a, **k: {"executions": [], "total": 0, "limit": 50, "offset": 0})
    out = ap.list_executions(user={"id": 1}, task_id=506, status=None,
                             limit=50, offset=0)
    assert out["executions"] == [] and out["total"] == 0


@pytest.mark.parametrize("status_code", [409, 403])
def test_executions_filter_does_not_swallow_access_gate(monkeypatch, status_code):
    from src.domains.mgmt.routes import autopilot as ap

    monkeypatch.setattr(ap, "_task_row_exists", lambda task_id: True)
    monkeypatch.setattr(ap, "_check_task_access",
                        lambda *a, **k: (_ for _ in ()).throw(
                            HTTPException(status_code=status_code,
                                          detail={"code": status_code,
                                                  "error_code": "TASK_REPO_KEY_MISSING"})))
    with pytest.raises(HTTPException) as exc:
        ap.list_executions(user={"id": 1}, task_id=506, status=None,
                           limit=50, offset=0)
    assert exc.value.status_code == status_code


def test_same_repo_set_rewrite_is_idempotent_noop(monkeypatch):
    from src.domains.mgmt.routes import settings as st

    monkeypatch.setattr(st._rt, "read_one_any",
                        lambda *a, **k: ("repo", "owner", "active"))
    monkeypatch.setattr(st._rt, "credential_repo_keys",
                        lambda cid: ["gitcode:o/r"])
    monkeypatch.setattr(st, "_apply_credential_repo_keys",
                        lambda cid, keys, scope: keys)
    monkeypatch.setattr(st, "_assert_caller_owns_repos",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("same-set rewrite must not re-check visibility")))
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit", lambda *a, **k: None)

    out = st.update_credential_repos(
        "9", st.CredReposBody(repo_keys=["gitcode:o/r"]),
        user={"id": "u1", "username": "owner"})
    assert out["repo_keys"] == ["gitcode:o/r"]

def test_template_source_gate_message_and_error_code_contract(monkeypatch):
    import asyncio
    import types

    from src.domains.mgmt.routes import templates as t
    from src.domains.mgmt.user import repo_manager as rm

    def _raise(*a, **k):
        raise rm.TemplateSourceUnavailable("模板源仓已下线或不存在: org/gone")

    monkeypatch.setattr(t, "precheck_template_source", _raise)
    monkeypatch.setattr(t, "_find_template",
                        lambda tid: {"template": {"id": "tpl", "default_repo_name": "demo",
                                                  "source_repo": "org/gone",
                                                  "source_platform": "gitcode"}})
    monkeypatch.setattr(t, "get_user_token_for", lambda *a, **k: "tok")
    import src.api.oauth_token as ot
    monkeypatch.setattr(ot, "with_oauth_token", lambda user, prov, fn: fn("tok"))
    body = types.SimpleNamespace(template_id="tpl", provider="github", repo_name="demo",
                                 dev_scene="", owner="", private=False)
    user = {"id": "33", "username": "someone", "login_provider": "github"}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(t.create_from_template(body, user=user))
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "TEMPLATE_SOURCE_UNAVAILABLE"
    assert exc.value.detail["message"].startswith("平台/模板门禁：") or \
        "平台/模板门禁" in exc.value.detail["message"]


def test_oauth_userinfo_accepts_response_without_status_code(monkeypatch):
    from src.domains.mgmt.auth import providers as p

    card = {"name": "GitHub", "type": "oauth2", "user_url": "https://api.github.example/user",
            "id_field": "id", "login_field": "login", "name_field": "name",
            "avatar_field": "avatar_url"}

    class _Resp:
        def json(self):
            return {"id": 7540, "login": "oauth7540", "name": "OAuth"}

    monkeypatch.setattr(p, "get_provider", lambda provider: dict(card))
    monkeypatch.setattr("requests.get", lambda *a, **k: _Resp())
    info = p.get_user_info("github", "token")
    assert info and info["external_id"] == "7540"
    assert info["external_login"] == "oauth7540"
