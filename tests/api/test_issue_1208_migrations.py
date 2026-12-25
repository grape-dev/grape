import json
import sqlite3

import pytest

UID1 = "aaaaaaaa-1111-4111-8111-111111111111"
UID2 = "bbbbbbbb-2222-4222-8222-222222222222"


@pytest.fixture()
def mig_conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "mig.db"))
    c.executescript("""
    CREATE TABLE devops_pipeline_scene (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT, name TEXT DEFAULT '',
        description TEXT DEFAULT '', nodes_json TEXT DEFAULT '[]',
        onboarding TEXT DEFAULT '', is_active INTEGER DEFAULT 1, repo_key TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL,
        credential_id INTEGER DEFAULT 0, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        status TEXT DEFAULT 'online', healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1,
        last_seen_at TEXT DEFAULT '', role_tags TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, device_name TEXT DEFAULT '', owner_name TEXT DEFAULT ''
    );
    """)
    yield c
    c.close()


def _seed(c):
    c.execute("INSERT INTO agent_runtimes (id, engine_uid) VALUES (10, ?)", (UID1,))
    c.execute("INSERT INTO agent_runtimes (id, engine_uid) VALUES (11, ?)", (UID2,))
    c.execute("INSERT INTO agent_runtimes (id, engine_uid) VALUES (12, NULL)")
    c.executemany(
        "INSERT INTO devops_pipeline_scene (scene_id, nodes_json, is_active, repo_key) VALUES (?,?,1,'')",
        [
            ("sc-valid", json.dumps([{"id": "coding", "tag": "coding",
                                      "engine_runtime_ids": [10, 11], "engine_runtime_uids": []}])),
            ("sc-dangling", json.dumps([{"id": "coding", "tag": "coding",
                                         "engine_runtime_ids": [99]}])),
            ("sc-null-uid", json.dumps([{"id": "coding", "tag": "coding",
                                         "engine_runtime_ids": [12]}])),
            ("sc-nobind", json.dumps([{"id": "coding", "tag": "coding",
                                       "engine_runtime_ids": [], "engine_runtime_uids": []}])),
            ("sc-selector", json.dumps([{"id": "coding", "tag": "coding",
                                         "engine_runtime_ids": [],
                                         "engine_selector": {"tags": ["scope:repo"]}}])),
            ("sc-inactive", json.dumps([{"id": "coding", "tag": "coding",
                                         "engine_runtime_ids": [10]}])),
        ])
    c.execute("UPDATE devops_pipeline_scene SET is_active=0 WHERE scene_id='sc-inactive'")
    c.commit()


class TestT11Backfill:
    def test_valid_upgraded_dangling_skipped(self, mig_conn):
        from src.api.db_setup import _migration_1208_backfill_scene_uids
        _seed(mig_conn)
        report = _migration_1208_backfill_scene_uids(conn=mig_conn)
        nodes = {r[0]: json.loads(r[1]) for r in
                 mig_conn.execute("SELECT scene_id, nodes_json FROM devops_pipeline_scene")}
        nv = nodes["sc-valid"][0]
        assert nv["engine_runtime_uids"] == [UID1, UID2]
        assert nv["engine_runtime_ids"] == [10, 11]
        bk = mig_conn.execute(
            "SELECT scene_id, nodes_json FROM devops_pipeline_scene_uid_backup_1208 "
            "WHERE scene_id='sc-valid'").fetchall()
        assert len(bk) == 1
        assert json.loads(bk[0][1])[0]["engine_runtime_ids"] == [10, 11]
        assert report["backup_rows"] == 1 and report["ids_retained"] is True
        nd = nodes["sc-dangling"][0]
        assert nd["engine_runtime_ids"] == [99] and nd.get("engine_runtime_uids") in (None, [])
        assert any(d["scene_id"] == "sc-dangling" for d in report.get("dangling", []))
        assert nodes["sc-null-uid"][0]["engine_runtime_ids"] == [12]
        assert any(d["scene_id"] == "sc-null-uid" for d in report.get("dangling", []))
        assert nodes["sc-nobind"][0]["engine_runtime_ids"] == []
        assert nodes["sc-selector"][0]["engine_selector"] == {"tags": ["scope:repo"]}
        assert not nodes["sc-selector"][0].get("engine_runtime_uids")
        assert nodes["sc-inactive"][0]["engine_runtime_ids"] == [10]

    def test_idempotent_two_runs_stable(self, mig_conn):
        from src.api.db_setup import _migration_1208_backfill_scene_uids
        _seed(mig_conn)
        r1 = _migration_1208_backfill_scene_uids(conn=mig_conn)
        n1 = mig_conn.execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-valid'").fetchone()[0]
        r2 = _migration_1208_backfill_scene_uids(conn=mig_conn)
        n2 = mig_conn.execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-valid'").fetchone()[0]
        assert n1 == n2
        assert r2["upgraded_nodes"] == 0
        assert r1["upgraded_nodes"] == 1

    def test_read_side_equivalence(self, mig_conn, monkeypatch):
        from src.api.db_setup import _migration_1208_backfill_scene_uids
        import src.kernel.session_manager as sm
        _seed(mig_conn)
        monkeypatch.setattr(sm, "db", mig_conn)
        monkeypatch.setattr(sm, "db_lock", __import__("threading").RLock())
        from src.domains.mgmt import pipeline_config as pc
        from src.domains.runtime.engine.engine_select import _engines_by_ids, _engines_by_uids
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        pc.invalidate_scene_cache()
        before_ids = get_scene_engine_binding("sc-valid", "coding", repo_key="")["engine_ids"]
        before = sorted(m["runtime_id"] for m in _engines_by_ids(before_ids, "", {}))
        assert before == [10, 11]

        _rep = _migration_1208_backfill_scene_uids(conn=mig_conn)
        assert _rep["upgraded_scenes"] == ["sc-valid"]

        import json as _json
        _node = _json.loads(mig_conn.execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-valid'").fetchone()[0])[0]
        _uids = _node["engine_runtime_uids"]
        assert _uids and _node["engine_runtime_ids"] == [10, 11]

        after = sorted(m["runtime_id"] for m in _engines_by_uids(_uids, ""))
        assert after == before == [10, 11]

    def test_missing_tables_tolerated(self, tmp_path):
        from src.api.db_setup import _migration_1208_backfill_scene_uids
        c = sqlite3.connect(str(tmp_path / "empty.db"))
        report = _migration_1208_backfill_scene_uids(conn=c)
        assert report.get("scenes_total", 0) == 0



class TestLegacyDualWriteSaveCompat:
    @pytest.fixture()
    def save_compat_db(self, mig_conn, monkeypatch):
        c = mig_conn
        c.execute("ALTER TABLE runtime_credentials ADD COLUMN scope TEXT DEFAULT 'global'")
        c.execute("ALTER TABLE runtime_credentials ADD COLUMN owner_id TEXT DEFAULT ''")
        c.execute("CREATE TABLE engine_capabilities (runtime_id INTEGER, tag TEXT, enabled INTEGER DEFAULT 1)")
        c.execute("INSERT INTO engine_capabilities VALUES (10, 'coding', 1)")
        c.execute("INSERT INTO engine_capabilities VALUES (11, 'coding', 1)")
        c.commit()
        import src.kernel.session_manager as sm
        monkeypatch.setattr(sm, "db", c)
        monkeypatch.setattr(sm, "db_lock", __import__("threading").RLock())
        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "db", c)
        monkeypatch.setattr(udb, "db_lock", __import__("threading").RLock())
        from src.domains.mgmt import pipeline_config as pc
        monkeypatch.setattr(pc, "_SCENE_CACHE", {})
        yield c

    def _migrated_node(self, db):
        from src.api.db_setup import _migration_1208_backfill_scene_uids
        _seed(db)
        _migration_1208_backfill_scene_uids(conn=db)
        return json.loads(db.execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-valid'").fetchone()[0])[0]

    def test_migrated_dual_write_passes_validation(self, save_compat_db):
        node = self._migrated_node(save_compat_db)
        assert node["engine_runtime_ids"] == [10, 11]
        assert node["engine_runtime_uids"] == [UID1, UID2]
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        _validate_scene_engine_ids([node], "gitcode:o/r", "u")

    def test_explicit_mismatched_dual_write_rejected(self, save_compat_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        node = self._migrated_node(save_compat_db)
        node["engine_runtime_ids"] = [10, 99]
        with pytest.raises(Exception) as ei:
            _validate_scene_engine_ids([node], "gitcode:o/r", "u")
        assert getattr(ei.value, "status_code", 0) == 400

    def test_migrated_node_upgrade_normalizes_to_uids_only(self, save_compat_db):
        node = self._migrated_node(save_compat_db)
        from src.domains.mgmt.routes.scenes import _upgrade_scene_nodes_uid
        _upgrade_scene_nodes_uid([node])
        assert node["engine_runtime_uids"] == [UID1, UID2]
        assert node["engine_runtime_ids"] == []

    def test_migrated_scene_end_to_end_save(self, save_compat_db):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids, _upgrade_scene_nodes_uid
        nodes = self._migrated_node(save_compat_db)
        _validate_scene_engine_ids([nodes], "gitcode:o/r", "u")
        _upgrade_scene_nodes_uid([nodes])
        save_compat_db.execute(
            "UPDATE devops_pipeline_scene SET nodes_json=? WHERE scene_id='sc-valid'",
            (json.dumps([nodes], ensure_ascii=False),))
        save_compat_db.commit()
        saved = json.loads(save_compat_db.execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id='sc-valid'").fetchone()[0])[0]
        assert saved["engine_runtime_uids"] == [UID1, UID2]
        assert saved["engine_runtime_ids"] == []


@pytest.fixture()
def tags_mig_conn():
    c = sqlite3.connect(":memory:")
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL,
        credential_id INTEGER DEFAULT 0, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        status TEXT DEFAULT 'online', healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1,
        last_seen_at TEXT DEFAULT '', role_tags TEXT DEFAULT '',
        scene_tags TEXT DEFAULT '["default"]', runtime_info TEXT DEFAULT '',
        agent_tags TEXT DEFAULT '[]'
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT ''
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    """)
    yield c
    c.close()


class TestBackfillDerivedAgentTagsColumnOrder:

    def _seed(self, c):
        c.execute("INSERT INTO agent_runtimes (id, name, credential_id, engine_uid, scene_tags) "
                  "VALUES (1, 'hermes', 0, ?, '[\"default\"]')", (UID1,))
        c.execute("INSERT INTO runtime_credentials (id, scope, owner_id) VALUES (7, 'user', 'u7')")
        c.execute("INSERT INTO agent_runtimes (id, name, credential_id, engine_uid, runtime_info, "
                  "scene_tags) VALUES (2, 'hermes:hermes-git-acp:s2:4', 7, ?, ?, '[\"default\"]')",
                  (UID2, json.dumps({"engine_type": "hermes"})))
        c.commit()

    def test_scope_and_engine_type_come_from_the_right_columns(self, tags_mig_conn):
        from src.api.db_setup import _migration_1208_backfill_derived_agent_tags
        self._seed(tags_mig_conn)
        report = _migration_1208_backfill_derived_agent_tags(conn=tags_mig_conn)
        assert report["engines_total"] == 2 and report["synced"] == 2 and report["errors"] == 0

        def tags(rid):
            return {r[0] for r in tags_mig_conn.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))}

        assert tags(1) == {"engine:hermes", "scope:global", "scene:default"}
        assert tags(2) == {"engine:hermes", "scope:user", "scene:default"}

    def test_engine_type_from_runtime_info_not_the_four_segment_name(self, tags_mig_conn):
        from src.api.db_setup import _migration_1208_backfill_derived_agent_tags
        self._seed(tags_mig_conn)
        _migration_1208_backfill_derived_agent_tags(conn=tags_mig_conn)
        cloud = {r[0] for r in tags_mig_conn.execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=2")}
        assert "engine:hermes" in cloud
        assert not any(t.startswith("engine:hermes:hermes-git-acp") for t in cloud)
