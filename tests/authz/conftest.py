"""Authz unit tests execute as the mgmt process; non-mgmt paths override this."""

import pytest


@pytest.fixture(autouse=True)
def _authz_default_mgmt_role(monkeypatch):
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
