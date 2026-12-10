import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import threading
import zipfile
from abc import ABC, abstractmethod

from src.kernel.config import log, OBS_LOCAL_CACHE

# 磁盘缓存根（OBS 模式下 zip 包缓存；默认 data/cache/storage）
CACHE_ROOT = OBS_LOCAL_CACHE or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
    "data", "cache", "storage",
)
ZIP_CACHE_DIR = os.path.join(CACHE_ROOT, "zips")
ZIP_CACHE_INDEX = os.path.join(ZIP_CACHE_DIR, "index.json")
# 内存提取缓存上限（SKILL.md 文本，约 50MB）
ZIP_CACHE_MAX_BYTES = int(os.environ.get("OBS_ZIP_CACHE_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))
ZIP_CACHE_MAX_VERSIONS = int(os.environ.get("OBS_ZIP_CACHE_MAX_VERSIONS", "1"))

MEM_CACHE_MAX_BYTES = int(os.environ.get("OBS_MEM_CACHE_MAX_BYTES", str(50 * 1024 * 1024)))

# 动态片段白名单（拼 key 前必过）
# D105：user_id 主键 UUIDv7 化——白名单在存量纯数字外放行 36 位标准 UUID
_RE_USER_ID = re.compile(r"^(\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_RE_NAME = re.compile(r"^[\w.\-]+$")
_RE_RAND8 = re.compile(r"^[0-9a-f]{8}$")
_VALID_SCOPES = ("custom", "repo", "official")


class StorageError(RuntimeError):

    def __init__(self, message: str = "", *, op: str = "", key: str = "", status: int = 0,
                 error_code: str = "", error_message: str = "",
                 request_id: str = "", kind: str = "") -> None:
        super().__init__(message)
        self.op = str(op or "")
        self.key = str(key or "")
        self.status = _coerce_status(status)
        self.error_code = str(error_code or "")
        self.error_message = str(error_message or "")
        self.request_id = str(request_id or "")
        self.kind = str(kind or "")

    def diagnostics(self) -> dict:
        return {
            "op": self.op,
            "status": self.status,
            "kind": self.kind,
            "errorCode": self.error_code,
            "message": self.error_message,
            "requestId": self.request_id,
        }


# ===== OBS 失败分档（Issue #4413 S2：实现与门禁判定的唯一口径）=====

STORAGE_KIND_OK = "ok"
STORAGE_KIND_MISSING = "missing"
STORAGE_KIND_DENIED = "denied"
STORAGE_KIND_UPSTREAM = "upstream"
STORAGE_KIND_ERROR = "error"


def _coerce_status(status) -> int:
    try:
        return int(status or 0)
    except (TypeError, ValueError):
        return 0


def classify_storage_status(status, error_code: str = "") -> str:
    code = str(error_code or "").strip()
    st = _coerce_status(status)
    if st in (401, 403):
        return STORAGE_KIND_DENIED
    if st == 404 or code in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
        return STORAGE_KIND_MISSING
    if st >= 500 or st == 0:
        return STORAGE_KIND_UPSTREAM
    return STORAGE_KIND_ERROR


# 凭据类字段名（k=v / k: v 形态）——502 body 与日志出口一律剔除
_SECRET_KV_RE = re.compile(
    r"(?i)\b(access[_-]?key(?:[_-]?id)?|secret[_-]?key|secret[_-]?access[_-]?key|"
    r"signature|security[_-]?token|session[_-]?token|credential|x-amz-[a-z-]+)\b"
    r"(\s*[=:]\s*)(?!\*\*\*)([^\s,;&\"'<>\]\)}]+)"
)

#: 502 body / 日志里错误文本的长度上限（防止 SDK 原文回显）
STORAGE_ERROR_TEXT_LIMIT = 300


def sanitize_error_text(text, limit: int = STORAGE_ERROR_TEXT_LIMIT) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return "<error-text-unavailable>"
    try:
        out = _SECRET_KV_RE.sub(lambda m: m.group(1) + m.group(2) + "***", text)
    except Exception:
        out = "<error-text-unavailable>"
    limit = max(0, int(limit or 0))
    if limit and len(out) > limit:
        out = out[:limit] + "…"
    return out


def storage_error_payload(exc, limit: int = STORAGE_ERROR_TEXT_LIMIT) -> dict | None:
    if not isinstance(exc, StorageError):
        return None
    try:
        diag = exc.diagnostics()
    except Exception:
        return None
    if not any((diag.get("op"), diag.get("status"), diag.get("errorCode"),
                diag.get("requestId"), diag.get("kind"))):
        return None
    diag["message"] = sanitize_error_text(diag.get("message"), limit=limit)
    return diag


class StorageBackend(ABC):

    @abstractmethod
    def backend_name(self) -> str:
        pass

    @abstractmethod
    def save_bytes(self, key: str, data: bytes) -> str:
        pass

    @abstractmethod
    def save_stream(self, key: str, source: str) -> str:
        pass

    @abstractmethod
    def read_bytes(self, key: str) -> bytes | None:
        pass

    def read_object(self, key: str) -> tuple[bytes | None, str, dict | None]:
        try:
            data = self.read_bytes(key)
        except StorageError as e:
            return None, (e.kind or STORAGE_KIND_ERROR), e.diagnostics()
        except Exception as e:
            return None, STORAGE_KIND_UPSTREAM, {"op": "get", "status": 0,
                                                 "kind": STORAGE_KIND_UPSTREAM,
                                                 "message": sanitize_error_text(e)}
        if data is None:
            return None, STORAGE_KIND_MISSING, None
        return data, STORAGE_KIND_OK, None

    @abstractmethod
    def read_file(self, key: str, local_path: str) -> bool:
        pass

    @abstractmethod
    def exists(self, key: str) -> bool:
        pass

    @abstractmethod
    def list_keys(self, prefix: str) -> list[str]:
        pass

    @abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        pass

    @abstractmethod
    def delete_object(self, key: str) -> bool:
        pass

    @abstractmethod
    def temporary_url(self, key: str, expires: int = 300) -> str:
        pass

    def list_objects_with_meta(self, prefix: str, cursor: str = "", limit: int = 1000) -> tuple[list[dict], str | None]:
        keys = self.list_keys(prefix)
        items = [{"key": k, "size": 0, "last_modified": ""} for k in keys]
        return items, None

    def generate_file_urls(self, filtered_files: dict) -> dict:
        return {}

    async def read_batch(self, keys: list[str]) -> dict[str, str]:
        import asyncio
        sem = asyncio.Semaphore(10)

        async def _read(key: str) -> tuple[str, str]:
            async with sem:
                try:
                    data = self.read_bytes(key)
                    return key, (data.decode("utf-8") if isinstance(data, bytes) else (data or ""))
                except Exception:
                    return key, ""

        results = await asyncio.gather(*[_read(k) for k in keys])
        return dict(results)



_storage: StorageBackend | None = None
_storage_lock = threading.Lock()


def get_storage() -> StorageBackend | None:
    global _storage
    if _storage is None:
        with _storage_lock:
            if _storage is None:
                from src.kernel.config import (
                    OBS_ENABLED, OBS_BUCKET, OBS_ACCESS_KEY, OBS_SECRET_KEY,
                    OBS_ENDPOINT, OBS_PREFIX, OBS_URL_EXPIRES,
                )
                if OBS_ENABLED and OBS_BUCKET and OBS_ACCESS_KEY and OBS_SECRET_KEY:
                    from src.domains.runtime.storage.obs import ObsStorage
                    _storage = ObsStorage(
                        endpoint=OBS_ENDPOINT, bucket=OBS_BUCKET,
                        access_key=OBS_ACCESS_KEY, secret_key=OBS_SECRET_KEY,
                        prefix=OBS_PREFIX, default_expires=OBS_URL_EXPIRES,
                    )
                    log.info(f"StorageBackend: obs (bucket={OBS_BUCKET}, prefix={OBS_PREFIX})")
                else:
                    log.info("StorageBackend: local (OBS not enabled)")
    return _storage


def reset_storage() -> None:
    global _storage
    _storage = None


# ===== 技能域存储（OBS 未启用时单机本地兜底，docs/weekly-06/skill-local-storage-fallback-design.md）=====

def get_skill_storage() -> StorageBackend | None:
    return _build_skill_storage(get_storage())


def _build_skill_storage(_base: StorageBackend | None) -> StorageBackend | None:
    from src.kernel.config import SKILL_STORAGE, SKILL_STORAGE_DIR
    _mode = (SKILL_STORAGE or "auto").lower()
    if _base is not None:
        return _base
    if _mode in ("auto", "local"):
        from src.domains.runtime.storage.local import LocalStorage
        log.info(f"StorageBackend: local skill storage (dir={SKILL_STORAGE_DIR}, mode={_mode})")
        return LocalStorage(SKILL_STORAGE_DIR)
    return None


def reset_skill_storage() -> None:
    pass



def skill_key(scope: str, owner: str, skill_name: str, version: int | None = None,
              rand8: str | None = None) -> str:
    if scope not in _VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope}")
    if not _RE_NAME.match(skill_name or ""):
        raise ValueError(f"invalid skill_name: {skill_name}")
    if scope == "custom":
        if not _RE_USER_ID.match(owner or ""):
            raise ValueError(f"invalid user_id: {owner}")
        owner_seg = owner
    elif scope == "repo":
        # provider 段（#444 根治）：repo_key 前缀即 provider；无前缀默认 gitcode
        # S87/D63：派生统一走 parse_repo_key（裸键回落 gitcode 存量语义）
        # S106：修复 S87 引入的变量名笔误（解构目标 _owner 未定义 → UnboundLocalError
        # 被 convert 路径 502 兜底吞掉，仓库↔个人技能转换全链路不可用）
        from src.kernel.repo_key import parse_repo_key as _prk_st
        _provider, _owner, _repo_seg = _prk_st(owner or "")
        if not _RE_NAME.match(_provider):
            raise ValueError(f"invalid provider in repo_key: {owner}")
        if not _RE_NAME.match(_owner) or not _RE_NAME.match(_repo_seg):
            raise ValueError(f"invalid repo_key: {owner}")
        owner_seg = f"{_provider}/{_owner}/{_repo_seg}"
    else:
        owner_seg = ""
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    base = f"skills/{scope}/{owner_seg}" if owner_seg else f"skills/{scope}"
    return f"{prefix}/{base}/{skill_name}/{skill_name}.zip"


def parse_skill_key(object_key: str) -> dict:
    key = object_key or ""
    m = re.search(r"/skills/custom/(\d+)/([^/]+)/([^/]+)\.zip", key)
    if m:
        return {"scope": "custom", "owner": m.group(1), "skill_name": m.group(2), "version": 0, "provider": ""}
    m = re.search(r"/skills/repo/([\w.\-]+)/([\w.\-]+)/([\w.\-]+)/([^/]+)/([^/]+)\.zip", key)
    if m:
        return {"scope": "repo", "owner": f"{m.group(2)}/{m.group(3)}",
                "skill_name": m.group(4), "version": 0, "provider": m.group(1)}
    m = re.search(r"/skills/repo/([\w.\-]+)/([\w.\-]+)/([^/]+)/([^/]+)\.zip", key)
    if m:
        return {"scope": "repo", "owner": f"{m.group(1)}/{m.group(2)}",
                "skill_name": m.group(3), "version": 0, "provider": ""}
    m = re.search(r"/skills/official/([^/]+)/([^/]+)\.zip", key)
    if m:
        return {"scope": "official", "owner": "", "skill_name": m.group(1), "version": 0, "provider": ""}
    return {"scope": "", "owner": "", "skill_name": "", "version": 0, "provider": ""}


def skill_tag_from_key(object_key: str) -> str:
    return (object_key or "").rsplit("/", 1)[0]


def skill_prefix_of_key(object_key: str) -> str:
    return skill_tag_from_key(object_key) + "/"


# ===== 磁盘 LRU zip 缓存（可丢） =====

_zip_lock = threading.Lock()


def _zip_index() -> dict:
    try:
        with open(ZIP_CACHE_INDEX, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _zip_write_index(index: dict) -> None:
    try:
        os.makedirs(ZIP_CACHE_DIR, exist_ok=True)
        tmp = ZIP_CACHE_INDEX + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f)
        os.replace(tmp, ZIP_CACHE_INDEX)
    except Exception as e:
        log.warning(f"zip cache index write failed: {e}")


def zip_cache_get(object_key: str) -> bytes | None:
    result = zip_cache_get_with_hash(object_key)
    return result[0] if result else None


def zip_cache_get_with_hash(object_key: str) -> tuple[bytes, str, int] | None:
    try:
        with _zip_lock:
            index = _zip_index()
            entry = index.get(object_key)
            if not entry:
                return None
            path = os.path.join(ZIP_CACHE_DIR, entry.get("file", ""))
            if not os.path.isfile(path):
                index.pop(object_key, None)
                _zip_write_index(index)
                return None
            with open(path, "rb") as f:
                data = f.read()
            return (data, entry.get("hash", ""), int(entry.get("sid") or 0))
    except Exception as e:
        log.warning(f"zip cache get failed: {e}")
        return None


def zip_cache_put(object_key: str, data: bytes, content_hash: str = "",
                  skill_id: int = 0) -> None:
    try:
        with _zip_lock:
            os.makedirs(ZIP_CACHE_DIR, exist_ok=True)
            fname = hashlib.sha256(object_key.encode("utf-8")).hexdigest()[:24] + ".zip"
            path = os.path.join(ZIP_CACHE_DIR, fname)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            index = _zip_index()
            index[object_key] = {"file": fname, "size": len(data),
                                 "mtime": os.path.getmtime(path),
                                 "tag": skill_tag_from_key(object_key),
                                 "hash": content_hash or "",
                                 "sid": int(skill_id or 0)}
            _zip_write_index(index)
            _zip_evict(index)
    except Exception as e:
        log.warning(f"zip cache put failed: {e}")


def _zip_evict(index: dict) -> None:
        # 同技能版本数控制（按版本号升序删旧，保留最新）
    try:
        by_tag: dict[str, list[str]] = {}
        for k, e in index.items():
            by_tag.setdefault(e.get("tag", ""), []).append(k)
        for tag, keys in by_tag.items():
            if len(keys) > ZIP_CACHE_MAX_VERSIONS:
                def _ver(k):
                    return parse_skill_key(k).get("version", 0)
                keys_sorted = sorted(keys, key=_ver)
                for k in keys_sorted[: len(keys) - ZIP_CACHE_MAX_VERSIONS]:
                    _zip_remove(index, k)
        total = sum(e.get("size", 0) for e in index.values())
        if total > ZIP_CACHE_MAX_BYTES:
            order = sorted(index.keys(), key=lambda k: index[k].get("mtime", 0))
            for k in order:
                if total <= ZIP_CACHE_MAX_BYTES:
                    break
                total -= index[k].get("size", 0)
                _zip_remove(index, k)
        _zip_write_index(index)
    except Exception as e:
        log.warning(f"zip cache evict failed: {e}")


def _zip_remove(index: dict, object_key: str) -> None:
    entry = index.pop(object_key, None)
    if entry:
        try:
            p = os.path.join(ZIP_CACHE_DIR, entry.get("file", ""))
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass


def zip_cache_invalidate(object_key: str) -> None:
    try:
        with _zip_lock:
            index = _zip_index()
            _zip_remove(index, object_key)
            _zip_write_index(index)
    except Exception as e:
        log.warning(f"zip cache invalidate failed: {e}")


# ===== 内存 LRU 提取缓存（SKILL.md 文本） =====

_mem_cache: dict[str, tuple[str, int, str, int]] = {}
_mem_lock = threading.Lock()


def mem_cache_get(key: str) -> str | None:
    result = mem_cache_get_with_hash(key)
    return result[0] if result else None


def mem_cache_get_with_hash(key: str) -> tuple[str, str, int] | None:
    with _mem_lock:
        hit = _mem_cache.get(key)
        if hit:
            _mem_cache.pop(key)
            _mem_cache[key] = hit
            return (hit[0], hit[2] if len(hit) > 2 else "", hit[3] if len(hit) > 3 else 0)
        return None


def mem_cache_put(key: str, content: str, content_hash: str = "",
                  skill_id: int = 0) -> None:
    if not content:
        return
    with _mem_lock:
        _mem_cache[key] = (content, len(content.encode("utf-8")), content_hash or "",
                           int(skill_id or 0))
        total = sum(v[1] for v in _mem_cache.values())
        while total > MEM_CACHE_MAX_BYTES and len(_mem_cache) > 1:
            _, v = next(iter(_mem_cache.items()))
            _mem_cache.pop(next(iter(_mem_cache.keys())))
            total -= v[1]


def mem_cache_invalidate(key: str) -> None:
    with _mem_lock:
        _mem_cache.pop(key, None)


def invalidate_skill_caches(object_key: str) -> None:
    zip_cache_invalidate(object_key)
    # Issue #444：内存缓存 key 即 object_key（防同名跨 scope 串键），直接失效
    mem_cache_invalidate(object_key)



def get_skill_zip_bytes(object_key: str, skill_name: str = "") -> bytes | None:
    cached = zip_cache_get_with_hash(object_key)
    if cached is not None:
        zip_bytes, cached_hash, cached_sid = cached
        if _verify_skill_cache_hash(object_key, cached_hash, cached_sid):
            return zip_bytes
        # hash 不一致 → 失效磁盘缓存，回源
        zip_cache_invalidate(object_key)
    storage = get_skill_storage()
    if storage is None:
        return None
    data = storage.read_bytes(object_key)
    if data is not None:
        db_hash, db_sid = _db_hash_for_object_key(object_key, skill_name)
        zip_cache_put(object_key, data, db_hash, db_sid)
    return data


def _db_hash_for_object_key(object_key: str, skill_name: str) -> tuple[str, int]:
    try:
        from src.domains.mgmt.public import get_skill_hash_by_key, get_skill_hashes_by_name_scope
        info = parse_skill_key(object_key)
        name = info.get("skill_name") or skill_name
        scope = info.get("scope") or ""
        if not name or not scope:
            log.warning(f"skill key parse failed, cannot locate row: '{object_key}'")
            return ("", 0)
        db_scope = "user" if scope == "custom" else scope
        owner = info.get("owner") or ""
        if db_scope == "repo":
            provider = info.get("provider") or ""
            if provider:
                # 新格式键（#444 根治）：provider 段显式 → DB owner_id 精确三元组查询，
                # UNIQUE 唯一行，sid 直接锚定（repo 冷读不再 sid=0）
                sid, db_hash, _, _ = get_skill_hash_by_key(name, db_scope, f"{provider}:{owner}")
                if sid:
                    return (db_hash or "", sid)
                return ("", 0)
            # 旧格式键（存量行 file_path）：无 provider 段——取全部 (name, scope='repo')
            # 行，去前缀后比对 owner（兼容口径；行集不含 id，sid 留待锚点查询补齐）
            for db_owner, db_hash in get_skill_hashes_by_name_scope(name, db_scope):
                _db_owner = db_owner.split(":", 1)[1] if ":" in db_owner else db_owner
                if _db_owner == owner:
                    if db_hash:
                        return (db_hash, 0)
                    return ("", 0)
            return ("", 0)
        sid, db_hash, _, _ = get_skill_hash_by_key(name, db_scope, owner)
        return (db_hash or "", sid)
    except Exception as e:
        log.warning(f"db hash lookup failed for '{object_key}': {e}")
        return ("", 0)


def _anchor_hash_for_sid(skill_id: int) -> tuple[str, bool]:
    try:
        from src.domains.mgmt.public import get_skill_hash_by_id
        sid, db_hash, _, is_active = get_skill_hash_by_id(skill_id)
        if sid == 0:
            return ("", False)
        if not is_active:
            return ("", False)
        return (db_hash or "", True)
    except Exception as e:
        log.warning(f"anchor hash lookup failed for skill_id={skill_id}: {e}")
        return ("", True)


def _verify_skill_cache_hash(object_key: str, cached_hash: str,
                             skill_id: int = 0) -> bool:
    if not cached_hash:
        return True
    if skill_id and skill_id > 0:
        db_hash, exists = _anchor_hash_for_sid(skill_id)
        if not exists:
            return False
        if not db_hash:
            return True
        return db_hash == cached_hash
    db_hash, _sid = _db_hash_for_object_key(object_key, "")
    if not db_hash:
        return True
    return db_hash == cached_hash


def skill_md_content(object_key: str, skill_name: str) -> str | None:
    mem_hit = mem_cache_get_with_hash(object_key)
    if mem_hit is not None:
        content, cached_hash, cached_sid = mem_hit
        if _verify_skill_cache_hash(object_key, cached_hash, cached_sid):
        # hash 不一致 → 失效内存缓存，回源
            return content
        mem_cache_invalidate(object_key)

    # 磁盘缓存 → OBS 回源
    zip_hit = zip_cache_get_with_hash(object_key)
    if zip_hit is not None:
        zip_bytes, cached_hash, cached_sid = zip_hit
        if _verify_skill_cache_hash(object_key, cached_hash, cached_sid):
            content = extract_skill_md(zip_bytes, skill_name) if zip_bytes else None
            if content:
                mem_cache_put(object_key, content, cached_hash, cached_sid)
            return content
        # hash 不一致 → 失效磁盘缓存，回源 OBS
        zip_cache_invalidate(object_key)

    storage = get_skill_storage()
    if storage is None:
        return None
    data = storage.read_bytes(object_key)
    if data is None:
        return None
    # 回源后定位行：取最新 hash + skill_id（锚点），写入两级缓存
    content = extract_skill_md(data, skill_name)
    db_hash, db_sid = _db_hash_for_object_key(object_key, skill_name)
    zip_cache_put(object_key, data, db_hash, db_sid)
    if content:
        mem_cache_put(object_key, content, db_hash, db_sid)
    return content


# 内置特殊技能：zip 包内目录名与 skill_name 不一致（_template 打包结构为 skills/_template/my-skill/，
# 见 scripts/sync_skills.sh SKILL_AGENT_DIRS + src/domains/runtime/storage/skill_sync.py _pack_skill_zip）。
# extract_skill_md 对这类技能启用兜底匹配；常规技能（上传/官方同步均规范化为 {skill_name}/）不启用。
_BUILTIN_SPECIAL_SKILLS = {"_template"}


def extract_skill_md(zip_bytes: bytes, skill_name: str) -> str | None:
    if not zip_bytes:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            candidates = []
            for n in names:
                base = n.rstrip("/").split("/")
                if len(base) == 2 and base[0] == skill_name and base[1].lower() == "skill.md":
                    candidates.append(n)
            if not candidates:
                # 兜底 1：内置特殊技能（如 _template，zip 内目录名与 skill_name 不一致，
                # 见 scripts/sync_skills.sh 打包结构）。常规技能保持精确匹配语义，
                # 目录名不一致即视为包内容错乱 → 返回 None（Issue #355 QA 反馈）。
                if skill_name in _BUILTIN_SPECIAL_SKILLS:
                    skill_md_entries = [n for n in names
                                        if n.lower().endswith("skill.md") and n.count("/") == 1]
                    if len(skill_md_entries) == 1:
                        candidates.append(skill_md_entries[0])
            if not candidates:
                # 兜底 2：根目录下的 skill.md（任意大小写）
                for n in names:
                    if n.lower().endswith("skill.md") and n.count("/") == 1 and n.split("/")[0] == skill_name:
                        candidates.append(n)
            if not candidates:
                return None
            raw = zf.read(candidates[0])
            return raw.decode("utf-8-sig", errors="replace")
    except Exception as e:
        log.warning(f"extract_skill_md failed: {e}")
        return None



def list_zip_sub_skills(zip_bytes: bytes, skill_name: str) -> list:
    if not zip_bytes or not skill_name:
        return []
    subs: dict = {}
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            for n in names:
                parts = n.rstrip("/").split("/")
                if (len(parts) != 4 or parts[0] != skill_name
                        or parts[1] != "references" or parts[3].lower() != "skill.md"):
                    continue
                sub_name = parts[2]
                if not sub_name or sub_name in (".", "..") or sub_name in subs:
                    continue
                try:
                    front = zf.read(n).decode("utf-8-sig", errors="replace")[:500]
                except Exception:
                    front = ""
                display_name, description = sub_name, ""
                m = re.search(r'description:\s*["\']?(.*?)["\']?$', front, re.MULTILINE)
                if m:
                    description = m.group(1)[:200]
                dm = re.search(r'name:\s*["\']?(.*?)["\']?$', front, re.MULTILINE)
                if dm:
                    display_name = dm.group(1)
                prefix = f"{skill_name}/references/{sub_name}/"
                file_count = sum(1 for x in names if x.startswith(prefix) and not x.endswith("/"))
                subs[sub_name] = {
                    "name": sub_name,
                    "display_name": display_name,
                    "description": description,
                    "file_count": file_count,
                    "readable": True,
                }
    except Exception as e:
        log.warning(f"list_zip_sub_skills failed: {e}")
        return []
    return [subs[k] for k in sorted(subs)]


def read_zip_sub_skill(zip_bytes: bytes, skill_name: str, sub_name: str) -> dict | None:
    if not zip_bytes or not skill_name or not sub_name:
        return None
    if "/" in sub_name or sub_name in (".", ".."):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            entry = f"{skill_name}/references/{sub_name}/SKILL.md"
            if entry not in names:
                return None
            content = zf.read(entry).decode("utf-8-sig", errors="replace")
            refs = []
            ref_prefix = f"{skill_name}/references/{sub_name}/references/"
            for n in sorted(names):
                if not n.startswith(ref_prefix) or n.endswith("/"):
                    continue
                rest = n[len(ref_prefix):]
                if not rest or "/" in rest:
                    continue
                try:
                    refs.append({"name": rest, "content": zf.read(n).decode("utf-8", errors="replace")[:2000]})
                except Exception:
                    refs.append({"name": rest, "content": ""})
            return {"content": content, "references": refs}
    except Exception as e:
        log.warning(f"read_zip_sub_skill failed: {e}")
        return None
