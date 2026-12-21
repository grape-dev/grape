"""Issue #7632 A14：失败响应的兼容契约（默认旧形 200，fail-closed 显式开启）。

架构守护 A14 要求既有端点的响应语义变更默认兼容（同仓先例 #7056）。因此：

- 默认：失败返回 200 + ``status=error``（既有调用方行为不变），并带增量字段
  ``degraded=true`` / ``degraded_reason=error_body_legacy``；
- 显式 fail-closed：``?strict_error_body=1`` 或请求头 ``X-Grape-Error-Contract: strict``
  → 抛 403/409/429/502/503（Web 控制台与按状态码分流的调用方走这条）。
"""
import types

import pytest
from fastapi import HTTPException


def _req(q=None, headers=None):
    return types.SimpleNamespace(query_params=q or {}, headers=headers or {})


def _boom(**kw):
    raise HTTPException(403, detail={"error_code": "REPO_CLAIM_FORBIDDEN",
                                     "message": "认领需要仓库管理员权限",
                                     "repo_key": "gitcode:a/b"})


def test_default_is_legacy_200_with_status_error():
    """默认（不带任何开关）保持旧形：既有调用方不受影响。"""
    from src.domains.mgmt.routes import repos as R
    _w = R._error_body_contract(_boom)
    resp = _w(request=_req())
    assert resp.status_code == 200
    import json
    body = json.loads(resp.body)
    assert body["status"] == "error"
    assert body["error_code"] == "REPO_CLAIM_FORBIDDEN"
    assert body["legacy_status_code"] == 403
    assert body["degraded"] is True
    assert body["degraded_reason"] == "error_body_legacy"


@pytest.mark.parametrize("q", [{"strict_error_body": "1"}, {"strict_error_body": "true"},
                               {"strict_error_body": "yes"}])
def test_query_flag_opts_into_fail_closed(q):
    from src.domains.mgmt.routes import repos as R
    _w = R._error_body_contract(_boom)
    with pytest.raises(HTTPException) as ei:
        _w(request=_req(q))
    assert ei.value.status_code == 403


def test_header_opts_into_fail_closed():
    from src.domains.mgmt.routes import repos as R
    _w = R._error_body_contract(_boom)
    with pytest.raises(HTTPException) as ei:
        _w(request=_req(headers={"x-grape-error-contract": "strict"}))
    assert ei.value.status_code == 403


@pytest.mark.parametrize("val", ["0", "false", "", "no"])
def test_other_values_stay_legacy(val):
    from src.domains.mgmt.routes import repos as R
    _w = R._error_body_contract(_boom)
    assert _w(request=_req({"strict_error_body": val})).status_code == 200


def test_success_path_untouched():
    from src.domains.mgmt.routes import repos as R

    def _ok(**kw):
        return {"status": "ok"}

    _w = R._error_body_contract(_ok)
    assert _w(request=_req({"strict_error_body": "1"})) == {"status": "ok"}


def _raise403(*a, **kw):
    raise HTTPException(403, detail={"code": 403, "error_code": "REPO_HOSTED_BY_OTHER",
                                     "message": "该仓库已由他人托管", "repo_key": "gitcode:a/b"})


def _patch_host(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    monkeypatch.setattr(R, "_host_owner_conflict", _raise403)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    return R


def test_host_endpoint_default_returns_legacy_200(monkeypatch):
    """经真实端点：默认是旧形 200（A14 默认兼容，CS8-03 要求走端点而非私有装饰器）。"""
    from src.domains.mgmt.routes.repos import RepoAction
    R = _patch_host(monkeypatch)
    resp = R.host_repo(body=RepoAction(full_name="a/b"),
                       user={"id": "u-a", "username": "u-a"},
                       request=_req(), provider="gitcode")
    assert resp.status_code == 200
    import json
    body = json.loads(resp.body)
    assert body["status"] == "error" and body["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_host_endpoint_strict_is_4xx(monkeypatch):
    from src.domains.mgmt.routes.repos import RepoAction
    R = _patch_host(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        R.host_repo(body=RepoAction(full_name="a/b"),
                    user={"id": "u-a", "username": "u-a"},
                    request=_req({"strict_error_body": "1"}), provider="gitcode")
    assert ei.value.status_code == 403


def _patch_repair(monkeypatch):
    """备好走到归属闸门所需的最小环境：有 token、未注册仓、访问校验 403。"""
    from src.domains.mgmt.routes import repos as R
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **kw: "tok")
    monkeypatch.setattr("src.api.deps.check_repo_access", _raise403)
    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists", lambda rk: True)
    return R


def test_repair_endpoint_strict_is_4xx(monkeypatch):
    """经真实端点：strict 下 repair 的失败必须是 403 + error_code（复审 CS8-03）。"""
    R = _patch_repair(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("a", "b", provider="gitcode",
                      user={"id": "u-a", "username": "u-a"},
                      request=_req({"strict_error_body": "1"}))
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_repair_endpoint_default_is_legacy_200(monkeypatch):
    """同一端点默认仍是旧形 200 + status=error（A14 默认兼容）。"""
    import json
    R = _patch_repair(monkeypatch)
    resp = R.repair_host("a", "b", provider="gitcode",
                         user={"id": "u-a", "username": "u-a"}, request=_req())
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["status"] == "error"
    assert body["error_code"] == "REPO_HOSTED_BY_OTHER"
    assert body["legacy_status_code"] == 403
    assert body["degraded"] is True


def test_legacy_body_keeps_every_detail_field():
    """复审 CS2-05：旧形出口不能按白名单丢字段（host_status/retry_after/guidance）。"""
    from src.domains.mgmt.routes import repos as R
    import json

    def _rich(**kw):
        raise HTTPException(429, detail={
            "code": 429, "error_code": "RATE_LIMITED", "message": "上游限流",
            "retryable": True, "retry_after": 42, "host_status": "webhook_pending",
            "guidance": "请稍后重试", "missing": ["hook"],
        })

    resp = R._error_body_contract(_rich)(request=_req())
    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert body["retry_after"] == 42
    assert body["host_status"] == "webhook_pending"
    assert body["guidance"] == "请稍后重试"
    assert body["legacy_status_code"] == 429
