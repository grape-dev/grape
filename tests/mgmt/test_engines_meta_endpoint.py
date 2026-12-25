import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine.registry

from src.api.main import app


client = TestClient(app)


@pytest.fixture
def member_client():
    from src.api.deps import get_current_user_or_api_key
    user = {"id": "1", "username": "engmeta_t", "auth_type": "jwt", "org_id": "1"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    yield client
    app.dependency_overrides.clear()


def test_engines_meta_returns_descriptor_data(member_client):
    r = member_client.get("/api/engines/meta")
    assert r.status_code == 200
    data = r.json()
    engines = {e["canonical"]: e for e in data["engines"]}
    for canonical in ("opencode", "hermes", "hwcloud", "aishell-dsh", "cursor",
                      "codearts", "codex", "dsh", "atomcode"):
        assert canonical in engines, f"meta 缺 {canonical}"
    assert engines["hermes"]["display"]["dot_color"] == "#8b5cf6"
    assert engines["opencode"]["display"]["name"] == "OpenCode"
    assert "aishell" in engines["hwcloud"]["aliases"]
    assert engines["hermes"]["protocol"] == "acp"


def test_engines_meta_matches_registry_exactly(member_client):
    from src.domains.runtime.engine.descriptor import get_registry
    r = member_client.get("/api/engines/meta")
    got = {e["canonical"] for e in r.json()["engines"]}
    assert got == set(get_registry().all().keys())


def test_engines_meta_is_readonly(member_client):
    assert member_client.post("/api/engines/meta").status_code == 405


def test_engines_meta_requires_auth():
    from src.api.main import app as _app
    from src.api.deps import get_current_user_or_api_key

    r = client.get("/api/engines/meta")
    assert r.status_code in (401, 403), \
        f"/api/engines/meta 匿名请求应被鉴权拒绝，got {r.status_code}"

    user = {"id": "1", "username": "engmeta_t", "auth_type": "jwt", "org_id": "1"}
    _app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    try:
        r2 = client.get("/api/engines/meta")
        assert r2.status_code == 200, f"成员凭据应 200，got {r2.status_code}: {r2.text[:200]}"
        assert r2.json()["engines"]
    finally:
        _app.dependency_overrides.clear()
