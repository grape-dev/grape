import pytest

from src.api import db_setup


class _EmptyCursor:
    def execute(self, sql, params=()):
        self.last = sql
        return self

    def fetchall(self):
        return []


def test_register_migration_defaults_to_mgmt_and_accepts_domains():
    mg = db_setup.register_migration("299901010001", "t-default", "safe", lambda: None)
    rt = db_setup.register_migration(
        "299901010002", "t-runtime", "safe", lambda: None, domains=("runtime",))
    try:
        assert mg.domains == ("mgmt",)
        assert rt.domains == ("runtime",)
    finally:
        db_setup._MIGRATIONS[:] = [
            m for m in db_setup._MIGRATIONS if m.version not in ("299901010001", "299901010002")]


def test_issue_646_precheck_skips_only_delegated_foreign_tables(monkeypatch):
    monkeypatch.setattr(db_setup, "_foreign_owner_will_run", lambda tbl, **k: True)
    assert db_setup._issue_646_columns_missing(_EmptyCursor()) == []

    monkeypatch.setattr(db_setup, "_foreign_owner_will_run", lambda tbl, **k: False)
    assert "agent_runtimes.engine_uid" in db_setup._issue_646_columns_missing(_EmptyCursor())


def test_issue_868_precheck_skips_only_delegated_foreign_tables(monkeypatch):
    monkeypatch.setattr(db_setup, "_foreign_owner_will_run", lambda tbl, **k: True)
    assert db_setup._issue_868_session_columns_missing(_EmptyCursor()) == []
    monkeypatch.setattr(db_setup, "_foreign_owner_will_run", lambda tbl, **k: False)
    assert "devops_agent_session.engine_uid" in db_setup._issue_868_session_columns_missing(_EmptyCursor())


def test_run_domain_migrations_filters_by_domain_and_never_runs_legacy(monkeypatch):
    mg = db_setup.register_migration("299901010003", "t-default", "safe", lambda: None)
    rt = db_setup.register_migration(
        "299901010004", "t-runtime", "safe", lambda: None, domains=("runtime",))
    captured = {}

    def _fake_runner(conn, registry=None, mdl_holders=None, allow_legacy=True):
        captured["versions"] = [m.version for m in (registry or [])]
        captured["allow_legacy"] = allow_legacy

    monkeypatch.setattr(db_setup, "_run_migrations_with_conn", _fake_runner)
    monkeypatch.setattr(db_setup, "_ensure_migrations_ledger", lambda conn: None)
    monkeypatch.setattr(db_setup, "_ensure_migration_session_lock_timeout", lambda: None)
    try:
        monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
        monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
        db_setup.run_domain_migrations()
        assert "299901010004" in captured["versions"]
        assert "299901010003" not in captured["versions"]
        assert all("runtime" in m.domains for m in db_setup._MIGRATIONS
                   if m.version in captured["versions"])
        assert captured["allow_legacy"] is False

        for owner in ("", "mgmt"):
            captured.clear()
            monkeypatch.setenv("GRAPE_MIGRATION_OWNER", owner)
            db_setup.run_domain_migrations()
            assert captured == {}, owner
    finally:
        db_setup._MIGRATIONS[:] = [
            m for m in db_setup._MIGRATIONS
            if m.version not in (mg.version, rt.version)]


def test_empty_domain_ledger_does_not_trigger_legacy_full_migration(monkeypatch):
    called = {"legacy": 0}

    def _boom():
        called["legacy"] += 1

    monkeypatch.setattr(db_setup, "_run_all_migrations", _boom)

    class _Conn:
        def cursor(self):
            return _EmptyCursor()

        def commit(self):
            pass

    class _M:
        version = "299901010005"
        name = "t-empty"
        kind = "safe"
        domains = ("runtime",)
        checksum = ""

        def fn(self):
            pass

    db_setup._run_migrations_with_conn(_Conn(), registry=[_M()], allow_legacy=False)
    assert called["legacy"] == 0



def test_current_domain_requires_three_db_flag(monkeypatch):
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    assert db_setup.current_migration_domain() == ""

    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    assert db_setup.current_migration_domain() == "runtime"

    for _k in ("DEVOPS_DB_NAME", "GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME"):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "worker")
    assert db_setup.current_migration_domain() == ""


def test_registry_filter_drops_migrations_of_other_domains(monkeypatch):
    mg = db_setup.register_migration("299901010006", "t-mgmt-only", "safe", lambda: None)
    rt = db_setup.register_migration(
        "299901010007", "t-runtime-only", "safe", lambda: None, domains=("runtime",))
    try:
        monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
        monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
        versions = [m.version for m in db_setup.filter_migration_registry(db_setup._MIGRATIONS)]
        assert "299901010007" in versions
        assert "299901010006" not in versions
        assert all("runtime" in m.domains for m in db_setup.filter_migration_registry(
            db_setup._MIGRATIONS))

        monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "mgmt")
        versions = [m.version for m in db_setup.filter_migration_registry(db_setup._MIGRATIONS)]
        assert "299901010006" in versions and "299901010007" not in versions

        monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
        versions = [m.version for m in db_setup.filter_migration_registry(db_setup._MIGRATIONS)]
        assert "299901010006" in versions and "299901010007" in versions
    finally:
        db_setup._MIGRATIONS[:] = [
            m for m in db_setup._MIGRATIONS
            if m.version not in (mg.version, rt.version)]


def test_anchor_migration_no_longer_touches_the_mgmt_table():
    import inspect

    src = inspect.getsource(db_setup._migration_1011_add_engine_anchor_columns)
    body = src.split('"""')[-1]
    assert '_ensure_column(c, "autopilot_tasks"' not in body, \
        "runtime 域迁移里不能再建 mgmt 表列"

    by_version = {m.version: m for m in db_setup._MIGRATIONS}
    assert "202611170046" in by_version, "缺少拆分后的 mgmt 域迁移"
    assert by_version["202611170046"].domains == ("mgmt",)
    assert "autopilot_tasks" in inspect.getsource(
        db_setup._migration_202611170046_autopilot_engine_runtime_uids)


def test_both_startup_paths_export_the_migration_owner():
    import os

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sysd = open(os.path.join(root, "scripts/grape-systemd-run.sh"), encoding="utf-8").read()
    db3 = open(os.path.join(root, "deploy/deploy3db.sh"), encoding="utf-8").read()

    src_pos = sysd.index('. "$_3db_env"')
    own_pos = sysd.index('export GRAPE_MIGRATION_OWNER="runtime"')
    assert own_pos > src_pos, "owner 导出必须晚于 DSN 文件 source，否则会被同名变量覆盖"

    assert "GRAPE_MIGRATION_OWNER=\"$_mig_owner\"" in db3
    assert '_mig_owner="runtime"' in db3 and '_mig_owner="insight"' in db3
    assert '_mig_owner="mgmt"' in db3


def test_authz_dsn_only_for_mgmt_and_nohup_backfill_trigger():
    import os

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sysd = open(os.path.join(root, "scripts/grape-systemd-run.sh"), encoding="utf-8").read()
    db3 = open(os.path.join(root, "deploy/deploy3db.sh"), encoding="utf-8").read()
    assert 'if [ "$role" = "mgmt" ]; then\n        export GRAPE_AUTHZ_DSN' in sysd
    assert 'unset GRAPE_AUTHZ_DSN' in sysd
    assert 'export GRAPE_AUTHZ_DSN="${GRAPE_AUTHZ_DSN:-$dsn}"' in db3
    assert 'unset GRAPE_AUTHZ_DSN' in db3
    assert 'scripts/authz_backfill_api_keys.py --apply' in db3



def test_migration_versions_are_unique_and_keep_the_shared_numbers():
    by_version = {}
    for m in db_setup._MIGRATIONS:
        assert m.version not in by_version, \
            f"版本号 {m.version} 重复登记（{by_version[m.version].name} / {m.name}）"
        by_version[m.version] = m

    assert by_version["202611170043"].name == "issue2925-issue-title-fetched-at"
    assert by_version["202611170047"].name == "agent-tasks-pool-selector-definition"
    assert callable(by_version["202611170043"].fn)


def test_cross_domain_legacy_migrations_are_labelled_by_the_owning_domain():
    by_version = {m.version: m for m in db_setup._MIGRATIONS}
    for version, doms in db_setup._LEGACY_DOMAIN_LABELS.items():
        assert version in by_version, f"补正表里的 {version} 不存在（拼错号？）"
        assert by_version[version].domains == doms, \
            f"{version} 的生效域 {by_version[version].domains} != 补正表 {doms}"

    assert by_version["202611170045"].domains == ("runtime",)
    assert by_version["202611170044"].domains == ("mgmt",)
    assert by_version["202611170046"].domains == ("mgmt",)
    assert by_version["202611170047"].domains == ("runtime",)


def test_domain_migrations_run_under_the_migrate_lock(monkeypatch):
    import inspect

    src = inspect.getsource(db_setup.run_domain_migrations)
    assert "_run_with_migrate_lock(" in src, "域迁移执行器绕过了迁移锁"

    locked = {}

    def _fake_lock(runner):
        locked["ran"] = True
        runner()

    monkeypatch.setattr(db_setup, "_run_with_migrate_lock", _fake_lock)
    monkeypatch.setattr(db_setup, "_ensure_migrations_ledger", lambda *a, **k: None)
    monkeypatch.setattr(db_setup, "_run_migrations_with_conn", lambda *a, **k: None)
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
    db_setup.run_domain_migrations()
    assert locked.get("ran") is True


def test_prechecks_do_not_treat_ownership_inference_as_proof():
    import inspect

    for fn in (db_setup._issue_646_columns_missing,
               db_setup._issue_868_session_columns_missing,
               db_setup._migration_1011_backfill_rederive_engine_uids):
        src = inspect.getsource(fn)
        assert "_foreign_owner_will_run(" in src or "PRECHECK" in src, \
            f"{fn.__name__} 仍在用归属推断替代落库实测"

    from src.kernel import table_ownership as _own

    monkeypatch_calls = {"owner": "runtime"}

    def _fake_foreign_owner(table, domain=None):
        return monkeypatch_calls["owner"]

    def _fake_guard_enabled():
        return True

    real_fo, real_ge = _own.foreign_owner, _own.guard_enabled
    _own.foreign_owner, _own.guard_enabled = _fake_foreign_owner, _fake_guard_enabled
    try:
        import os
        old_env = {k: os.environ.get(k) for k in ("GRAPE_DOMAIN_LIB", "GRAPE_MIGRATION_OWNER")}
        os.environ.pop("GRAPE_DOMAIN_LIB", None)
        os.environ["GRAPE_MIGRATION_OWNER"] = "insight"
        assert db_setup._foreign_owner_will_run("agent_runtimes") is False, \
            "单库/角色回落时归属不能替代实测"

        os.environ["GRAPE_DOMAIN_LIB"] = "1"
        os.environ["GRAPE_MIGRATION_OWNER"] = "mgmt"
        assert db_setup._foreign_owner_will_run("agent_runtimes") is True
    finally:
        _own.foreign_owner, _own.guard_enabled = real_fo, real_ge
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

def test_run_domain_migrations_honors_skip_db_init(monkeypatch):
    calls = []
    monkeypatch.setattr(db_setup, "_ensure_migrations_ledger", lambda *a, **k: calls.append("ledger"))
    monkeypatch.setattr(db_setup, "_run_migrations_with_conn", lambda *a, **k: calls.append("migrations"))
    monkeypatch.setattr(db_setup, "_ensure_migration_session_lock_timeout", lambda *a, **k: None)
    monkeypatch.setattr(db_setup, "_run_with_migrate_lock", lambda fn, *a, **k: fn())
    monkeypatch.setattr(db_setup, "verify_migration_targets", lambda *a, **k: None)
    monkeypatch.setattr(db_setup, "_warn_missing_migration_owner_if_multi_db", lambda *a, **k: None)
    monkeypatch.setattr(db_setup, "_process_role", lambda: "event")
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
    db_setup.register_migration("299901010999", "t-skip-guard", "safe", lambda: None, domains=("runtime",))
    try:
        monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
        db_setup.run_domain_migrations()
        assert calls == []

        monkeypatch.delenv("GRAPE_SKIP_DB_INIT", raising=False)
        db_setup.run_domain_migrations()
        assert calls[:1] == ["ledger"]
    finally:
        db_setup._MIGRATIONS[:] = [m for m in db_setup._MIGRATIONS if m.version != "299901010999"]
