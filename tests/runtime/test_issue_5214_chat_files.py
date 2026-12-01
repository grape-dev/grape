"""Issue #5214 — chat 文件附件（至少 .xlsx）上传/解析/读取回归。

覆盖：
  1. ChatMessage 保留 file_data 字段（pydantic 不丢字段）
  2. _parse_chat_file_items：合法 / 超限 / 不支持类型 / 非法 base64
  3. _save_chat_files 落盘 + _build_file_markers
  4. _understand_files：xlsx 内容（sheet/cell）注入 prompt；解析失败结构化错误
  5. GET /api/chat/file/{conv_id}/{filename} 回读；路径/扩展名非法 400
"""
import base64
import io
import json
import os
import shutil
import uuid

import pytest

from src.api.main import app
from src.domains.runtime.routes.chat import (
    ChatMessage,
    CHAT_FILE_MAX_BYTES,
    _build_file_markers,
    _parse_chat_file_items,
    _save_chat_files,
    _understand_files,
    serve_chat_file,
)


def _xlsx_bytes() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "销售表"
    ws.append(["产品", "数量"])
    ws.append(["苹果", 3])
    ws.append(["香蕉", 5])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _file_data(name="sales.xlsx", raw=None):
    raw = raw if raw is not None else _xlsx_bytes()
    return json.dumps([{
        "name": name,
        "data": "data:application/vnd.openxmlformats-officedocument.spreadsheetml.sheet;base64,"
                + base64.b64encode(raw).decode(),
    }])


def _conv_id():
    return "cfile5214-" + uuid.uuid4().hex[:8]


def test_chat_message_keeps_file_data_field():
    data = _file_data()
    msg = ChatMessage(message="看下附件", file_data=data)
    assert msg.file_data == data


def test_parse_file_items_valid_and_too_large():
    items = _parse_chat_file_items(_file_data())
    assert len(items) == 1
    assert items[0]["ext"] == ".xlsx"
    assert items[0]["error"] is None
    assert items[0]["raw"]

    big = json.dumps([{"name": "big.xlsx",
                       "data": base64.b64encode(b"x" * (CHAT_FILE_MAX_BYTES + 1)).decode()}])
    rec = _parse_chat_file_items(big)[0]
    assert rec["error"]["code"] == "file_too_large"


def test_parse_file_items_unsupported_type_and_bad_base64():
    unsupported = json.dumps([{"name": "a.exe", "data": base64.b64encode(b"x").decode()}])
    assert _parse_chat_file_items(unsupported)[0]["error"]["code"] == "unsupported_file_type"
    bad = json.dumps([{"name": "a.xlsx", "data": "not-base64!!"}])
    assert _parse_chat_file_items(bad)[0]["error"]["code"] == "invalid_file_base64"


def test_save_files_and_markers():
    conv_id = _conv_id()
    try:
        saved = _save_chat_files(_file_data(), conv_id)
        assert len(saved) == 1
        assert saved[0]["url"] == f"/api/chat/file/{conv_id}/{saved[0]['filename']}"
        path = os.path.join("data", "chat_files", conv_id, saved[0]["filename"])
        assert os.path.isfile(path)
        marker = _build_file_markers(saved)
        assert f"[chat_file:{saved[0]['url']}:{saved[0]['name']}]" in marker
    finally:
        shutil.rmtree(os.path.join("data", "chat_files", conv_id), ignore_errors=True)


def test_save_files_rejects_invalid_conv_id():
    assert _save_chat_files(_file_data(), "../evil") == []


def test_understand_files_injects_xlsx_content():
    text = _understand_files(_file_data())
    assert "销售表" in text
    assert "苹果" in text
    assert "香蕉" in text
    assert "请基于以上文件内容回答用户问题" in text


def test_understand_files_reports_structured_error():
    unsupported = json.dumps([{"name": "a.exe", "data": base64.b64encode(b"x").decode()}])
    text = _understand_files(unsupported)
    assert "unsupported_file_type" in text
    assert "解析失败" in text


def test_understand_files_parse_failure_is_structured():
    corrupted = json.dumps([{"name": "broken.xlsx",
                             "data": base64.b64encode(b"not-a-zip").decode()}])
    text = _understand_files(corrupted)
    assert "file_parse_failed" in text


def test_serve_file_endpoint_roundtrip():
    from fastapi.testclient import TestClient

    conv_id = _conv_id()
    try:
        saved = _save_chat_files(_file_data(), conv_id)
        url = saved[0]["url"]
        client = TestClient(app)
        r = client.get(url)
        assert r.status_code == 200, r.text
        assert r.content == _xlsx_bytes()

        from fastapi import HTTPException
        for bad_conv, bad_name in (("../evil", "x.xlsx"), (conv_id, "x.exe")):
            with pytest.raises(HTTPException) as exc:
                serve_chat_file(bad_conv, bad_name)
            assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            serve_chat_file(conv_id, "missing.xlsx")
        assert exc.value.status_code == 404
    finally:
        shutil.rmtree(os.path.join("data", "chat_files", conv_id), ignore_errors=True)