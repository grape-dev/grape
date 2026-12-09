"""Issue #5214 — chat 文件附件（至少 .xlsx）上传/解析/读取回归。

MR !3138 第 1 轮整改后口径（A5/A9/C1）：
  1. ChatMessage 保留 file_data 字段（pydantic 不丢字段）
  2. _parse_chat_file_items：合法 / 超限 / 不支持类型 / 非法 base64
  3. _save_chat_files 经存储抽象写入（A5）：返回对象 key，本地 LocalStorage
     显式降级；marker 只含 URL（不携带本地磁盘路径）
  4. _understand_files：xlsx 内容注入 prompt；解析失败结构化错误
  5. GET /api/chat/file/{conv_id}/{filename} 回读（A9 鉴权 + 会话归属）：
     无凭据 → 401；他人会话 → 403；路径/扩展名非法 → 400；缺失 → 404
  6. C1：落盘对象为 AES-GCM 密文（ENC1 前缀、非明文 zip），读回自动解密
"""
import base64
import io
import json
import os
import shutil
import uuid

import pytest

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.routes.chat import ChatMessage
from src.domains.runtime.routes import chat_files
from src.domains.runtime.routes.chat_files import (
    CHAT_FILE_MAX_BYTES,
    CHAT_FILE_STORAGE_DIR,
    _build_file_markers,
    _parse_chat_file_items,
    _save_chat_files,
    _understand_files,
    chat_file_key,
    get_chat_file_storage,
)

UID = 99051
OWNER_UID = 99052


@pytest.fixture(autouse=True)
def _auth_override():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": "cf_tester"}
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _clean_state():
    yield
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "DELETE FROM chat_conversations WHERE user_id IN (?, ?)", (UID, OWNER_UID))
        db.commit()
    shutil.rmtree(CHAT_FILE_STORAGE_DIR, ignore_errors=True)
    chat_files.reset_chat_file_enc_key()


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


def _ensure_conversation(conv_id: str, user_id: int) -> None:
    """直接插行固定 conv_id（create_conversation 自生成 id，不适合本测试）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT INTO chat_conversations (id, user_id) VALUES (?, ?)",
            (conv_id, user_id))
        db.commit()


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


def test_save_files_via_storage_abstraction_and_key_markers():
    conv_id = _conv_id()
    saved = _save_chat_files(_file_data(), conv_id)
    assert len(saved) == 1
    # A5：记录携带对象 key（非本地路径）；URL 仍由 conv_id+filename 确定
    assert saved[0]["key"] == chat_file_key(conv_id, saved[0]["filename"])
    assert saved[0]["url"] == f"/api/chat/file/{conv_id}/{saved[0]['filename']}"
    # 存储抽象可读回（本地 LocalStorage 显式降级形态）
    storage = get_chat_file_storage()
    assert storage.backend_name() == "local"
    assert storage.exists(saved[0]["key"])
    marker = _build_file_markers(saved)
    assert f"[chat_file:{saved[0]['url']}:{saved[0]['name']}]" in marker
    # marker 不携带本地磁盘路径
    assert CHAT_FILE_STORAGE_DIR not in marker and "/root/" not in marker


def test_save_files_rejects_invalid_conv_id():
    assert _save_chat_files(_file_data(), "../evil") == []


def test_save_failure_returns_structured_error_marker():
    conv_id = _conv_id()
    from unittest.mock import patch
    with patch.object(chat_files, "get_chat_file_storage") as _gs:
        _gs.return_value.backend_name.return_value = "obs"
        _gs.return_value.save_bytes.side_effect = RuntimeError("obs 503")
        saved = _save_chat_files(_file_data(), conv_id)
    assert len(saved) == 1
    assert saved[0]["error"]["code"] == "file_save_failed"
    marker = _build_file_markers(saved)
    assert "[chat_file_error:" in marker and "file_save_failed" in marker



def test_saved_object_is_encrypted_at_rest():
    conv_id = _conv_id()
    saved = _save_chat_files(_file_data(), conv_id)
    assert len(saved) == 1
    local_path = os.path.join(CHAT_FILE_STORAGE_DIR, *saved[0]["key"].split("/"))
    assert os.path.isfile(local_path)
    with open(local_path, "rb") as f:
        blob = f.read()
    # C1：AES-GCM 密文（ENC1 前缀），非明文 xlsx zip（PK 头）
    assert blob.startswith(b"ENC1")
    assert not blob.startswith(b"PK")


def test_enc_key_survives_process_restart_roundtrip(monkeypatch):
    """C1 第 4 轮：重启复现——清进程内 key 缓存 + 重新 _load_enc_key，
    回读同一把 .enc_key，旧附件仍可解密读回。"""
    monkeypatch.delenv("GRAPE_CHAT_FILE_ENC_KEY", raising=False)
    chat_files.reset_chat_file_enc_key()
    conv_id = _conv_id()
    _ensure_conversation(conv_id, UID)
    raw = _xlsx_bytes()
    saved = _save_chat_files(_file_data(raw=raw), conv_id)

    key_path = os.path.join(CHAT_FILE_STORAGE_DIR, ".enc_key")
    assert os.path.isfile(key_path)
    key_before = chat_files._load_enc_key()
    assert key_before is not None and len(key_before) == 32

    # 模拟重启：进程内缓存清空，重新走 _load_enc_key（应回读而非重新生成）
    chat_files.reset_chat_file_enc_key()
    key_after = chat_files._load_enc_key()
    assert key_after == key_before
    with open(key_path, "rb") as f:
        assert f.read() == key_before

    # 旧附件仍可解密读回
    from fastapi.testclient import TestClient
    client = TestClient(app)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": "owner"}
    r = client.get(saved[0]["url"])
    assert r.status_code == 200, r.text[:200]
    assert r.content == raw


def test_enc_key_corrupt_file_raises_encryption_unavailable(monkeypatch):
    """C1 第 4 轮：.enc_key 损坏（长度≠32）→ 统一 EncryptionUnavailable 错型。"""
    monkeypatch.delenv("GRAPE_CHAT_FILE_ENC_KEY", raising=False)
    os.makedirs(CHAT_FILE_STORAGE_DIR, exist_ok=True)
    key_path = os.path.join(CHAT_FILE_STORAGE_DIR, ".enc_key")
    with open(key_path, "wb") as f:
        f.write(b"short-corrupt")
    chat_files.reset_chat_file_enc_key()
    with pytest.raises(chat_files.EncryptionUnavailable):
        chat_files._load_enc_key()
    shutil.rmtree(CHAT_FILE_STORAGE_DIR, ignore_errors=True)
    chat_files.reset_chat_file_enc_key()


def test_obs_backend_without_env_key_writes_no_local_key_file(monkeypatch):
    """C1 第 4 轮：OBS 后端缺 env key → 提前返回，不写本地 .enc_key
    （旧实现会落到 f.write(None) 的 TypeError 错型）。"""
    monkeypatch.delenv("GRAPE_CHAT_FILE_ENC_KEY", raising=False)
    from unittest.mock import patch
    with patch("src.domains.runtime.storage.get_storage", return_value=object()):
        chat_files.reset_chat_file_enc_key()
        key = chat_files._load_enc_key()
    assert key is None
    assert not os.path.exists(os.path.join(CHAT_FILE_STORAGE_DIR, ".enc_key"))
    chat_files.reset_chat_file_enc_key()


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


def test_serve_file_endpoint_roundtrip_with_auth():
    from fastapi.testclient import TestClient
    client = TestClient(app)
    conv_id = _conv_id()
    _ensure_conversation(conv_id, UID)
    # 确定性：raw 只生成一次，保存与断言共用同一份（避免 zip 时间戳导致读回比对漂移）
    raw = _xlsx_bytes()
    saved = _save_chat_files(_file_data(raw=raw), conv_id)
    url = saved[0]["url"]

    # A9：无凭据 → 401
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    r = client.get(url)
    assert r.status_code == 401, (r.status_code, r.text[:200])

    # 属主 → 200 + C1 解密 roundtrip
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": "owner"}
    r = client.get(url)
    assert r.status_code == 200, r.text
    assert r.content == raw
    assert "max-age" in r.headers.get("Cache-Control", "")


def test_serve_file_rejects_other_owner():
    from fastapi.testclient import TestClient
    client = TestClient(app)
    conv_id = _conv_id()
    _ensure_conversation(conv_id, OWNER_UID)
    saved = _save_chat_files(_file_data(), conv_id)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": "attacker"}
    r = client.get(saved[0]["url"])
    assert r.status_code == 403, (r.status_code, r.text[:200])


def test_serve_file_bad_path_and_missing():
    from fastapi.testclient import TestClient
    client = TestClient(app)
    conv_id = _conv_id()
    _ensure_conversation(conv_id, UID)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": UID, "username": "owner"}
    # 路径穿越被 httpx 在 HTTP 层归一化（../evil/x.xlsx → /api/chat/evil/... 404 无路由），
    # 400 分支用直接函数调用覆盖（与原第 1 轮测试口径一致）
    from fastapi import HTTPException
    from src.domains.runtime.routes.chat_files import serve_chat_file
    owner = {"id": UID, "username": "owner"}
    for bad_conv, bad_name in (("../evil", "x.xlsx"), (conv_id, "x.exe")):
        with pytest.raises(HTTPException) as exc:
            serve_chat_file(bad_conv, bad_name, user=owner)
        assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        serve_chat_file(conv_id, "missing.xlsx", user=owner)
    assert exc.value.status_code == 404
    r = client.get(f"/api/chat/file/{conv_id}/missing.xlsx")
    assert r.status_code == 404
    # 会话不存在 → 404（不暴露他人会话存在性）
    r = client.get(f"/api/chat/file/{_conv_id()}/missing.xlsx")
    assert r.status_code == 404
