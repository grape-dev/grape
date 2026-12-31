import base64
import hashlib
import json
import os
import re
import threading
import time as _time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log

router = APIRouter(tags=["chat"])

CHAT_FILE_MAX_BYTES = int(os.environ.get("GRAPE_CHAT_FILE_MAX_BYTES") or 5 * 1024 * 1024)
CHAT_FILE_MAX_COUNT = int(os.environ.get("GRAPE_CHAT_FILE_MAX_COUNT") or 5)
CHAT_XLSX_MAX_ROWS = int(os.environ.get("GRAPE_CHAT_XLSX_MAX_ROWS") or 200)
CHAT_XLSX_MAX_COLS = int(os.environ.get("GRAPE_CHAT_XLSX_MAX_COLS") or 30)
CHAT_TEXT_MAX_CHARS = int(os.environ.get("GRAPE_CHAT_TEXT_MAX_CHARS") or 8000)
CHAT_FILE_CACHE_MAX_AGE = int(os.environ.get("GRAPE_CHAT_FILE_CACHE_MAX_AGE") or 86400)

CHAT_FILE_ALLOWED_EXTS = (".xlsx", ".xlsm", ".csv", ".txt", ".md", ".json")
_CHAT_FILE_MIME = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".csv": "text/csv",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json",
}

_RE_CONV_ID = re.compile(r"^[a-zA-Z0-9_\-]+$")
_RE_FILE_NAME = re.compile(r"^[a-zA-Z0-9_\-]+\.(xlsx|xlsm|csv|txt|md|json)$")



def _grape_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))


CHAT_FILE_STORAGE_DIR = os.path.abspath(
    os.environ.get("GRAPE_CHAT_FILE_STORAGE_DIR")
    or os.path.join(_grape_root(), "data", "chat_files"))


def get_chat_file_storage():
    from src.domains.runtime.storage import get_storage
    from src.domains.runtime.storage.local import LocalStorage
    base = get_storage()
    if base is not None:
        return base
    log.info(f"chat file storage: local fallback (dir={CHAT_FILE_STORAGE_DIR})")
    return LocalStorage(CHAT_FILE_STORAGE_DIR)


def chat_file_key(conv_id: str, filename: str) -> str:
    return f"chat_files/{conv_id}/{filename}"



_ENC_MAGIC = b"ENC1"
_ENC_LOCK = threading.Lock()
_enc_key = None
_enc_key_state = "unset"
_enc_key_reason = ""
_enc_key_error = None
_enc_selfcheck_logged = False
_enc_reject_logged = False
_ENC_KEY_ENV = "GRAPE_CHAT_FILE_ENC_KEY"
_ENC_KEY_INVALID_REASONS = ("decode_failed", "illegal_char", "length_mismatch")


def _enc_generation_command() -> str:
    return "python3 -c \"import os,base64;print(base64.b64encode(os.urandom(32)).decode())\""


def _enc_key_fingerprint(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


def _enc_key_guidance(reason: str) -> str:
    return (
        f"chat file encryption key issue ({reason}): set {_ENC_KEY_ENV} in `/etc/grape/grape.env` "
        "(file mode 0600) to 64 hex characters or standard base64 of 32 bytes "
        "(urlsafe base64 containing '-' or '_' is rejected). Generate with: "
        + _enc_generation_command()
        + ". All processes (mgmt/worker/legacy) and all instances sharing OBS storage must use the same key; "
        "configuration changes take effect after restart. "
        f"MissingEnv={_ENC_KEY_ENV}"
    )


def _parse_enc_key(raw: str) -> tuple[bytes | None, str]:
    if "-" in raw or "_" in raw:
        return None, "illegal_char"
    if len(raw) == 64:
        try:
            key = bytes.fromhex(raw)
        except ValueError:
            try:
                decoded = base64.b64decode(raw, validate=True)
            except Exception:
                return None, "decode_failed"
            return None, f"length_mismatch:{len(decoded)}"
        if len(key) != 32:
            return None, f"length_mismatch:{len(key)}"
        return key, ""
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception:
        return None, "decode_failed"
    if len(key) != 32:
        return None, f"length_mismatch:{len(key)}"
    return key, ""


def _ensure_enc_key_loaded() -> str:
    global _enc_key, _enc_key_state, _enc_key_reason, _enc_key_error
    if _enc_key_state != "unset":
        return _enc_key_state
    with _ENC_LOCK:
        if _enc_key_state != "unset":
            return _enc_key_state
        raw = (os.environ.get(_ENC_KEY_ENV) or "").strip()
        if raw:
            key, reason = _parse_enc_key(raw)
            if key is None:
                _enc_key = None
                _enc_key_state = "invalid"
                _enc_key_reason = reason
                _enc_key_error = None
                return _enc_key_state
            _enc_key = key
            _enc_key_state = "ok"
            _enc_key_reason = ""
            _enc_key_error = None
            return _enc_key_state
        try:
            from src.domains.runtime.storage import get_storage as _get_obs
            obs_backend = _get_obs() is not None
        except Exception as e:
            err = EncryptionUnavailable(
                f"chat file storage probe failed: {e}",
                missing_env=_ENC_KEY_ENV,
                reason="storage_probe_failed")
            _enc_key = None
            _enc_key_state = "invalid"
            _enc_key_reason = err.reason
            _enc_key_error = err
            raise err from e
        if obs_backend:
            _enc_key = None
            _enc_key_state = "missing"
            _enc_key_reason = "env_missing"
            _enc_key_error = None
            return _enc_key_state
        key_path = os.path.join(CHAT_FILE_STORAGE_DIR, ".enc_key")
        key = None
        try:
            os.makedirs(CHAT_FILE_STORAGE_DIR, exist_ok=True)
            try:
                with open(key_path, "rb") as f:
                    key = f.read()
            except FileNotFoundError:
                key = None
            if key is not None and len(key) != 32:
                raise EncryptionUnavailable(
                    f"chat file local .enc_key corrupt (length={len(key)}, expect 32); "
                    f"fix or remove the file, or set {_ENC_KEY_ENV}",
                    missing_env=_ENC_KEY_ENV,
                    reason="local_key_corrupt")
            if key is None:
                import secrets as _secrets
                key = _secrets.token_bytes(32)
                with open(key_path, "wb") as f:
                    f.write(key)
                os.chmod(key_path, 0o600)
                log.info("chat file encryption: generated local .enc_key "
                         f"(set {_ENC_KEY_ENV} for multi-instance deployments)")
        except EncryptionUnavailable as e:
            _enc_key = None
            _enc_key_state = "invalid"
            _enc_key_reason = e.reason or "local_key_corrupt"
            _enc_key_error = e
            raise
        except OSError as e:
            err = EncryptionUnavailable(
                f"chat file enc key persist failed: {e}",
                missing_env=_ENC_KEY_ENV,
                reason="local_key_persist_failed")
            _enc_key = None
            _enc_key_state = "invalid"
            _enc_key_reason = err.reason
            _enc_key_error = err
            raise err from e
        _enc_key = key
        _enc_key_state = "ok"
        _enc_key_reason = ""
        _enc_key_error = None
        return _enc_key_state


def _load_enc_key() -> bytes | None:
    state = _ensure_enc_key_loaded()
    if state == "ok":
        return _enc_key
    if _enc_key_error is not None:
        raise _enc_key_error
    return None


def chat_file_enc_status() -> str:
    if _enc_key_state != "unset":
        return _enc_key_state
    try:
        if not (os.environ.get(_ENC_KEY_ENV) or "").strip():
            from src.domains.runtime.storage import get_storage as _get_obs
            if _get_obs() is None:
                key_path = os.path.join(CHAT_FILE_STORAGE_DIR, ".enc_key")
                if not os.path.exists(key_path):
                    return "ok"
        return _ensure_enc_key_loaded()
    except EncryptionUnavailable:
        return "invalid"
    except Exception:
        return "invalid"


def chat_file_enc_selfcheck() -> str:
    global _enc_selfcheck_logged
    try:
        state = _ensure_enc_key_loaded()
        reason = _enc_key_reason
    except EncryptionUnavailable as e:
        state = "invalid"
        reason = e.reason or "local_key_corrupt"
    except Exception as e:
        state = "invalid"
        reason = f"selfcheck_failed:{e}"
    if state == "ok":
        if not _enc_selfcheck_logged:
            _enc_selfcheck_logged = True
            log.info("chat file encryption selfcheck: ok fingerprint=sha256:%s",
                     _enc_key_fingerprint(_enc_key))
        return "ok"
    if not _enc_selfcheck_logged:
        _enc_selfcheck_logged = True
        log.warning("%s", _enc_key_guidance(reason or state))
    return state


def reset_chat_file_enc_key() -> None:
    global _enc_key, _enc_key_state, _enc_key_reason, _enc_key_error, _enc_selfcheck_logged, _enc_reject_logged
    _enc_key = None
    _enc_key_state = "unset"
    _enc_key_reason = ""
    _enc_key_error = None
    _enc_selfcheck_logged = False
    _enc_reject_logged = False


def _encrypt_bytes(data: bytes) -> bytes:
    key = _load_enc_key()
    if key is None:
        reason = _enc_key_reason or _enc_key_state
        raise EncryptionUnavailable(
            _enc_key_guidance(reason),
            missing_env=_ENC_KEY_ENV,
            reason=reason)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, data, None)
    return _ENC_MAGIC + nonce + ct


def _decrypt_bytes(blob: bytes) -> bytes:
    if not blob.startswith(_ENC_MAGIC) or len(blob) <= len(_ENC_MAGIC) + 12:
        return blob
    key = _load_enc_key()
    if key is None:
        raise StorageReadError("encrypted object present but encryption key unavailable")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce, ct = blob[len(_ENC_MAGIC):len(_ENC_MAGIC) + 12], blob[len(_ENC_MAGIC) + 12:]
    return AESGCM(key).decrypt(nonce, ct, None)


class StorageReadError(RuntimeError):
    pass


class EncryptionUnavailable(RuntimeError):
    def __init__(self, message: str, missing_env: str = "", reason: str = ""):
        super().__init__(message)
        self.missing_env = missing_env
        self.reason = reason


def _safe_chat_file_name(name: str, ext: str) -> str:
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = base[:-len(ext)] if base.lower().endswith(ext) else base
    stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff ]", "_", stem).strip()[:60]
    return (stem or "file") + ext


def _parse_chat_file_items(file_data: str) -> list:
    if not file_data:
        return []
    try:
        items = json.loads(file_data)
    except Exception:
        return [{"name": "unknown", "ext": "", "raw": b"",
                 "error": {"code": "invalid_file_data", "message": "file_data 不是合法 JSON"}}]
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return [{"name": "unknown", "ext": "", "raw": b"",
                 "error": {"code": "invalid_file_data", "message": "file_data 必为数组"}}]
    out = []
    for item in items[:CHAT_FILE_MAX_COUNT]:
        if isinstance(item, str):
            item = {"name": "file", "data": item}
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "file")
        _base = name.replace("\\", "/").rsplit("/", 1)[-1]
        ext = ("." + _base.rsplit(".", 1)[-1].lower()) if "." in _base else ""
        rec = {"name": _safe_chat_file_name(name, ext) if ext else name,
               "ext": ext, "raw": b"", "error": None}
        if ext not in CHAT_FILE_ALLOWED_EXTS:
            rec["error"] = {"code": "unsupported_file_type",
                            "message": f"不支持的文件类型 {ext or '(无扩展名)'}，仅支持 {'/'.join(CHAT_FILE_ALLOWED_EXTS)}"}
            out.append(rec)
            continue
        raw_b64 = str(item.get("data") or item.get("content") or "")
        content_type = str(item.get("type") or item.get("mime") or "")
        if raw_b64.startswith("data:"):
            meta, sep, body = raw_b64[5:].partition(",")
            if sep:
                raw_b64 = body
                meta_ct = meta.split(";", 1)[0]
                if meta_ct:
                    content_type = meta_ct
        try:
            raw = base64.b64decode(raw_b64, validate=True) if raw_b64 else b""
        except Exception:
            rec["error"] = {"code": "invalid_file_base64", "message": "文件 base64 解码失败"}
            out.append(rec)
            continue
        if not raw:
            rec["error"] = {"code": "empty_file", "message": "文件内容为空"}
            out.append(rec)
            continue
        if len(raw) > CHAT_FILE_MAX_BYTES:
            rec["error"] = {"code": "file_too_large",
                            "message": f"文件超过 {CHAT_FILE_MAX_BYTES // (1024 * 1024)}MB 上限"}
            out.append(rec)
            continue
        rec["content_type"] = content_type
        rec["raw"] = raw
        out.append(rec)
    return out


def _save_chat_files(file_data: str, conv_id: str) -> list:
    global _enc_reject_logged
    if not file_data or not _RE_CONV_ID.match(conv_id or ""):
        return []
    storage = get_chat_file_storage()
    saved = []
    for i, rec in enumerate(_parse_chat_file_items(file_data)):
        if rec.get("error") or not rec.get("raw"):
            continue
        from src.domains.runtime.storage.upload_guard import validate_upload
        try:
            validate_upload(rec["name"], rec.get("content_type") or "", rec["raw"],
                            CHAT_FILE_ALLOWED_EXTS, max_size=CHAT_FILE_MAX_BYTES)
        except HTTPException as e:
            detail = e.detail if isinstance(e.detail, dict) else {}
            saved.append({"name": rec["name"], "ext": rec["ext"],
                          "error": {"code": "invalid_file_content",
                                    "message": detail.get("message") or "文件内容不合法"}})
            continue
        ts = int(_time.time() * 1000)
        stem = re.sub(r"[^A-Za-z0-9_\-]", "_", rec["name"][:-len(rec["ext"])] if rec["ext"] else rec["name"])[:40] or "file"
        fname = f"{ts}_{i}_{stem}{rec['ext']}"
        if not _RE_FILE_NAME.match(fname):
            log.warning(f"Chat: skip file with unsafe name {fname!r}")
            continue
        key = chat_file_key(conv_id, fname)
        try:
            storage.save_bytes(key, _encrypt_bytes(rec["raw"]))
        except EncryptionUnavailable as e:
            reason_raw = str(e.reason or "")
            code = ("file_encryption_key_invalid"
                    if reason_raw.startswith(_ENC_KEY_INVALID_REASONS)
                    else "file_encryption_unavailable")
            missing_env = e.missing_env or _ENC_KEY_ENV
            detail = str(e)
            if f"MissingEnv={missing_env}" not in detail:
                detail = f"{detail} (MissingEnv={missing_env})"
            if not _enc_reject_logged:
                _enc_reject_logged = True
                log.warning(f"Chat: save file rejected key={key} code={code} {detail}")
            saved.append({"name": rec["name"], "ext": rec["ext"],
                          "error": {"code": code, "message": f"附件保存失败: {detail}",
                                    "missing_env": missing_env,
                                    "reason": e.reason or "unknown"}})
            continue
        except Exception as e:
            log.warning(f"Chat: save file to storage failed (key={key}): {e}")
            saved.append({"name": rec["name"], "ext": rec["ext"],
                          "error": {"code": "file_save_failed",
                                    "message": f"附件保存失败: {e}"}})
            continue
        saved.append({"name": rec["name"], "ext": rec["ext"], "filename": fname,
                      "key": key,
                      "url": f"/api/chat/file/{conv_id}/{fname}"})
        log.info(f"Chat: saved file key={key} backend={storage.backend_name()} ({len(rec['raw'])} bytes)")
    return saved


def _build_file_markers(files: list) -> str:
    if not files:
        return ""
    parts = []
    for f in files:
        if f.get("error"):
            parts.append(f"[chat_file_error:{json.dumps(f['error'], ensure_ascii=False)}:{f['name']}]")
        else:
            parts.append(f"[chat_file:{f['url']}:{f['name']}]")
    return "\n" + "\n".join(parts)


def _parse_xlsx_bytes(raw: bytes) -> str:
    import io as _io
    import openpyxl
    wb = openpyxl.load_workbook(_io.BytesIO(raw), read_only=True, data_only=True)
    parts = []
    total = 0
    try:
        for ws in wb.worksheets:
            lines = [f"### Sheet: {ws.title}"]
            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= CHAT_XLSX_MAX_ROWS:
                    lines.append(f"...(仅展示前 {CHAT_XLSX_MAX_ROWS} 行)")
                    break
                cells = ["" if v is None else str(v) for v in (row or [])[:CHAT_XLSX_MAX_COLS]]
                if any(c.strip() for c in cells):
                    lines.append("\t".join(cells))
            text = "\n".join(lines)
            total += len(text)
            parts.append(text)
            if total >= CHAT_TEXT_MAX_CHARS:
                parts.append("...(文件内容过长，已截断)")
                break
    finally:
        try:
            wb.close()
        except Exception as _ce:
            log.debug(f"chat xlsx parse: workbook close failed: {_ce}")
    return "\n\n".join(parts)


def _parse_file_bytes(name: str, ext: str, raw: bytes) -> str:
    if ext in (".xlsx", ".xlsm"):
        return _parse_xlsx_bytes(raw)
    if ext == ".csv":
        return raw.decode("utf-8", errors="replace")[:CHAT_TEXT_MAX_CHARS]
    return raw.decode("utf-8", errors="replace")[:CHAT_TEXT_MAX_CHARS]


def _understand_files(file_data: str) -> str:
    items = _parse_chat_file_items(file_data)
    if not items:
        return ""
    parts = []
    ok = 0
    for rec in items:
        name = rec["name"]
        if rec.get("error"):
            parts.append(f"### 文件 {name}\n解析失败: {json.dumps(rec['error'], ensure_ascii=False)}")
            continue
        try:
            text = _parse_file_bytes(name, rec["ext"], rec["raw"])
            if text.strip():
                ok += 1
                parts.append(f"### 文件 {name}\n{text}")
            else:
                parts.append(f"### 文件 {name}\n解析失败: {json.dumps({'code': 'empty_content', 'message': '未提取到有效内容'}, ensure_ascii=False)}")
        except Exception as e:
            log.warning(f"Chat: file parse failed for {name}: {e}")
            parts.append(f"### 文件 {name}\n解析失败: {json.dumps({'code': 'file_parse_failed', 'message': str(e)}, ensure_ascii=False)}")
    if not parts:
        return ""
    header = f"## 用户上传了 {len(items)} 个文件" if len(items) > 1 else "## 用户上传了一个文件"
    result = header + "\n\n" + "\n\n".join(parts)
    if ok:
        result += "\n\n## 请基于以上文件内容回答用户问题"
    from src.kernel.prompt_untrusted import sanitize_untrusted_media_analysis
    result = sanitize_untrusted_media_analysis(result)
    log.info(f"Web Chat: {len(items)} file(s) processed, {ok} parsed, {len(result)} chars total")
    return result


@router.get("/file/{conv_id}/{filename}", operation_id="serve_chat_file",
            summary="Read chat conversation file attachment (Chat)",
            description="Issue #5214 chat attachment readback endpoint. Requires credentials "
                        "(grape_ API Key / JWT / tk_ session token) plus conversation ownership: "
                        "missing or invalid credentials -> 401, conversation exists but owned by "
                        "another user -> 403, conversation or file not found -> 404. Reads through "
                        "the storage abstraction (OBS first, local fallback, at-rest encrypted).")
def serve_chat_file(conv_id: str, filename: str,
                    user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import get_conversation
    if not _RE_CONV_ID.match(conv_id or "") or not _RE_FILE_NAME.match(filename or ""):
        raise HTTPException(status_code=400, detail="Invalid path")
    conv = get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "对话未找到"})
    if str(conv.get("user_id")) != str(user.get("id")):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "无权访问该会话附件"})
    storage = get_chat_file_storage()
    data, kind, _diag = storage.read_object(chat_file_key(conv_id, filename))
    if data is None:
        if kind in ("denied", "upstream", "error"):
            log.warning(f"Chat: file read failed key=chat_files/{conv_id}/{filename} kind={kind}")
            raise HTTPException(status_code=502, detail={"code": 502, "message": "附件读取失败"})
        raise HTTPException(status_code=404, detail="File not found")
    try:
        data = _decrypt_bytes(data)
    except StorageReadError as e:
        raise HTTPException(status_code=502, detail={"code": 502, "message": str(e)})
    except Exception as e:
        log.warning(f"Chat: file decrypt failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "附件解密失败"})
    from src.domains.runtime.storage.upload_guard import apply_upload_security_headers
    resp = Response(content=data,
                    media_type=_CHAT_FILE_MIME.get("." + filename.rsplit(".", 1)[-1].lower(),
                                                    "application/octet-stream"),
                    headers={"Cache-Control": f"private, max-age={CHAT_FILE_CACHE_MAX_AGE}"})
    return apply_upload_security_headers(resp, filename)
