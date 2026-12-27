import collections
import json
import os
import sqlite3

import pytest

from src.api import db_setup
from src.kernel.engine_uid import derive_engine_uid


CRED_UID = "cu-1011-0001"
CLOUD_NAME = "hermes:s11:cube:5"
PROVIDER_UID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TEMPLATE_UID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

LEGACY_UID = derive_engine_uid(CRED_UID, CLOUD_NAME, "global", "", "")
ANCHOR_UID = derive_engine_uid(CRED_UID, CLOUD_NAME, "global", "", "",
                               engine_type="hermes", provider_uid=PROVIDER_UID,
                               template_uid=TEMPLATE_UID)
PLAIN_UID = derive_engine_uid(CRED_UID, "opencode", "global", "", "")


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "mig.db"))
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        credential_id INTEGER DEFAULT 0,
        name TEXT NOT NULL,
        scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '',
        host_name TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL,
        credential_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        credential_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE agent_type_runtime_pool (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_type TEXT,
        runtime_id INTEGER,
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE engine_capabilities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        runtime_id INTEGER,
        tag TEXT,
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY,
        runtime_id INTEGER,
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT,
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE autopilot_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        engine_runtime_ids TEXT DEFAULT '',
        engine_runtime_uids TEXT DEFAULT ''
    );
    CREATE TABLE grape_t_schema_migrations (
        version TEXT PRIMARY KEY,
        name TEXT,
        kind TEXT,
        applied_at TEXT,
        duration_ms INTEGER,
        checksum TEXT
    );
    """)
    c.execute("INSERT INTO runtime_credentials (name, credential_uid) VALUES ('w1', ?)", (CRED_UID,))
    c.execute(
        "INSERT INTO agent_runtimes (name, credential_id, engine_uid, credential_uid) "
        "VALUES (?, 1, ?, ?)", (CLOUD_NAME, LEGACY_UID, CRED_UID))
    c.execute(
        "INSERT INTO agent_runtimes (name, credential_id, engine_uid, credential_uid) "
        "VALUES ('opencode', 1, ?, ?)", (PLAIN_UID, CRED_UID))
    c.commit()
    yield c
    c.close()


def _add_anchor_columns(c):
    db_setup._migration_1011_add_engine_anchor_columns(c)



class TestAddColumns:
    def test_columns_added_idempotent(self, conn):
        _add_anchor_columns(conn)
        _add_anchor_columns(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col in ("engine_type", "provider_id", "template_id", "provider_uid", "template_uid"):
            assert col in cols, f"锚快照列 {col} 未建成"
        acols = [r[1] for r in conn.execute("PRAGMA table_info(autopilot_tasks)").fetchall()]
        assert "engine_runtime_uids" in acols

    def test_backfill_prereq_missing_columns_raises(self, conn):
        with pytest.raises(RuntimeError):
            db_setup._migration_1011_backfill_rederive_engine_uids(conn)



class TestRederiveBackfill:
    def test_cloud_rederive_rebinds_references(self, conn):
        _add_anchor_columns(conn)
        conn.execute(
            "UPDATE agent_runtimes SET engine_type='hermes', provider_uid=?, template_uid=? "
            "WHERE name=?", (PROVIDER_UID, TEMPLATE_UID, CLOUD_NAME))
        conn.execute("INSERT INTO agent_type_runtime_pool (agent_type, runtime_id, engine_uid) VALUES ('coding', 1, ?)", (LEGACY_UID,))
        conn.execute("INSERT INTO engine_capabilities (runtime_id, tag, engine_uid) VALUES (1, 'all', ?)", (LEGACY_UID,))
        conn.execute("INSERT INTO agent_tasks (id, runtime_id, engine_uid) VALUES ('t1', 1, ?)", (LEGACY_UID,))
        conn.execute("INSERT INTO task_messages (task_id, engine_uid) VALUES ('t1', ?)", (LEGACY_UID,))
        conn.commit()

        report = db_setup._migration_1011_backfill_rederive_engine_uids(conn)
        assert report["engines_total"] == 2
        assert report["engines_rederived"] == 1, "仅云引擎重派（普通引擎=原值零变更）"
        assert report["engines_unchanged"] == 1
        assert conn.execute("SELECT engine_uid FROM agent_runtimes WHERE name=?", (CLOUD_NAME,)).fetchone()[0] == ANCHOR_UID
        assert conn.execute("SELECT engine_uid FROM agent_runtimes WHERE name='opencode'").fetchone()[0] == PLAIN_UID
        assert conn.execute("SELECT engine_uid FROM agent_type_runtime_pool").fetchone()[0] == ANCHOR_UID
        assert conn.execute("SELECT engine_uid FROM engine_capabilities").fetchone()[0] == ANCHOR_UID
        assert conn.execute("SELECT engine_uid FROM agent_tasks WHERE id='t1'").fetchone()[0] == ANCHOR_UID
        assert conn.execute("SELECT engine_uid FROM task_messages").fetchone()[0] == ANCHOR_UID

    def test_idempotent_two_runs(self, conn):
        _add_anchor_columns(conn)
        conn.execute(
            "UPDATE agent_runtimes SET engine_type='hermes', provider_uid=?, template_uid=? "
            "WHERE name=?", (PROVIDER_UID, TEMPLATE_UID, CLOUD_NAME))
        conn.commit()
        db_setup._migration_1011_backfill_rederive_engine_uids(conn)
        uids1 = conn.execute("SELECT id, engine_uid FROM agent_runtimes ORDER BY id").fetchall()
        report2 = db_setup._migration_1011_backfill_rederive_engine_uids(conn)
        uids2 = conn.execute("SELECT id, engine_uid FROM agent_runtimes ORDER BY id").fetchall()
        assert uids1 == uids2, "幂等两跑 uid 稳定"
        assert report2["engines_rederived"] == 0, "第二跑应零重派"

    def test_report_file_written(self, conn, tmp_path):
        _add_anchor_columns(conn)
        report = db_setup._migration_1011_backfill_rederive_engine_uids(conn)
        path = report.get("report_file")
        assert path and os.path.exists(path), "对账报告应落盘（tag=1011）"
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert data["issue"] == "1011"
        assert data["report"]["engines_total"] == 2

    def test_null_uid_row_gets_derived(self, conn):
        _add_anchor_columns(conn)
        conn.execute("UPDATE agent_runtimes SET engine_uid=NULL WHERE name='opencode'")
        conn.commit()
        db_setup._migration_1011_backfill_rederive_engine_uids(conn)
        assert conn.execute("SELECT engine_uid FROM agent_runtimes WHERE name='opencode'").fetchone()[0] == PLAIN_UID

    def test_alias_duplicate_row_converges_instead_of_conflicting(self, conn):
        conn.execute("CREATE UNIQUE INDEX idx_agent_runtimes_engine_uid "
                     "ON agent_runtimes(engine_uid)")
        canon_uid = derive_engine_uid(CRED_UID, "hwcloud", "global", "", "")
        alias_uid = derive_engine_uid(CRED_UID, "aishell", "global", "", "")
        assert canon_uid != alias_uid
        conn.execute(
            "INSERT INTO agent_runtimes (name, credential_id, engine_uid, credential_uid) "
            "VALUES ('hwcloud', 1, ?, ?)", (canon_uid, CRED_UID))
        keeper_id = conn.execute("SELECT id FROM agent_runtimes WHERE name='hwcloud'").fetchone()[0]
        conn.execute(
            "INSERT INTO agent_runtimes (name, credential_id, engine_uid, credential_uid) "
            "VALUES ('aishell', 1, ?, ?)", (alias_uid, CRED_UID))
        alias_id = conn.execute("SELECT id FROM agent_runtimes WHERE name='aishell'").fetchone()[0]
        conn.execute("INSERT INTO agent_type_runtime_pool (agent_type, runtime_id, engine_uid) "
                     "VALUES ('coding', ?, ?)", (alias_id, alias_uid))
        conn.execute("UPDATE agent_runtimes SET engine_uid=NULL WHERE name='opencode'")
        conn.commit()

        _add_anchor_columns(conn)
        report = db_setup._migration_1011_backfill_rederive_engine_uids(conn)

        assert conn.execute("SELECT engine_uid FROM agent_runtimes WHERE name='hwcloud'")\
            .fetchone()[0] == canon_uid, "持有者 uid 不变"
        assert conn.execute("SELECT engine_uid FROM agent_runtimes WHERE name='aishell'")\
            .fetchone()[0] is None, "重行让出 uid（唯一索引无冲突）"
        assert conn.execute("SELECT engine_uid FROM agent_type_runtime_pool")\
            .fetchone()[0] == canon_uid, "重行引用改绑到持有者 uid"
        assert any(d["runtime_id"] == alias_id and d["kept_id"] == keeper_id
                   for d in report["duplicated_engine_rows"])



class TestReportBackfill:
    def test_stamped_db_report_backfilled_once(self, conn, tmp_path, monkeypatch):
        conn.execute(
            "INSERT INTO grape_t_schema_migrations (version, name) VALUES ('202611030005', 'issue-868-session-uid-columns')")
        conn.commit()
        out = db_setup._backfill_missing_migration_reports(conn)
        assert "868" in out, "已盖章 868 库应补写报告"
        path = out["868"]
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "先前版本" in data["note"]
        before = os.path.getmtime(path)
        out2 = db_setup._backfill_missing_migration_reports(conn)
        assert "868" not in out2
        assert os.path.getmtime(path) == before

    def test_unstamped_tag_not_backfilled(self, conn, tmp_path):
        conn.execute(
            "INSERT INTO grape_t_schema_migrations (version, name) VALUES ('202610300001', 'legacy-run-all-migrations')")
        conn.commit()
        out = db_setup._backfill_missing_migration_reports(conn)
        assert "1011" not in out, "1011 迁移未盖章（未跑）不补写报告"


def test_registered_versions_unique_and_cross_line_free():
    versions = [m.version for m in db_setup._MIGRATIONS]
    dupes = [v for v, n in collections.Counter(versions).items() if n > 1]
    assert not dupes, f"注册表内撞号: {dupes}"
    names = [m.name for m in db_setup._MIGRATIONS]
    uuid_five = {"202611080011", "202611080012", "202611080013",
                 "202611080014", "202611080015"}
    assert uuid_five.issubset(set(versions)), "uuid 线五条迁移未全部注册"
    for v in uuid_five:
        idx = versions.index(v)
        assert names[idx].startswith("issue-"), f"uuid 号 {v} 被 {names[idx]} 顶替"
