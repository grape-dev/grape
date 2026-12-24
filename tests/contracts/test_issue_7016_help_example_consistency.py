"""Issue #7016：issues_create 的 help 字段与示例来源一致性守护。

CLI help 同屏展示两段信息，来源不同：
- `Body fields:` 取自 requestBody schema 的 properties；
- `Examples:` 取自 grape-cli 包内的 examples.json（按 operationId 索引，独立仓），
  该处的内置示例是 `title`+`body`。
服务端 `create_issue` 只消费 `description`；`body` 作为等价别名与 `description`
同源落库。这里把「内置示例字段 ⊆ schema ⊆ description 声明字段」以及「body 别名
与 description 等价」钉成可执行断言，任一处漂移都会红。
"""
import json
import re
from pathlib import Path

from src.domains.runtime.routes.issues import router, _issue_description_from_body

_REPO = Path(__file__).resolve().parents[2]
_SHELL_OPENAPI = _REPO / "src" / "api" / "frontend" / "shell" / "openapi.json"
_OP_ID = "issues_create"
_BODY_SPLIT_STOP = "Issue #"
# grape-cli 内置 examples.json 的 issues_create 示例键（独立仓维护，此处按其口径守卫）。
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
    """grape-cli 内置示例（title+body）必须整体落在 schema 内，否则同屏字段与示例脱节。"""
    props = set(_request_body(_route().openapi_extra)["schema"]["properties"])
    missing = _CLI_EXAMPLE_KEYS - props
    assert not missing, f"CLI example keys not declared in schema: {sorted(missing)}"


def test_body_is_equivalent_alias_of_description():
    """body 与 description 等价：任一落库为 Issue 正文，同时给定时 description 优先。"""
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
    # 落盘契约是 CLI 下载的静态源；路由改了而工件没重生成时这里红。
    assert artifact.get("example") == live["example"]
    assert "body" not in artifact.get("example", {})
    assert set(artifact["schema"].get("properties") or {}) == set(live["schema"]["properties"])