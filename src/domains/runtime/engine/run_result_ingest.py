from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager

from src.domains.runtime.engine.run_stage_meta import read_json

log = logging.getLogger("devops-bot")

__all__ = [
    "STATUS_INGESTED",
    "STATUS_SKIPPED",
    "STATUS_FAILED",
    "SUCCESS",
    "is_safe_run_id",
    "read_stage_status",
    "chain_all_success",
    "scan_ingest_candidates",
    "ingest_run_once",
    "sweep_ingest",
]

STATUS_INGESTED = "ingested"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
SUCCESS = "success"

_LOCK_REGISTRY_GUARD = threading.Lock()


class _RunLock:

    __slots__ = ("lock", "refs")

    def __init__(self):
        self.lock = threading.Lock()
        self.refs = 0


_LOCK_REGISTRY: dict[str, _RunLock] = {}


def _norm_run_id(run_id) -> str:
    return str(run_id or "").strip()


def is_safe_run_id(run_id) -> bool:
    rid = _norm_run_id(run_id)
    if not rid or rid in (".", ".."):
        return False
    if rid.startswith("."):
        return False
    if "/" in rid or "\\" in rid or os.sep in rid:
        return False
    return True


@contextmanager
def _run_lock(run_id: str):
    with _LOCK_REGISTRY_GUARD:
        entry = _LOCK_REGISTRY.get(run_id)
        if entry is None:
            entry = _RunLock()
            _LOCK_REGISTRY[run_id] = entry
        entry.refs += 1
    entry.lock.acquire()
    try:
        yield
    finally:
        entry.lock.release()
        with _LOCK_REGISTRY_GUARD:
            entry.refs -= 1
            if entry.refs <= 0:
                _LOCK_REGISTRY.pop(run_id, None)


def read_stage_status(run_dir: str, stage: str) -> str:
    st = str(stage or "").strip()
    if not st or "/" in st or "\\" in st or st in (".", ".."):
        return ""
    meta = read_json(os.path.join(run_dir, st, "meta.json"))
    return str(meta.get("status") or "").strip().lower()


def chain_all_success(run_dir: str, stages) -> bool:
    sts = [str(s or "").strip() for s in (stages or ())]
    if not sts or not os.path.isdir(run_dir):
        return False
    return all(read_stage_status(run_dir, s) == SUCCESS for s in sts)


def _iter_run_dirs(runs_root: str):
    try:
        names = sorted(os.listdir(runs_root))
    except OSError as exc:
        log.warning(f"run_result_ingest: list runs_root failed {runs_root}: {exc}")
        return
    for name in names:
        if not is_safe_run_id(name):
            continue
        path = os.path.join(runs_root, name)
        if os.path.isdir(path):
            yield name, path


def scan_ingest_candidates(runs_root: str, stages, result_exists) -> list[str]:
    root = str(runs_root or "").strip()
    if not root or not os.path.isdir(root) or not callable(result_exists):
        return []
    out: list[str] = []
    for run_id, run_dir in _iter_run_dirs(root):
        if not chain_all_success(run_dir, stages):
            continue
        try:
            exists = bool(result_exists(run_id))
        except Exception as exc:  # noqa: BLE001 - 判重失败按未入库处理，跳过该 run 不阻断整轮
            log.warning(f"run_result_ingest: result_exists failed run={run_id}: {exc}")
            continue
        if not exists:
            out.append(run_id)
    return out


def ingest_run_once(run_id, result_exists, ingest) -> dict:
    rid = _norm_run_id(run_id)
    if not is_safe_run_id(rid):
        return {"run_id": rid, "status": STATUS_FAILED, "error": "unsafe_run_id"}
    if not callable(result_exists) or not callable(ingest):
        return {"run_id": rid, "status": STATUS_FAILED, "error": "missing_callback"}

    try:
        if result_exists(rid):
            return {"run_id": rid, "status": STATUS_SKIPPED,
                    "reason": "already_ingested"}
    except Exception as exc:  # noqa: BLE001 - 判重失败按未入库处理，由主过程兜底
        return {"run_id": rid, "status": STATUS_FAILED,
                "error": f"result_exists_failed: {exc}"}

    with _run_lock(rid):
        try:
            if result_exists(rid):
                return {"run_id": rid, "status": STATUS_SKIPPED,
                        "reason": "already_ingested"}
            ingest(rid)
        except Exception as exc:  # noqa: BLE001 - 单 run 入库失败不阻断扫描
            return {"run_id": rid, "status": STATUS_FAILED, "error": str(exc)}
    return {"run_id": rid, "status": STATUS_INGESTED}


def sweep_ingest(runs_root: str, stages, result_exists, ingest) -> dict:
    counts = {"scanned_ok": True, "candidates": 0, "ingested": 0,
              "skipped": 0, "failed": 0, "run_ids": []}
    root = str(runs_root or "").strip()
    if not root or not os.path.isdir(root):
        counts["scanned_ok"] = False
        return counts
    candidates = scan_ingest_candidates(root, stages, result_exists)
    counts["candidates"] = len(candidates)
    for rid in candidates:
        result = ingest_run_once(rid, result_exists, ingest)
        status = result.get("status")
        if status == STATUS_INGESTED:
            counts["ingested"] += 1
            counts["run_ids"].append(rid)
        elif status == STATUS_SKIPPED:
            counts["skipped"] += 1
        else:
            counts["failed"] += 1
    return counts