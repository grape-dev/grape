"""mgmt 侧审计队列消费者：锁内轮转 caller 活跃文件后，批量入链。

生产者按 caller 共用活跃 `.jsonl` 文件并在跨进程锁内追加；消费者在同一把锁内
rename 为独占 processing 文件，生产者随后写新活跃文件，避免并发追加丢行。
- 流式读取 processing 文件，每批至多 QUEUE_BATCH_SIZE 行；
- 批量预取 event_uid + 单事务写入（AuditStore.write_batch），减少逐行 DB 往返；
- 解析/字段非法行进 dead-letter，DB 失败行追加到 retry 队列下一轮重试；
- 失败原因写入日志与审计 metrics，不再静默吞掉。
"""
from __future__ import annotations

import glob
import json
import logging
import os
from typing import Any

from src.kernel.audit.config import QUEUE_BATCH_SIZE
from src.kernel.audit.metrics import inc as _inc
from src.kernel.audit.model import AuditEvent
from src.kernel.audit.queue import QUEUE_PREFIX, append_line, claim_queue_file

log = logging.getLogger("devops-bot")
_DEAD_PREFIX = "audit_deadletter_"
_RETRY_NAME = "audit_queue_retry.jsonl"


def _queue_files(spool_dir: str) -> list[str]:
    active = glob.glob(os.path.join(spool_dir, f"{QUEUE_PREFIX}*.jsonl"))
    retained = glob.glob(os.path.join(spool_dir, f"{QUEUE_PREFIX}*.processing"))
    return sorted(set(active + retained))


def _dead_letter(spool_dir: str, line: str, exc: Exception) -> bool:
    try:
        append_line(os.path.join(spool_dir, f"{_DEAD_PREFIX}{os.getpid()}.jsonl"), line)
    except Exception as write_exc:  # noqa: BLE001
        log.warning(f"audit dead-letter write failed: {type(write_exc).__name__}: {write_exc}")
        _inc("errors", {"phase": "queue_deadletter_failed"})
        return False
    log.warning(f"audit queue bad row quarantined: {type(exc).__name__}: {exc}")
    _inc("errors", {"phase": "queue_bad_row"})
    return True


def _flush_batch(store: Any, spool_dir: str, raw_lines: list[str],
                 events: list[AuditEvent], result: dict[str, int]) -> bool:
    if not events:
        return True
    try:
        applied, duplicate = store.write_batch(events)
        result["applied"] += applied
        result["duplicate"] += duplicate
        return True
    except Exception as exc:  # noqa: BLE001 - 可重试：DB/IO 抖动
        result["failed"] += len(events)
        log.warning(f"audit queue batch write failed, keep retry: {type(exc).__name__}: {exc}")
        _inc("errors", {"phase": "queue_write"})
        retry_path = os.path.join(spool_dir, _RETRY_NAME)
        all_ok = True
        for raw in raw_lines:
            try:
                append_line(retry_path, raw)
            except Exception as write_exc:  # noqa: BLE001
                all_ok = False
                _inc("errors", {"phase": "queue_retry_failed"})
                log.warning(f"audit retry queue write failed: {type(write_exc).__name__}: {write_exc}")
        return all_ok


def _drain_file(processing: str, store: Any, spool_dir: str,
                result: dict[str, int]) -> None:
    raw_batch: list[str] = []
    event_batch: list[AuditEvent] = []
    completed = True
    try:
        with open(processing, encoding="utf-8") as fh:
            for raw in fh:
                text = raw.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                    event = AuditEvent.from_row(row)
                except Exception as exc:  # noqa: BLE001 - 坏行隔离
                    if not _dead_letter(spool_dir, text, exc):
                        completed = False
                        break
                    result["dead"] += 1
                    continue
                raw_batch.append(text)
                event_batch.append(event)
                if len(event_batch) >= QUEUE_BATCH_SIZE:
                    if not _flush_batch(store, spool_dir, raw_batch, event_batch, result):
                        completed = False
                        break
                    raw_batch = []
                    event_batch = []
        if completed and event_batch:
            if not _flush_batch(store, spool_dir, raw_batch, event_batch, result):
                completed = False
    except Exception as exc:  # noqa: BLE001 - 保留 processing 文件供下一轮重试
        completed = False
        _inc("errors", {"phase": "queue_drain"})
        log.warning(f"audit queue drain aborted, keep processing: {type(exc).__name__}: {exc}")
    finally:
        if completed:
            try:
                os.remove(processing)
            except OSError as exc:
                _inc("errors", {"phase": "queue_remove"})
                log.warning(f"audit queue processing remove failed: {type(exc).__name__}: {exc}")
        else:
            log.warning(f"audit queue processing retained for retry: {os.path.basename(processing)}")


def drain_once(store: Any, spool_dir: str) -> dict[str, int]:
    """轮转当前活跃队列文件并批量入链；返回本轮计数。"""
    result = {"files": 0, "applied": 0, "duplicate": 0, "failed": 0, "dead": 0}
    if not spool_dir:
        return result
    for path in _queue_files(spool_dir):
        try:
            processing = claim_queue_file(path)
        except OSError as exc:
            log.warning(f"audit queue claim failed, skip {os.path.basename(path)}: {exc}")
            _inc("errors", {"phase": "queue_claim"})
            continue
        if not processing:
            continue
        result["files"] += 1
        _drain_file(processing, store, spool_dir, result)
    return result
