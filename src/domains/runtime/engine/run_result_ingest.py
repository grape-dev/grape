"""Issue #6219：非任务驱动场景链末端入库的兜底扫描 + 幂等判重（共享组件）。

## 背景

看门狗（#327 自动入库分支）只扫台账表里 ``RUNNING`` 的场景行
（``findRunningSceneTasks``），引擎 ``step/start`` 直建、无台账行的场景链不在扫描
范围内。这类链即使五段全部成功，结果也只能滞留在 ``run`` 目录，无人入库。

本模块把「候选扫描 + 幂等判重」收敛为唯一实现，供任务编排运行时（vod 服务）
在看门狗里接入兜底分支；接入点与消费方改动清单见
``docs/issue-6219/integration.md``。

## 目录与状态口径

- run 目录约定与 ``run_stage_meta`` 一致：``<runs_root>/<run_id>/<stage>/meta.json``；
- 单段 ``meta.status == "success"`` 视为该段成功；
- 「五段全成」= 调用方给定的全部阶段均 ``success``；
- 「结果表无该 run 行」由调用方注入的 ``result_exists(run_id)`` 判定。

## 幂等保证

1. 入库前先判重：``result_exists(run_id)`` 为真即跳过（已入库不重复入库）；
2. 进程内同一 run 串行化，避免巡检多线程/重入并发入库；
3. 跨进程/多副本的最终幂等由结果表 ``run_id`` 唯一约束或 upsert 保证（调用方职责，
   见集成文档）。本模块不写任何持久状态，只做扫描与判重编排。
"""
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
    """run_id 级锁条目（引用计数回收，避免巡检长期运行无界增长）。"""

    __slots__ = ("lock", "refs")

    def __init__(self):
        self.lock = threading.Lock()
        self.refs = 0


_LOCK_REGISTRY: dict[str, _RunLock] = {}


def _norm_run_id(run_id) -> str:
    return str(run_id or "").strip()


def is_safe_run_id(run_id) -> bool:
    """run_id 只允许单段目录名（拒绝空值、路径分隔符、``..``、隐藏目录）。

    扫描会把 run_id 拼进文件路径，必须在拼接前过滤，避免把 ``../`` 之类带出
    ``runs_root``。
    """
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
    """同一个 run 串行化；引用计数归零即从注册表淘汰（避免无界增长）。"""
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
    """读取单个阶段的状态；meta 缺失/损坏/无 status → 空串（不判成功）。"""
    st = str(stage or "").strip()
    if not st or "/" in st or "\\" in st or st in (".", ".."):
        return ""
    meta = read_json(os.path.join(run_dir, st, "meta.json"))
    return str(meta.get("status") or "").strip().lower()


def chain_all_success(run_dir: str, stages) -> bool:
    """全部给定阶段均为 ``success`` 才为真；stages 为空 → False（不误判全成）。"""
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
    """扫描「全部阶段成功且结果表无该 run 行」的 run，返回 run_id 列表（升序）。

    - 目录不可读/run_id 不安全/阶段未齐 → 跳过，不影响其它 run；
    - ``result_exists`` 抛错 → 该 run 跳过（失败开放，避免扫描整体中断）；
    - 判重只读调用方结果表，不写任何状态。
    """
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
    """对单个 run 幂等入库。

    返回 ``{"run_id", "status": ingested|skipped|failed, "reason"/"error"}``：

    - 入库前 ``result_exists`` 为真 → ``skipped``（``reason=already_ingested``）；
    - 抢到 run 锁后二次判重，防止并发下重复入库；
    - ``ingest(run_id)`` 抛错 → ``failed``，不向上抛（看门狗单 run 失败不阻断整轮）。
    """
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
    """看门狗兜底入口：扫描候选并逐个幂等入库，返回本轮统计。

    返回 ``{"scanned_ok": bool, "candidates", "ingested", "skipped", "failed",
    "run_ids"}``；``run_ids`` 为本轮候选中已入库/已跳过的 run。
    """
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