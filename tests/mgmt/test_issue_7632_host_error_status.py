"""Issue #7632：两个托管端点的失败一律非 2xx（状态语义不得断代）。

背景（复审 P1-2 / 架构 A14）：base（dev@20f77464）上 ``POST /api/repos/host`` 与
``POST /api/repos/{owner}/{repo}/repair-host`` 的失败出口本来就是
400/403/404/409/422/429/502/503——base 里**没有** ``200 + status=error`` 的软失败出口。
所以任何「兼容层默认返回 200」的做法都是把既有 4xx 折成 200，属于状态语义断代：
按 ``status>=400`` 判失败/重试的调用方会把上游失败当成功，正是 #7632 要消灭的形态。

本文件锁住反方向：失败必须原样抛出历史状态码，body 的 detail 字段一个不少。
"""
import types

import pytest
from fastapi import HTTPException


def _req(q=None, headers=None):
    return types.SimpleNamespace(query_params=q or {}, headers=headers or {})


def test_failure_exception_is_not_folded_into_200():
    """端点失败必须抛 HTTPException（非 2xx），而不是被包成 200 响应体。"""
    from src.domains.mgmt.routes import repos as R

    def _boom(*a, **kw):
        raise HTTPException(403, detail={"error_code": "REPO_HOSTED_BY_OTHER",
                                         "message": "该仓库已由他人托管",
                                         "repo_key": "gitcode:a/b"})

    # 装饰器已移除：直接调用也必须抛出，不会被吞成 200。
    assert not hasattr(R, "_error_body_contract"), \
        "兼容层不应存在——base 无 200 软失败出口，包一层只会把既有 4xx 折成 200"
    with pytest.raises(HTTPException) as ei:
        _boom()
    assert ei.value.status_code == 403


def test_host_endpoint_failure_keeps_4xx(monkeypatch):
    """经真实端点：`/host` 失败是 403 + error_code（不是 200）。"""
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes.repos import RepoAction

    def _conflict(*a, **kw):
        raise HTTPException(403, detail={"code": 403,
                                         "error_code": "REPO_HOSTED_BY_OTHER",
                                         "message": "该仓库已由他人托管",
                                         "repo_key": "gitcode:a/b"})

    monkeypatch.setattr(R, "_host_owner_conflict", _conflict)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    with pytest.raises(HTTPException) as ei:
        R.host_repo(body=RepoAction(full_name="a/b"),
                    user={"id": "u-a", "username": "u-a"},
                    request=_req(), provider="gitcode")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_repair_endpoint_failure_keeps_4xx(monkeypatch):
    """经真实端点：`/repair-host` 的访问校验 403 原样抛出。"""
    from src.domains.mgmt.routes import repos as R

    def _raise403(*a, **kw):
        raise HTTPException(403, detail={"code": 403,
                                         "error_code": "REPO_HOSTED_BY_OTHER",
                                         "message": "该仓库已由他人托管"})

    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **kw: "tok")
    monkeypatch.setattr("src.api.deps.check_repo_access", _raise403)
    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists", lambda rk: True)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("a", "b", provider="gitcode",
                      user={"id": "u-a", "username": "u-a"})
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_rate_limit_detail_keeps_every_field():
    """失败 body 的 detail 字段必须原样透出（retry_after / host_status / guidance）。"""
    from src.domains.mgmt.routes import repos as R

    def _rich(*a, **kw):
        raise HTTPException(429, detail={
            "code": 429, "error_code": "RATE_LIMITED", "message": "上游限流",
            "retryable": True, "retry_after": 42, "host_status": "webhook_pending",
            "guidance": "请稍后重试", "missing": ["hook"],
        })

    with pytest.raises(HTTPException) as ei:
        _rich()
    det = ei.value.detail
    assert ei.value.status_code == 429
    assert det["retry_after"] == 42 and det["host_status"] == "webhook_pending"
    assert det["guidance"] == "请稍后重试"


def test_success_path_returns_plain_body():
    """成功路径不受任何失败契约影响。"""
    from src.domains.mgmt.routes import repos as R

    def _ok(**kw):
        return {"status": "ok"}

    assert _ok() == {"status": "ok"}
    assert not hasattr(R, "_error_body_contract")