import importlib

from src.api.main import app
from src.api.openapi import custom_openapi


def _schema():
    schema = custom_openapi(app)
    return schema["components"]["schemas"]["IssueUpdateBody"]


def test_state_contract_enum_description_example():
    schema = _schema()
    state = schema["properties"]["state"]
    assert state.get("enum") == ["reopen", "close"]
    assert "reopen" in state.get("description", "") and "close" in state.get("description", "")
    assert state.get("examples") == ["reopen"]
    assert schema.get("examples") == [{"state": "reopen"}]


def test_state_runtime_unchanged_still_free_string():
    gra = importlib.import_module("src.api.git_repo_api")
    body = gra.IssueUpdateBody()
    assert body.state == ""
    body = gra.IssueUpdateBody(state="close")
    assert body.state == "close"
