import pytest

from src.domains.mgmt.routes import skills as skills_route
from src.domains.mgmt.plugins import registry as plugin_registry


USER = {"id": 1, "username": "tester", "auth_type": "jwt", "org_id": 0}


def _skill_row(name: str, sid: int, scope: str, owner: str = ""):
    return (sid, name, name, "desc", "coding", scope, owner, 0, 0,
            0, 0, 0, 0, "", "", "")


@pytest.fixture()
def skill_env(monkeypatch):
    rows = [
        _skill_row("dup", 101, "official", ""),
        _skill_row("dup", 202, "user", "7"),
        _skill_row("dup", 303, "repo", "repo:o/r"),
        _skill_row("solo", 404, "official", ""),
    ]

    monkeypatch.setattr(skills_route._rt_skills, "skill_search",
                        lambda **kw: (len(rows), rows))
    monkeypatch.setattr(skills_route._rt_skills, "skill_created_by_map",
                        lambda ids: {})
    monkeypatch.setattr(skills_route, "_skill_read_context", lambda user: {})
    monkeypatch.setattr(skills_route, "_skill_read_access",
                        lambda sc, ow, sid, user, ctx=None, created_by=None:
                        (True, "read"))
    from src.domains.mgmt.user import db as user_db
    monkeypatch.setattr(user_db, "list_skill_categories", lambda: [])
    monkeypatch.setattr(user_db, "list_category_dict", lambda kind: [])
    monkeypatch.setattr(user_db, "batch_skill_liked", lambda uid, ids: {})
    monkeypatch.setattr(user_db, "get_skill_usage_stats", lambda ids: {})
    monkeypatch.setattr(user_db, "batch_skill_scenes", lambda ids: {})
    monkeypatch.setattr(plugin_registry, "plugin_skill_source_map", lambda: {})
    return rows


def test_list_skills_marks_same_name_across_scopes(skill_env):
    out = skills_route.list_skills(user=USER, scope="all", page_size=0)
    by_id = {s["id"]: s for s in out["skills"]}

    dup_official = by_id[101]["name_collisions"]
    assert sorted((c["skill_id"], c["scope"]) for c in dup_official) == [
        (202, "user"), (303, "repo")]
    assert all(c["skill_id"] != 101 for c in dup_official), "应排除自身 skill_id"
    assert all(set(c.keys()) == {"skill_id", "scope"} for c in dup_official), (
        "owner_id 不得泄露进响应体（Issue #4018）")

    dup_user = by_id[202]["name_collisions"]
    assert sorted(c["skill_id"] for c in dup_user) == [101, 303]

    dup_repo = by_id[303]["name_collisions"]
    assert sorted(c["skill_id"] for c in dup_repo) == [101, 202]


def test_list_skills_unique_name_has_no_collision_field(skill_env):
    out = skills_route.list_skills(user=USER, scope="all", page_size=0)
    by_name = {s["name"]: s for s in out["skills"]}
    assert "name_collisions" not in by_name["solo"], (
        "唯一名/无同名的单档条目不应输出 name_collisions")