import argparse
import json
import os
import shutil
import sys
import time
from urllib.parse import quote

from fastapi import HTTPException

from src.kernel.config import log

DANGEROUS_EXTS = frozenset({
    ".html", ".htm", ".xhtml", ".xht", ".xml", ".xsl", ".xslt",
    ".svg", ".svgz", ".js", ".mjs", ".cjs",
})

BITMAP_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})

BITMAP_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

_TEXT_EXTS = frozenset({
    ".md", ".markdown", ".txt", ".csv", ".json", ".yaml", ".yml",
    ".py", ".ts", ".java", ".go", ".rs", ".c", ".cpp", ".h",
    ".sh", ".sql", ".tf", ".dockerfile",
})

_ZIP_EXTS = frozenset({".zip", ".docx", ".xlsx", ".xlsm", ".pptx"})
_OLE_EXTS = frozenset({".doc", ".xls", ".ppt"})

_CONTENT_TYPES = {
    ".jpg": {"image/jpeg", "image/jpg", "image/pjpeg"},
    ".jpeg": {"image/jpeg", "image/jpg", "image/pjpeg"},
    ".png": {"image/png"},
    ".gif": {"image/gif"},
    ".webp": {"image/webp"},
    ".bmp": {"image/bmp", "image/x-ms-bmp"},
    ".zip": {"application/zip", "application/x-zip-compressed", "multipart/x-zip"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    ".xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ".xlsm": {"application/vnd.ms-excel.sheet.macroenabled.12"},
    ".pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation"},
    ".doc": {"application/msword"},
    ".xls": {"application/vnd.ms-excel"},
    ".ppt": {"application/vnd.ms-powerpoint"},
    ".pdf": {"application/pdf"},
    ".md": {"text/markdown", "text/x-markdown", "text/plain"},
    ".markdown": {"text/markdown", "text/x-markdown", "text/plain"},
    ".txt": {"text/plain"},
    ".csv": {"text/csv", "text/plain", "application/csv"},
    ".json": {"application/json", "text/json", "text/plain"},
    ".yaml": {"application/yaml", "application/x-yaml", "text/yaml", "text/x-yaml", "text/plain"},
    ".yml": {"application/yaml", "application/x-yaml", "text/yaml", "text/x-yaml", "text/plain"},
    ".py": {"text/x-python", "text/plain", "application/x-python-code", "application/python"},
    ".ts": {"text/typescript", "application/typescript", "text/plain"},
    ".java": {"text/x-java-source", "text/plain"},
    ".go": {"text/plain", "text/x-go"},
    ".rs": {"text/plain", "text/x-rust"},
    ".c": {"text/plain", "text/x-c"},
    ".h": {"text/plain", "text/x-c", "text/x-c++"},
    ".cpp": {"text/plain", "text/x-c++src", "text/x-c++"},
    ".sh": {"application/x-sh", "text/x-shellscript", "text/plain"},
    ".sql": {"text/plain", "application/sql", "text/x-sql"},
    ".tf": {"text/plain", "application/x-terraform", "text/x-hcl"},
    ".dockerfile": {"text/plain"},
    ".rar": {"application/vnd.rar", "application/x-rar-compressed", "application/x-rar"},
    ".tar": {"application/x-tar", "application/tar"},
    ".gz": {"application/gzip", "application/x-gzip"},
    ".tgz": {"application/gzip", "application/x-gzip", "application/x-compressed-tar"},
    ".bz2": {"application/x-bzip2", "application/bzip2"},
    ".7z": {"application/x-7z-compressed"},
}

_ACTIVE_PREFIXES = (
    "<!doctype", "<html", "<head", "<body", "<script", "<svg",
    "<?xml", "<xsl", "<iframe", "<object", "<embed", "<math",
    "<meta", "<link", "<style",
)


def _error(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": 400, "message": message})


def _media_type(content_type) -> str:
    return str(content_type or "").split(";", 1)[0].strip().lower()


def _content_type_matches(ext: str, content_type) -> bool:
    mt = _media_type(content_type)
    return bool(mt) and mt in {
        str(value).lower() for value in _CONTENT_TYPES.get(ext, set())}


_UTF8_MAX_BYTES = 4


def _text_inspect_limit():
    raw = os.environ.get("UPLOAD_TEXT_INSPECT_BYTES", "0")
    try:
        val = int(raw)
    except (TypeError, ValueError, OverflowError):
        log.warning(f"UPLOAD_TEXT_INSPECT_BYTES={raw!r} is not a valid integer; "
                    f"falling back to full scan")
        return None
    return val if val > 0 else None


def _text_format_ok(data: bytes) -> bool:
    limit = _text_inspect_limit()
    head = data if limit is None else data[:limit]
    if b"\x00" in head:
        return False
    truncated = limit is not None and len(data) > limit
    text = None
    for enc in ("utf-8-sig", "gbk"):
        trims = range(_UTF8_MAX_BYTES) if truncated else (0,)
        for trim in trims:
            chunk = head if trim == 0 else head[:-trim]
            try:
                text = chunk.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is not None:
            break
    if text is None:
        return False
    stripped = text.lstrip().lower()
    if stripped.startswith(_ACTIVE_PREFIXES):
        return False
    if "<svg" in stripped or "<script" in stripped:
        return False
    return True


def _magic_ok(ext: str, data: bytes) -> bool:
    if ext in _TEXT_EXTS:
        return _text_format_ok(data)
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".bmp":
        return data.startswith(b"BM")
    if ext in _ZIP_EXTS:
        return data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
    if ext in _OLE_EXTS:
        return data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if ext == ".pdf":
        return data.startswith(b"%PDF-")
    if ext == ".rar":
        return data.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"))
    if ext == ".tar":
        return len(data) >= 263 and data[257:262] == b"ustar"
    if ext in (".gz", ".tgz"):
        return data.startswith(b"\x1f\x8b")
    if ext == ".bz2":
        return data.startswith(b"BZh")
    if ext == ".7z":
        return data.startswith(b"7z\xbc\xaf\x27\x1c")
    return False


def bitmap_ext_from_magic(data: bytes) -> str:
    for ext in (".png", ".jpg", ".gif", ".webp", ".bmp"):
        if _magic_ok(ext, data):
            return ext
    return ""


def validate_upload(filename: str, content_type, data: bytes, allowed_exts,
                    max_size=None, label: str = "文件"):
    raw_name = str(filename or "")
    ext = os.path.splitext(raw_name)[1].lower()
    if not ext:
        raise _error(f"不支持的文件类型：缺少扩展名")
    if ext in DANGEROUS_EXTS:
        raise _error(f"不允许上传可执行内容类型: {ext}")
    if ext not in allowed_exts:
        raise _error(f"不支持的文件类型: {ext}")
    if not _content_type_matches(ext, content_type):
        raise _error(f"Content-Type 与文件扩展名不一致: {ext}")
    if max_size is not None and len(data) > max_size:
        raise _error(f"{label}不能超过 {max_size // (1024 * 1024)}MB")
    if not _magic_ok(ext, data):
        raise _error(f"文件内容与扩展名不匹配: {ext}")
    return ext


def content_disposition(filename: str) -> str:
    name = os.path.basename(str(filename or "download")) or "download"
    safe = name.replace("\r", "").replace("\n", "").replace('"', "_")
    return f'attachment; filename="{safe}"; filename*=UTF-8\'\'{quote(safe)}'


def apply_upload_security_headers(response, path: str):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in BITMAP_EXTS:
        media_type = BITMAP_MEDIA_TYPES[ext]
        response.media_type = media_type
        response.headers["Content-Type"] = media_type
    else:
        response.media_type = "application/octet-stream"
        response.headers["Content-Type"] = "application/octet-stream"
        response.headers["Content-Disposition"] = content_disposition(path)
    return response


def _repo_root() -> str:
    return os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", ".."))


def _workspace_issue_attachments() -> str | None:
    try:
        from src.kernel.config import WORKSPACE_DIR
        return os.path.abspath(os.path.join(WORKSPACE_DIR, "..", "data", "issue_attachments"))
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        log.warning(f"WORKSPACE_DIR derived issue_attachments unavailable: {exc}")
        return None


def upload_static_roots() -> list:
    root = _repo_root()
    api_dir = os.path.join(root, "src", "api")
    roots = [
        os.path.join(api_dir, "frontend", "shell", "uploads"),
        os.path.join(api_dir, "data", "community_uploads"),
        os.path.join(root, "data", "issue_attachments"),
    ]
    ws_issue = _workspace_issue_attachments()
    if ws_issue and ws_issue not in roots:
        roots.append(ws_issue)
    return [os.path.realpath(p) for p in roots]


def is_protected_upload_path(path: str) -> bool:
    target = os.path.realpath(str(path or ""))
    for root in upload_static_roots():
        try:
            if os.path.commonpath([target, root]) == root:
                return True
        except ValueError:
            continue
    return False


def local_upload_dirs() -> dict:
    root = _repo_root()
    dirs = {
        "feedback": os.path.join(root, "src", "api", "frontend", "shell", "uploads", "feedback"),
        "scene-icons": os.path.join(root, "src", "api", "frontend", "shell", "uploads", "scene-icons"),
        "community_uploads": os.path.join(root, "src", "api", "data", "community_uploads"),
        "issue_attachments": os.path.join(root, "data", "issue_attachments"),
    }
    ws_issue = _workspace_issue_attachments()
    if ws_issue and ws_issue != dirs["issue_attachments"]:
        dirs["issue_attachments_runtime"] = ws_issue
    return dirs


def _append_error(errors, entry):
    if errors is not None:
        errors.append(entry)


def _scan_local_dangerous(dirs=None, errors=None) -> list:
    found = []
    if dirs is None:
        dirs = local_upload_dirs()
    for label, base in dirs.items():
        if not os.path.isdir(base):
            continue

        def _onerror(e, label=label):
            _append_error(errors, {
                "backend": "local",
                "location": label,
                "path": str(getattr(e, "filename", "") or ""),
                "error": str(e),
            })

        for root, _subdirs, files in os.walk(base, onerror=_onerror):
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in DANGEROUS_EXTS:
                    continue
                fpath = os.path.join(root, fname)
                try:
                    size = os.path.getsize(fpath)
                except OSError:
                    size = 0
                found.append({
                    "backend": "local",
                    "location": label,
                    "path": fpath,
                    "ext": ext,
                    "size": size,
                })
    return found


def _scan_obs_dangerous(errors=None) -> list:
    found = []
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
    except Exception as e:
        _append_error(errors, {
            "backend": "obs",
            "location": "storage",
            "path": "",
            "error": str(e),
        })
        return found
    if storage is None:
        return found
    try:
        from src.kernel.config import OBS_PREFIX
    except Exception as e:
        _append_error(errors, {
            "backend": "obs",
            "location": "config",
            "path": "",
            "error": str(e),
        })
        return found
    prefix = (OBS_PREFIX or "").strip("/")
    for label, rel in (("feedback", "feedback/"),
                       ("scene-icons", "scene-icons/"),
                       ("issue_attachments", "issue_attachments/")):
        base_prefix = f"{prefix}/{rel}" if prefix else rel
        cursor = ""
        try:
            while True:
                items, cursor = storage.list_objects_with_meta(
                    base_prefix, cursor=cursor,
                    raise_on_error=True)
                for item in items or []:
                    key = str(item.get("key") or "")
                    ext = os.path.splitext(key)[1].lower()
                    if ext not in DANGEROUS_EXTS:
                        continue
                    found.append({
                        "backend": "obs",
                        "location": label,
                        "path": key,
                        "ext": ext,
                        "size": int(item.get("size") or 0),
                    })
                if not cursor:
                    break
        except Exception as e:
            _append_error(errors, {
                "backend": "obs",
                "location": label,
                "path": base_prefix,
                "error": str(e),
            })
    return found


def scan_upload_dangerous_files(dirs=None, include_obs: bool = True,
                                errors=None) -> list:
    found = _scan_local_dangerous(dirs, errors)
    if include_obs:
        found.extend(_scan_obs_dangerous(errors))
    return found


def quarantine_local_dangerous_files(dirs=None, apply: bool = False,
                                     quarantine_root: str = "",
                                     errors=None) -> list:
    found = _scan_local_dangerous(dirs, errors)
    if not apply:
        return found
    root = quarantine_root or os.path.join(
        _repo_root(), "data", "upload_quarantine",
        time.strftime("%Y%m%d-%H%M%S"))
    moved = []
    for item in found:
        src = item["path"]
        rel = os.path.relpath(src, _repo_root())
        if rel.startswith(".."):
            rel = os.path.basename(src)
        dst = os.path.join(root, rel)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            item = dict(item, quarantined_to=dst)
            moved.append(item)
        except OSError as e:
            _append_error(errors, {
                "backend": "local",
                "location": item.get("location", ""),
                "path": src,
                "error": str(e),
            })
            item = dict(item, error=str(e))
            moved.append(item)
    return moved


def quarantine_obs_dangerous_files(apply: bool = False,
                                   quarantine_root: str = "",
                                   errors=None) -> list:
    found = _scan_obs_dangerous(errors)
    if not apply:
        return found
    root = quarantine_root or (
        "upload_quarantine/" + time.strftime("%Y%m%d-%H%M%S"))
    moved = []
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
    except Exception as e:
        _append_error(errors, {
            "backend": "obs",
            "location": "storage",
            "path": "",
            "error": str(e),
        })
        storage = None
    if storage is None:
        for item in found:
            msg = "OBS storage unavailable"
            _append_error(errors, {
                "backend": "obs",
                "location": item.get("location", ""),
                "path": item.get("path", ""),
                "error": msg,
            })
            moved.append(dict(item, error=msg))
        return moved
    for item in found:
        key = item["path"]
        dest = f"{root.strip('/')}/{key.lstrip('/')}"
        try:
            data = storage.read_bytes(key)
            if data is None:
                raise RuntimeError("read failed")
            storage.save_bytes(dest, data)
            if not storage.delete_object(key):
                raise RuntimeError("delete failed")
            moved.append(dict(item, quarantined_to=dest))
        except Exception as e:
            _append_error(errors, {
                "backend": "obs",
                "location": item.get("location", ""),
                "path": key,
                "error": str(e),
            })
            moved.append(dict(item, error=str(e)))
    return moved


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan and optionally quarantine dangerous user upload files")
    parser.add_argument("--apply", action="store_true",
                        help="move local and OBS dangerous files into quarantine")
    parser.add_argument("--no-obs", action="store_true",
                        help="skip OBS prefix scan")
    parser.add_argument("--json", action="store_true", help="output JSON")
    args = parser.parse_args(argv)
    errors = []
    items = []
    if args.apply:
        items.extend(quarantine_local_dangerous_files(apply=True, errors=errors))
        if not args.no_obs:
            items.extend(quarantine_obs_dangerous_files(apply=True, errors=errors))
    else:
        items = scan_upload_dangerous_files(
            include_obs=not args.no_obs, errors=errors)
    if args.json:
        print(json.dumps({"items": items, "errors": errors},
                         ensure_ascii=False, indent=2))
    else:
        print(f"dangerous upload files: {len(items)}")
        for item in items:
            print(f"  [{item.get('backend')}] {item.get('location')} "
                  f"{item.get('path')}" +
                  (f" -> {item['quarantined_to']}" if item.get("quarantined_to") else "") +
                  (f" ERROR: {item['error']}" if item.get("error") else ""))
        for err in errors:
            print(f"  [error] {err.get('backend')} {err.get('location')}: {err.get('error')}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
