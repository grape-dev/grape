import pytest

from src.api import db_setup


def test_current_seed_tables_all_owned():
    assert db_setup._seed_owners_missing() == []


def test_unowned_seed_table_is_reported(monkeypatch):
    monkeypatch.setattr(
        db_setup, "_SEED_FILES",
        [("demo_seed", "demo.json", "table_without_owner_for_test")],
    )
    assert db_setup._seed_owners_missing() == ["table_without_owner_for_test"]


def test_manifest_unavailable_does_not_block(monkeypatch):
    import src.kernel.table_ownership as own

    def _boom():
        raise RuntimeError("manifest broken")

    monkeypatch.setattr(own, "owner_map", _boom)
    assert db_setup._seed_owners_missing() == []
