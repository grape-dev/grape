"""Issue #6082：run 落盘时将 ``input.json`` 登记为 artifact 并回填 ``meta.input_hash``。

背景（用户反馈 24929）：clean_persist 收据的「上游零篡改」一项缺少可独立重算的锚点——
引擎 run 的 ``runs/<id>/input.json`` 未被登记为 run artifact（artifact 接口按 stage+path
取回返回 404），``meta.input_hash`` 也为空，qa/sre 只能显式声明「不可验」。

**接入边界（与 Issue #5217 / #5928 同型）**：``runs/<id>/`` 的落盘与 artifact 接口都在
**任务编排运行时（vod 服务）**内；本仓 ``grape`` 只提供共享组件。本模块是 vod 侧落盘、
artifact 取回、收据核验三处唯一复用的实现，接入契约见
``docs/issue-6082/integration.md``。

本模块只依赖标准库，不改变 engine 既有清洗/统计逻辑，只做三件事：

1. **登记**：``register_input_artifact(run_dir)`` 读取 ``<run_dir>/input.json``，把
   ``sha256`` / ``size`` 写入 run 级 ``meta.json`` 的 ``input_hash`` 等字段，并在
   ``artifacts.json`` 清单登记 ``{stage, path, source, sha256, size}``，使 artifact 接口
   可按 stage+path 取回（不再 404）；
2. **取回**：``resolve_artifact`` / ``read_artifact`` 按 stage+path 解析清单并读取源文件，
   路径安全按不可信输入处理（拒绝 ``..``、绝对路径、符号链接逃逸）；
3. **独立核验**：``verify_input_integrity`` / ``build_input_integrity_receipt`` 用
   ``meta.input_hash`` 对 artifact 内容（或已登记 ``meta.input_source``）重算 sha256；缺登记/缺文件
   时返回 ``verifiable=False`` 并带 ``warning``，**绝不静默判通过**。

所有落盘走同目录 tmp + ``os.replace``（原子替换），并发登记在进程内 path 级锁 +
best-effort ``fcntl`` 文件锁内做「读-改-写」，避免并发 run 写坏 meta/清单。
"""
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
    "atomic_write_json",
    "register_input_artifact",
    "resolve_artifact",
    "read_artifact",
    "list_artifacts",
    "verify_input_integrity",
    "build_input_integrity_receipt",
]

# run 目录内的固定文件名（引擎落盘约定，artifact 接口复用）。
INPUT_STAGE = "input"
INPUT_PATH = "input.json"
RUN_META_FILE = "meta.json"
ARTIFACT_MANIFEST_FILE = "artifacts.json"
MANIFEST_VERSION = 1

# meta.json 字段（只增不改，向后兼容已有 run meta）。
FIELD_INPUT_HASH = "input_hash"
FIELD_INPUT_STAGE = "input_stage"
FIELD_INPUT_PATH = "input_path"
FIELD_INPUT_SOURCE = "input_source"
FIELD_INPUT_SIZE = "input_size"
FIELD_INPUT_REGISTERED_AT = "input_registered_at"
FIELD_UPDATED_AT = "updated_at"

CONTENT_TYPE_JSON = "application/json"

# stage 名：单段、不以点开头、不含路径分隔符（input / 01_clean / A_classify 均通过）。
_STAGE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\u4e00-\u9fff-]*")


class RunInputArtifactError(Exception):
    """input artifact 登记/取回/核验基类；``code`` 供路由映射 404/400/409 语义。"""

    code = "run_input_artifact_error"

    def __init__(self, message: str = "", *, available=None):
        self.available = list(available or [])
        super().__init__(message)


class RunArtifactPathNotAllowed(RunInputArtifactError):
    """stage/path 越界（目录穿越、绝对路径、符号链接逃逸）→ 路由侧 400 拒读。"""

    code = "artifact_path_not_allowed"


class RunInputMissing(RunInputArtifactError):
    """run 目录或 input.json 不存在 → 无法登记。"""

    code = "input_missing"


class RunArtifactNotFound(RunInputArtifactError):
    """artifact 清单无该 stage+path（或源文件已缺失）→ 路由侧 404。"""

    code = "artifact_not_found"


class RunArtifactManifestInvalid(RunInputArtifactError):
    """artifacts.json 结构非法（非对象/artifacts 非列表）→ 显式失败，不静默丢登记。"""

    code = "artifact_manifest_invalid"


# ── 路径与安全 ────────────────────────────────────────────────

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
    """把 ``rel`` 解析到 ``base_dir`` 下的真实路径；越界（含符号链接逃逸）即拒。"""
    clean = _norm_relpath(rel)
    base_real = os.path.realpath(base_dir)
    cand = os.path.join(base_dir, *clean.split("/"))
    cand_real = os.path.realpath(cand)
    if cand_real != base_real and not cand_real.startswith(base_real + os.sep):
        raise RunArtifactPathNotAllowed(f"路径越界: {rel!r}")
    return cand


# ── 原子读写与并发 ────────────────────────────────────────────

def read_json(path: str, default=None):
    """读取 JSON 文件；不存在返回 ``default``，损坏抛 ``ValueError``（不静默吞）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def atomic_write_json(path: str, payload) -> None:
    """同目录 tmp + ``os.replace`` 原子替换，``os.replace`` 后 fsync 父目录（best-effort）。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp",
                               dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


_LOCK_REGISTRY_GUARD = threading.Lock()


class _PathLock:
    __slots__ = ("lock", "refs")

    def __init__(self):
        self.lock = threading.Lock()
        self.refs = 0


_LOCK_REGISTRY: dict[str, _PathLock] = {}


@contextmanager
def _path_lock(path: str):
    """进程内 path 级锁（引用计数回收）+ best-effort 跨进程 flock。"""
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


# ── hash ─────────────────────────────────────────────────────

# 数值口径（平台待决策清单 / MR !3080 B2 占位法，policy bound 非实测最终值）：
#   _HASH_CHUNK_BYTES=65536 <undecided: 需要典型 run_dir/input.json 大小分布与
#     64KiB vs 其他块大小的哈希耗时实测来收敛>
# 保留 env override，测量数据到位后收敛最终值（见 docs/issue-*/pending-values.md）。
def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_HASH_CHUNK_BYTES = _env_int("RUN_INPUT_HASH_CHUNK_BYTES", 65536)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(bytes(data or b"")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_input_hash(run_dir: str) -> str:
    """重算 ``<run_dir>/input.json`` 的 sha256；文件缺失抛 ``RunInputMissing``。"""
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


# ── 清单读写 ─────────────────────────────────────────────────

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


# ── 登记 ─────────────────────────────────────────────────────

def register_input_artifact(run_dir: str, *, stage: str = INPUT_STAGE,
                            path: str = INPUT_PATH, source: str = INPUT_PATH,
                            now=None, extra_meta: dict | None = None) -> dict:
    """把 ``input.json`` 登记为 run artifact，并回填 ``meta.input_hash``。

    - 源文件默认 ``<run_dir>/input.json``；``source`` 必须是 run 目录内的相对路径（安全校验）；
    - ``meta.json`` 写入 ``input_hash`` / ``input_stage`` / ``input_path`` / ``input_source``
      / ``input_size`` / ``input_registered_at`` / ``updated_at``（其余旧字段保留）；
    - ``artifacts.json`` 按 ``(stage, path)`` 幂等 upsert 一条记录；
    - 返回登记记录（可直接作为 artifact 接口 200 主体的一部分）。

    源文件缺失 → ``RunInputMissing``（fail-closed，不写空 hash）。
    """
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


# ── 取回 ─────────────────────────────────────────────────────

def list_artifacts(run_dir: str) -> list[dict]:
    """列出清单中的 artifact 记录（不校验源文件是否仍存在）。"""
    run_dir = _norm_run_dir(run_dir)
    return [dict(a) for a in _read_manifest(run_dir).get("artifacts") or []]


def resolve_artifact(run_dir: str, stage: str, path: str) -> dict:
    """按 stage+path 解析 artifact 登记记录；未登记 → ``RunArtifactNotFound``（404）。"""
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
    """按 stage+path 读取 artifact 内容（文本 + 元数据 + 现场 hash 比对）。"""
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


# ── 独立核验 / 收据 ──────────────────────────────────────────

def _load_run_meta(run_dir: str) -> dict:
    try:
        meta = read_json(os.path.join(run_dir, RUN_META_FILE), default=None)
    except ValueError:
        meta = None
    return dict(meta) if isinstance(meta, dict) else {}


def verify_input_integrity(run_dir: str, *, artifact_bytes: bytes | None = None,
                           meta: dict | None = None) -> dict:
    """用 ``meta.input_hash`` 重算核验「上游零篡改」。

    核验对象优先级：显式 ``artifact_bytes``（下游取回的 artifact 内容）> 已登记的
    ``meta.input_source``（经 ``_resolve_within`` 安全解析）> 缺省 ``<run_dir>/input.json``
    （存量 run 无 ``input_source`` 字段时）。缺 ``input_hash`` / 缺文件一律
    ``verifiable=False``，带 ``code`` 与 ``warning``，不当作通过。

    失败戳记按真实原因区分（``warning`` 不谎报 ``input.json`` 缺失）：

    - ``input_hash_missing``：``meta.input_hash`` 未登记；
    - ``input_source_missing``：已登记 ``meta.input_source`` 文件缺失；
    - ``input_source_invalid``：已登记 ``meta.input_source`` 越界/非法，无法安全解析；
    - ``input_missing``：未登记 source 且缺省 ``<run_dir>/input.json`` 缺失。
    """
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
    """构造 clean_persist 收据「上游零篡改」项；不可验/不一致时告警并显式标记。

    返回（字段只增不改）：``{item, verifiable, match, expected, actual, code, warning}``。
    """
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