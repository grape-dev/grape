import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from src.kernel.config import _write_runtime_config_for_test, RUNTIME_CONFIG_PATH, invalidate_runtime_config_cache

DEFAULT_TPL = "4ef59a2b4d3d4909aacd80f6007c00b2"
DEFAULT_FLAVOR = "23ebdfe3b2d34cc4b34a1aaf03d27c54"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("RUNTIME_TASK_TIMEOUT", "GRAPE_DEVSTAGE_FLAVOR_ID",
              "GRAPE_DEVSTAGE_CORES", "GRAPE_DEVSTAGE_MEMORY", "GRAPE_DEVSTAGE_ARCH"):
        monkeypatch.delenv(k, raising=False)
    from src.domains.mgmt.user.db import set_meta_value
    for k in ("runtime_task_timeout", "devstage_template_id", "devstage_flavor_id",
              "devstage_cores", "devstage_memory", "devstage_arch"):
        set_meta_value(k, "")
    if os.path.exists(RUNTIME_CONFIG_PATH):
        os.remove(RUNTIME_CONFIG_PATH)
    invalidate_runtime_config_cache()
    yield
    if os.path.exists(RUNTIME_CONFIG_PATH):
        os.remove(RUNTIME_CONFIG_PATH)
    from src.domains.mgmt.user.db import set_meta_value
    for k in ("runtime_task_timeout", "devstage_template_id", "devstage_flavor_id",
              "devstage_cores", "devstage_memory", "devstage_arch"):
        set_meta_value(k, "")
    invalidate_runtime_config_cache()


class TestDevstageConvergence:

    def test_template_id_single_source(self):
        from src.domains.mgmt.routes import devstage as ds
        assert ds.GRAPE_AI_DEVSPACE_TEMPLATE() == DEFAULT_TPL

    def test_template_id_from_config(self):
        _write_runtime_config_for_test({"devstage": {"template_id": "tpl-42"}})
        from src.domains.mgmt.routes import devstage as ds
        assert ds.GRAPE_AI_DEVSPACE_TEMPLATE() == "tpl-42"

    def test_create_env_uses_unified_flavor(self):
        from src.domains.mgmt.routes import devstage as ds
        args = ds._create_env_call_args({"name": "env-1"})
        assert args["template_id"] == DEFAULT_TPL
        assert args["flavor_id"] == DEFAULT_FLAVOR
        assert args["cores"] == 3
        assert args["memory"] == 6
        assert args["arch"] == "ARM"

    def test_create_env_flavor_from_config(self):
        _write_runtime_config_for_test({"devstage": {
            "flavor_id": "fl-9", "cores": 8, "memory": 32, "arch": "x86"}})
        from src.domains.mgmt.routes import devstage as ds
        args = ds._create_env_call_args({"name": "env-2"})
        assert args["flavor_id"] == "fl-9"
        assert args["cores"] == 8
        assert args["memory"] == 32
        assert args["arch"] == "x86"

    def test_create_env_env_vars_still_override(self, monkeypatch):
        _write_runtime_config_for_test({"devstage": {"cores": 8, "memory": 32}})
        monkeypatch.setenv("GRAPE_DEVSTAGE_CORES", "2")
        monkeypatch.setenv("GRAPE_DEVSTAGE_MEMORY", "4")
        from src.domains.mgmt.routes import devstage as ds
        args = ds._create_env_call_args({"name": "env-3"})
        assert args["cores"] == 2
        assert args["memory"] == 4


_MOCK_ADMIN = {"id": 1, "username": "admin", "token_type": "admin"}


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import require_admin
    app.dependency_overrides[require_admin] = lambda: _MOCK_ADMIN
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


class TestAdminRuntimeConfig:

    def test_get_returns_defaults(self, client):
        r = client.get("/api/admin/config")
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["runtime_task_timeout"] == 3600
        assert cfg["runtime_task_timeout_effective"] == 3600
        assert cfg["devstage_template_id"] == DEFAULT_TPL
        assert cfg["devstage_flavor_id"] == DEFAULT_FLAVOR
        assert cfg["devstage_cores"] == 3
        assert cfg["devstage_memory"] == 6
        assert cfg["devstage_arch"] == "ARM"

    def test_put_updates_and_echoes(self, client):
        r = client.put("/api/admin/config", json={
            "runtime_task_timeout": 7200,
            "devstage_template_id": "tpl-admin",
            "devstage_flavor_id": "fl-admin",
            "devstage_cores": 4,
            "devstage_memory": 8,
            "devstage_arch": "x86",
        })
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["runtime_task_timeout"] == 7200
        assert cfg["runtime_task_timeout_effective"] == 7200
        assert cfg["devstage_template_id"] == "tpl-admin"
        assert cfg["devstage_cores"] == 4

    def test_effective_after_save(self, client):
        client.put("/api/admin/config", json={"runtime_task_timeout": "5400"})
        from src.kernel.config import get_runtime_task_timeout
        assert get_runtime_task_timeout() == 5400

    def test_invalid_timeout_rejected(self, client):
        r = client.put("/api/admin/config", json={"runtime_task_timeout": -5})
        assert r.status_code == 422
        from src.kernel.config import get_runtime_task_timeout
        assert get_runtime_task_timeout() == 3600

    def test_partial_put_keeps_other_fields(self, client):
        client.put("/api/admin/config", json={"devstage_cores": 4})
        r2 = client.put("/api/admin/config", json={"runtime_task_timeout": 1800})
        cfg = r2.json()["config"]
        assert cfg["devstage_cores"] == 4
        assert cfg["runtime_task_timeout"] == 1800

    def test_get_with_dirty_meta_falls_back(self, client):
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("runtime_task_timeout", "abc")
        set_meta_value("devstage_cores", "x-large")
        set_meta_value("devstage_memory", "6GB")
        r = client.get("/api/admin/config")
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["runtime_task_timeout"] == 3600
        assert cfg["devstage_cores"] == 3
        assert cfg["devstage_memory"] == 6
