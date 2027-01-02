import os

import pytest

import src.kernel.session_manager as sm


class _Clock:
    def __init__(self):
        self._tick = 0

    def now(self):
        from datetime import datetime as _dt

        self._tick += 1
        return _dt(2027, 1, 2, 0, 0, self._tick)


@pytest.fixture(autouse=True)
def _sqlite_backend(monkeypatch):
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    monkeypatch.setenv("DB_BACKUP_KEEP", "5")
    monkeypatch.setattr(sm, "datetime", _Clock())


def _backup_names(directory):
    return sorted(f for f in os.listdir(directory) if f.endswith(".bak"))


@pytest.mark.parametrize("tag", ["", "pre-uuid-organization"])
def test_backups_prune_to_keep_limit(tmp_path, tag):
    db = tmp_path / "test_sessions.db"
    db.write_bytes(b"x" * 1024)

    for _ in range(8):
        sm._backup_db(str(db), tag=tag)

    assert len(_backup_names(tmp_path / "backups")) == 5


def test_prune_leaves_prefixed_sibling_databases_alone(tmp_path):
    db = tmp_path / "sessions.db"
    db.write_bytes(b"x")
    sibling = tmp_path / "sessions.db2"
    sibling.write_bytes(b"x")

    for _ in range(8):
        sm._backup_db(str(db))
    for _ in range(8):
        sm._backup_db(str(sibling))

    names = _backup_names(tmp_path / "backups")
    assert len([f for f in names if f.startswith("sessions.db.")]) == 5
    assert len([f for f in names if f.startswith("sessions.db2.")]) == 5
