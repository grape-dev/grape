#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
SPEC = importlib.util.spec_from_file_location(
    "deploy_mysql_gate", REPO / "scripts" / "deploy_mysql_gate.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


class FakeCursor:
    def __init__(self, world):
        self.world = world

    def execute(self, query, args=()):
        self.last = (query, args)
        return self

    def fetchall(self):
        q, args = self.last
        if "TABLES" in q and "grape_t_schema_migrations" in q:
            db = args[0]
            n = 1 if "grape_t_schema_migrations" in self.world.tables.get(db, set()) else 0
            return [(n,)]
        if "FROM grape_t_schema_migrations" in q:
            return [(self.world.stamps.get(self.last_db, 0),)]
        if "COLUMNS" in q:
            return self.world.columns.get(args[0], [])
        if q == "SHOW TABLES":
            return [(t,) for t in sorted(self.world.tables.get(self.last_db, set()))]
        if "SELECT COUNT(*) FROM `" in q:
            t = q.split("FROM `")[1].split("`")[0]
            return [(self.world.counts.get((self.last_db, t), 0),)]
        if "FROM grape_accounts" in q:
            ids = self.world.account_ids.get(self.last_db, {})
            return [(ids.get(a, None),) for a in args if a in ids]
        return []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, world, db):
        self.world, self.db = world, db

    def cursor(self):
        c = FakeCursor(self.world)
        c.last_db = self.db
        return c

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class World:
    def __init__(self):
        self.tables: dict[str, set] = {"grape": {"grape_accounts", "grape_events",
                                                 "grape_t_schema_migrations"},
                                       "grape_upgrade_sim": set()}
        self.counts: dict[tuple, int] = {("grape", "grape_accounts"): 3,
                                         ("grape", "grape_events"): 0}
        self.account_ids: dict[str, dict] = {"grape": {"1": "1", "2": "2", "3": "3"},
                                             "grape_upgrade_sim": {}}
        self.columns: dict[str, list] = {}
        self.stamps: dict[str, int] = {}
        self.migrated: set[str] = set()
        self.dropped: set[str] = set()
        self.dump_ok = True
        self.migration_calls: list[str] = []

    def restore_and_migrate(self, db):
        self.tables[db] = set(self.tables["grape"])
        for (d, t), n in list(self.counts.items()):
            if d == "grape":
                self.counts[(db, t)] = n
        self.account_ids[db] = dict(self.account_ids["grape"])
        self.columns[db] = [("grape_accounts", "user_id", "varchar")] * 3
        self.tables[db].add("grape_t_schema_migrations")


@pytest.fixture()
def world(monkeypatch):
    w = World()

    def fake_sql_rows(db, query, args=()):
        cur = FakeCursor(w)
        cur.last_db = db
        cur.execute(query, args)
        if "DROP DATABASE" in query:
            w.dropped.add(query.split("`")[1] if "`" in query else db)
        return cur.fetchall()

    monkeypatch.setattr(gate, "sql_rows", fake_sql_rows)

    def fake_run_cmd(cmd, stdin_file=None, stdout_file=None, env=None):
        assert not any(str(c).startswith("-p") for c in cmd), f"口令进 argv: {cmd}"
        if env is not None:
            assert "MYSQL_PWD" in env, "口令必须经 MYSQL_PWD env 注入"
        if cmd[0] == "mysqldump":
            if not w.dump_ok:
                raise gate.GateError("dump fail")
            assert "--single-transaction" in cmd
            Path(stdout_file).write_text(
                "-- dump\nCREATE TABLE `grape_accounts` (...);\n")
        elif cmd[0] == "mysql":
            db = cmd[-1]
            w.restore_and_migrate(db)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate, "run_cmd", fake_run_cmd)

    def fake_chain(db, migration_cmd):
        w.migration_calls.append(db)
        w.migrated.add(db)
        w.stamps[db] = 42
        return "fake-chain"

    monkeypatch.setattr(gate, "run_migration_chain", fake_chain)
    return w


def test_backup_phase_creates_validated_dump(world, tmp_path):
    path = gate.phase_backup(str(tmp_path), "grape")
    assert os.path.getsize(path) > 0
    assert "grape" in os.path.basename(path)


def test_backup_fails_on_empty_dump(world, tmp_path, monkeypatch):
    def bad_dump(cmd, stdin_file=None, stdout_file=None, env=None):
        Path(stdout_file).write_text("")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(gate, "run_cmd", bad_dump)
    with pytest.raises(gate.GateError, match="为空"):
        gate.phase_backup(str(tmp_path), "grape")


def test_backup_fails_without_create_table(world, tmp_path, monkeypatch):
    def bad_dump(cmd, stdin_file=None, stdout_file=None, env=None):
        Path(stdout_file).write_text("-- header only\n")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(gate, "run_cmd", bad_dump)
    with pytest.raises(gate.GateError, match="CREATE TABLE"):
        gate.phase_backup(str(tmp_path), "grape")


def test_shadow_full_flow_green(world, tmp_path):
    world.tables["grape"].add("grape_t_schema_migrations")
    backup = gate.phase_backup(str(tmp_path), "grape")
    gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)
    assert "grape_upgrade_sim" in world.migrated
    assert world.stamps["grape_upgrade_sim"] == 42


def test_shadow_rowcount_mismatch_aborts(world, tmp_path, monkeypatch):
    backup = gate.phase_backup(str(tmp_path), "grape")
    def bad_run_cmd(cmd, stdin_file=None, stdout_file=None, env=None):
        w = world
        db = cmd[-1]
        w.tables[db] = set(w.tables["grape"])
        for (d, t), n in list(w.counts.items()):
            if d == "grape":
                w.counts[(db, t)] = n - 1
        w.account_ids[db] = dict(w.account_ids["grape"])
        w.columns[db] = [("grape_accounts", "user_id", "varchar")]
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(gate, "run_cmd", bad_run_cmd)
    with pytest.raises(gate.GateError, match="行数不一致"):
        gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)


def test_shadow_bad_id_type_aborts(world, tmp_path):
    backup = gate.phase_backup(str(tmp_path), "grape")
    orig_chain = gate.run_migration_chain

    def chain_int_ids(db, cmd):
        orig_chain(db, cmd)
        world.account_ids[db] = {1: 1, 2: 2, 3: 3}
    monkey = pytest.MonkeyPatch()
    monkey.setattr(gate, "run_migration_chain", chain_int_ids)
    with pytest.raises(gate.GateError, match="id"):
        gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)
    monkey.undo()


def test_shadow_non_varchar_user_id_aborts(world, tmp_path):
    world.tables["grape"].add("grape_t_schema_migrations")
    orig_chain = gate.run_migration_chain

    def chain_bad_cols(db, cmd):
        orig_chain(db, cmd)
        world.columns[db] = [("grape_accounts", "user_id", "int"),
                             ("grape_events", "user_id", "bigint")]
    monkey = pytest.MonkeyPatch()
    monkey.setattr(gate, "run_migration_chain", chain_bad_cols)
    backup = gate.phase_backup(str(tmp_path), "grape")
    with pytest.raises(gate.GateError, match="不变式"):
        gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)
    monkey.undo()


def test_no_allow_prod_is_plan_only(world, tmp_path):
    rc = gate.main(["--backup-dir", str(tmp_path)])
    assert rc == 0
    assert "grape" not in world.migrated


def test_shadow_eq_source_db_rejected(world, tmp_path):
    with pytest.raises(gate.GateError, match="演练库名不安全"):
        gate.main(["--backup-dir", str(tmp_path), "--shadow-db", "grape"])
    assert "grape" not in world.dropped


def test_shadow_protected_db_name_rejected(world, tmp_path):
    with pytest.raises(gate.GateError, match="演练库名不安全"):
        gate.main(["--backup-dir", str(tmp_path), "--shadow-db", "mysql"])
    with pytest.raises(gate.GateError, match="演练库名不安全"):
        gate.main(["--backup-dir", str(tmp_path), "--shadow-db", "grape_system_db"])


def test_allow_prod_gate_applies_and_smokes(world, tmp_path):
    rc = gate.main(["--backup-dir", str(tmp_path), "--allow-prod"])
    assert rc == 0
    assert "grape" in world.migrated
    assert "grape_upgrade_sim" in world.migrated


def test_apply_idempotent_reentry(world):
    gate.phase_apply("grape", None)
    gate.phase_apply("grape", None)
    assert world.migration_calls.count("grape") == 2


def test_shadow_phase_idempotent_reentry(world, tmp_path):
    backup = gate.phase_backup(str(tmp_path), "grape")
    world.tables["grape"].add("grape_t_schema_migrations")
    gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)
    gate.phase_shadow(backup, "grape", "grape_upgrade_sim", None)
    assert world.migration_calls.count("grape_upgrade_sim") == 2


def test_sql_smoke_fails_when_stamps_missing(world):
    world.tables["grape"] = {"grape_accounts"}
    with pytest.raises(gate.GateError, match="关键表缺失"):
        gate._sql_smoke("grape")


def test_sql_smoke_fails_when_stamp_table_empty(world):
    world.tables["grape"] = {"grape_accounts", "grape_t_schema_migrations"}
    with pytest.raises(gate.GateError, match="记录不完整"):
        gate._sql_smoke("grape")


def test_api_smoke_skips_on_network_error(caplog):
    gate._api_smoke("http://127.0.0.1:1")


def test_dump_failure_aborts(world, tmp_path):
    world.dump_ok = False
    with pytest.raises(gate.GateError):
        gate.phase_backup(str(tmp_path), "grape")


def test_structured_log_lines(capfd):
    gate.log("gate_start", phase="backup", k=1)
    out = capfd.readouterr().out.strip().splitlines()[-1]
    rec = json.loads(out)
    assert rec["event"] == "gate_start" and rec["phase"] == "backup"


def test_run_migration_chain_injects_target_connection(monkeypatch):
    gate.TARGET.update(host="192.0.2.9", port=3307, user="root", password="")
    monkeypatch.setattr(gate, "sql_rows",
                        lambda db, q, args=(): [(1,)]
                        if "grape_t_schema_migrations" in q else [])
    captured = {}

    class FakeEntry:
        @staticmethod
        def run_migrations_for_mysql(host, port, user, password, database):
            captured.update(host=host, port=port, user=user, password=password,
                            database=database)

    fake_mod = types.ModuleType("src.api.db_setup")
    fake_mod.run_migrations_for_mysql = FakeEntry.run_migrations_for_mysql
    fake_pkg = types.ModuleType("src.api")
    fake_pkg.db_setup = fake_mod
    fake_src = types.ModuleType("src")
    fake_src.api = fake_pkg
    monkeypatch.setitem(sys.modules, "src", fake_src)
    monkeypatch.setitem(sys.modules, "src.api", fake_pkg)
    monkeypatch.setitem(sys.modules, "src.api.db_setup", fake_mod)
    via = gate.run_migration_chain("grape_upgrade_sim", None)
    assert via == "src.api.db_setup.run_migrations_for_mysql"
    assert captured == {"host": "192.0.2.9", "port": 3307, "user": "root",
                        "password": "", "database": "grape_upgrade_sim"}


def test_mysql_target_swap_restores_env_and_globals():
    import os
    sys.path.insert(0, str(REPO))
    import src.api.db_setup as ds
    import src.kernel.session_manager as sm
    saved_env = {k: os.environ.get(k) for k in ds._MYSQL_TARGET_ENV_KEYS}
    try:
        os.environ.pop("DEVOPS_DB_BACKEND", None)
        os.environ.pop("DEVOPS_DB_NAME", None)
        saved_setup_db = ds.db
        saved_sm_db = sm.db

        class FakeTargetConn:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        created = {}

        class FakeCompatDB(FakeTargetConn):
            def __init__(self, **cfg):
                super().__init__()
                created.update(cfg)

        import types as _t
        mc = _t.ModuleType("src.kernel.mysql_compat")
        mc.MySQLCompatDB = FakeCompatDB
        monkey_mod = pytest.MonkeyPatch()
        monkey_mod.setitem(sys.modules, "src.kernel.mysql_compat", mc)
        try:
            with ds._mysql_target_swap("h1", 3307, "u1", "p1", "db1") as conn:
                assert isinstance(conn, FakeCompatDB)
                assert created["host"] == "h1" and created["port"] == 3307
                assert created["database"] == "db1" and created["user"] == "u1"
                assert ds.db is conn and sm.db is conn
                assert os.environ["DEVOPS_DB_BACKEND"] == "mysql"
                assert os.environ["DEVOPS_DB_NAME"] == "db1"
            assert ds.db is saved_setup_db and sm.db is saved_sm_db
            assert os.environ.get("DEVOPS_DB_BACKEND") is None
            assert os.environ.get("DEVOPS_DB_NAME") is None
            assert conn.closed
        finally:
            monkey_mod.undo()
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
