import pytest

from src.domains.mgmt.routes import skills as skills_route
from src.domains.mgmt.routes import plugins as plugins_route
from src.domains.mgmt.plugins import registry as plugin_registry


USER = {"id": 1, "username": "tester", "auth_type": "jwt", "org_id": 0}


def _skill_row(name: str, sid: int):
    return (sid, name, name, "desc", "coding", "official", "", 0, 0,
            0, 0, 0, 0, "", "", "")


@pytest.fixture()
def skill_env(monkeypatch):
    rows = [_skill_row("bundled-a", 1), _skill_row("bundled-b", 2),
            _skill_row("plain", 3)]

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
    return rows


def test_list_skills_attaches_source_plugin_in_single_batch(skill_env, monkeypatch):
    calls = {"n": 0}

    def _map():
        calls["n"] += 1
        return {"bundled-a": "Demo Plugin", "bundled-b": "Demo Plugin"}

    monkeypatch.setattr(plugin_registry, "plugin_skill_source_map", _map)

    out = skills_route.list_skills(user=USER, scope="all", page_size=0)
    by_name = {s["name"]: s for s in out["skills"]}

    assert by_name["bundled-a"]["source_plugin"] == "Demo Plugin"
    assert by_name["bundled-b"]["source_plugin"] == "Demo Plugin"
    assert by_name["plain"]["source_plugin"] == ""
    assert calls["n"] == 1, f"source_map 应整页一次批量查询，实际 {calls['n']} 次（N+1）"


def test_list_skills_degrades_when_source_map_unavailable(skill_env, monkeypatch):
    def _boom():
        raise RuntimeError("grape_t_plugin_skill missing")

    monkeypatch.setattr(plugin_registry, "plugin_skill_source_map", _boom)

    out = skills_route.list_skills(user=USER, scope="all", page_size=0)
    assert all(s["source_plugin"] == "" for s in out["skills"]), (
        "来源映射故障时列表应降级为空标注，而不是 5xx（标注是增量字段）")


DETAIL_ROW = ("bundled-a", "Demo Skill", "desc", "coding", "demo-skill", "official",
              "", 42, 0, 0, 0, 0, 0, 0, "")


@pytest.fixture()
def detail_env(monkeypatch):
    from src.domains.mgmt.user import db as user_db

    def _read_one(name, params):
        return {
            "skill_detail_by_id": DETAIL_ROW,
            "skill_detail_by_name": DETAIL_ROW,
            "skill_detail_extra_by_id": ("summary", 3, "2026-12-01", "2026-12-02",
                                         "u", "u"),
            "skill_intro_override_by_id": ("{}",),
            "skill_version_latest": ("1.0.0",),
            "skill_comment_count": (0,),
            "skill_file_count": (0,),
        }.get(name)

    monkeypatch.setattr(skills_route._rt_skills, "read_one_any", _read_one)
    monkeypatch.setattr(skills_route._rt_skills, "read_all_any", lambda n, p: [])
    monkeypatch.setattr(skills_route, "_ensure_skill_scope_visible",
                        lambda *a, **kw: None)
    monkeypatch.setattr(skills_route, "_ensure_official_skill_files",
                        lambda *a, **kw: [])
    monkeypatch.setattr(skills_route, "_ensure_official_skill_version",
                        lambda *a, **kw: "1.0.0")
    monkeypatch.setattr(skills_route, "_related_skills", lambda *a, **kw: [])
    monkeypatch.setattr(skills_route, "_skill_category_payload",
                        lambda *a, **kw: "")
    monkeypatch.setattr(user_db, "get_skill_category", lambda cid: None)
    monkeypatch.setattr(user_db, "is_skill_liked", lambda uid, sid: False)
    monkeypatch.setattr(user_db, "get_skill_scenes", lambda sid: [])
    monkeypatch.setattr(user_db, "get_skill_object_key", lambda sid: "")
    import src.domains.runtime.public as runtime_public
    monkeypatch.setattr(runtime_public, "get_skill_storage", lambda: None)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda name: None)


def test_skill_detail_attaches_source_plugin(detail_env, monkeypatch):
    monkeypatch.setattr(plugin_registry, "plugin_skill_source_map",
                        lambda: {"bundled-a": "Demo Plugin"})

    out = skills_route.get_skill_detail_by_id("42", user=USER, repo="")
    assert out["source_plugin"] == "Demo Plugin"


def test_bundled_skills_endpoint_marks_annotation(monkeypatch):
    plugin = {
        "name": "demo", "display_name": "Demo Plugin",
        "bundled_skills": [{"skill_name": "bundled-a", "display_name": "A",
                            "agent_type": "coding"},
                           {"skill_name": "missing-b", "display_name": "B",
                            "agent_type": "qa"}],
    }
    monkeypatch.setattr(plugin_registry, "get_plugin",
                        lambda name, *args, **kwargs: plugin)
    monkeypatch.setattr(plugin_registry, "plugin_skill_source_map",
                        lambda: {"bundled-a": "Demo Plugin"})

    out = plugins_route.runtime_plugin_bundled_skills_api("demo", user=USER)
    assert out["plugin"] == "demo"
    by_name = {s["skill_name"]: s for s in out["skills"]}
    assert by_name["bundled-a"]["annotated"] is True
    assert by_name["bundled-a"]["source_plugin"] == "Demo Plugin"
    assert by_name["missing-b"]["annotated"] is False
