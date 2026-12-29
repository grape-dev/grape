"""Issue #7861：9 个前端慢接口读链路缓存/索引/失效行为。"""
import asyncio
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock

_TTL_ENVS = (
    "PLUGIN_CATEGORY_CACHE_TTL",
    "PLUGIN_USAGE_CACHE_TTL",
    "SKILL_FEATURED_CACHE_TTL",
    "SKILL_AGENT_STATS_CACHE_TTL",
    "SKILL_AI_FILL_CACHE_TTL",
    "SKILL_PLUGIN_SOURCE_CACHE_TTL",
    "SKILL_CATEGORY_CACHE_TTL",
    "CATEGORY_DICT_CACHE_TTL",
    "SKILL_SCENE_STATS_CACHE_TTL",
)


@pytest.fixture(autouse=True)
def _enable_7861_caches(monkeypatch):
    for name in _TTL_ENVS:
        monkeypatch.setenv(name, "60")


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


def test_agent_installed_cache_and_refresh_rules(monkeypatch):
    from src.domains.mgmt.routes import plugins_agent as PA
    import src.domains.runtime.engine.plugin_state as ps

    calls = {"invalidate": 0, "collect": 0}
    monkeypatch.setattr(ps, "invalidate_plugin_cache",
                        lambda: calls.__setitem__("invalidate", calls["invalidate"] + 1))
    monkeypatch.setattr(ps, "collect_plugin_capabilities",
                        lambda *a, **k: (calls.__setitem__("collect", calls["collect"] + 1) or []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda u, rk: None)

    user = {"id": "7861001", "auth_type": "jwt"}
    a = PA.installed_plugins(user=user)
    b = PA.installed_plugins(user=user)
    assert a == b
    assert calls == {"invalidate": 0, "collect": 2}

    PA.installed_plugins(refresh=True, user=user)
    assert calls == {"invalidate": 1, "collect": 3}

    session_user = {"id": "7861001", "auth_type": "session_token", "repo_key": "",
                    "agent_type": "coding", "session_key": "sk-7861"}
    PA.installed_plugins(user=session_user)
    PA.installed_plugins(user=session_user)
    assert calls == {"invalidate": 3, "collect": 5}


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


def test_skills_featured_cache_does_not_leak_liked_by_me(monkeypatch):
    import src.domains.mgmt.routes.skills as S
    import src.domains.mgmt.user.db as udb

    S.SKILL_FEATURED_CACHE.invalidate()
    cached = [{"id": 786101, "skill_name": "sk7861-feat"}]
    monkeypatch.setattr(S, "_load_featured_skill_items", lambda limit: cached)
    monkeypatch.setattr(
        udb, "batch_skill_liked",
        lambda uid, ids: {786101: uid == "u1"},
    )

    first = S.list_featured_skills(user={"id": "u1"})
    second = S.list_featured_skills(user={"id": "u2"})
    assert first["skills"][0]["liked_by_me"] is True
    assert second["skills"][0]["liked_by_me"] is False
    assert "liked_by_me" not in cached[0]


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


def test_skill_scenes_and_category_payload_cached(monkeypatch):
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.routes.skills as S

    seen = []
    monkeypatch.setattr(udb, "_mg_db", _DbProbe(db, seen))
    udb.SKILL_SCENE_STATS_CACHE.invalidate()
    udb.CATEGORY_DICT_CACHE.invalidate()
    a = udb.batch_skill_scenes([786101, 786102])
    scenes_sql_first = _sql_count(seen, "FROM scene_skill_ref")
    assert scenes_sql_first == 1
    assert any("sr.skill_id IN" in sql for sql in seen)
    assert not any(
        "FROM scene_skill_ref" in sql and "WHERE" not in sql for sql in seen)
    b = udb.batch_skill_scenes([786101, 786102])
    assert a == b
    assert _sql_count(seen, "FROM scene_skill_ref") == scenes_sql_first
    assert udb.SKILL_SCENE_STATS_CACHE.stats()["hits"] >= 2

    cat_misses_before = udb.CATEGORY_DICT_CACHE.stats()["misses"]
    p1 = S._skill_category_payload(0, 0)
    p2 = S._skill_category_payload(0, 0)
    assert p1 == p2
    assert udb.CATEGORY_DICT_CACHE.stats()["misses"] - cat_misses_before == 1
    assert udb.CATEGORY_DICT_CACHE.stats()["hits"] >= 1


def test_skill_usage_stats_subset_filters_ids_and_caches(monkeypatch):
    import src.domains.mgmt.user.db as udb

    seen = []
    monkeypatch.setattr(udb, "_mg_db", _DbProbe(db, seen))
    udb.SKILL_SCENE_STATS_CACHE.invalidate()
    a = udb.get_skill_usage_stats([786101, 786102])
    usage_sql = [sql for sql in seen if "FROM scene_skill_ref" in sql]
    assert len(usage_sql) == 1
    assert "WHERE sr.skill_id IN" in usage_sql[0]
    assert "WHERE" in usage_sql[0]
    b = udb.get_skill_usage_stats([786101, 786102])
    assert a == b
    assert _sql_count(seen, "FROM scene_skill_ref") == 1
    assert udb.SKILL_SCENE_STATS_CACHE.stats()["hits"] >= 2

    udb.get_skill_usage_stats()
    full_sql = [sql for sql in seen if "FROM scene_skill_ref" in sql][-1]
    assert "WHERE sr.skill_id IN" not in full_sql
    assert _sql_count(seen, "FROM scene_skill_ref") == 2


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


def test_ai_fill_force_bypasses_cache(monkeypatch):
    from src.domains.mgmt.routes import skills as S

    S.AI_FILL_CACHE.invalidate()
    calls = {"llm": 0}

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
                        lambda sid, name: ("obj/7861.zip", "# body 7861", None))
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "list_category_tree", lambda scope="": [])

    user = {"id": "7"}
    first = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    second = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    assert first == second
    assert calls["llm"] == 1

    forced = asyncio.run(S.ai_fill_skill_meta(
        786101, {"instruction": "简洁", "force": True}, user=user))
    assert calls["llm"] == 2
    assert forced["summary"] == "s2"
    assert forced != first

    after = asyncio.run(S.ai_fill_skill_meta(786101, {"instruction": "简洁"}, user=user))
    assert calls["llm"] == 2
    assert after == forced


def test_skills_frontend_regenerate_all_sends_force():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/SkillsView.vue").read_text(
        encoding="utf-8")
    idx = vue.index("function aiFillMeta(")
    seg = vue[idx:idx + 3500]
    assert "scope === 'all'" in seg
    assert "payload.force = true" in seg


def test_skill_read_caches_invalidated_on_like_and_meta_patch(monkeypatch):
    from src.domains.mgmt.routes import skills as S
    import src.domains.mgmt.user.db as udb

    S.SKILL_FEATURED_CACHE.invalidate()
    S.SKILL_AGENT_STATS_CACHE.invalidate()
    S.SKILL_FEATURED_CACHE.set(5, [{"id": 786201}])
    S.SKILL_AGENT_STATS_CACHE.set(("", "7", ""), [{"agent_type": "coding", "count": 1}])
    monkeypatch.setattr(S._rt_skills, "skill_exists_active", lambda sid: True)
    monkeypatch.setattr(udb, "toggle_skill_like", lambda uid, sid: (True, 1))
    out = S.toggle_skill_like(786201, user={"id": "7"})
    assert out == {"liked": True, "like_count": 1}
    assert S.SKILL_FEATURED_CACHE.stats()["entries"] == 0
    assert S.SKILL_AGENT_STATS_CACHE.stats()["entries"] == 0

    S.SKILL_FEATURED_CACHE.set(5, [{"id": 786201}])
    S.SKILL_AGENT_STATS_CACHE.set(("", "7", ""), [{"agent_type": "coding", "count": 1}])
    row = ("sk7861-patch", "sk7861-patch", "old desc", "coding", "",
           "user", "7", "", "", "", "", 0, 0, 0, "")
    rows = {
        "skill_detail_by_id": row,
        "skill_detail_extra_by_id": ("old summary", "", "", "2026-12-28"),
        "skill_version_latest": ("1.0.0",),
    }
    writes = []
    monkeypatch.setattr(S._rt_skills, "read_one_any",
                        lambda name, params=(): rows.get(name))
    monkeypatch.setattr(S._rt_skills, "exec_any",
                        lambda name, params=(): writes.append((name, params)))
    patched = S.patch_skill_meta(786201, {"description": "new desc"}, user={"id": "7"})
    assert patched["skill_id"] == 786201
    assert any(name == "skill_meta_patch_update" for name, _ in writes)
    assert S.SKILL_FEATURED_CACHE.stats()["entries"] == 0
    assert S.SKILL_AGENT_STATS_CACHE.stats()["entries"] == 0


def test_ttl_caches_disabled_when_env_unset(monkeypatch, plugins_cache_clean, seed_7861_plugins):
    from src.domains.mgmt.routes import plugins as P
    from src.domains.mgmt.plugins import read_cache as RC

    for name in _TTL_ENVS:
        monkeypatch.delenv(name, raising=False)
    seen = []
    monkeypatch.setattr("src.kernel.session_manager.db", _DbProbe(db, seen))
    hits_before = RC.PLUGIN_USAGE_CACHE.stats()["hits"]
    user = {"id": "7861001", "org_id": 0}
    P.list_plugins(user=user)
    P.list_plugins(user=user)
    assert _sql_count(seen, "SELECT nodes_json FROM devops_pipeline_scene") == 2
    assert _sql_count(seen, "FROM grape_t_plugin_category") == 2
    stats = RC.PLUGIN_USAGE_CACHE.stats()
    assert stats["enabled"] is False
    assert stats["ttl_seconds"] == 0
    assert stats["hits"] == hits_before
    assert stats["entries"] == 0


def test_agent_stats_failure_logged_and_not_cached(monkeypatch, caplog):
    import src.domains.mgmt.routes.skills as S
    import src.domains.runtime.public as rt

    S.SKILL_AGENT_STATS_CACHE.invalidate()
    calls = {"n": 0}

    def _counts(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return [("coding", 4)]

    monkeypatch.setattr(rt, "skill_agent_counts", _counts)
    user = {"id": "7861001", "auth_type": "jwt"}
    with caplog.at_level("WARNING"):
        first = S.get_agent_stats(user=user)
    assert first == {"total": 0, "agents": []}
    assert any("agent_stats query failed" in rec.getMessage() for rec in caplog.records)
    assert S.SKILL_AGENT_STATS_CACHE.stats()["entries"] == 0
    second = S.get_agent_stats(user=user)
    assert second == {"total": 4, "agents": [{"agent_type": "coding", "count": 4}]}
    assert calls["n"] == 2
    third = S.get_agent_stats(user=user)
    assert third == second
    assert calls["n"] == 2


def test_agent_installed_refresh_recontract_and_prompt(monkeypatch):
    import src.domains.mgmt.routes.plugins_agent as PA
    import src.domains.runtime.engine.plugin_state as ps
    from src.kernel import prompt_builder as pb

    ps.invalidate_plugin_cache()
    state = {"plugins": [{"name": "demo-v1", "status": "installed"}]}
    monkeypatch.setattr(ps, "_read_disabled_plugin_names", lambda *a, **k: set())
    monkeypatch.setattr(ps, "get_installed_plugins",
                        lambda *a, **k: list(state["plugins"]))
    monkeypatch.setattr(ps, "get_declared_plugins", lambda *a, **k: [])
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda u, rk: None)
    user = {"id": "7861001", "auth_type": "jwt"}
    first = PA.installed_plugins(user=user)
    assert [p["name"] for p in first["plugins"]] == ["demo-v1"]

    state["plugins"] = [{"name": "demo-v2", "status": "installed"}]
    cached = PA.installed_plugins(user=user)
    assert [p["name"] for p in cached["plugins"]] == ["demo-v1"]
    refreshed = PA.installed_plugins(refresh=True, user=user)
    assert [p["name"] for p in refreshed["plugins"]] == ["demo-v2"]
    again = PA.installed_plugins(user=user)
    assert [p["name"] for p in again["plugins"]] == ["demo-v2"]

    session_user = {"id": "7861001", "auth_type": "session_token", "repo_key": "",
                    "agent_type": "coding", "session_key": "sk-7861"}
    state["plugins"] = [{"name": "demo-v3", "status": "installed"}]
    session_fresh = PA.installed_plugins(user=session_user)
    assert [p["name"] for p in session_fresh["plugins"]] == ["demo-v3"]

    monkeypatch.setattr(pb._plugins, "collect_plugin_capabilities", lambda *a, **k: [])
    section = pb._build_plugin_capability_section("gitcode:o/r")
    assert "/api/plugins/agent/installed?refresh=true" in section


def test_installed_plugins_frontend_passes_refresh():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/RuntimesView.vue").read_text(
        encoding="utf-8")
    idx = vue.index("function loadRtPlugins(")
    seg = vue[idx:idx + 2000]
    assert "/plugins/agent/installed" in seg
    assert "refresh=true" in seg


def test_ttl_cache_metrics_and_stats_export(monkeypatch):
    from prometheus_client import CollectorRegistry
    from src.domains.insight import observability as obs
    from src.kernel import ttl_cache_metrics as tm
    from src.kernel.config import _JsonFormatter
    from src.kernel.ttl_cache import TTLCache, all_stats

    reg = CollectorRegistry()
    assert tm.install(reg) is True
    cache = TTLCache("metric-probe-7861", lambda: 60)
    assert cache.get_or_compute("k", lambda: {"v": 1}) == {"v": 1}
    assert cache.get_or_compute("k", lambda: {"v": 2}) == {"v": 1}
    assert cache.invalidate() == 1
    assert reg.get_sample_value("grape_ttl_cache_hits_total",
                                {"cache": "metric-probe-7861"}) == 1.0
    assert reg.get_sample_value("grape_ttl_cache_misses_total",
                                {"cache": "metric-probe-7861"}) == 1.0
    assert reg.get_sample_value("grape_ttl_cache_invalidations_total",
                                {"cache": "metric-probe-7861"}) == 1.0
    assert reg.get_sample_value("grape_ttl_cache_entries",
                                {"cache": "metric-probe-7861"}) == 0.0
    assert reg.get_sample_value("grape_ttl_cache_ttl_seconds",
                                {"cache": "metric-probe-7861"}) == 60.0
    stats = cache.stats()
    assert stats["invalidations"] == 1
    assert stats["entries"] == 0
    assert stats["ttl_seconds"] == 60
    assert stats["enabled"] is True
    assert any(item["name"] == "metric-probe-7861" for item in all_stats())

    from src.domains.mgmt.plugins import read_cache as RC
    RC.PLUGIN_USAGE_CACHE.invalidate()
    assert obs.registry.get_sample_value(
        "grape_ttl_cache_invalidations_total", {"cache": "plugin-usage"}) is not None

    bad = TTLCache("bad-ttl-7861", lambda: (_ for _ in ()).throw(ValueError("bad")))
    bot_logger = logging.getLogger("devops-bot")
    records = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _CaptureHandler(level=logging.WARNING)
    handler.setFormatter(_JsonFormatter())
    bot_logger.addHandler(handler)
    try:
        with pytest.raises(ValueError):
            bad.invalidate()
    finally:
        bot_logger.removeHandler(handler)
    matched = [rec for rec in records
               if "ttl_cache_invalidate_failed" in rec.getMessage()]
    assert matched
    rec = matched[-1]
    assert rec.event == "ttl_cache_invalidate_failed"
    assert rec.cache == "bad-ttl-7861"
    assert rec.error_type == "ValueError"
    assert hasattr(rec, "request_id")
    formatted = handler.format(rec)
    assert "ttl_cache_invalidate_failed" in formatted
    assert '"cache": "bad-ttl-7861"' in formatted

def test_skill_agent_stats_index_mysql_path(monkeypatch):
    from src.domains.runtime.migrations import skill_agent_stats_index as mig

    calls = []

    state = {"present": False}

    class FakeCursor:
        def execute(self, sql, params=()):
            calls.append(sql)
            if sql.lstrip().startswith("CREATE INDEX"):
                state["present"] = True

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            calls.append("COMMIT")

        def rollback(self):
            calls.append("ROLLBACK")

    class FakeDS:
        def _mysql_backend(self):
            return True

        def _migration_conn(self, domain, default=None):
            assert domain == "runtime"
            return FakeConn()

        def _index_present(self, c, table, name):
            assert table == mig.TABLE and name == mig.INDEX_NAME
            return state["present"]

    monkeypatch.setattr(mig, "_db_setup", lambda: FakeDS())
    mig.ensure_skill_agent_stats_index()
    mig.verify_skill_agent_stats_index()
    assert any("CREATE INDEX idx_skill_agent_stats" in sql for sql in calls)
    assert any("scope(191)" in sql and "owner_id(191)" in sql
               and "agent_type(191)" in sql for sql in calls)
    assert "COMMIT" in calls

