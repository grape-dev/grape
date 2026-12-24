import json
import re
from pathlib import Path

from src.domains.runtime.routes.issues import router, _issue_description_from_body

_REPO = Path(__file__).resolve().parents[2]
_SHELL_OPENAPI = _REPO / "src" / "api" / "frontend" / "shell" / "openapi.json"
_OP_ID = "issues_create"
_BODY_SPLIT_STOP = "Issue #"
_CLI_EXAMPLE_KEYS = {"title", "body"}


def _route():
    for r in router.routes:
        if getattr(r, "operation_id", "") == _OP_ID:
            return r
    raise AssertionError(f"{_OP_ID} route not found")


def _declared_fields(description: str) -> set:
    assert "Body:" in description, "description must declare its Body fields"
    seg = description.split("Body:", 1)[1].split(_BODY_SPLIT_STOP, 1)[0]
    seg = seg.split("(", 1)[0]
    fields = set(re.findall(r"[a-z_]+", seg))
    if "pr_intervention" in description:
        fields.add("pr_intervention")
    return fields


def _request_body(extra: dict) -> dict:
    return extra["requestBody"]["content"]["application/json"]


def test_schema_properties_are_declared_in_description():
    route = _route()
    schema = _request_body(route.openapi_extra)["schema"]
    props = set(schema["properties"])
    assert props, "requestBody schema must declare properties"
    missing = props - _declared_fields(route.description)
    assert not missing, f"schema fields not declared in description: {sorted(missing)}"


def test_example_is_subset_of_schema_and_omits_body():
    route = _route()
    rb = _request_body(route.openapi_extra)
    extra_keys = set(rb["example"]) - set(rb["schema"]["properties"])
    assert not extra_keys, f"example fields missing from schema: {sorted(extra_keys)}"
    assert "body" not in rb["example"], "server example must use description, not body"
    assert "description" in rb["example"], "example must demonstrate the description field"


def test_cli_example_keys_are_declared_in_schema():
    props = set(_request_body(_route().openapi_extra)["schema"]["properties"])
    missing = _CLI_EXAMPLE_KEYS - props
    assert not missing, f"CLI example keys not declared in schema: {sorted(missing)}"


def test_body_is_equivalent_alias_of_description():
    assert _issue_description_from_body({"title": "t", "body": "legacy"}) == "legacy"
    assert _issue_description_from_body({"title": "t", "description": "canonical"}) == "canonical"
    assert _issue_description_from_body(
        {"title": "t", "description": "canonical", "body": "legacy"}) == "canonical"
    assert _issue_description_from_body({"title": "t"}) == ""


def test_checked_in_artifact_matches_route_contract():
    doc = json.loads(_SHELL_OPENAPI.read_text(encoding="utf-8"))
    op = doc["paths"]["/api/issues/{owner}/{repo}"]["post"]
    assert op["operationId"] == _OP_ID
    artifact = op["requestBody"]["content"]["application/json"]
    live = _request_body(_route().openapi_extra)
    assert artifact.get("example") == live["example"]
    assert "body" not in artifact.get("example", {})
    assert set(artifact["schema"].get("properties") or {}) == set(live["schema"]["properties"])
