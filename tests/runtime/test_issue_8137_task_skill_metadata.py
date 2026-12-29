import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

_TASK_PREFIX = "t8137-%"
_REPO = "gitcode:8137/demo"


def _insert_credential(name, owner_id, owner_name, device_name):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, owner_id, status) VALUES (?,?,?,?,?,?, 'active')",
            ("h-" + name, name, device_name, "user", owner_name, owner_id))
        cid = c.lastrowid
        db.commit()
        return cid


def _insert_runtime(name, credential_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
            "status, host_name) VALUES (?,?,?,1,'online','')",
            (credential_id, name, name))
        rid = c.lastrowid
        db.commit()
        return rid


def _insert_task(task_id, runtime_id, skill, event_type, agent_type):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "result_text, account, user_id, repo_key, agent_type, skill, event_type) "
            "VALUES (?,?,?,'p','completed','r','',1001,?,?,?,?)",
            (task_id, "s-" + task_id, runtime_id, _REPO, agent_type, skill, event_type))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'b8137-%'")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'b8137-%'")
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def world():
    cid = _insert_credential("b8137-engine", "9001", "engineowner8137", "dev-8137")
    return {"cid": cid, "rid": _insert_runtime("b8137-engine", cid),
            "engineowner": {"id": "9001", "username": "engineowner8137"}}


@pytest.fixture
def client(world):
    from src.api.deps import require_no_session_token, require_runtime_read
    from src.api.main import app

    app.dependency_overrides[require_no_session_token] = lambda: world["engineowner"]
    app.dependency_overrides[require_runtime_read] = lambda: world["engineowner"]
    yield TestClient(app)
    app.dependency_overrides.pop(require_no_session_token, None)
    app.dependency_overrides.pop(require_runtime_read, None)


def _rows(client, world, path=None):
    r = client.get(path or f"/api/runtime/runtimes/{world['rid']}/tasks")
    assert r.status_code == 200, r.text
    return {t["id"]: t for t in r.json()["tasks"]}


def test_bound_skill_task_reports_skill_and_bound_flag(client, world):
    _insert_task("t8137-bound", world["rid"], "qa-cli", "a2a_event", "qa")
    row = _rows(client, world)["t8137-bound"]
    assert row["skill"] == "qa-cli"
    assert row["skill_bound"] is True
    assert row["event_type"] == "a2a_event"


def test_skill_less_automation_task_is_distinguishable_from_missing_metadata(client, world):
    _insert_task("t8137-noskill", world["rid"], "", "autopilot_event", "sre")
    _insert_task("t8137-missing", world["rid"], "", "", "")
    rows = _rows(client, world)
    no_skill = rows["t8137-noskill"]
    assert no_skill["skill"] == ""
    assert no_skill["skill_bound"] is False
    assert no_skill["event_type"] == "autopilot_event"
    missing = rows["t8137-missing"]
    assert missing["skill_bound"] is False
    assert missing["event_type"] == ""


def test_credential_task_view_carries_same_skill_metadata(client, world):
    _insert_task("t8137-cred", world["rid"], "", "autopilot_event", "sre")
    rows = _rows(client, world, path=f"/api/runtime/credentials/{world['cid']}/tasks")
    row = rows["t8137-cred"]
    assert row["skill_bound"] is False
    assert row["event_type"] == "autopilot_event"
