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
    "file_lock",
    "now_iso",
    "norm_status",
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


def norm_status(value) -> str:
    return str(value or "").strip().lower()


def now_iso(now=None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc).isoformat()
        return now.astimezone(timezone.utc).isoformat()
    return str(now)


def is_terminal_status(status) -> bool:
    return norm_status(status) in TERMINAL_STATUSES


def current_fill_round(meta) -> int:
    raw = _as_meta_dict(meta).get(FIELD_FILL_ROUND)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def begin_stage_round(meta, *, now=None) -> dict:
    out = _as_meta_dict(meta)
    old_hash = str(out.get(FIELD_OUTPUT_HASH) or "")
    old_updated = str(out.get(FIELD_UPDATED_AT) or "")
    stamp = now_iso(now)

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
    st = norm_status(status)
    if st not in TERMINAL_STATUSES:
        raise ValueError(
            f"finish_stage_round only accepts terminal status, got: {status!r}")

    out = _as_meta_dict(meta)
    out[FIELD_STATUS] = st
    out[FIELD_STATE] = st
    out[FIELD_OUTPUT_HASH] = str(output_hash or "")
    out[FIELD_UPDATED_AT] = now_iso(now)
    if FIELD_FILL_ROUND in out:
        out[FIELD_FILL_ROUND] = current_fill_round(out)
    if isinstance(extra, dict) and extra:
        out.update(extra)
    return out


def expose_stage_meta(meta) -> dict:
    src = _as_meta_dict(meta)
    out = dict(src)
    out.pop(PREV_FIELD_OUTPUT_HASH, None)
    out.pop(PREV_FIELD_UPDATED_AT, None)

    st = norm_status(out.get(FIELD_STATUS) or out.get(FIELD_STATE))
    if st:
        out[FIELD_STATUS] = st
    if st and not is_terminal_status(st):
        out[FIELD_OUTPUT_HASH] = ""
    elif FIELD_OUTPUT_HASH in out:
        out[FIELD_OUTPUT_HASH] = str(out.get(FIELD_OUTPUT_HASH) or "")
    if st == STATUS_RUNNING:
        out[FIELD_STATE] = STATUS_RUNNING

    out[FIELD_FILL_ROUND] = current_fill_round(src)
    return out


def read_json(path, default=None) -> dict:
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
def file_lock(path: str):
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

    def __init__(self, path: str):
        p = str(path or "").strip()
        if not p:
            raise ValueError("StageMetaFile requires a non-empty path")
        self.path = p

    def read(self) -> dict:
        return read_json(self.path)

    def begin(self, *, now=None) -> dict:
        with file_lock(self.path):
            meta = begin_stage_round(self.read(), now=now)
            atomic_write_json(self.path, meta)
            return meta

    def finish(self, *, status, output_hash, now=None, extra=None) -> dict:
        with file_lock(self.path):
            meta = finish_stage_round(
                self.read(), status=status, output_hash=output_hash,
                now=now, extra=extra)
            atomic_write_json(self.path, meta)
            return meta

    def view(self) -> dict:
        return expose_stage_meta(self.read())