from __future__ import annotations

import pytest

from src.api import db_setup as D


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    for k in ("GRAPE_DOMAIN_LIB", "GRAPE_MIGRATION_OWNER", "DEVOPS_DB_NAME",
              "GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME"):
        monkeypatch.delenv(k, raising=False)
    yield


def _three_db(monkeypatch, *, owner=None, dbname=None, role=None):
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    if owner is not None:
        monkeypatch.setenv("GRAPE_MIGRATION_OWNER", owner)
    if dbname is not None:
        monkeypatch.setenv("DEVOPS_DB_NAME", dbname)
    if role is not None:
        monkeypatch.setenv("GRAPE_PROCESS_ROLE", role)


def test_s1_explicit_owner_wins(monkeypatch):
    _three_db(monkeypatch, owner="insight", dbname="app_runtime", role="worker")
    assert D.current_migration_domain() == "insight"


def test_s2_infer_runtime_from_db_name(monkeypatch):
    _three_db(monkeypatch, dbname="app_runtime")
    assert D.current_migration_domain() == "runtime"


def test_s3_infer_mgmt_from_db_name(monkeypatch):
    _three_db(monkeypatch, dbname="app_mgmt")
    assert D.current_migration_domain() == "mgmt"


def test_s4_invalid_owner_falls_back_to_inference(monkeypatch):
    _three_db(monkeypatch, owner="runtme", dbname="app_runtime")
    assert D.current_migration_domain() == "runtime"


def test_s5_role_mapping_when_db_name_unknown(monkeypatch):
    _three_db(monkeypatch, dbname="some_custom_db", role="event")
    assert D.current_migration_domain() == "runtime"

    _three_db(monkeypatch, dbname="some_custom_db", role="insight")
    assert D.current_migration_domain() == "insight"

    _three_db(monkeypatch, dbname="some_custom_db", role="server")
    assert D.current_migration_domain() == "mgmt"


def test_s6_single_db_mode_stays_empty(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_NAME", "app_runtime")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "event")
    assert D.current_migration_domain() == ""


def test_s7_worker_skips_domain_migrations(monkeypatch):
    _three_db(monkeypatch, dbname="app_runtime", role="worker")
    calls: list[str] = []
    monkeypatch.setattr(D, "_ensure_migrations_ledger", lambda db: calls.append("ledger"))
    monkeypatch.setattr(D, "_run_migrations_with_conn",
                        lambda *a, **k: calls.append("run"))

    D.run_domain_migrations()

    assert calls == [], "worker 不得执行域迁移（台账/DDL 都不该碰）"
    assert D.current_migration_domain() == "runtime"

def test_s8_inferred_domain_does_not_trigger_error_guard(monkeypatch, caplog):
    import logging

    _three_db(monkeypatch, dbname="app_mgmt", role="server")
    monkeypatch.setattr(D, "log", logging.getLogger("test.migration.guard"), raising=False)
    with caplog.at_level(logging.INFO):
        D._warn_missing_migration_owner_if_multi_db("pending")

    assert "ERROR" not in caplog.text, "推断成功不得报 ERROR"
    if caplog.text:
        assert "已按本进程推断域" in caplog.text or "库名/角色" in caplog.text
