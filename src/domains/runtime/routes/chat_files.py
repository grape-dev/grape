"""Issue #5214：chat 通用文件附件（至少 .xlsx）——路由子模块。

与 image/video 同款 base64 随消息模式，服务端落存储 + 解析注入 prompt。

MR !3138 第 1 轮线上清单整改（A5/A8/A9/C1）：
- A5（BLOCKED）：附件写入/读回统一走 StorageBackend（OBS 优先，本地 LocalStorage
  仅显式降级），消息 marker 与 saved 记录存对象 key，不再绑本地磁盘路径。
- A8（Medium）：从 routes/chat.py 的 ~230 行附件特性拆出本模块，chat.py 只留挂接。
- A9（BLOCKED）：serve 端点补 get_current_user_or_api_key 鉴权 + 会话归属校验。
- C1（Medium）：应用层 AES-GCM-256 静态加密（key 来自 GRAPE_CHAT_FILE_ENC_KEY，
  未配置时在存储根生成 .enc_key（0600），多实例 OBS 部署必须显式配置 env key）。
"""
import base64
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

# ── B2 数值占位（MR !3138 第 1 轮，同前几轮配方；docs/issue-5214/pending-values.md）──
# <undecided: 需要真实附件体积/数量分布实测定界；5MB/5 为临时工作值>
CHAT_FILE_MAX_BYTES = int(os.environ.get("GRAPE_CHAT_FILE_MAX_BYTES") or 5 * 1024 * 1024)
CHAT_FILE_MAX_COUNT = int(os.environ.get("GRAPE_CHAT_FILE_MAX_COUNT") or 5)
# <undecided: 需要 xlsx 解析耗时/输出 token 占用实测定界；200/30/8000 为临时工作值>
CHAT_XLSX_MAX_ROWS = int(os.environ.get("GRAPE_CHAT_XLSX_MAX_ROWS") or 200)
CHAT_XLSX_MAX_COLS = int(os.environ.get("GRAPE_CHAT_XLSX_MAX_COLS") or 30)
CHAT_TEXT_MAX_CHARS = int(os.environ.get("GRAPE_CHAT_TEXT_MAX_CHARS") or 8000)
# <undecided: 需要附件变更频率实测定界；86400 为临时工作值>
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


# ── A5：统一存储入口（chat 附件域）─────────────────────────────────────────

def _grape_root() -> str:
    # chat_files.py → routes → runtime → domains → src → root
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))


CHAT_FILE_STORAGE_DIR = os.path.abspath(
    os.environ.get("GRAPE_CHAT_FILE_STORAGE_DIR")
    or os.path.join(_grape_root(), "data", "chat_files"))


def get_chat_file_storage():
    """chat 附件统一存储入口：OBS 已配置 → ObsStorage；否则显式降级 LocalStorage。

    与 get_skill_storage 同构（不缓存单例，便于测试/运行时切换后端）；
    本地 LocalStorage 仅为单机显式降级路径——多实例部署应配置 OBS。
    返回值恒非 None（LocalStorage 兜底），调用方无需判空走旧路径。
    """
    from src.domains.runtime.storage import get_storage
    from src.domains.runtime.storage.local import LocalStorage
    base = get_storage()
    if base is not None:
        return base
    log.info(f"chat file storage: local fallback (dir={CHAT_FILE_STORAGE_DIR})")
    return LocalStorage(CHAT_FILE_STORAGE_DIR)


def chat_file_key(conv_id: str, filename: str) -> str:
    """对象 key 唯一入口：chat_files/{conv_id}/{filename}（两段均已白名单校验）。"""
    return f"chat_files/{conv_id}/{filename}"


# ── C1：应用层 AES-GCM-256 静态加密 ─────────────────────────────────────────

_ENC_MAGIC = b"ENC1"
_ENC_LOCK = threading.Lock()
_enc_key = None


def _load_enc_key() -> bytes | None:
    """加密 key 解析：env GRAPE_CHAT_FILE_ENC_KEY（hex/base64，32 字节）优先；
    未配置时本地降级先回读存储根已有 .enc_key（重启不换 key），不存在才生成
    并落盘（0600，仅本地单机语义）；OBS 分支提前返回、不读写本地 key 文件。

    多实例/OBS 部署必须显式设置 env key（实例间共享同一 key 才能互读）。
    <undecided: 需要密钥轮换/托管方案（KMS）决策，见 docs/issue-5214/pending-values.md>
    """
    global _enc_key
    if _enc_key is not None:
        return _enc_key
    with _ENC_LOCK:
        if _enc_key is not None:
            return _enc_key
        raw = (os.environ.get("GRAPE_CHAT_FILE_ENC_KEY") or "").strip()
        if raw:
            try:
                if len(raw) == 64:  # hex 32 bytes
                    key = bytes.fromhex(raw)
                else:  # base64
                    key = base64.b64decode(raw)
                if len(key) != 32:
                    log.warning("chat file enc key must be 32 bytes, got %d; encryption disabled" % len(key))
                    key = None
            except Exception as e:
                log.warning(f"chat file enc key parse failed, encryption disabled: {e}")
                key = None
        else:
            from src.domains.runtime.storage import get_storage as _get_obs
            if _get_obs() is not None:
                # CS5-03：OBS 后端必须显式配置 env key（多实例共享）；禁止静默明文写对象，
                # 也不得在 OBS 语义下读写本地 .enc_key 文件——提前返回，不落任何文件。
                log.error("chat file encryption: GRAPE_CHAT_FILE_ENC_KEY required with "
                          "OBS-backed storage; refusing unencrypted writes")
                _enc_key = None
                return _enc_key
            # C1 第 4 轮：本地降级先**回读**已有 .enc_key（重启后进程内缓存丢失，
            # 仍能用同一把 key 解密旧附件）；不存在才生成新 key 并落盘（0600）。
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
                    # 已存在的 key 文件损坏/长度不对：不是"没有 key"，统一抛
                    # EncryptionUnavailable（消 TypeError/静默禁用错型），避免拿错误
                    # 长度的 key 走 AESGCM 后炸出底层异常。
                    raise EncryptionUnavailable(
                        f"chat file local .enc_key corrupt (length={len(key)}, expect 32); "
                        "fix or remove the file, or set GRAPE_CHAT_FILE_ENC_KEY")
                if key is None:
                    import secrets as _secrets
                    key = _secrets.token_bytes(32)
                    with open(key_path, "wb") as f:
                        f.write(key)
                    os.chmod(key_path, 0o600)
                    log.info("chat file encryption: generated local .enc_key "
                             "(set GRAPE_CHAT_FILE_ENC_KEY for multi-instance deployments)")
            except EncryptionUnavailable:
                raise
            except OSError as e:
                # 落盘失败与其它失败路径统一为 EncryptionUnavailable 错型
                raise EncryptionUnavailable(
                    f"chat file enc key persist failed: {e}") from e
        _enc_key = key
        return _enc_key


def reset_chat_file_enc_key() -> None:
    """测试用：重置加密 key 缓存。"""
    global _enc_key
    _enc_key = None


def _encrypt_bytes(data: bytes) -> bytes:
    key = _load_enc_key()
    if key is None:
        # CS5-03：密钥不可用（OBS 未配 env key / 本地 key 落盘失败）→ 显式失败，不静默明文
        raise EncryptionUnavailable("chat file encryption key unavailable; set GRAPE_CHAT_FILE_ENC_KEY")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, data, None)
    return _ENC_MAGIC + nonce + ct


def _decrypt_bytes(blob: bytes) -> bytes:
    if not blob.startswith(_ENC_MAGIC) or len(blob) <= len(_ENC_MAGIC) + 12:
        return blob  # 兼容历史未加密对象
    key = _load_enc_key()
    if key is None:
        raise StorageReadError("encrypted object present but encryption key unavailable")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce, ct = blob[len(_ENC_MAGIC):len(_ENC_MAGIC) + 12], blob[len(_ENC_MAGIC) + 12:]
    return AESGCM(key).decrypt(nonce, ct, None)


class StorageReadError(RuntimeError):
    """存储读回失败（加密损坏/上游故障），映射 502。"""


class EncryptionUnavailable(RuntimeError):
    """加密密钥不可用（写入侧显式失败，禁止静默明文落盘）。"""


def _safe_chat_file_name(name: str, ext: str) -> str:
    """文件展示名净化：只保留 basename 的可读字符，扩展名由白名单单独校验。"""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = base[:-len(ext)] if base.lower().endswith(ext) else base
    stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff ]", "_", stem).strip()[:60]
    return (stem or "file") + ext


def _parse_chat_file_items(file_data: str) -> list:
    """解析 file_data（JSON 数组/对象）→ [{name, ext, raw(bytes), error}]。

    单条超限 / 不支持类型 / base64 解码失败都在条目上给出 error，由调用方
    转成结构化提示，不静默丢弃整批。
    """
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
        if raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[-1]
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
        rec["raw"] = raw
        out.append(rec)
    return out


def _save_chat_files(file_data: str, conv_id: str) -> list:
    """保存合法文件到存储抽象（对象 key = chat_files/{conv_id}/{fname}），返回 [{name, ext, url, key}]。"""
    if not file_data or not _RE_CONV_ID.match(conv_id or ""):
        return []
    storage = get_chat_file_storage()
    saved = []
    for i, rec in enumerate(_parse_chat_file_items(file_data)):
        if rec.get("error") or not rec.get("raw"):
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
        except Exception as e:
            # CS3-01：保存失败不再静默丢弃——回传结构化 error，由调用方拼进消息，
            # 用户/会话记录可见（「模型看到了文件、会话记录里没有」的分叉消除）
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
    """Build [chat_file:url:name] markers for message content.

    A5：marker 引用稳定的读取 URL（由 conv_id+filename 可确定性地映射到对象
    key chat_files/{conv_id}/{filename}），不携带任何本地磁盘路径；
    saved 记录内的 ``key`` 字段即对象 key，供后续清理/审计直接消费。
    """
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
    """xlsx/xlsm → 纯文本摘要（sheet 名 + 单元格值），只读值、限行限列。"""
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
    """解析文件附件并生成 prompt 注入文本；失败返回结构化错误而非静默吞异常。"""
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
    """A9：附件读取端点鉴权 + 会话归属校验（同 chat.py 其余端点口径）。

    - 未带凭据/凭据无效 → 401（get_current_user_or_api_key）；
    - 会话不存在 → 404（信息隐藏，不暴露他人会话存在性）；
    - 会话存在但不属于当前用户 → 403；
    - A5：读回经存储抽象（read_object），OBS/本地同一路径，不再直读本地磁盘。
    """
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
    ext = "." + filename.rsplit(".", 1)[-1].lower()
    return Response(content=data, media_type=_CHAT_FILE_MIME.get(ext, "application/octet-stream"),
                    headers={"Cache-Control": f"private, max-age={CHAT_FILE_CACHE_MAX_AGE}"})
