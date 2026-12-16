"""Issue #7000：mgmt 进程对 4 条 v1 数字 id 认领 POST 的结构化 405 兜底。

验收口径（Spec「mgmt 结构化兜底」）：
- 4 条认领路径打 mgmt 都返回结构化 405（不只是 Starlette 的裸 detail），带 worker
  上游地址与 v2 替代入口；
- 不新增 runtime POST 的 openapi 条目 / operationId（include_in_schema=False），
  既有 GET 行为不变——mgmt 不接管 runtime 协议，分流仍由网关负责。
"""
import json
import os

os.environ.setdefault("GRAPE_AUTO_DETECT_URL", "false")

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_7000_claim_hint.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest
from fastapi.testclient import TestClient

from src.api import grape_server
from src.kernel import runtime_claim_hint

CLAIM_URLS = (
    "/api/runtime/runtimes/1/tasks/claim",
    "/api/runtime/runtimes/1/tasks/claim-bound",
    "/api/runtime/runtimes/1/tasks/claim-by-tag/demo",
    "/api/runtime/runtimes/1/tasks/claim-by-tag-bound/demo",
)


@pytest.fixture(scope="module")
def client():
    with TestClient(grape_server.app) as c:
        yield c


@pytest.mark.parametrize("url", CLAIM_URLS)
def test_mgmt_claim_post_returns_structured_405(client, url):
    r = client.post(url)
    assert r.status_code == 405, r.text
    body = json.loads(r.text)
    assert body["error_code"] == runtime_claim_hint.MGMT_RUNTIME_CLAIM_ERROR_CODE
    assert body["requested_path"] in runtime_claim_hint.V1_CLAIM_ROUTES
    assert body["worker_upstream"].startswith("http")
    assert "/uid/{engine_uid}/tasks/claim" in body["alternative"]


def test_mgmt_claim_fallback_adds_no_runtime_post_to_openapi(client):
    """兜底是 hidden 路由：openapi 里不得出现认领路径，避免重复 operationId。"""
    paths = (grape_server.app.openapi().get("paths") or {})
    assert not [p for p in paths if "tasks/claim" in p], sorted(paths)


def test_mgmt_claim_fallback_registered_once_per_method_path():
    """(POST, 认领路径) 在路由表里各只有一条——兜底不是第二次注册协议端点。"""
    pairs = []
    for route in grape_server.app.routes:
        path = getattr(route, "path", "") or ""
        if "tasks/claim" not in path:
            continue
        for m in (getattr(route, "methods", None) or set()):
            pairs.append((str(m).upper(), path))
    for path in runtime_claim_hint.V1_CLAIM_ROUTES:
        assert pairs.count(("POST", path)) == 1, pairs


def test_worker_upstream_env_override(monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_URL", "http://worker.example.com:9000/")
    body = runtime_claim_hint.build_mgmt_runtime_claim_redirect(CLAIM_URLS[0])
    assert body["worker_upstream"] == "http://worker.example.com:9000"