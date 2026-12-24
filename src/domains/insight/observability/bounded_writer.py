
from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from src.kernel.config import log

QUEUE_MAXSIZE = 1024
BATCH_SIZE = 100


def writer_mode(env_name: str) -> tuple:
    mode = os.environ.get(env_name, "1").strip().lower()
    return (mode not in ("0", "false", "no"), mode == "sync")


class BoundedRowWriter:

    def __init__(self, label: str, insert_sql: str, maxsize: int = QUEUE_MAXSIZE,
                 batch_size: int = BATCH_SIZE, db_domain: str = "insight",
                 thread_name: str = "", uuid_id: bool = False) -> None:
        self.label = label
        self._insert_sql = insert_sql
        self._batch_size = max(1, int(batch_size))
        self._db_domain = db_domain
        self._thread_name = thread_name or f"{label}-writer"
        self._uuid_id = bool(uuid_id)
        self.q: "queue.Queue" = queue.Queue(maxsize=max(1, int(maxsize)))
        self.written = 0
        self.dropped = 0
        self.failed = 0
        self._enqueued = 0
        self._processed = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name=self._thread_name, daemon=True)
        self._thread.start()


    def write_rows(self, rows: List[tuple]) -> bool:
        if not rows:
            return True
        if self._uuid_id:
            rows = [(uuid.uuid4().hex,) + tuple(r) for r in rows]
        try:
            from src.kernel.db_registry import cursor_for

            with cursor_for(self._db_domain, write=True) as c:
                c.executemany(self._insert_sql, rows)
            return True
        except Exception as e:
            log.warning(f"{self.label} ingest failed ({len(rows)} rows): {e}")
            return False

    def enqueue(self, row: tuple) -> bool:
        try:
            self.q.put_nowait(row)
            self._enqueued += 1
            return True
        except queue.Full:
            self.dropped += 1
            return False
        except Exception as e:
            self.failed += 1
            log.debug(f"{self.label} enqueue failed: {e}")
            return False


    def _run(self) -> None:
        batch: List[tuple] = []
        while not self._stop.is_set():
            try:
                rec = self.q.get(timeout=1.0)
            except queue.Empty:
                rec = None
            if rec is not None:
                batch.append(rec)
            while len(batch) < self._batch_size:
                try:
                    batch.append(self.q.get_nowait())
                except queue.Empty:
                    break
            if batch:
                self._flush(batch)
                self._processed += len(batch)
                batch = []

    def _flush(self, batch: List[tuple]) -> bool:
        if self.write_rows(batch):
            self.written += len(batch)
            return True
        self.failed += len(batch)
        return False

    def flush(self, timeout: float = 2.0) -> None:
        target = self._enqueued
        deadline = time.time() + timeout
        while time.time() < deadline and self._processed < target:
            time.sleep(0.02)

    def stats(self) -> Dict[str, Any]:
        return {"queued": self.q.qsize(), "written": self.written,
                "dropped": self.dropped, "failed": self.failed}
