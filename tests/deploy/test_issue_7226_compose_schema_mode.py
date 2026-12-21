"""Issue #7226：默认 compose 不得把 GRAPE_SCHEMA_MODE 硬性默认成 1。

SQLite 单机开前缀模式时，建索引 DDL 会指向裸表导致空库首启失败；compose 默认必须
留给进程按 DEVOPS_DB_BACKEND 取默认（SQLite 关闭、MySQL 开启）。
"""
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
