import json
import os

import pytest

import src.kernel.mysql_compat as mc


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    monkeypatch.delenv("DEVOPS_DB_URL", raising=False)
    for k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
              "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
        monkeypatch.delenv(k, raising=False)


def _write_cfg(tmp_path, backend="sqlite", mysql=None):
    cfg = {"backend": backend, "mysql": mysql or {
        "host": "10.0.0.1", "port": 3307, "user": "u",
        "password": "p", "database": "db"}}
    p = tmp_path / "db-backend.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


@pytest.mark.parametrize("backend,expect", [
    ("sqlite", "sqlite"),
    ("mysql", "mysql"),
    ("MySQL", "mysql"),
    ("rds", "rds"),
])
def test_load_db_backend_config_reads_backend(tmp_path, backend, expect):
    p = _write_cfg(tmp_path, backend=backend)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    try:
        assert mc.load_db_backend_config()["backend"] == expect
    finally:
        monkeypatch.undo()


def test_load_db_backend_config_missing_file(tmp_path):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "nope.json"))
    try:
        assert mc.load_db_backend_config() == {"backend": "sqlite", "mysql": {}}
    finally:
        monkeypatch.undo()


def test_get_db_backend_default_sqlite(tmp_path):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "nope.json"))
    try:
        assert mc.get_db_backend() == "sqlite"
    finally:
        monkeypatch.undo()


def test_get_db_backend_env_overrides_config(tmp_path):
    p = _write_cfg(tmp_path, backend="mysql")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    try:
        assert mc.get_db_backend() == "sqlite"
    finally:
        monkeypatch.undo()


def test_get_db_backend_config_wins_when_no_env(tmp_path):
    p = _write_cfg(tmp_path, backend="mysql")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    try:
        assert mc.get_db_backend() == "mysql"
    finally:
        monkeypatch.undo()


def test_mysql_config_reads_file(tmp_path):
    p = _write_cfg(tmp_path, backend="mysql")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    try:
        c = mc.mysql_config()
        assert c["host"] == "10.0.0.1"
        assert c["port"] == 3307
        assert c["user"] == "u"
        assert c["password"] == "p"
        assert c["database"] == "db"
    finally:
        monkeypatch.undo()


def test_mysql_config_env_overrides_file(tmp_path):
    p = _write_cfg(tmp_path, backend="mysql")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    monkeypatch.setenv("DEVOPS_DB_HOST", "10.9.9.9")
    monkeypatch.setenv("DEVOPS_DB_PASSWORD", "secret")
    try:
        c = mc.mysql_config()
        assert c["host"] == "10.9.9.9"
        assert c["password"] == "secret"
        assert c["database"] == "db"
    finally:
        monkeypatch.undo()


def test_mysql_config_url_shortcut(tmp_path):
    p = _write_cfg(tmp_path, backend="mysql")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    monkeypatch.setenv("DEVOPS_DB_URL", "mysql://u2:p2@10.1.1.1:3308/db2")
    try:
        c = mc.mysql_config()
        assert c["host"] == "10.1.1.1"
        assert c["port"] == 3308
        assert c["user"] == "u2"
        assert c["password"] == "p2"
        assert c["database"] == "db2"
    finally:
        monkeypatch.undo()


def test_example_template_default_sqlite():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(mc.__file__))),
                     "configs", "db-backend.example.json")
    assert os.path.exists(p), f"missing {p}"
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    assert cfg["backend"] == "sqlite"
    assert "mysql" in cfg


def test_translate_alter_modify_text_default():
    sql = "ALTER TABLE agent_tasks MODIFY skill_files MEDIUMTEXT DEFAULT '{}'"
    out = mc.translate_sql(sql)
    assert "DEFAULT ('{}')" in out, out
    out2 = mc.translate_sql("ALTER TABLE skill ADD COLUMN current_version INTEGER DEFAULT 1")
    assert out2 == "ALTER TABLE skill ADD COLUMN current_version INTEGER DEFAULT 1"
    out3 = mc.translate_sql("ALTER TABLE agent_tasks MODIFY skill_files MEDIUMTEXT NOT NULL")
    assert "DEFAULT" not in out3


def test_get_db_backend_cache_hits_and_revalidates_on_mtime(tmp_path):
    p = _write_cfg(tmp_path, backend="sqlite")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mc, "_DB_BACKEND_CONFIG_PATH", str(p))
    monkeypatch.setitem(mc._DB_BACKEND_CACHE, "entry", None)
    try:
        assert mc.get_db_backend() == "sqlite"
        entry = mc._DB_BACKEND_CACHE["entry"]
        assert entry and entry[0][0] == str(p) and entry[1] == "sqlite"
        assert mc.get_db_backend() == "sqlite"
        _write_cfg(tmp_path, backend="mysql")
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert mc.get_db_backend() == "mysql"
        assert mc._DB_BACKEND_CACHE["entry"][1] == "mysql"
    finally:
        monkeypatch.undo()
