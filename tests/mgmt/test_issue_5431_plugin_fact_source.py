import json
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.plugins import registry
from src.domains.runtime.engine import plugin_state

TEST_REPO = "gitcode:issue5431/test-repo"
_NAME_PREFIX = "issue5431-"


def _manifest(name, display_name="", skill_name=""):
    m = {
        "name": name,
        "version": "1.0.0",
        "display_name": display_name or name,
        "description": f"{name} 能力说明",
        "bundled_skills": [],
    }
    if skill_name:
        m["bundled_skills"] = [{
            "skill_name": skill_name,
            "display_name": skill_name,
            "description": "bundle skill",
            "agent_type": "auto",
        }]
    return m


@pytest.fixture(autouse=True)
def _isolate():
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DROP TABLE IF EXISTS installed_plugins")
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE ?", (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (_NAME_PREFIX + "%",))
        db.commit()
    yield
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE ?", (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (_NAME_PREFIX + "%",))
        db.commit()


def _install(name, skill_name=""):
    out = registry.install_plugin(_manifest(name, skill_name=skill_name))
    assert out["ok"], out
    return out


def _insert_market_row(name, status="installed", display_name=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_plugin (id, name, version, display_name, description, "
            "scope, owner_id, status) VALUES (?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, name, "1.0.0", display_name or name,
             f"{name} 市场说明", "user", "", status))
        db.commit()


def test_install_then_plugin_state_fallback_returns_installed():
    _install("issue5431-basic")
    items = plugin_state.get_installed_plugins(TEST_REPO)
    names = [i["name"] for i in items]
    assert "issue5431-basic" in names
    item = next(i for i in items if i["name"] == "issue5431-basic")
    assert item["status"] == "installed"
    assert item["source"] == "grape_t_plugin_registry"


def test_market_row_is_not_install_fact():
    _insert_market_row("issue5431-market-only", status="installed")
    items = plugin_state.get_installed_plugins(TEST_REPO)
    assert "issue5431-market-only" not in [i["name"] for i in items]


def test_install_then_source_map_annotates_skill():
    _install("issue5431-bundle", skill_name="issue5431-skill-a")
    source_map = registry.plugin_skill_source_map()
    assert source_map.get("issue5431-skill-a") == "issue5431-bundle"


def test_skills_api_annotated_true_after_install():
    from src.domains.mgmt.routes.plugins import runtime_plugin_bundled_skills_api
    _install("issue5431-api", skill_name="issue5431-skill-b")
    body = runtime_plugin_bundled_skills_api("issue5431-api", user={"id": 1})
    skills = body["skills"]
    assert skills, body
    assert all(s["annotated"] is True for s in skills), json.dumps(body, ensure_ascii=False)
