import json
import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/presetenv"
UID = "9148"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        db.commit()


def _seed_member(user_id=UID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (RK, "org", "presetenv", "presetenv"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)", (user_id, RK, "org", "presetenv"))
        db.commit()


def _seed_scene(scene_id, advanced_options=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,?,?)",
            (scene_id, "Preset Scene", RK, "[]", 1, advanced_options or "{}"))
        db.commit()


def _read_ao(scene_id="s1"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT advanced_options FROM devops_pipeline_scene "
            "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1",
            (scene_id, RK))
        row = c.fetchone()
    return json.loads(row[0]) if (row and row[0]) else {}


class _Body:
    def __init__(self, work_branch="main", custom_fields=None):
        self.work_branch = work_branch
        self.custom_fields = custom_fields or []
        self.a2a_tail_template = None
        self.evaluation_type = None


_PRESET_JSON = json.dumps([
    {"name": "AI_MODEL", "is_secret": False, "scope": ["all"], "default_value": ""},
    {"name": "AI_API_KEY", "is_secret": True, "scope": ["coding"], "default_value": ""},
])


def test_merge_preset_appends_missing_only():
    from src.domains.mgmt.routes.scenes import _merge_preset_custom_fields
    _seed_scene("s1")
    _merge_preset_custom_fields("s1", RK, _PRESET_JSON)
    ao = _read_ao()
    names = {f["name"] for f in ao["custom_fields"]}
    assert names == {"AI_MODEL", "AI_API_KEY"}
    assert ao["custom_fields"][0]["preset"] is True
    assert "preset_custom_fields" in ao


def test_merge_preset_does_not_overwrite_user_config():
    from src.domains.mgmt.routes.scenes import _merge_preset_custom_fields
    _seed_scene("s1", json.dumps({
        "custom_fields": [{"name": "AI_MODEL", "value": "user-chosen", "is_secret": False, "scope": ["all"], "preset": False}],
    }))
    _merge_preset_custom_fields("s1", RK, _PRESET_JSON)
    ao = _read_ao()
    by_name = {f["name"]: f for f in ao["custom_fields"]}
    assert by_name["AI_MODEL"]["value"] == "user-chosen"
    assert "AI_API_KEY" in by_name


def test_get_advanced_options_returns_preset_flag():
    from src.domains.mgmt.routes.scenes import get_advanced_options
    _seed_scene("s1", json.dumps({
        "custom_fields": [
            {"name": "AI_MODEL", "value": "gpt", "is_secret": False, "scope": ["all"], "preset": True},
            {"name": "MY_OWN", "value": "v", "is_secret": False, "scope": ["all"], "preset": False},
        ],
    }))
    _seed_member()
    d = get_advanced_options("s1", user={"id": UID}, repo="org/presetenv")
    by_name = {x["name"]: x for x in d["custom_fields"]}
    assert by_name["AI_MODEL"]["preset"] is True
    assert by_name["MY_OWN"]["preset"] is False


def test_save_preset_protected_fields():
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_scene("s1", json.dumps({
        "custom_fields": [
            {"name": "AI_MODEL", "value": "gpt", "is_secret": False, "scope": ["all"], "preset": True},
            {"name": "AI_API_KEY", "value": "secret-1", "is_secret": True, "scope": ["coding"], "preset": True},
        ],
        "preset_custom_fields": json.loads(_PRESET_JSON),
    }))
    _seed_member()
    save_advanced_options(
        "s1",
        _Body("main", [
            {"name": "AI_MODEL", "value": "gpt4", "is_secret": False, "scope": ["sre"], "preset": True},
            {"name": "HACKED", "value": "x", "is_secret": False, "scope": ["all"], "preset": False},
        ]),
        user={"id": UID}, repo="org/presetenv")

    d = get_advanced_options("s1", user={"id": UID}, repo="org/presetenv")
    names = {x["name"] for x in d["custom_fields"]}
    by_name = {x["name"]: x for x in d["custom_fields"]}
    assert "AI_MODEL" in names and "AI_API_KEY" in names and "HACKED" in names
    preset_names = {x["name"] for x in d["custom_fields"] if x["preset"]}
    assert preset_names == {"AI_MODEL", "AI_API_KEY"}
    assert by_name["AI_MODEL"]["value"] == "gpt4"
    assert by_name["AI_MODEL"]["scope"] == ["all"]
    assert by_name["AI_API_KEY"]["value"] == ""
    assert by_name["AI_API_KEY"]["has_value"] is True


def test_save_preset_cannot_be_deleted():
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_scene("s1", json.dumps({
        "custom_fields": [
            {"name": "AI_API_KEY", "value": "secret-1", "is_secret": True, "scope": ["coding"], "preset": True},
        ],
        "preset_custom_fields": json.loads(_PRESET_JSON),
    }))
    _seed_member()
    save_advanced_options(
        "s1",
        _Body("main", [{"name": "NEW_VAR", "value": "n", "is_secret": False, "scope": ["all"], "preset": False}]),
        user={"id": UID}, repo="org/presetenv")
    d = get_advanced_options("s1", user={"id": UID}, repo="org/presetenv")
    names = {x["name"] for x in d["custom_fields"]}
    assert "AI_API_KEY" in names
    assert names >= {"AI_API_KEY", "NEW_VAR"}


def test_merge_preset_default_value_applied():
    from src.domains.mgmt.routes.scenes import _merge_preset_custom_fields
    preset = json.dumps([
        {"name": "AI_BASE_URL", "is_secret": False, "scope": ["all"], "default_value": "http://localhost:8080"},
    ])
    _seed_scene("s1")
    _merge_preset_custom_fields("s1", RK, preset)
    ao = _read_ao()
    assert ao["custom_fields"][0]["value"] == "http://localhost:8080"
    assert ao["custom_fields"][0]["preset"] is True


def test_description_persisted_and_locked():
    from src.domains.mgmt.routes.scenes import _merge_preset_custom_fields, get_advanced_options, save_advanced_options
    preset = json.dumps([
        {"name": "AI_MODEL", "is_secret": False, "scope": ["all"], "default_value": "", "description": "模型名称，如 gpt-4o"},
    ])
    _seed_member()
    _seed_scene("s1")
    _merge_preset_custom_fields("s1", RK, preset)
    d1 = get_advanced_options("s1", user={"id": UID}, repo="org/presetenv")
    item1 = [x for x in d1["custom_fields"] if x["name"] == "AI_MODEL"][0]
    assert item1["description"] == "模型名称，如 gpt-4o"
    save_advanced_options(
        "s1",
        _Body("main", [{"name": "AI_MODEL", "value": "gpt-4o", "is_secret": False, "scope": ["all"], "preset": True, "description": "HACKED"}]),
        user={"id": UID}, repo="org/presetenv")
    d2 = get_advanced_options("s1", user={"id": UID}, repo="org/presetenv")
    item2 = [x for x in d2["custom_fields"] if x["name"] == "AI_MODEL"][0]
    assert item2["description"] == "模型名称，如 gpt-4o"