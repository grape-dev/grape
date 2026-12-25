
import pytest


@pytest.fixture(autouse=True)
def _authz_default_mgmt_role(monkeypatch):
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
