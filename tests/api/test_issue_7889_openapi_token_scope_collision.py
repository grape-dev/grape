"""Issue #7889：同一 OpenAPI path+method 多路由归一后 x-token-scope 必须确定性取最严档。

背景：`/api/repos/{owner}/{repo}/workspace` 与 `/api/repos/{owner:path}/{repo}/workspace`
归一为同一契约路径，`scopes` 由集合推导 → 随 PYTHONHASHSEED 在 session_only/dual 间抖动，
导致 help/api/openapi-baseline.json 重生成把会话专用端点写成 dual（QA 报 Required）。
"""
import os

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.main import app

from src.api.openapi import _collapse_token_scopes, custom_openapi


def test_collapse_prefers_strictest_scope_regardless_of_order():
    dual_first = _collapse_token_scopes([("/x", "get", "dual"), ("/x", "get", "session_only")])
    strict_first = _collapse_token_scopes([("/x", "get", "session_only"), ("/x", "get", "dual")])
    assert dual_first == strict_first == {("/x", "get"): "session_only"}
    assert _collapse_token_scopes([("/y", "post", "dual"), ("/y", "post", "user_only")]) == {
        ("/y", "post"): "user_only"}


def test_collapse_skips_none_scope():
    assert _collapse_token_scopes([("/x", "get", None), ("/x", "get", "dual")]) == {
        ("/x", "get"): "dual"}
    assert _collapse_token_scopes([("/x", "get", None)]) == {}


def test_schema_session_only_collisions_stay_session_only():
    schema = custom_openapi(app, check_baseline=False)
    paths = schema["paths"]

    def scope(path: str) -> str:
        return paths[path]["get"]["x-token-scope"]

    assert scope("/api/repos/{owner}/{repo}/workspace") == "session_only"
    assert scope("/api/repos/{owner}/{repo}/git-credential") == "session_only"
    # 渲染结果可复用（缓存第二次调用结果一致）
    assert custom_openapi(app, check_baseline=False)["paths"]["/api/repos/{owner}/{repo}/workspace"]["get"][
        "x-token-scope"] == "session_only"