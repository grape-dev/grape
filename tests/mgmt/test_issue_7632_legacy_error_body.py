"""Issue #7632 F2：`?legacy_error_body=1` 把失败响应还原成旧形 200（契约兼容出口）。"""
import types

import pytest
from fastapi import HTTPException


def _req(q):
    return types.SimpleNamespace(query_params=q)


def _boom(**kw):
    raise HTTPException(403, detail={"error_code": "REPO_CLAIM_FORBIDDEN",
                                     "message": "认领需要仓库管理员权限",
                                     "repo_key": "gitcode:a/b"})


def test_legacy_flag_restores_200_with_status_error():
    from src.domains.mgmt.routes import repos as R
    _w = R._legacy_error_body_compat(_boom)
    resp = _w(request=_req({"legacy_error_body": "1"}))
    assert resp.status_code == 200
    import json
    body = json.loads(resp.body)
    assert body["status"] == "error"
    assert body["error_code"] == "REPO_CLAIM_FORBIDDEN"
    assert body["legacy_status_code"] == 403


def test_without_flag_keeps_new_contract():
    from src.domains.mgmt.routes import repos as R
    _w = R._legacy_error_body_compat(_boom)
    with pytest.raises(HTTPException) as ei:
        _w(request=_req({}))
    assert ei.value.status_code == 403


@pytest.mark.parametrize("val", ["0", "false", "", "no"])
def test_other_values_keep_new_contract(val):
    from src.domains.mgmt.routes import repos as R
    _w = R._legacy_error_body_compat(_boom)
    with pytest.raises(HTTPException):
        _w(request=_req({"legacy_error_body": val}))


def test_success_path_untouched():
    from src.domains.mgmt.routes import repos as R

    def _ok(**kw):
        return {"status": "ok"}

    _w = R._legacy_error_body_compat(_ok)
    assert _w(request=_req({"legacy_error_body": "1"})) == {"status": "ok"}