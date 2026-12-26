import os
import sys
import json

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_755_a2a_issue_number.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

sys.path.insert(0, ROOT)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO_KEY = "gitcode:org/test-755"
REPO = "org/test-755"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _set_issue(number, scene_id="", carried=None, assignee=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id, carried_context) "
            "VALUES (0, ?, ?, ?, 'processing', ?, ?)",
            (assignee, REPO_KEY, number, scene_id, json.dumps(carried) if carried else ""))
        db.commit()


def _set_scene(scene_id, nodes):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO_KEY, json.dumps(nodes)))
        db.commit()



def test_issue_exists_in_db():
    from src.domains.runtime.routes.webhook import _issue_exists_in_db
    _set_issue(755)
    assert _issue_exists_in_db(REPO_KEY, 755) is True
    assert _issue_exists_in_db(REPO_KEY, "755") is True
    assert _issue_exists_in_db(REPO_KEY, 1099) is False
    assert _issue_exists_in_db(REPO_KEY, "abc") is False


def test_resolve_kept_when_issue_in_db():
    from src.domains.runtime.routes.webhook import _resolve_cross_repo_issue_number
    _set_issue(755)
    assert _resolve_cross_repo_issue_number(REPO_KEY, "755", {}) == ("755", "kept")


def test_resolve_target_field():
    from src.domains.runtime.routes.webhook import _resolve_cross_repo_issue_number
    _set_issue(755, carried={"source_issue_number": 1099})
    num, via = _resolve_cross_repo_issue_number(
        REPO_KEY, "1099", {"source_issue_number": 1099, "target_issue_number": 755})
    assert (num, via) == ("755", "target_field")


def test_resolve_db_mapping():
    from src.domains.runtime.routes.webhook import _resolve_cross_repo_issue_number
    _set_issue(753, carried={"source_issue_number": 1099})
    _set_issue(754, carried={"source_issue_number": 1099})
    num, via = _resolve_cross_repo_issue_number(REPO_KEY, "1099", {})
    assert (num, via) == ("754", "db_mapping")


def test_resolve_unresolved():
    from src.domains.runtime.routes.webhook import _resolve_cross_repo_issue_number
    assert _resolve_cross_repo_issue_number(REPO_KEY, "1099", {}) == ("1099", "unresolved")
    assert _resolve_cross_repo_issue_number(REPO_KEY, "", {}) == ("", "unresolved")
    assert _resolve_cross_repo_issue_number(REPO_KEY, "#1099", {}) == ("1099", "unresolved")


def test_vcs_check_verdicts(monkeypatch):
    from src.domains.runtime.routes.webhook import _a2a_issue_vcs_check
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token", lambda self, rk: "tok-755")
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue", lambda self, n: {"number": n})
    assert _a2a_issue_vcs_check(REPO_KEY, "755") == "exists"
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue",
                        lambda self, n: {"error": "HTTP 404", "status_code": 404})
    assert _a2a_issue_vcs_check(REPO_KEY, "755") == "not_found"
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue",
                        lambda self, n: {"error": "conn timeout"})
    assert _a2a_issue_vcs_check(REPO_KEY, "755") == "unknown"
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token", lambda self, rk: "")
    assert _a2a_issue_vcs_check(REPO_KEY, "755") == "unknown"
    def _no_call(*a, **kw):
        raise AssertionError("no-token path must not call VCS")
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue", _no_call)
    assert _a2a_issue_vcs_check(REPO_KEY, "755") == "unknown"



def test_cross_pipeline_handoff_backfills_source_number():
    from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
    _set_issue(755, scene_id="source-scene", carried={"source_issue_number": 1099})
    _set_scene("target-scene", [{"id": "vod"}])
    carried = {"source_issue_number": 1099, "source_scene_id": "source-scene", "rating": "ready"}
    result = _cross_pipeline_handoff(
        REPO_KEY, "1099", "target-scene", "vod",
        carried, "", None, "跨流水线接续测试",
        REPO, REPO,
    )
    assert result["ok"] is True

    with db_lock:
        c = db.cursor()
        c.execute("SELECT event_type, payload FROM events WHERE repo_key=? ORDER BY seq DESC",
                  (REPO_KEY,))
        rows = c.fetchall()
    types = [r[0] for r in rows]
    assert "cross_scene_handoff" in types and "a2a_event" in types
    for _t, _p in rows:
        if _t == "a2a_event":
            _payload = json.loads(_p)
            assert _payload.get("issue_number") == "755", _payload
    with db_lock:
        c = db.cursor()
        c.execute("SELECT carried_context FROM issue WHERE repo_key=? AND issue_number=755", (REPO_KEY,))
        _raw = c.fetchone()[0]
    _ctx = json.loads(_raw)
    assert _ctx.get("source_issue_number") == 1099
    assert _ctx.get("target_issue_number") == 755


def test_cross_pipeline_handoff_keeps_existing_number():
    from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
    _set_issue(100, scene_id="source-scene")
    _set_scene("target-scene", [{"id": "vod"}])
    result = _cross_pipeline_handoff(
        REPO_KEY, "100", "target-scene", "vod",
        {"source_issue_number": 100}, "", None, "ctx", REPO, REPO)
    assert result["ok"] is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id='#100'", (REPO_KEY,))
        assert c.fetchone()[0] > 0
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id='#1099'", (REPO_KEY,))
        assert c.fetchone()[0] == 0



def _client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _session_token():
    from src.kernel.auth_sdk.auth_token import issue_session_token
    return issue_session_token(session_key="sess-755", repo_key=REPO_KEY, agent_type="coding")


def _seed_registered():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "org", "test-755", REPO))
        db.commit()


def test_a2a_endpoint_backfills_number(monkeypatch):
    _seed_registered()
    _set_issue(755, scene_id="", carried={"source_issue_number": 1099})
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token", lambda self, rk: "")
    body = {
        "agent": "coding",
        "payload": {
            "repository": REPO,
            "account": REPO,
            "issue_number": "1099",
            "pr_number": "",
            "context": "跨仓 A2A 转交回填测试",
        },
    }
    r = _client().post("/api/a2a", json=body, headers={"Authorization": f"Bearer {_session_token()}"})
    assert r.status_code == 200, r.text
    with db_lock:
        c = db.cursor()
        c.execute("SELECT issue_id, event_type FROM events WHERE repo_key=? AND event_type='a2a_event'",
                  (REPO_KEY,))
        rows = c.fetchall()
    assert rows and all(rid == "#755" for rid, _ in rows), rows


def test_a2a_endpoint_400_on_vcs_not_found(monkeypatch):
    _seed_registered()
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token", lambda self, rk: "tok-755")
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_issue",
                        lambda self, n: {"error": "HTTP 404", "status_code": 404})
    body = {
        "agent": "coding",
        "payload": {
            "repository": REPO,
            "account": REPO,
            "issue_number": "1099",
            "pr_number": "",
            "context": "不存在的源仓单号",
        },
    }
    r = _client().post("/api/a2a", json=body, headers={"Authorization": f"Bearer {_session_token()}"})
    assert r.status_code == 400, r.text
    assert "not found" in r.text and "建单" in r.text, r.text
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO_KEY,))
        assert c.fetchone()[0] == 0


def test_a2a_endpoint_vcs_unknown_not_blocked(monkeypatch):
    _seed_registered()
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token", lambda self, rk: "")
    body = {
        "agent": "coding",
        "payload": {
            "repository": REPO,
            "account": REPO,
            "issue_number": "5",
            "pr_number": "",
            "context": "unknown 放行回归",
        },
    }
    r = _client().post("/api/a2a", json=body, headers={"Authorization": f"Bearer {_session_token()}"})
    assert r.status_code == 200, r.text



def test_resolve_issue_id_target_mapping():
    from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
    assert resolve_issue_id({
        "issue_number": "1099",
        "carried_context": {"source_issue_number": 1099, "target_issue_number": 755},
    }) == "#755"
    assert resolve_issue_id({"issue_number": "755"}) == "#755"
    assert resolve_issue_id({
        "issue_number": "800",
        "carried_context": {"source_issue_number": 1099, "target_issue_number": 755},
    }) == "#800"
    assert resolve_issue_id({
        "issue_number": "1099",
        "carried_context": {"source_issue_number": 1099},
    }) == "#1099"
