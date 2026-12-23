from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

log = logging.getLogger("devops-bot")

__all__ = [
    "INPUT_STAGE",
    "INPUT_PATH",
    "RUN_META_FILE",
    "ARTIFACT_MANIFEST_FILE",
    "MANIFEST_VERSION",
    "FIELD_INPUT_HASH",
    "FIELD_INPUT_STAGE",
    "FIELD_INPUT_PATH",
    "FIELD_INPUT_SOURCE",
    "FIELD_INPUT_SIZE",
    "FIELD_INPUT_REGISTERED_AT",
    "FIELD_UPDATED_AT",
    "RunInputArtifactError",
    "RunArtifactPathNotAllowed",
    "RunInputMissing",
    "RunArtifactNotFound",
    "RunArtifactManifestInvalid",
    "sha256_bytes",
    "sha256_file",
    "compute_input_hash",
    "read_json",
    "env_int",
    "fsync_dir",
    "atomic_write_bytes",
    "atomic_write_json",
    "register_input_artifact",
    "resolve_artifact",
    "read_artifact",
    "list_artifacts",
    "verify_input_integrity",
    "build_input_integrity_receipt",
]

INPUT_STAGE = "input"
INPUT_PATH = "input.json"
RUN_META_FILE = "meta.json"
ARTIFACT_MANIFEST_FILE = "artifacts.json"
MANIFEST_VERSION = 1

FIELD_INPUT_HASH = "input_hash"
FIELD_INPUT_STAGE = "input_stage"
FIELD_INPUT_PATH = "input_path"
FIELD_INPUT_SOURCE = "input_source"
FIELD_INPUT_SIZE = "input_size"
FIELD_INPUT_REGISTERED_AT = "input_registered_at"
FIELD_UPDATED_AT = "updated_at"

CONTENT_TYPE_JSON = "application/json"

_STAGE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\u4e00-\u9fff-]*")


class RunInputArtifactError(Exception):

    code = "run_input_artifact_error"

    def __init__(self, message: str = "", *, available=None):
        self.available = list(available or [])
        super().__init__(message)


class RunArtifactPathNotAllowed(RunInputArtifactError):

    code = "artifact_path_not_allowed"


class RunInputMissing(RunInputArtifactError):

    code = "input_missing"


class RunArtifactNotFound(RunInputArtifactError):

    code = "artifact_not_found"


class RunArtifactManifestInvalid(RunInputArtifactError):

    code = "artifact_manifest_invalid"



def _norm_run_dir(run_dir) -> str:
    raw = str(run_dir or "").strip()
    if not raw:
        raise RunInputMissing("run_dir 为空")
    return os.path.abspath(raw)


def _norm_stage(stage) -> str:
    s = str(stage or "").strip()
    if not s or s in (".", "..") or not _STAGE_RE.fullmatch(s):
        raise RunArtifactPathNotAllowed(f"非法 stage 名: {stage!r}")
    return s


def _norm_relpath(rel) -> str:
    r = str(rel or "").strip()
    if not r or "\x00" in r or r.startswith(("/", "\\")):
        raise RunArtifactPathNotAllowed(f"非法相对路径: {rel!r}")
    parts = r.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise RunArtifactPathNotAllowed(f"非法相对路径: {rel!r}")
    return "/".join(parts)


def _resolve_within(base_dir: str, rel: str) -> str:
    clean = _norm_relpath(rel)
    base_real = os.path.realpath(base_dir)
    cand = os.path.join(base_dir, *clean.split("/"))
    cand_real = os.path.realpath(cand)
    if cand_real != base_real and not cand_real.startswith(base_real + os.sep):
        raise RunArtifactPathNotAllowed(f"路径越界: {rel!r}")
    return cand


# ── 原子读写与并发 ────────────────────────────────────────────

def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def fsync_dir(directory: str) -> None:
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp",
                               dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(directory)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def atomic_write_json(path: str, payload) -> None:
    data = json.dumps(payload, ensure_ascii=False, indent=2,
                      sort_keys=True).encode("utf-8")
    atomic_write_bytes(path, data)


_LOCK_REGISTRY_GUARD = threading.Lock()


class _PathLock:
    __slots__ = ("lock", "refs")

    def __init__(self):
        self.lock = threading.Lock()
        self.refs = 0


_LOCK_REGISTRY: dict[str, _PathLock] = {}


@contextmanager
def _path_lock(path: str):
    key = os.path.abspath(path)
    with _LOCK_REGISTRY_GUARD:
        entry = _LOCK_REGISTRY.get(key)
        if entry is None:
            entry = _PathLock()
            _LOCK_REGISTRY[key] = entry
        entry.refs += 1
    entry.lock.acquire()
    fh = None
    try:
        try:
            import fcntl
            fh = open(key + ".lock", "a+")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            fh = None
        yield
    finally:
        if fh is not None:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()
        entry.lock.release()
        with _LOCK_REGISTRY_GUARD:
            entry.refs -= 1
            if entry.refs <= 0:
                _LOCK_REGISTRY.pop(key, None)


# 数值口径（平台待决策清单 / MR !3080 B2 占位法，policy bound 非实测最终值）：
#   _HASH_CHUNK_BYTES=65536 <undecided: 需要典型 run_dir/input.json 大小分布与
#     64KiB vs 其他块大小的哈希耗时实测来收敛>
# 保留 env override，测量数据到位后收敛最终值（见 docs/issue-*/pending-values.md）。

def env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_HASH_CHUNK_BYTES = env_int("RUN_INPUT_HASH_CHUNK_BYTES", 65536)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(bytes(data or b"")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_input_hash(run_dir: str) -> str:
    p = os.path.join(run_dir, INPUT_PATH)
    if not os.path.isfile(p):
        raise RunInputMissing(f"runs/<id>/input.json 缺失: {run_dir}")
    return sha256_file(p)


def _now_iso(now=None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc).isoformat()
        return now.astimezone(timezone.utc).isoformat()
    return str(now)



def _manifest_path(run_dir: str) -> str:
    return os.path.join(run_dir, ARTIFACT_MANIFEST_FILE)


def _read_manifest(run_dir: str) -> dict:
    try:
        data = read_json(_manifest_path(run_dir), default=None)
    except ValueError as e:
        raise RunArtifactManifestInvalid(
            f"artifacts.json 损坏（非 JSON）: {run_dir}: {e}") from None
    if data is None:
        return {"version": MANIFEST_VERSION, "artifacts": []}
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        raise RunArtifactManifestInvalid(
            f"artifacts.json 结构非法（需 object 且 artifacts 为 list）: {run_dir}")
    out = dict(data)
    out.setdefault("version", MANIFEST_VERSION)
    out["artifacts"] = [a for a in out["artifacts"] if isinstance(a, dict)]
    return out


def _available_pairs(manifest: dict) -> list[str]:
    return [f"{a.get('stage')}/{a.get('path')}" for a in manifest.get("artifacts") or []
            if a.get("stage") and a.get("path")]


def _upsert_artifact(manifest: dict, record: dict) -> None:
    arts = manifest["artifacts"]
    for i, a in enumerate(arts):
        if a.get("stage") == record["stage"] and a.get("path") == record["path"]:
            arts[i] = record
            return
    arts.append(record)



def register_input_artifact(run_dir: str, *, stage: str = INPUT_STAGE,
                            path: str = INPUT_PATH, source: str = INPUT_PATH,
                            now=None, extra_meta: dict | None = None) -> dict:
    run_dir = _norm_run_dir(run_dir)
    if not run_dir or not os.path.isdir(run_dir):
        raise RunInputMissing(f"run 目录不存在: {run_dir}")
    stage = _norm_stage(stage)
    path = _norm_relpath(path)
    source = _norm_relpath(source)
    src_path = _resolve_within(run_dir, source)
    if not os.path.isfile(src_path):
        raise RunInputMissing(f"input 源文件缺失: {source}（run_dir={run_dir}）")

    digest = sha256_file(src_path)
    size = os.path.getsize(src_path)
    stamp = _now_iso(now)

    record = {
        "stage": stage,
        "path": path,
        "source": source,
        "sha256": digest,
        "size": size,
        "content_type": CONTENT_TYPE_JSON,
        "registered_at": stamp,
    }

    meta_path = os.path.join(run_dir, RUN_META_FILE)
    with _path_lock(meta_path):
        try:
            meta = read_json(meta_path, default=None)
        except ValueError as e:
            raise RunArtifactManifestInvalid(f"meta.json 损坏（非 JSON）: {run_dir}: {e}") from None
        meta = dict(meta) if isinstance(meta, dict) else {}
        meta.update({
            FIELD_INPUT_HASH: digest,
            FIELD_INPUT_STAGE: stage,
            FIELD_INPUT_PATH: path,
            FIELD_INPUT_SOURCE: source,
            FIELD_INPUT_SIZE: size,
            FIELD_INPUT_REGISTERED_AT: stamp,
            FIELD_UPDATED_AT: stamp,
        })
        if isinstance(extra_meta, dict) and extra_meta:
            meta.update(extra_meta)
        atomic_write_json(meta_path, meta)

    manifest_path = _manifest_path(run_dir)
    with _path_lock(manifest_path):
        manifest = _read_manifest(run_dir)
        _upsert_artifact(manifest, record)
        atomic_write_json(manifest_path, manifest)

    return dict(record)



def list_artifacts(run_dir: str) -> list[dict]:
    run_dir = _norm_run_dir(run_dir)
    return [dict(a) for a in _read_manifest(run_dir).get("artifacts") or []]


def resolve_artifact(run_dir: str, stage: str, path: str) -> dict:
    run_dir = _norm_run_dir(run_dir)
    stage = _norm_stage(stage)
    path = _norm_relpath(path)
    manifest = _read_manifest(run_dir)
    for a in manifest.get("artifacts") or []:
        if a.get("stage") == stage and a.get("path") == path:
            src = _resolve_within(run_dir, str(a.get("source") or ""))
            if not os.path.isfile(src):
                raise RunArtifactNotFound(
                    f"artifact 源文件已缺失: {stage}/{path}",
                    available=_available_pairs(manifest))
            return dict(a)
    raise RunArtifactNotFound(
        f"artifact 未登记: {stage}/{path}（artifact 接口将返回 404）",
        available=_available_pairs(manifest))


def read_artifact(run_dir: str, stage: str, path: str) -> dict:
    rec = resolve_artifact(run_dir, stage, path)
    src = _resolve_within(run_dir, str(rec.get("source") or ""))
    with open(src, "rb") as f:
        data = f.read()
    actual = sha256_bytes(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
    return {
        "stage": rec["stage"],
        "path": rec["path"],
        "source": rec["source"],
        "sha256": rec.get("sha256", ""),
        "actual_sha256": actual,
        "hash_match": actual == rec.get("sha256", ""),
        "size": len(data),
        "content_type": rec.get("content_type", CONTENT_TYPE_JSON),
        "text": text,
        "bytes": len(data),
    }



def _load_run_meta(run_dir: str) -> dict:
    try:
        meta = read_json(os.path.join(run_dir, RUN_META_FILE), default=None)
    except ValueError:
        meta = None
    return dict(meta) if isinstance(meta, dict) else {}


def verify_input_integrity(run_dir: str, *, artifact_bytes: bytes | None = None,
                           meta: dict | None = None) -> dict:
    run_dir = _norm_run_dir(run_dir)
    meta = dict(meta) if isinstance(meta, dict) else _load_run_meta(run_dir)
    expected = str(meta.get(FIELD_INPUT_HASH) or "")
    actual = ""
    source = ""
    registered_source = ""
    rel_source = INPUT_PATH
    path_invalid = False
    if artifact_bytes is not None:
        actual = sha256_bytes(artifact_bytes)
        source = "artifact"
    else:
        # 登记口径 = 核验口径：以 meta.input_source 为核验对象（经 _resolve_within 安全解析），
        # 缺省回退 <run_dir>/input.json（存量 run 无 input_source 字段）。若已登记的 source
        # 越界/非法，按不可验处理，不退回 input.json 造成口径漂移。
        registered_source = str(meta.get(FIELD_INPUT_SOURCE) or "").strip()
        rel_source = registered_source or INPUT_PATH
        source = rel_source
        try:
            p = _resolve_within(run_dir, rel_source)
        except RunArtifactPathNotAllowed:
            p = ""
            path_invalid = True
        if p and os.path.isfile(p):
            actual = sha256_file(p)

    base = {
        "item": "upstream_untampered",
        "expected": expected,
        "actual": actual,
        "source": source,
    }
    if not expected:
        return {**base, "verifiable": False, "match": False,
                "code": "input_hash_missing",
                "warning": "meta.input_hash 未登记：上游零篡改不可独立核验（存量 run 需补登记）"}
    if not actual:
        if path_invalid:
            return {**base, "verifiable": False, "match": False,
                    "code": "input_source_invalid",
                    "warning": f"已登记 meta.input_source={rel_source!r} 越界/非法："
                               "无法安全解析，无法重算上游零篡改"}
        if registered_source:
            return {**base, "verifiable": False, "match": False,
                    "code": "input_source_missing",
                    "warning": f"已登记 meta.input_source={rel_source!r} 缺失："
                               "无法重算上游零篡改"}
        return {**base, "verifiable": False, "match": False,
                "code": "input_missing",
                "warning": "runs/<id>/input.json 缺失：无法重算上游零篡改"}
    match = expected == actual
    return {**base, "verifiable": True, "match": match,
            "code": "ok" if match else "input_hash_mismatch",
            "warning": "" if match else "重算 sha256 与 meta.input_hash 不一致：上游可能被篡改"}


def build_input_integrity_receipt(run_dir: str, *, artifact_bytes: bytes | None = None,
                                  meta: dict | None = None) -> dict:
    res = verify_input_integrity(run_dir, artifact_bytes=artifact_bytes, meta=meta)
    receipt = {
        "item": res["item"],
        "verifiable": res["verifiable"],
        "match": res["match"],
        "expected": res["expected"],
        "actual": res["actual"],
        "code": res["code"],
        "warning": res["warning"],
    }
    if receipt["verifiable"] and not receipt["match"]:
        log.warning("run_input_artifact: 上游零篡改核验不一致 run_dir=%s expected=%s actual=%s",
                    run_dir, receipt["expected"], receipt["actual"])
    elif not receipt["verifiable"]:
        log.warning("run_input_artifact: 上游零篡改不可验 run_dir=%s code=%s",
                    run_dir, receipt["code"])
    return receipt