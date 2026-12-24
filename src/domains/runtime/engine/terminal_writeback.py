"""Durable journal for terminal task writes deferred by DB write-lock contention.

When the direct executor exits while another connection still holds the SQLite
write lock, the terminal write is retried briefly and then recorded here. The
record lives beside the database (not in it) so it survives the executor process
exit, which is exactly the failure mode that leaves a task stuck at ``running``
after ``exit=0``. A sweeper replay reapplies the record once the lock is gone,
through the same atomic terminal write, so task status, event status and the
busy slot release converge together and replaying is idempotent.

A record is keyed by ``task_id``; a later defer for the same task overwrites the
previous one, so repeated executor attempts do not accumulate duplicates.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time

from src.kernel.config import log

_DIR_NAME = "terminal_writeback"
#: 单条记录上限；超过时退化为仅保留终态定位所需字段（见 ``_slim_record``）。
#: 来源=五源登记：<undecided: 需要终端终态记录体积分布测量>。
#: 现为防单条记录撑爆内存的工程护栏；1 MiB 与 nginx client_max_body_size 默认值对齐。
_MAX_RECORD_BYTES = 1 << 20
#: 精简记录里保留的字符串长度上限（result_text 等大字段截断而非丢弃）。
#: 来源=五源登记：<undecided: 需要精简记录字段长度分布测量>。
#: 现为兼顾可读性与存储成本的工程护栏，无业务口径。
_SLIM_TEXT_MAX = 2000
_WRITE_LOCK = threading.Lock()


def _state_dir() -> str:
    """Journal directory beside the active DB file (resolved per call for tests)."""
    from src.kernel.session_manager import default_db_path
    db_path = os.path.abspath(os.environ.get("DEVOPS_DB_PATH") or default_db_path())
    return os.path.join(os.path.dirname(db_path), _DIR_NAME)


def _record_path(task_id: str) -> str:
    digest = hashlib.sha1(str(task_id).encode("utf-8")).hexdigest()
    return os.path.join(_state_dir(), f"{digest}.json")


def _atomic_write(path: str, record: dict) -> bool:
    try:
        raw = json.dumps(record, ensure_ascii=False, default=str)
    except Exception as e:
        log.error(f"terminal writeback: serialize failed task={record.get('task_id')}: {e}")
        return False
    if len(raw.encode("utf-8")) > _MAX_RECORD_BYTES:
        log.error(f"terminal writeback: record exceeds {_MAX_RECORD_BYTES} bytes, "
                  f"not journaling task={record.get('task_id')}")
        return False
    directory = os.path.dirname(path)
    with _WRITE_LOCK:
        tmp = ""
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".twb-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
            os.replace(tmp, path)
            return True
        except Exception as e:
            log.error(f"terminal writeback: persist failed path={path}: {e}")
            return False
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def defer(task_id, status, kwargs, *, started_at="", error="") -> str:
    """Journal a terminal write that could not reach the DB; returns record path.

    ``started_at`` pins the execution generation so a replay cannot land on a
    task that was requeued and re-claimed in the meantime. When the full record
    exceeds the size limit (or holds unserializable values), a slim record keeps
    the fields needed to reach a terminal state; an empty return means nothing
    could be persisted.
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        return ""
    record = {
        "task_id": task_id,
        "status": str(status or ""),
        "started_at": str(started_at or ""),
        "kwargs": kwargs or {},
        "enqueued_at": time.time(),
        "attempts": 0,
        "last_error": str(error or "")[:500],
    }
    path = _record_path(task_id)
    if _atomic_write(path, record):
        log.warning(f"terminal writeback: deferred terminal write task={task_id} "
                    f"status={status} (database locked)")
        return path
    slim = _slim_record(record)
    if _atomic_write(path, slim):
        log.warning(f"terminal writeback: deferred slim terminal write task={task_id} "
                    f"status={status} (record over limit/unserializable)")
        return path
    return ""


def _slim_record(record: dict) -> dict:
    """Drop large/unserializable payload, keeping the terminal outcome and cause."""
    kwargs = record.get("kwargs") if isinstance(record.get("kwargs"), dict) else {}
    slim_kwargs = {}
    for key, value in kwargs.items():
        if isinstance(value, str):
            slim_kwargs[key] = value[:_SLIM_TEXT_MAX]
        elif value is None or isinstance(value, (int, float, bool)):
            slim_kwargs[key] = value
    slim = {key: record.get(key) for key in
            ("task_id", "status", "started_at", "enqueued_at", "attempts", "last_error")}
    slim["kwargs"] = slim_kwargs
    slim["slim"] = True
    return slim


def pending() -> list[dict]:
    """Return all journaled records, oldest first; each carries ``_path``."""
    directory = _state_dir()
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning(f"terminal writeback: list journal failed: {e}")
        return []
    out = []
    for name in sorted(names):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.getsize(path) > _MAX_RECORD_BYTES:
                log.error(f"terminal writeback: oversized record, skip {name}")
                continue
            with open(path, encoding="utf-8") as fh:
                record = json.load(fh)
        except Exception as e:
            log.warning(f"terminal writeback: read {name} failed: {e}")
            continue
        if not isinstance(record, dict) or not record.get("task_id"):
            continue
        record["_path"] = path
        out.append(record)
    out.sort(key=lambda r: float(r.get("enqueued_at") or 0))
    return out


def bump(record: dict, error: str = "") -> dict:
    """Increment a record's replay attempt count; returns the updated record."""
    path = (record or {}).get("_path")
    if not path:
        return record or {}
    updated = {k: v for k, v in record.items() if k != "_path"}
    updated["attempts"] = int(updated.get("attempts") or 0) + 1
    updated["last_error"] = str(error or "")[:500]
    updated["last_attempt_at"] = time.time()
    if _atomic_write(path, updated):
        updated["_path"] = path
        return updated
    return record


def resolve(record: dict) -> None:
    """Drop a record after its terminal write landed."""
    path = (record or {}).get("_path")
    if not path:
        return
    with _WRITE_LOCK:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"terminal writeback: remove {path} failed: {e}")
