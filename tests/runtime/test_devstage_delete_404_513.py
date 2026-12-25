import json
from unittest.mock import patch

import pytest

from src.domains.mgmt.routes import devstage as ds_route
from src.domains.runtime.im import devstage_client as ds_client
from src.domains.runtime.im.devstage_client import DevStageError

MISSING_ID = "does-not-exist-xyz"
UPSTREAM_NOT_FOUND_CODE = "HD.97420111"


def _make_user():
    return {"username": "test_user", "id": 1}


def _mock_ak_sk():
    return ("AKTEST", "SKTEST")



@pytest.mark.atomic
@patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
@patch.object(ds_route, "_delete_env")
@patch.object(ds_route, "_list_envs")
def test_delete_missing_environment_is_404(mock_list, mock_delete, mock_aksk):
    from fastapi import HTTPException
    mock_list.return_value = [
        {"id": "env-1", "name": "env-one", "status": "cde.0004"},
    ]
    with pytest.raises(HTTPException) as exc_info:
        ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
    assert exc_info.value.status_code == 404
    detail = exc_info.value.detail
    assert detail["code"] == 404
    assert "message" in detail and detail["message"]
    assert "HD." not in json.dumps(detail)
    mock_delete.assert_not_called()



class TestDeleteEnvironmentNotFound:

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_missing_id_in_list_maps_404(self, mock_list, mock_delete, mock_aksk):
        from fastapi import HTTPException
        mock_list.return_value = [
            {"id": "env-1", "name": "env-one", "status": "cde.0004"},
        ]
        with pytest.raises(HTTPException) as exc_info:
            ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
        assert exc_info.value.status_code == 404
        detail = exc_info.value.detail
        assert detail["code"] == 404
        assert "message" in detail and detail["message"]
        assert "HD." not in json.dumps(detail)
        mock_delete.assert_not_called()

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_empty_list_maps_404(self, mock_list, mock_delete, mock_aksk):
        from fastapi import HTTPException
        mock_list.return_value = []
        with pytest.raises(HTTPException) as exc_info:
            ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail["code"] == 404
        mock_delete.assert_not_called()

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_upstream_not_found_code_maps_404(self, mock_list, mock_delete, mock_aksk):
        from fastapi import HTTPException
        mock_list.side_effect = DevStageError("NETWORK", "Network error: boom")
        mock_delete.side_effect = DevStageError(
            UPSTREAM_NOT_FOUND_CODE, "parameter invalid: devstage_id not found",
            not_found=True)
        with pytest.raises(HTTPException) as exc_info:
            ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
        assert exc_info.value.status_code == 404
        detail = exc_info.value.detail
        assert detail["code"] == 404
        assert "HD." not in json.dumps(detail)
        mock_delete.assert_called_once()



class TestDeleteEnvironmentUpstreamFailure:

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_upstream_real_failure_keeps_502(self, mock_list, mock_delete, mock_aksk):
        from fastapi import HTTPException
        mock_list.side_effect = DevStageError("NETWORK", "Network error: boom")
        mock_delete.side_effect = DevStageError("NETWORK", "Network error: boom")
        with pytest.raises(HTTPException) as exc_info:
            ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
        assert exc_info.value.status_code == 502
        assert exc_info.value.detail["code"] == "NETWORK"

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_upstream_other_error_code_keeps_502(self, mock_list, mock_delete, mock_aksk):
        from fastapi import HTTPException
        mock_list.side_effect = DevStageError("NETWORK", "Network error: boom")
        mock_delete.side_effect = DevStageError("HD.974xxxxx", "quota exceeded")
        with pytest.raises(HTTPException) as exc_info:
            ds_route.delete_environment(devstage_id=MISSING_ID, user=_make_user())
        assert exc_info.value.status_code == 502
        assert exc_info.value.detail["code"] == "HD.974xxxxx"

    @patch.object(ds_route, "_get_ak_sk", return_value=_mock_ak_sk())
    @patch.object(ds_route, "_delete_env")
    @patch.object(ds_route, "_list_envs")
    def test_existing_environment_delete_unaffected(self, mock_list, mock_delete, mock_aksk):
        mock_list.return_value = [
            {"id": "env-1", "name": "env-one", "status": "cde.0004"},
        ]
        mock_delete.return_value = {"result": "ok"}
        result = ds_route.delete_environment(devstage_id="env-1", user=_make_user())
        assert result == {"result": "ok"}
        mock_delete.assert_called_once()



class TestClientRequestClassification:

    def _patch_urlopen(self, raw_response):
        import urllib.request
        import io

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return self._payload.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return patch.object(
            urllib.request, "urlopen",
            return_value=_FakeResp(json.dumps(raw_response)))

    def test_upstream_not_found_error_code_flagged(self):
        with self._patch_urlopen({"error_code": UPSTREAM_NOT_FOUND_CODE,
                                  "error_msg": "parameter invalid"}):
            with pytest.raises(DevStageError) as exc_info:
                ds_client._request("DELETE", "/open-api-public/v1/devenvs/xxx", "AK", "SK")
        assert exc_info.value.not_found is True
        assert exc_info.value.code == UPSTREAM_NOT_FOUND_CODE

    def test_other_error_code_not_flagged(self):
        with self._patch_urlopen({"error_code": "HD.974xxxxx",
                                  "error_msg": "quota exceeded"}):
            with pytest.raises(DevStageError) as exc_info:
                ds_client._request("DELETE", "/open-api-public/v1/devenvs/xxx", "AK", "SK")
        assert exc_info.value.not_found is False

    def test_success_no_flag(self):
        with self._patch_urlopen({"error_code": "0000", "result": {"ok": True}}):
            r = ds_client._request("DELETE", "/open-api-public/v1/devenvs/xxx", "AK", "SK")
        assert r == {"ok": True}

    def test_network_error_not_flagged(self):
        import urllib.error
        import urllib.request
        with patch.object(urllib.request, "urlopen",
                          side_effect=urllib.error.URLError("conn refused")):
            with pytest.raises(DevStageError) as exc_info:
                ds_client._request("DELETE", "/open-api-public/v1/devenvs/xxx", "AK", "SK")
        assert exc_info.value.not_found is False
        assert exc_info.value.code == "NETWORK"

    def test_devstage_error_default_not_found_false(self):
        e = DevStageError("HD.97420111", "parameter invalid")
        assert e.not_found is False

    def test_error_code_variants_not_flagged(self):
        import email.message
        import urllib.error
        import urllib.request
        err = urllib.error.HTTPError(
            url="https://devstation.myhuaweicloud.com/x", code=500,
            msg="Internal Server Error", hdrs=email.message.Message(), fp=None)
        with patch.object(urllib.request, "urlopen", side_effect=err):
            with pytest.raises(DevStageError) as exc_info:
                ds_client._request("DELETE", "/open-api-public/v1/devenvs/xxx", "AK", "SK")
        assert exc_info.value.not_found is False
