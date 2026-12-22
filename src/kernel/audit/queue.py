"""非 mgmt 进程的本地审计队列：只落盘，不调用 mgmt 服务。

每个 caller 共用一个 `audit_queue_<caller>.jsonl` 活跃文件；生产者在跨进程锁内
`O_APPEND` 单行写入，mgmt 消费者在锁内把活跃文件 rename 为独占 processing 文件后
再流式消费，生产者随后写入新的活跃文件，避免轮转与并发追加丢行。
队列目录可用 `GRAPE_AUDIT_SPOOL_DIR` 指向共享卷。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from typing import Any, Callable

from .metrics import inc as _inc
from .model import AuditEvent
from .privacy import protect_row

log = logging.getLogger("devops-bot")
QUEUE_PREFIX = "audit_queue_"
_SAFE_CALLER = re.compile(r"[^a-zA-Z0-9_.-]+")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class _PathLock:
    """进程内线程锁 + 跨进程文件锁（Linux flock / Windows msvcrt）。"""

    def __init__(self, path: str):
        self._path = os.path.abspath(path + ".lock")
        self._tlock: threading.Lock | None = None
        self._fh: Any = None

    def __enter__(self) -> "_PathLock":
        with _LOCKS_GUARD:
            self._tlock = _LOCKS.setdefault(self._path, threading.Lock())
        self._tlock.acquire()
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            self._fh = open(self._path, "a+b")
            self._fh.seek(0, os.SEEK_END)
            if self._fh.tell() == 0:
                self._fh.write(b"0")
                self._fh.flush()
            self._fh.seek(0)
            try:
                import fcntl
                fcntl.flock(self._fh, fcntl.LOCK_EX)
            except ImportError:
                try:
                    import msvcrt
                    lock = getattr(msvcrt, "LK_LOCK", None)
                    if lock is None:
                        raise ImportError("msvcrt.locking unavailable")
                    msvcrt.locking(self._fh.fileno(), lock, 1)
                except (ImportError, OSError) as exc:
                    raise OSError(f"audit queue file lock unavailable: {exc}") from exc
            except OSError as exc:
                raise OSError(f"audit queue file lock failed: {exc}") from exc
        except BaseException:
            try:
                if self._fh is not None:
                    self._fh.close()
            except OSError:
                pass
            self._fh = None
            self._tlock.release()
            self._tlock = None
            raise
        return self

    def __exit__(self, *exc: Any) -> bool:
        if self._fh is not None:
            try:
                import fcntl
                fcntl.flock(self._fh, fcntl.LOCK_UN)
            except ImportError:
                try:
                    import msvcrt
                    unlock = getattr(msvcrt, "LK_UNLCK", None)
                    if unlock is not None:
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), unlock, 1)
                except (ImportError, OSError):
                    pass
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        if self._tlock is not None:
            self._tlock.release()
            self._tlock = None
        return False


def queue_path(spool_dir: str, caller: str) -> str:
    safe = _SAFE_CALLER.sub("_", caller or "unknown") or "unknown"
    return os.path.join(spool_dir, f"{QUEUE_PREFIX}{safe}.jsonl")


def append_line(path: str, line: str) -> None:
    """锁内追加一行并 fsync；供入队、retry/dead-letter 共用。"""
    with _PathLock(path):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def claim_queue_file(path: str) -> str | None:
    """锁内把活跃文件 rename 为独占 processing 文件；不存在返回 None。"""
    with _PathLock(path):
        if not os.path.exists(path):
            return None
        processing = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.processing"
        os.replace(path, processing)
        return processing


def enqueue_row(spool_dir: str, caller: str, row: dict[str, Any],
                on_error: Callable[[str, Exception], None] | None = None) -> bool:
    if not spool_dir:
        return False
    try:
        os.makedirs(spool_dir, exist_ok=True)
        row = protect_row(row)
        data = json.dumps(row, ensure_ascii=False, default=str)
        path = queue_path(spool_dir, caller)
        with _PathLock(path):
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                view = memoryview((data + "\n").encode("utf-8"))
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
        return True
    except Exception as exc:  # noqa: BLE001
        _inc("errors", {"phase": "queue_enqueue"})
        if on_error:
            try:
                on_error("audit_queue_enqueue_failed", exc)
            except Exception:
                pass
        return False


class SpoolAuditStore:
    """非 mgmt 写入器：事件进本 caller 的活跃队列文件，异步由 mgmt 消费者入库。"""

    def __init__(self, *, caller: str, spool_dir: str = "",
                 on_error: Callable[[str, Exception], None] | None = None) -> None:
        self.caller = caller or "unknown"
        self._spool_dir = spool_dir
        self._on_error = on_error
        self._lock = threading.RLock()
        self._written = 0
        self._failed = 0
        self._spooled = 0

    def write(self, event: AuditEvent) -> None:
        row = event.to_row()
        from .mask import mask_payload

        row["detail"] = mask_payload(row.get("detail") or {})
        if enqueue_row(self._spool_dir, self.caller, row, self._on_error):
            self._written += 1
            _inc("write", {"result": "queued"})
        else:
            self._failed += 1
            _inc("write", {"result": "queue_failed"})

    def replay_spool(self) -> int:
        return 0

    def refresh(self) -> None:
        return

    def close(self) -> None:
        return

    def stats(self) -> dict[str, int]:
        return {"written": self._written, "failed": self._failed, "spooled": self._spooled}
