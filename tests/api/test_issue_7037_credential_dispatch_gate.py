"""Issue #7037 回归：派发前的写仓凭据守卫只认「凭据不完整」这一种 409。

复审 CS3-02 指出原先 `except Exception` 一网打尽、只要 detail 是 dict 就改写成
`blocked`——任何带 dict detail 的其它 HTTP 失败都会被静默吞成「凭据不完整」，
调用方拿不到原始错误码。这里钉住两条：本守卫的 409 走 blocked，其它失败原样上抛。
"""

import asyncio

import pytest
from fastapi import HTTPException

from src.api import pipeline_executor
from src.domains.mgmt import public as mgmt_public

CFG = {"nodes": [{"id": "coding", "tag": "coding", "mode": "emit"}]}
CODE = "REPO_CREDENTIAL_INCOMPLETE"


def _run(monkeypatch, exc):
    """用最小配置跑一次 dispatch_node，守卫抛出 `exc`。"""
    def _fake_require(repo_key, label, user, force=False):
        raise exc

    monkeypatch.setattr(mgmt_public, "require_repo_credentials_complete", _fake_require)
    monkeypatch.setattr(pipeline_executor, "get_pipeline_config", lambda *a, **k: CFG)
    return asyncio.run(pipeline_executor.dispatch_node(
        "scene-1", "coding", "gitcode:owner/repo", "issue-1", 1, {}, user_id="7"))


def test_credential_incomplete_409_is_blocked(monkeypatch):
    exc = HTTPException(status_code=409, detail={"error_code": CODE, "missing": ["webhook"]})
    out = _run(monkeypatch, exc)
    assert out["status"] == "blocked", out
    assert out["error_code"] == CODE
    assert out["detail"]["missing"] == ["webhook"]


def test_other_http_failure_is_not_swallowed(monkeypatch):
    exc = HTTPException(status_code=409, detail={"error_code": "SOMETHING_ELSE"})
    with pytest.raises(HTTPException) as ei:
        _run(monkeypatch, exc)
    assert ei.value.detail == {"error_code": "SOMETHING_ELSE"}


def test_non_http_exception_is_not_swallowed(monkeypatch):
    with pytest.raises(RuntimeError):
        _run(monkeypatch, RuntimeError("upstream exploded"))
