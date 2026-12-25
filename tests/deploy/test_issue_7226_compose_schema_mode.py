import os

import yaml

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_COMPOSE = os.path.join(_REPO_ROOT, "deploy", "docker-compose.yml")
_APP_SERVICES = (
    "grape-server",
    "grape-event-server",
    "grape-worker-server",
    "grape-insight-server",
)


def _compose() -> dict:
    with open(_COMPOSE, encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_schema_mode_not_defaulted_to_one():
    d = _compose()
    for svc in _APP_SERVICES:
        env = d["services"][svc]["environment"]
        entries = [e for e in env if str(e).startswith("GRAPE_SCHEMA_MODE=")]
        assert len(entries) == 1, (svc, entries)
        assert entries[0] == "GRAPE_SCHEMA_MODE=${GRAPE_SCHEMA_MODE:-}", (svc, entries[0])


def test_sqlite_unset_schema_mode_disabled(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    monkeypatch.delenv("GRAPE_SCHEMA_MODE", raising=False)
    from src.kernel.db import schema_mode_enabled
    assert schema_mode_enabled() is False
