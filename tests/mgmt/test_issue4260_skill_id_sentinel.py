import os

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"),
)

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import skills as skills_route


@pytest.mark.parametrize(
    "sentinel",
    ["", " ", "undefined", "UNDEFINED", "Undefined", "null", "NULL", "  null  "],
)
def test_sentinel_id_returns_400_invalid_skill_id(sentinel):
    with pytest.raises(HTTPException) as ei:
        skills_route.get_skill_detail_by_id(sentinel, user={"id": "1"})
    assert ei.value.status_code == 400
    assert ei.value.detail == {"code": 400, "message": "invalid_skill_id"}


def test_unknown_name_still_404_not_400(monkeypatch):
    import src.domains.mgmt.user.db as user_db
    monkeypatch.setattr(user_db, "resolve_skill_id", lambda *a, **kw: None)
    with pytest.raises(HTTPException) as ei:
        skills_route.get_skill_detail_by_id("no-such-skill-4260xyz", user={"id": "1"})
    assert ei.value.status_code == 404
    detail = ei.value.detail
    assert detail["code"] == 404
    assert "技能未找到" in detail["message"]
    assert "--repo" in detail["message"] and "skill_id" in detail["message"]


def test_empty_path_route_returns_400():
    from fastapi.testclient import TestClient
    from src.api.main import app

    r = TestClient(app).get("/api/skills/by-id/")
    assert r.status_code == 400, f"{r.status_code}: {r.text[:200]}"
    assert r.json().get("detail", {}).get("message") == "invalid_skill_id"