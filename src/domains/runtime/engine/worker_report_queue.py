import json
import os
import threading
import time

import logging

from src.kernel.config import log

_log = logging.getLogger(__name__)

_TTL_SECONDS = int(os.environ.get("GRAPE_WORKER_REPORT_TTL", str(24 * 3600)))
_CAP = int(os.environ.get("GRAPE_WORKER_REPORT_CAP", "10000"))


_QUEUE_FILENAME = "worker-report-queue.jsonl"


def _default_path() -> str:
    from src.domains.runtime.engine.os_adapter import config_dir
    return os.path.join(config_dir(), _QUEUE_FILENAME)


def _adopt_legacy_shared_queue(new_path: str) -> None:
    legacy = os.path.join(os.path.expanduser("~"), ".grape", _QUEUE_FILENAME)
    try:
        if os.path.exists(new_path) or not os.path.exists(legacy):
            return
        legacy_env = os.path.join(os.path.dirname(legacy), "runtime.env")
        if os.path.exists(legacy_env):
            _log.warning(
                "legacy shared report queue %s left in place: a default-dir "
                "instance shares the host (shared runtime.env present); moving "
                "the file would drop its pending entries. Copy entries manually "
                "if this instance needs them.", legacy)
            return
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        try:
            os.rename(legacy, new_path)
        except OSError:
            import shutil
            shutil.copy2(legacy, new_path)
            os.unlink(legacy)
    except OSError as e:
        _log.warning("report queue legacy adoption failed (%s); entries remain in %s", e, legacy)





class WorkerReportQueue:

    def __init__(self, path: str = "", ttl: int = _TTL_SECONDS, cap: int = _CAP):
        self.path = path or _default_path()
        if not path:
            _adopt_legacy_shared_queue(self.path)
        self.ttl = ttl
        self.cap = cap
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._inflight: set[str] = set()
        self._load()

    def _load(self):
        try:
            if not os.path.exists(self.path):
                return
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(e, dict) and e.get("task_id"):
                        self._pending[e["task_id"]] = e
        except Exception as e:
            log.warning(f"worker_report_queue: load failed: {e}")

    def _flush(self) -> bool:
        try:
            tmp = self.path + ".tmp"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                for e in self._pending.values():
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            os.replace(tmp, self.path)
            return True
        except Exception as e:
            log.warning(f"worker_report_queue: flush failed: {e}")
            return False

    def _add_locked(self, entry: dict):
        entry = dict(entry)
        entry.setdefault("created_at", time.time())
        self._pending[entry.get("task_id") or entry["task_id"]] = entry
        if len(self._pending) > self.cap:
            _now = time.time()
            keys = list(self._pending.keys())
            keys.sort(key=lambda k: self._pending[k].get("created_at", 0))
            for k in keys:
                if len(self._pending) <= self.cap:
                    break
                if (_now - (self._pending[k].get("created_at") or 0)) > self.ttl or len(self._pending) > self.cap:
                    self._pending.pop(k, None)

    def add(self, entry: dict) -> bool:
        with self._lock:
            self._add_locked(entry)
            return self._flush()

    def add_many(self, entries: list) -> int:
        entries = [dict(e) for e in entries]
        if not entries:
            return 0
        with self._lock:
            before = dict(self._pending)
            for e in entries:
                self._add_locked(e)
            if self._flush():
                return len(entries)
            self._pending = before
            return 0

    def remove(self, task_id: str):
        with self._lock:
            if self._pending.pop(task_id, None) is not None:
                self._flush()

    def prune_expired(self) -> int:
        _now = time.time()
        with self._lock:
            old = [k for k, v in self._pending.items() if _now - (v.get("created_at") or 0) > self.ttl]
            for k in old:
                self._pending.pop(k, None)
            if old:
                self._flush()
            return len(old)

    def pending(self) -> list[dict]:
        with self._lock:
            return [dict(v) for v in self._pending.values()]

    def mark_inflight(self, task_id: str) -> None:
        with self._lock:
            self._inflight.add(task_id)

    def clear_inflight(self, task_id: str) -> None:
        with self._lock:
            self._inflight.discard(task_id)

    def inflight(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._inflight

    def size(self) -> int:
        with self._lock:
            return len(self._pending)


async def replay_pending_reports(client, queue: WorkerReportQueue):
    pruned = queue.prune_expired()
    if pruned:
        log.info(f"worker_report_queue: pruned {pruned} expired report(s)")
    for entry in queue.pending():
        task_id = entry.get("task_id") or ""
        if entry.get("kind") == "messages":
            await _replay_messages(client, queue, entry)
            continue
        if queue.inflight(task_id):
            continue
        run_token = entry.get("run_token") or ""
        _euid = str(entry.get("engine_uid") or "").strip().lower()
        _sink: dict = {}
        try:
            if entry.get("status") == "failed":
                resp = await client.fail(task_id, entry.get("result_text") or "", entry.get("exit_code") or -1,
                                         run_token=run_token, engine_uid=_euid, error_sink=_sink,
                                         error_code=str(entry.get("error_code") or ""),
                                         task_errors=entry.get("task_errors") or [])
            else:
                resp = await client.complete(task_id, entry.get("result_text") or "", entry.get("exit_code") or 0,
                                             session_id=entry.get("session_id") or "",
                                             work_dir=entry.get("work_dir") or "",
                                             engine=entry.get("engine") or "",
                                             run_token=run_token, engine_uid=_euid, error_sink=_sink,
                                             task_errors=entry.get("task_errors") or [],
                                             write_denied=bool(entry.get("write_denied")))
            if resp is not None:
                queue.remove(task_id)
                log.info(f"worker_report_queue: replayed {task_id} ({entry.get('status')})")
            elif _sink.get("status") in (404, 410):
                queue.remove(task_id)
                log.info(f"worker_report_queue: dropped {task_id} "
                         f"(task gone server-side, status={_sink.get('status')})")
        except Exception as e:
            log.warning(f"worker_report_queue: replay {task_id} failed: {e}")


async def _replay_messages(client, queue: WorkerReportQueue, entry: dict):
    from src.domains.runtime.engine.client import ReportBatchError
    from src.domains.runtime.engine.message_report import degrade_failed_batch, real_task_id
    task_id = entry.get("task_id") or ""
    real_tid = real_task_id(task_id, entry.get("task") or "")
    message = entry.get("message") or []
    try:
        resp = await client.report_messages(real_tid, [message])
        if isinstance(resp, dict) and resp.get("status") == "ok":
            queue.remove(task_id)
            log.info(f"worker_report_queue: replayed messages {task_id}")
            return
        if resp is None:
            queue.remove(task_id)
            log.info(f"worker_report_queue: messages {task_id} dropped (task terminal)")
            return
        return
    except ReportBatchError as e:
        try:
            _res = await degrade_failed_batch(
                lambda msgs: client.report_messages(real_tid, msgs),
                real_tid, [message], e, enqueue=None)
        except Exception as _e:
            log.warning(f"worker_report_queue: messages degrade {task_id} failed: {_e}")
            return
        if _res.get("retry"):
            log.warning(f"worker_report_queue: messages {task_id} placeholder undelivered, "
                        f"keeping entry for next replay")
            return
        queue.remove(task_id)
    except Exception as e:
        log.warning(f"worker_report_queue: replay messages {task_id} failed: {e}")
