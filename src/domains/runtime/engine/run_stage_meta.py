"""Issue #5217：run stage meta 的「同轮一致」状态机（重判期间不暴露上一轮终态）。

背景：fill-empty 重判（rerun）启动后，``POST step/classify/run`` 已返回 running，
但 ``GET /api/vod/runs/{id}`` 中 ``A_classify.meta`` 在整个执行期间仍保持上一轮
``status=success`` + 旧 ``output_hash``（``updated_at`` 不变），直到产物落盘才一次性
翻新。按 ``meta.status ∈ {success, failed}`` 轮询的调用方会在第一拍误判终态并读取旧
产物哈希。

本模块把「触发 / 落盘 / 读取」三条路径收敛为**唯一实现**（禁止各节点自行改写 meta
导致口径漂移），只依赖标准库，供任务编排运行时（vod 服务）按接入契约直接调用：

1. **触发**：``begin_stage_round`` 立即把本轮置 ``running``（同时写 ``state``），
   ``fill_round`` 单调 +1，旧 ``output_hash`` 隔离到内部字段 ``prev_output_hash``，
   本轮对外可见的 ``output_hash`` 清空 —— 首拍即见 running，绝不把上一轮 hash 当本轮。
2. **落盘**：``finish_stage_round`` 一次性组装终态 + 新 ``output_hash`` + ``updated_at``，
   再由 ``atomic_write_json`` 原子替换，读侧永远不会看到「终态 + 旧 hash」的中间态。
3. **读取**：``expose_stage_meta`` 只暴露同一轮的组合：非终态轮强制 ``output_hash`` 为空，
   内部轮次字段（``prev_output_hash`` / ``prev_updated_at``）不下发；``fill_round`` 作为
   纯增量字段始终可读（缺省 0），既有只读 ``status`` / ``output_hash`` 的调用方向后兼容。

接入契约（写侧 / 读侧改动点在 vod 运行时仓库）：重判入口在开始执行前调用
``StageMetaFile.begin``（或 ``begin_stage_round`` + ``atomic_write_json``）；产物落盘时调用
``finish``；``GET /api/vod/runs/{id}`` 组装 meta 时用 ``view`` / ``expose_stage_meta``。
完整消费方改动清单与回归见 ``docs/issue-5217/integration.md``。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

log = logging.getLogger("devops-bot")

# 对外接入契约：消费方只依赖 __all__ 列出的符号。
__all__ = [
    "STATUS_RUNNING",
    "STATUS_SUCCESS",
    "STATUS_FAILED",
    "TERMINAL_STATUSES",
    "FIELD_FILL_ROUND",
    "FIELD_OUTPUT_HASH",
    "FIELD_UPDATED_AT",
    "PREV_FIELD_OUTPUT_HASH",
    "PREV_FIELD_UPDATED_AT",
    "is_terminal_status",
    "current_fill_round",
    "begin_stage_round",
    "finish_stage_round",
    "expose_stage_meta",
    "read_json",
    "atomic_write_json",
    "StageMetaFile",
]

STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
TERMINAL_STATUSES = frozenset({STATUS_SUCCESS, STATUS_FAILED})

FIELD_FILL_ROUND = "fill_round"
FIELD_OUTPUT_HASH = "output_hash"
FIELD_UPDATED_AT = "updated_at"
FIELD_STATUS = "status"
FIELD_STATE = "state"

# 内部字段：只用于审计/回溯上一轮，``expose_stage_meta`` 不下发，避免被当作本轮结果。
PREV_FIELD_OUTPUT_HASH = "prev_output_hash"
PREV_FIELD_UPDATED_AT = "prev_updated_at"

_LOCK_REGISTRY_GUARD = threading.Lock()
_LOCK_REGISTRY: dict[str, threading.Lock] = {}


def _as_meta_dict(meta) -> dict:
    return dict(meta) if isinstance(meta, dict) else {}


def _norm_status(value) -> str:
    return str(value or "").strip().lower()


def _now_iso(now=None) -> str:
    """统一时间戳口径：None → 当前 UTC；datetime → ISO；字符串原样保留（测试注入）。"""
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc).isoformat()
        return now.astimezone(timezone.utc).isoformat()
    return str(now)


def is_terminal_status(status) -> bool:
    """``success`` / ``failed`` 才判终态（大小写与首尾空白归一）。"""
    return _norm_status(status) in TERMINAL_STATUSES


def current_fill_round(meta) -> int:
    """当前轮次；缺失/非法一律按 0（向后兼容旧 meta）。"""
    raw = _as_meta_dict(meta).get(FIELD_FILL_ROUND)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def begin_stage_round(meta, *, now=None) -> dict:
    """重判启动：置 running、轮次 +1、隔离上一轮终态产物。

    - ``status`` / ``state`` = ``running``（首拍即见运行中）；
    - ``fill_round`` = 上一轮 + 1（同一 run 多次重判单调递增）；
    - 上一轮 ``output_hash`` / ``updated_at`` 存入内部 ``prev_*``，本轮
      ``output_hash`` 清空，避免轮询方第一拍读到旧 hash；
    - ``updated_at`` / ``started_at`` 刷新为本轮开始时间。
    """
    out = _as_meta_dict(meta)
    old_hash = str(out.get(FIELD_OUTPUT_HASH) or "")
    old_updated = str(out.get(FIELD_UPDATED_AT) or "")
    stamp = _now_iso(now)

    out[FIELD_FILL_ROUND] = current_fill_round(out) + 1
    out[FIELD_STATUS] = STATUS_RUNNING
    out[FIELD_STATE] = STATUS_RUNNING

    if old_hash:
        out[PREV_FIELD_OUTPUT_HASH] = old_hash
    else:
        out.pop(PREV_FIELD_OUTPUT_HASH, None)
    if old_updated:
        out[PREV_FIELD_UPDATED_AT] = old_updated
    else:
        out.pop(PREV_FIELD_UPDATED_AT, None)

    out[FIELD_OUTPUT_HASH] = ""
    out[FIELD_UPDATED_AT] = stamp
    out["started_at"] = stamp
    return out


def finish_stage_round(meta, *, status, output_hash, now=None, extra=None) -> dict:
    """产物落盘：一次性组装终态 + 新 ``output_hash`` + ``updated_at``。

    只接受 ``success`` / ``failed``；非终态显式 ``ValueError``（防止把 running 误写终态）。
    返回值须整体交给 ``atomic_write_json`` 原子替换，保证读侧不会看到
    「终态 + 旧 hash」的组合。``fill_round`` 保持 begin 写入的当前轮次不变。
    """
    st = _norm_status(status)
    if st not in TERMINAL_STATUSES:
        raise ValueError(
            f"finish_stage_round only accepts terminal status, got: {status!r}")

    out = _as_meta_dict(meta)
    out[FIELD_STATUS] = st
    out[FIELD_STATE] = st
    out[FIELD_OUTPUT_HASH] = str(output_hash or "")
    out[FIELD_UPDATED_AT] = _now_iso(now)
    if FIELD_FILL_ROUND in out:
        out[FIELD_FILL_ROUND] = current_fill_round(out)
    if isinstance(extra, dict) and extra:
        out.update(extra)
    return out


def expose_stage_meta(meta) -> dict:
    """读取侧：只暴露同一轮的组合（同轮一致快照）。

    - 非终态轮（含 running）强制 ``output_hash`` 为空 —— 轮询方不会拿到上一轮产物；
    - 终态轮返回落盘时的 ``output_hash``；
    - 内部 ``prev_output_hash`` / ``prev_updated_at`` 不下发；
    - ``fill_round`` 作为纯增量字段始终输出（旧 meta 缺省 0），不破坏旧调用方。
    """
    src = _as_meta_dict(meta)
    out = dict(src)
    out.pop(PREV_FIELD_OUTPUT_HASH, None)
    out.pop(PREV_FIELD_UPDATED_AT, None)

    st = _norm_status(out.get(FIELD_STATUS) or out.get(FIELD_STATE))
    if st:
        out[FIELD_STATUS] = st
    if st and not is_terminal_status(st):
        # running / dispatched / pending 等非终态：不复用上一轮产物哈希。
        out[FIELD_OUTPUT_HASH] = ""
    elif FIELD_OUTPUT_HASH in out:
        out[FIELD_OUTPUT_HASH] = str(out.get(FIELD_OUTPUT_HASH) or "")
    if st == STATUS_RUNNING:
        out[FIELD_STATE] = STATUS_RUNNING

    out[FIELD_FILL_ROUND] = current_fill_round(src)
    return out


def read_json(path, default=None) -> dict:
    """读 meta JSON；文件缺失/损坏/非对象一律返回 ``default``（缺省空 dict），不抛主链路。"""
    fallback = {} if default is None else default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return fallback
    except (ValueError, OSError) as e:  # noqa: BLE001 - 读失败降级为空快照
        log.warning(f"run_stage_meta: read failed path={path}: {e}")
        return fallback
    return data if isinstance(data, dict) else fallback


def atomic_write_json(path, data) -> str:
    """同目录临时文件 + ``os.replace`` 原子替换（读侧只会看到完整旧/新快照）。"""
    if not isinstance(data, dict):
        raise TypeError(f"stage meta must be a dict, got: {type(data).__name__}")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as _ue:
            log.debug(f"stage meta: temp cleanup failed for {path}: {_ue}")
        raise
    return path


def _thread_lock_for(path: str) -> threading.Lock:
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get(path)
        if lock is None:
            lock = threading.Lock()
            _LOCK_REGISTRY[path] = lock
    return lock


@contextmanager
def _file_lock(path: str):
    """同路径串行化「读-改-原子写」：先进程内线程锁，再 best-effort 跨进程 flock。"""
    lock = _thread_lock_for(path)
    with lock:
        lock_path = path + ".lock"
        directory = os.path.dirname(os.path.abspath(lock_path))
        os.makedirs(directory, exist_ok=True)
        handle = open(lock_path, "a+")
        try:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError) as _le:
                log.debug(f"stage meta: flock(LOCK_EX) unavailable, "
                          f"process-local serialization only: {_le}")
            yield
        finally:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except (ImportError, OSError) as _ue:
                log.debug(f"stage meta: flock(LOCK_UN) failed: {_ue}")
            handle.close()


class StageMetaFile:
    """单 stage meta 文件的同轮一致读写器（触发 / 落盘 / 读取三路径复用）。

    ``path`` 由调用方按运行时目录约定给出（例如 ``<run>/<stage>/meta.json``）。
    ``begin`` / ``finish`` 在锁内执行「读-改-原子写」，并发轮询只会看到完整快照。
    """

    def __init__(self, path: str):
        p = str(path or "").strip()
        if not p:
            raise ValueError("StageMetaFile requires a non-empty path")
        self.path = p

    def read(self) -> dict:
        return read_json(self.path)

    def begin(self, *, now=None) -> dict:
        with _file_lock(self.path):
            meta = begin_stage_round(self.read(), now=now)
            atomic_write_json(self.path, meta)
            return meta

    def finish(self, *, status, output_hash, now=None, extra=None) -> dict:
        with _file_lock(self.path):
            meta = finish_stage_round(
                self.read(), status=status, output_hash=output_hash,
                now=now, extra=extra)
            atomic_write_json(self.path, meta)
            return meta

    def view(self) -> dict:
        return expose_stage_meta(self.read())