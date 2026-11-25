# -*- coding: utf-8 -*-
"""Issue #4413 S1/S2/S3：OBS 失败可诊断性（结构化日志 + 分档 + 读三态）。

验证点：
  1. `classify_storage_status`：401/403→denied，404/NoSuchKey→missing，5xx/超时→upstream；
  2. `StorageError` 携带 op/key/status/errorCode/errorMessage/requestId/kind 且 `diagnostics()` 白名单；
  3. put/get 遇 403/404/500/网络异常：ERROR 日志含 `obs_op_failed op=… key=… status=… errorCode=… requestId=…`；
  4. `read_object` 三态 + `read_bytes` 兼容签名（None 且不抛）；
  5. `sanitize_error_text` 剔除 AK/SK/Signature/securityToken 并截断。
"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("OBS_PREFIX", "grape/test")

import pytest  # noqa: E402

from src.domains.runtime.storage import (  # noqa: E402
    StorageError,
    STORAGE_KIND_DENIED, STORAGE_KIND_ERROR, STORAGE_KIND_MISSING,
    STORAGE_KIND_OK, STORAGE_KIND_UPSTREAM,
    classify_storage_status, sanitize_error_text, storage_error_payload,
)
import src.domains.runtime.storage.obs as obs_mod  # noqa: E402

LOGGER = "devops-bot"


class FakeResp:
    """esdk-obs-python 响应对象的等价形状（属性 + 响应头）。"""

    def __init__(self, status, error_code="", error_message="", request_id="",
                 header=None, body=None):
        self.status = status
        self.errorCode = error_code
        self.errorMessage = error_message
        self.requestId = request_id
        self.header = header or []
        self.body = body


class FakeClient:
    def __init__(self, resp=None, exc=None):
        self.resp = resp
        self.exc = exc
        self.calls = []

    def _answer(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.exc is not None:
            raise self.exc
        return self.resp

    def putObject(self, *a, **k):
        return self._answer("putObject", *a, **k)

    def putFile(self, *a, **k):
        return self._answer("putFile", *a, **k)

    def getObject(self, *a, **k):
        return self._answer("getObject", *a, **k)

    def deleteObject(self, *a, **k):
        return self._answer("deleteObject", *a, **k)

    def copyObject(self, *a, **k):
        return self._answer("copyObject", *a, **k)


@pytest.fixture
def obs_storage(monkeypatch):
    """构造 ObsStorage，客户端换成 FakeClient（按用例注入响应/异常）。"""
    import src.kernel.config as _cfg
    monkeypatch.setattr(_cfg, "OBS_PREFIX", "grape/test")

    def _make(resp=None, exc=None):
        fake = FakeClient(resp=resp, exc=exc)
        monkeypatch.setattr(obs_mod, "ObsClient", lambda **kw: fake)
        return obs_mod.ObsStorage(endpoint="https://obs.cn-north-4.myhuaweicloud.com",
                                  bucket="obs-grape-dev-file", access_key="AK",
                                  secret_key="SK", prefix="grape/test")

    return _make


class TestClassify:
    @pytest.mark.parametrize("status,code,expected", [
        (401, "", STORAGE_KIND_DENIED),
        (403, "", STORAGE_KIND_DENIED),
        (403, "AccessDenied", STORAGE_KIND_DENIED),
        (404, "", STORAGE_KIND_MISSING),
        (403, "NoSuchKey", STORAGE_KIND_DENIED),   # 状态码优先：403 不是缺包
        (200, "NoSuchKey", STORAGE_KIND_MISSING),
        (500, "", STORAGE_KIND_UPSTREAM),
        (503, "ServiceUnavailable", STORAGE_KIND_UPSTREAM),
        (0, "", STORAGE_KIND_UPSTREAM),            # 无 HTTP 响应 = 网络/超时
        (None, "", STORAGE_KIND_UPSTREAM),
        (409, "", STORAGE_KIND_ERROR),
        (200, "", STORAGE_KIND_ERROR),
    ])
    def test_classification(self, status, code, expected):
        assert classify_storage_status(status, code) == expected


class TestStorageErrorContract:
    def test_fields_and_diagnostics(self):
        err = StorageError("put x failed", op="put", key="k", status=403,
                           error_code="AccessDenied", error_message="denied",
                           request_id="rid-1", kind=STORAGE_KIND_DENIED)
        diag = err.diagnostics()
        assert err.op == "put" and err.key == "k" and err.status == 403
        assert err.error_code == "AccessDenied" and err.request_id == "rid-1"
        assert err.kind == STORAGE_KIND_DENIED
        assert diag == {"op": "put", "status": 403, "kind": "denied",
                        "errorCode": "AccessDenied", "message": "denied",
                        "requestId": "rid-1"}

    def test_legacy_positional_construction_still_works(self):
        """存量 `StorageError("…")` 调用不改：首参仍是 message。"""
        err = StorageError("legacy message")
        assert str(err) == "legacy message"
        assert err.status == 0 and err.kind == ""

    def test_payload_is_none_for_plain_exception(self):
        assert storage_error_payload(RuntimeError("boom")) is None

    def test_payload_whitelist(self):
        err = StorageError("x", op="get", key="k", status=403,
                           error_code="AccessDenied", request_id="rid-2",
                           kind=STORAGE_KIND_DENIED)
        payload = storage_error_payload(err)
        assert payload is not None
        assert set(payload) == {"op", "status", "kind", "errorCode", "message", "requestId"}
        assert "key" not in payload


class TestWriteFailureDiagnostics:
    def test_put_403_logs_all_fields_and_raises_typed_error(self, obs_storage, caplog):
        s = obs_storage(FakeResp(403, "AccessDenied", "Access denied",
                                 header=[("x-obs-request-id", "rid-403")]))
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        with pytest.raises(StorageError) as ei:
            s.save_bytes("skills/custom/8/demo/demo.zip", b"zip-bytes")
        err = ei.value
        assert err.op == "put" and err.status == 403
        assert err.kind == STORAGE_KIND_DENIED
        assert err.error_code == "AccessDenied" and err.request_id == "rid-403"
        line = "\n".join(r.getMessage() for r in caplog.records if "obs_op_failed" in r.getMessage())
        for token in ("op=put", "key=skills/custom/8/demo/demo.zip", "status=403",
                      "kind=denied", "errorCode=AccessDenied", "requestId=rid-403"):
            assert token in line, f"{token} missing in: {line}"
        # ERROR 级（denied 属非预期失败）
        assert any(r.levelno == logging.ERROR and "obs_op_failed" in r.getMessage()
                   for r in caplog.records)

    def test_put_500_is_upstream(self, obs_storage, caplog):
        s = obs_storage(FakeResp(500, "InternalError", "boom", request_id="rid-500"))
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        with pytest.raises(StorageError) as ei:
            s.save_bytes("k", b"d")
        assert ei.value.kind == STORAGE_KIND_UPSTREAM and ei.value.status == 500

    def test_network_exception_is_upstream_with_request_id_empty(self, obs_storage, caplog):
        s = obs_storage(exc=ConnectionError("timed out"))
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        with pytest.raises(StorageError) as ei:
            s.save_bytes("k", b"d")
        err = ei.value
        assert err.kind == STORAGE_KIND_UPSTREAM and err.status == 0
        assert "timed out" in err.error_message
        assert any("obs_op_failed" in r.getMessage() and r.levelno == logging.ERROR
                   for r in caplog.records)

    def test_put_file_failure_keeps_same_contract(self, obs_storage):
        s = obs_storage(FakeResp(403, "AccessDenied", "no", request_id="rid-pf"))
        with pytest.raises(StorageError) as ei:
            s.save_stream("k", "/tmp/src")
        assert ei.value.op == "put_file" and ei.value.kind == STORAGE_KIND_DENIED


class TestReadTriState:
    def test_ok(self, obs_storage):
        s = obs_storage(FakeResp(200, body={"buffer": b"data"}))
        data, kind, detail = s.read_object("k")
        assert data == b"data" and kind == STORAGE_KIND_OK and detail is None
        assert s.read_bytes("k") == b"data"

    def test_missing_404(self, obs_storage, caplog):
        s = obs_storage(FakeResp(404, "NoSuchKey", "not found", request_id="rid-404"))
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        data, kind, detail = s.read_object("k")
        assert data is None and kind == STORAGE_KIND_MISSING
        assert detail["status"] == 404 and detail["requestId"] == "rid-404"
        # 兼容签名：bytes | None，不抛
        assert s.read_bytes("k") is None
        # 404 是存在性探针常态：不升 ERROR（避免刷屏），但字段仍可查
        assert not any(r.levelno == logging.ERROR and "obs_op_failed" in r.getMessage()
                       for r in caplog.records)

    def test_denied_403_not_missing(self, obs_storage, caplog):
        s = obs_storage(FakeResp(403, "AccessDenied", "denied", request_id="rid-d"))
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        data, kind, detail = s.read_object("k")
        assert data is None and kind == STORAGE_KIND_DENIED
        assert detail["errorCode"] == "AccessDenied" and detail["requestId"] == "rid-d"
        assert any(r.levelno == logging.ERROR and "obs_op_failed" in r.getMessage()
                   for r in caplog.records)

    def test_upstream_500_not_missing(self, obs_storage):
        s = obs_storage(FakeResp(503, "ServiceUnavailable", "busy", request_id="rid-u"))
        data, kind, detail = s.read_object("k")
        assert data is None and kind == STORAGE_KIND_UPSTREAM
        assert detail["status"] == 503

    def test_2xx_without_body_is_upstream_not_missing(self, obs_storage):
        """2xx 但无可读 body 不得当 missing（否则会误报缺包诱导重传）。"""
        s = obs_storage(FakeResp(200, body={}))
        data, kind, _detail = s.read_object("k")
        assert data is None and kind == STORAGE_KIND_UPSTREAM

    def test_network_exception_is_upstream(self, obs_storage):
        s = obs_storage(exc=TimeoutError("read timed out"))
        data, kind, detail = s.read_object("k")
        assert data is None and kind == STORAGE_KIND_UPSTREAM
        assert "timed out" in detail["message"]


class TestSanitize:
    def test_strips_credentials(self):
        text = ("AccessKey=FAKEAK4413EXAMPLE SecretKey=FAKESK4413PLACEHOLDER "
                "Signature=FAKESIG4413 securityToken=tok-xyz")
        out = sanitize_error_text(text)
        for secret in ("FAKEAK4413EXAMPLE", "FAKESK4413PLACEHOLDER", "FAKESIG4413", "tok-xyz"):
            assert secret not in out
        assert "AccessKey=***" in out

    def test_truncates(self):
        out = sanitize_error_text("x" * 1000, limit=50)
        assert len(out) <= 52 and out.endswith("…")

    def test_never_raises(self):
        assert sanitize_error_text(None) == ""
        assert isinstance(sanitize_error_text(123), str)