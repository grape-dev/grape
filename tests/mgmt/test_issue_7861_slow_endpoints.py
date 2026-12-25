"""Issue #7861：9 个前端慢接口读链路缓存/索引/失效行为。"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock


class _CursorProbe:
    def __init__(self, inner, seen):
        self._inner = inner
        self._seen = seen

    def execute(self, sql, *args, **kwargs):
        self._seen.append(sql)
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _DbProbe:
    def __init__(self, inner, seen):
        self._inner = inner
        self._seen = seen

    def cursor(self):
        return _CursorProbe(self._inner.cursor(), self._seen)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _sql_count(seen, needle):
    return sum(1 for s in seen if needle in s)


@pytest.fixture
def plugins_cache_clean():
    from src.domains.mgmt.routes import plugins as P
    P.PLUGIN_USAGE_CACHE.invalidate()
    P.PLUGIN_CATEGORY_CACHE.invalidate()
    yield
    P.PLUGIN_USAGE_CACHE.invalidate()
    P.PLUGIN_CATEGORY_CACHE.invalidate()


@pytest.fixture
def seed_7861_plugins():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'scene-7861-%'")
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p7861-%'")
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES ('scene-7861-a', '7861 A', '', ?, 1)",
            (json.dumps([{"id": "coding", "plugins": ["p7861-a"]}]),))
        for name in ("p7861-a", "p7861-b"):
            c.execute(
                "INSERT INTO grape_t_plugin (id, name, version, display_name, description, "
                "manifest, category_id, like_count, object_key, scope, owner_id, created_by, "
                "status, org_id) VALUES (?,?,?,?,?,?,0,0,?,?,'','7861','active',0)",
                (f"id-{name}", name, "1.0.0", name, "desc", "{}",
                 f"test/plugins/official/{name}-1.0.0.zip", "official"))
        db.commit()
    yield
    with db_lock:
        db.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'scene-7861-%'")
        db.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p7861-%'")
        db.commit()


def test_plugins_usage_and_categories_cached_and_invalidated(
        monkeypatch, plugins_cache_clean, seed_7861_plugins):
    from src.domains.mgmt.routes import plugins as P
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache

    seen = []
    monkeypatch.setattr("src.kernel.session_manager.db", _DbProbe(db, seen))
    user = {"id": "7861001", "org_id": 0}

    first = {p["name"]: p for p in P.list_plugins(user=user)["plugins"]}
    second = {p["name"]: p for p in P.list_plugins(user=user)["plugins"]}

    assert first["p7861-a"]["usage_count"] == 1
    assert second["p7861-a"]["usage_count"] == 1
    assert _sql_count(seen, "SELECT nodes_json FROM devops_pipeline_scene") == 1
    assert _sql_count(seen, "FROM grape_t_plugin_category") == 1
    assert P.PLUGIN_USAGE_CACHE.stats()["hits"] >= 1
    assert P.PLUGIN_CATEGORY_CACHE.stats()["hits"] >= 1

    with db_lock:
        db.execute(
            "UPDATE devops_pipeline_scene SET nodes_json=? WHERE scene_id='scene-7861-a'",
            (json.dumps([{"id": "coding", "plugins": ["p7861-b"]}]),))
        db.commit()
    invalidate_scene_cache()

    third = {p["name"]: p for p in P.list_plugins(user=user)["plugins"]}
    assert third["p7861-a"]["usage_count"] == 0
    assert third["p7861-b"]["usage_count"] == 1
    assert _sql_count(seen, "SELECT nodes_json FROM devops_pipeline_scene") == 2


def test_plugin_categories_endpoint_cached(monkeypatch, plugins_cache_clean):
    from src.domains.mgmt.routes import plugins as P

    seen = []
    monkeypatch.setattr("src.kernel.session_manager.db", _DbProbe(db, seen))
    user = {"id": "7861001", "org_id": 0}
    a = P.list_categories(user=user)
    b = P.list_categories(user=user)
    assert a == b
    assert _sql_count(seen, "FROM grape_t_plugin_category") == 1


def test_agent_installed_does_not_invalidate_unless_refresh(monkeypatch):
    from src.domains.mgmt.routes import plugins_agent as PA
    import src.domains.runtime.engine.plugin_state as ps

    calls = {"invalidate": 0, "collect": 0}
    monkeypatch.setattr(ps, "invalidate_plugin_cache",
                        lambda: calls.__setitem__("invalidate", calls["invalidate"] + 1))
    monkeypatch.setattr(ps, "collect_plugin_capabilities",
                        lambda *a, **k: (calls.__setitem__("collect", calls["collect"] + 1) or []))

    user = {"id": "7861001", "auth_type": "session_token", "repo_key": "",
            "agent_type": "coding", "session_key": "sk-7861"}
    a = PA.installed_plugins(user=user)
    b = PA.installed_plugins(user=user)
    assert a == b
    assert calls == {"invalidate": 0, "collect": 2}

    PA.installed_plugins(refresh=True, user=user)
    assert calls == {"invalidate": 1, "collect": 3}


def test_install_requests_uses_light_repo_keys_not_managed_repos(monkeypatch):
    from src.domains.mgmt.routes import plugins as P
    import src.domains.mgmt.user.db as udb
    import src.domains.runtime.engine.plugin_negotiation as neg

    uid = "7861002"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (int(uid),))
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:7861-org/%'")
        for rk in ("gitcode:7861-org/r1", "gitcode:7861-org/r2"):
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (rk, "7861-org", rk.split("/")[-1], rk.split(":", 1)[1]))
            c.execute(
                "INSERT INTO user_repos (user_id, repo_key) VALUES (?,?)", (int(uid), rk))
        db.commit()

    def _boom(*a, **k):
        raise AssertionError("get_managed_repos must not be called")

    monkeypatch.setattr(udb, "get_managed_repos", _boom)
    captured = {}
    monkeypatch.setattr(neg, "list_install_requests",
                        lambda **kw: (captured.update(kw) or []))

    out = P.list_grape_t_plugin_install_requests_api(user={"id": uid, "org_id": 0})
    assert out == {"requests": [], "total": 0}
    assert set(captured["repo_keys"]) == {"gitcode:7861-org/r1", "gitcode:7861-org/r2"}


def test_skills_categories_cached():
    import src.domains.mgmt.user.db as udb
    from src.domains.mgmt.routes import skills as S

    udb.SKILL_CATEGORY_CACHE.invalidate()
    udb.CATEGORY_DICT_CACHE.invalidate()
    cat0 = udb.SKILL_CATEGORY_CACHE.stats()["misses"]
    dict0 = udb.CATEGORY_DICT_CACHE.stats()["misses"]
    user = {"id": "7861001", "auth_type": "jwt"}
    a = S.list_categories(user=user)
    b = S.list_categories(user=user)
    assert a == b
    assert udb.SKILL_CATEGORY_CACHE.stats()["misses"] - cat0 == 1
    assert udb.SKILL_CATEGORY_CACHE.stats()["hits"] >= 1
    assert udb.CATEGORY_DICT_CACHE.stats()["misses"] - dict0 <= 2
    assert udb.CATEGORY_DICT_CACHE.stats()["hits"] >= 1


def test_skills_featured_cached(monkeypatch):
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.routes.skills as S
    import src.kernel.featured_order as fo

    monkeypatch.setattr(fo, "get_featured_order", lambda t: [])
    calls = {"featured": 0, "usage": 0, "scenes": 0}
    _fg = udb.get_featured_skills
    _us = udb.get_skill_usage_stats
    _sc = udb.batch_skill_scenes

    def _fg2(*a, **k):
        calls["featured"] += 1
        return _fg(*a, **k)

    def _us2(*a, **k):
        calls["usage"] += 1
        return _us(*a, **k)

    def _sc2(*a, **k):
        calls["scenes"] += 1
        return _sc(*a, **k)

    monkeypatch.setattr(udb, "get_featured_skills", _fg2)
    monkeypatch.setattr(udb, "get_skill_usage_stats", _us2)
    monkeypatch.setattr(udb, "batch_skill_scenes", _sc2)
    S.SKILL_FEATURED_CACHE.invalidate()

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'sk7861-%'")
        c.execute(
            "INSERT OR REPLACE INTO skill (id, skill_name, display_name, description, agent_type, "
            "scope, owner_id, is_active, is_featured, like_count, category_id, cat_l1_id, cat_l2_id, "
            "tags, summary) VALUES (786101, 'sk7861-feat', 'sk7861-feat', 'd', 'coding', "
            "'official', '', 1, 1, 0, 0, 0, 0, '', 's')")
        db.commit()

    user = {"id": "7861001", "auth_type": "jwt"}
    a = S.list_featured_skills(user=user)
    b = S.list_featured_skills(user=user)
    assert a == b
    assert any(x["id"] == 786101 for x in a["skills"])
    assert calls["featured"] == 1
    assert calls["usage"] == 1
    assert calls["scenes"] == 1
    assert S.SKILL_FEATURED_CACHE.stats()["hits"] >= 1


def test_skill_agent_stats_cached(monkeypatch):
    import src.domains.mgmt.routes.skills as S
    import src.domains.runtime.public as rt

    S.SKILL_AGENT_STATS_CACHE.invalidate()
    calls = {"n": 0}

    def _counts(*a, **k):
        calls["n"] += 1
        return [("coding", 2), ("qa", 1)]

    monkeypatch.setattr(rt, "skill_agent_counts", _counts)
    user = {"id": "7861001", "auth_type": "jwt"}
    a = S.get_agent_stats(user=user)
    b = S.get_agent_stats(user=user)
    assert a == b == {"total": 3, "agents": [
        {"agent_type": "coding", "count": 2}, {"agent_type": "qa", "count": 1}]}
    assert calls["n"] == 1
    assert S.SKILL_AGENT_STATS_CACHE.stats()["hits"] >= 1


def test_skill_agent_stats_index_migration():
    from src.domains.runtime.migrations.skill_agent_stats_index import MIGRATION

    MIGRATION["fn"]()
    MIGRATION["post_check"]()
    rows = db.cursor().execute("PRAGMA index_list(skill)").fetchall()
    names = {r[1] for r in rows}
    assert "idx_skill_agent_stats" in names


def test_skill_scenes_and_category_payload_cached():
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.routes.skills as S

    udb.SKILL_SCENE_STATS_CACHE.invalidate()
    udb.CATEGORY_DICT_CACHE.invalidate()
    misses_before = udb.SKILL_SCENE_STATS_CACHE.stats()["misses"]
    a = udb.batch_skill_scenes([786101, 786102])
    b = udb.batch_skill_scenes([786101, 786102])
    assert a == b
    assert udb.SKILL_SCENE_STATS_CACHE.stats()["misses"] - misses_before == 1
    assert udb.SKILL_SCENE_STATS_CACHE.stats()["hits"] >= 1

    cat_misses_before = udb.CATEGORY_DICT_CACHE.stats()["misses"]
    p1 = S._skill_category_payload(0, 0)
    p2 = S._skill_category_payload(0, 0)
    assert p1 == p2
    assert udb.CATEGORY_DICT_CACHE.stats()["misses"] - cat_misses_before == 1
    assert udb.CATEGORY_DICT_CACHE.stats()["hits"] >= 1


def test_plugin_source_map_cached(monkeypatch):
    import src.domains.mgmt.routes.skills as S
    import src.domains.mgmt.plugins.registry as reg

    reg._PLUGIN_SOURCE_CACHE.invalidate()
    misses_before = reg._PLUGIN_SOURCE_CACHE.stats()["misses"]
    calls = {"n": 0}

    def _map():
        calls["n"] += 1
        return {"sk7861-feat": "Plug X"}

    monkeypatch.setattr(reg, "_load_plugin_skill_source_map", _map)
    a = S._plugin_source_map()
    b = S._plugin_source_map()
    assert a == b == {"sk7861-feat": "Plug X"}
    assert calls["n"] == 1
    assert reg._PLUGIN_SOURCE_CACHE.stats()["misses"] - misses_before == 1
    assert reg._PLUGIN_SOURCE_CACHE.stats()["hits"] >= 1


def test_ai_fill_cached_by_content_and_instruction(monkeypatch):
    from src.domains.mgmt.routes import skills as S

    S.AI_FILL_CACHE.invalidate()
    calls = {"llm": 0, "content": "# body 7861"}

    def _gen(content, cat_tree, *, instruction="", llm_chat=None):
        calls["llm"] += 1
        return {"summary": f"s{calls['llm']}", "description": "d",
                "intro": {}, "tags": []}, None

    monkeypatch.setattr(S, "generate_skill_meta", _gen)
    monkeypatch.setattr(S._rt_skills, "read_one_any",
                        lambda name, params=(): ("sk7861-feat", "user", "7", "7"))
    monkeypatch.setattr(S, "_require_skill_write_access",
                        lambda row, user: ("sk7861-feat", "user", "7", "7"))
    monkeypatch.setattr(S, "_load_skill_md_for_action",
                        lambda sid, name: ("obj/7861.zip", calls["content"], None))
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "list_category_tree", lambda scope="": [])

    user = {"id": "7"}
    first = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    second = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    assert first == second
    assert calls["llm"] == 1
    assert S.AI_FILL_CACHE.stats()["hits"] >= 1

    third = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "更专业"}, user=user))
    assert third != first
    assert calls["llm"] == 2

    calls["content"] = "# body v2"
    fourth = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    assert calls["llm"] == 3
    assert fourth != first