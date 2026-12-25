import json
import sqlite3
import threading

import pytest



class TestValidateSelectorTags:
    def test_valid_tags_pass(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        assert validate_selector_tags(["scope:repo", "engine:opencode", "scene:default"]) == ""
        assert validate_selector_tags([]) == ""

    def test_unknown_prefix_rejected_with_label_hint(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        err = validate_selector_tags(["foo:bar"])
        assert "未实现的维度" in err
        assert "自定义标签维度未开放" in err

    def test_scope_value_domain(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        err = validate_selector_tags(["scope:xxx"])
        assert "合法值" in err and "global" in err and "user" in err and "repo" in err

    def test_engine_value_domain(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        err = validate_selector_tags(["engine:notanengine"])
        assert "合法值" in err and "opencode" in err

    def test_scene_dynamic_domain(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        err = validate_selector_tags(["scene:nope"], scene_values=["default", "iac"])
        assert "合法值" in err and "iac" in err
        assert validate_selector_tags(["scene:iac"], scene_values=["default", "iac"]) == ""

    def test_format_errors(self):
        from src.domains.runtime.engine.engine_select import validate_selector_tags
        assert validate_selector_tags(["Scope:Repo"]) != ""
        assert validate_selector_tags(["scope:re po"]) != ""
        assert validate_selector_tags(["scope:"]) != ""
        assert validate_selector_tags(["novalue"]) != ""



@pytest.fixture()
def save_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE devops_pipeline_scene (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT, name TEXT DEFAULT '',
        description TEXT DEFAULT '', nodes_json TEXT DEFAULT '[]', onboarding TEXT DEFAULT '',
        is_active INTEGER DEFAULT 1, repo_key TEXT DEFAULT '', updated_at TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
        scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (runtime_id INTEGER, tag TEXT, enabled INTEGER DEFAULT 1);
    CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, dev_scene TEXT DEFAULT '');
    """)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "db", c)
    monkeypatch.setattr(udb, "db_lock", threading.RLock())
    from src.domains.mgmt import pipeline_config as pc
    monkeypatch.setattr(pc, "_SCENE_CACHE", {})
    yield c
    c.close()


def _mk_engine(save_db, rid=1, uid="aaaaaaaa-1111-4111-8111-111111111111"):
    save_db.execute("INSERT INTO agent_runtimes (id, name, credential_id, engine_uid) "
                    "VALUES (?,?,1,?)", (rid, "opencode", uid))
    save_db.commit()


class TestThreeModeSave:
    def test_dual_nonempty_ids_uids_rejected(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes = [{"tag": "coding", "engine_runtime_ids": [1],
                  "engine_runtime_uids": ["aaaaaaaa-1111-4111-8111-111111111111"]}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")
        assert "400" in str(getattr(ei.value, "status_code", "")) or \
            getattr(ei.value, "status_code", 0) == 400

    def test_selector_with_ids_rejected(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes = [{"tag": "coding", "engine_runtime_ids": [1],
                  "engine_selector": {"tags": ["scope:repo"]}}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400

    def test_selector_with_uids_rejected(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes = [{"tag": "coding", "engine_runtime_uids": ["aaaaaaaa-1111-4111-8111-111111111111"],
                  "engine_selector": {"tags": ["scope:repo"]}}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400

    def test_selector_l1_invalid_rejected_with_values(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes = [{"tag": "coding", "engine_selector": {"tags": ["foo:bar"]}}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400
        assert "未实现的维度" in str(getattr(ei.value, "detail", ""))

    def test_sre_selector_counts_as_bound(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes_bad = [{"tag": "sre", "enabled": True, "engine_runtime_ids": []}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes_bad, "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400
        nodes_ok = [{"tag": "sre", "enabled": True,
                     "engine_selector": {"tags": ["scope:user", "scope:repo"]}}]
        _validate_scene_engine_ids(nodes_ok, "gitcode:o/r", "u")

    def test_invalid_uid_rejected(self, save_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        nodes = [{"tag": "coding", "engine_runtime_uids": ["dddddddd-0000-4000-8000-000000000000"]}]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400


class TestTransparentUidUpgrade:
    def test_ids_upgraded_to_uids_on_save(self, save_db):
        from src.domains.mgmt.routes.scenes import _upgrade_scene_nodes_uid
        _mk_engine(save_db, rid=1, uid="aaaaaaaa-1111-4111-8111-111111111111")
        nodes = [{"tag": "coding", "engine_runtime_ids": [1], "engine_runtime_uids": []}]
        _upgrade_scene_nodes_uid(nodes)
        n = nodes[0]
        assert n["engine_runtime_uids"] == ["aaaaaaaa-1111-4111-8111-111111111111"]
        assert n["engine_runtime_ids"] == []

    def test_uid_passthrough_kept(self, save_db):
        from src.domains.mgmt.routes.scenes import _upgrade_scene_nodes_uid
        nodes = [{"tag": "coding", "engine_runtime_ids": [],
                  "engine_runtime_uids": ["aaaaaaaa-1111-4111-8111-111111111111"]}]
        _upgrade_scene_nodes_uid(nodes)
        assert nodes[0]["engine_runtime_uids"] == ["aaaaaaaa-1111-4111-8111-111111111111"]

    def test_dangling_id_not_upgraded(self, save_db):
        from src.domains.mgmt.routes.scenes import _upgrade_scene_nodes_uid
        nodes = [{"tag": "coding", "engine_runtime_ids": [999], "engine_runtime_uids": []}]
        _upgrade_scene_nodes_uid(nodes)
        assert nodes[0]["engine_runtime_ids"] == [999]
        assert nodes[0]["engine_runtime_uids"] == []

    def test_selector_node_untouched(self, save_db):
        from src.domains.mgmt.routes.scenes import _upgrade_scene_nodes_uid
        nodes = [{"tag": "coding", "engine_runtime_ids": [], "engine_runtime_uids": [],
                  "engine_selector": {"tags": ["scope:repo"]}}]
        _upgrade_scene_nodes_uid(nodes)
        assert nodes[0]["engine_selector"] == {"tags": ["scope:repo"]}

    def test_agents_update_scene_engine_ids_writes_uids(self, save_db):
        from src.domains.mgmt.routes.agents import _update_scene_engine_ids
        _mk_engine(save_db, rid=1, uid="aaaaaaaa-1111-4111-8111-111111111111")
        save_db.execute("INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
                        "VALUES ('sc-a','s','[{\"id\":\"coding\",\"tag\":\"coding\",\"engine_runtime_ids\":[]}]',1,'gitcode:o/r')")
        save_db.execute("INSERT INTO managed_repos (repo_key, dev_scene) VALUES ('gitcode:o/r','sc-a')")
        save_db.commit()
        from src.domains.mgmt import pipeline_config as pc
        monkey_tmp = pc._SCENE_CACHE
        pc._SCENE_CACHE = {}
        try:
            _update_scene_engine_ids("gitcode:o/r", "coding", [1])
        finally:
            pc._SCENE_CACHE = monkey_tmp
        row = save_db.execute("SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-a'").fetchone()
        node = json.loads(row[0])[0]
        assert node["engine_runtime_uids"] == ["aaaaaaaa-1111-4111-8111-111111111111"]
        assert node["engine_runtime_ids"] == []
