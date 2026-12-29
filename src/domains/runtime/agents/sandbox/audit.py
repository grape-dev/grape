from __future__ import annotations

import hashlib
import hmac
import json
import locale
import logging
import os
import queue
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from src.domains.runtime.agents.common.audit import AuditListener, AuditEvent, AuditKind

log = logging.getLogger("devops-bot")

_MAX_BYTES = 100 * 1024 * 1024
_MAX_ROTATED = 5


def _audit_encoding_candidates() -> list[str]:
    candidates = ["utf-8"]
    seen = {"utf-8"}
    preferred = locale.getpreferredencoding(False)
    for encoding in (preferred, "gbk"):
        if not encoding:
            continue
        normalized = encoding.lower().replace("_", "-")
        if normalized in seen:
            continue
        seen.add(normalized)
        candidates.append(encoding)
    return candidates


def _is_utf8(encoding: str) -> bool:
    return encoding.lower().replace("_", "-") in ("utf-8", "utf8")


def _decode_audit_log(data: bytes) -> tuple[str, str]:
    encodings = _audit_encoding_candidates()
    for encoding in encodings[:-1]:
        try:
            return encoding, data.decode(encoding)
        except UnicodeDecodeError as e:
            log.debug(f"audit log not decodable as {encoding}: {e}")
            continue
    return encodings[-1], data.decode(encodings[-1])


def _read_audit_log(path: str) -> tuple[str, str]:
    with open(path, "rb") as f:
        return _decode_audit_log(f.read())


def _with_audit_text(path: str, read: Callable[[Any], Any]) -> Any:
    encodings = _audit_encoding_candidates()
    for encoding in encodings[:-1]:
        try:
            with open(path, encoding=encoding) as f:
                return read(f)
        except UnicodeDecodeError as e:
            log.debug(f"audit log not decodable as {encoding}: {e}")
            continue
    with open(path, encoding=encodings[-1]) as f:
        return read(f)


def _last_record_hash(text: str) -> str:
    lines = text.splitlines()
    if not lines:
        return ""
    try:
        last = json.loads(lines[-1].strip())
        return last.get("record_hash", "")
    except Exception:
        return ""


def _migrate_legacy_audit_log(path: str) -> str:
    with _write_lock:
        if not os.path.exists(path):
            return ""
        encoding, text = _read_audit_log(path)
        if _is_utf8(encoding):
            return text
        source_mode = stat.S_IMODE(os.stat(path).st_mode)
        directory = os.path.dirname(path) or "."
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=directory,
                prefix=os.path.basename(path) + ".",
                suffix=".utf8.tmp",
                delete=False,
            ) as dst:
                tmp_path = dst.name
                dst.write(text)
            os.chmod(tmp_path, source_mode)
            os.replace(tmp_path, path)
            tmp_path = None
            log.info(f"audit log migrated from {encoding} to utf-8: {path}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError as e:
                    log.warning(f"audit migration temp cleanup failed: {e}")
        return text


class _AsyncWriter:

    _FLUSH_SENTINEL = object()
    _BATCH_SIZE = 100
    _BATCH_TIMEOUT = 0.01

    def __init__(self):
        self._q: queue.Queue[Any] = queue.Queue(maxsize=10000)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def put(self, path: str, line: str) -> None:
        try:
            self._q.put_nowait((path, line))
        except queue.Full:
            with _write_lock:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)

    def flush(self) -> None:
        self._q.put(self._FLUSH_SENTINEL)
        import time as _t
        deadline = _t.monotonic() + 5
        while not self._q.empty() and _t.monotonic() < deadline:
            _t.sleep(0.01)
        if not self._q.empty():
            log.warning(f"audit flush timeout (5s), {self._q.qsize()} records may not be persisted")

    def _run(self) -> None:
        import time as _t
        while True:
            item = self._q.get()
            if item is self._FLUSH_SENTINEL:
                self._q.task_done()
                continue

            batch: list[tuple[str, str]] = []
            if isinstance(item, tuple):
                batch.append(item)
            deadline = _t.monotonic() + self._BATCH_TIMEOUT
            while len(batch) < self._BATCH_SIZE and _t.monotonic() < deadline:
                try:
                    item = self._q.get(block=True, timeout=max(0, deadline - _t.monotonic()))
                except queue.Empty:
                    break
                if item is self._FLUSH_SENTINEL:
                    self._q.task_done()
                    break
                if isinstance(item, tuple):
                    batch.append(item)

            if not batch:
                continue

            by_path: dict[str, list[str]] = {}
            for path, line in batch:
                by_path.setdefault(path, []).append(line)
            for path, lines in by_path.items():
                data = "".join(lines)
                try:
                    _write_with_rotate(path, data)
                except Exception as e:
                    log.error(f"audit write failed (propagated): {e}")

            for _ in batch:
                self._q.task_done()


_write_lock = threading.Lock()


def _write_with_rotate(path: str, data: str):
    with _write_lock:
        current = os.path.getsize(path) if os.path.exists(path) else 0
        if current > _MAX_BYTES:
            _rotate(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(data)


def _rotate(path: str):
    for i in range(_MAX_ROTATED - 1, 0, -1):
        old = f"{path}.{i}"
        new = f"{path}.{i + 1}"
        if os.path.exists(old):
            try:
                os.rename(old, new)
            except Exception:
                pass
    if os.path.exists(path):
        try:
            os.rename(path, f"{path}.1")
        except Exception:
            pass


class AuditLogUnreadable(Exception):
    pass


def _scan_audit_events(path: str, task_id: str) -> list[dict]:
    from .alert import _AlertConstants

    if not task_id:
        return []
    if not os.path.exists(path):
        parent = os.path.dirname(path) or "."
        if not os.path.isdir(parent):
            raise AuditLogUnreadable(f"audit log directory missing: {parent}")
        return []

    def scan(handle: Any) -> list[dict]:
        result: list[dict] = []
        count = 0
        for line in handle:
            count += 1
            if count > _AlertConstants.MAX_EVENTS_SCAN:
                log.warning(
                    f"audit scan truncated at {_AlertConstants.MAX_EVENTS_SCAN} "
                    f"lines for task={task_id}")
                break
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 合法 JSON 但不是对象（null / 123 / [] / "x"，来自文件损坏或异源写入）：
            # 会让 record.get 抛 AttributeError，越出本层变成管理端 500、
            # 绕过 path_unpublished / log_unreadable 的 503 原因码契约。
            if not isinstance(record, dict):
                continue
            if record.get("task_id") == task_id:
                result.append(record)
        result.sort(key=lambda r: r.get("ts", ""))
        return result

    try:
        return _with_audit_text(path, scan)
    except (OSError, UnicodeDecodeError) as e:
        raise AuditLogUnreadable(f"audit log unreadable ({type(e).__name__}): {path}") from e


class ReadOnlyAuditLog:

    def __init__(self, log_path: str):
        self._path = log_path

    @property
    def path(self) -> str:
        return self._path

    def get_events_by_task(self, task_id: str) -> list[dict]:
        return _scan_audit_events(self._path, task_id)


class FileAuditLogger:

    def __init__(self, log_path: str):
        self._path = log_path
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        self._hmac_key = self._load_or_create_key()
        self._prev_hash = self._load_prev_hash()
        self._writer = _AsyncWriter()
        self._chain_lock = threading.Lock()

    def log(self, event: AuditEvent) -> None:
        with self._chain_lock:
            record = {
                "ts": event.ts,
                "task_id": event.task_id,
                "kind": getattr(event.kind, "value", str(event.kind)),
                "outcome": event.outcome,
                "host": event.host,
                "method": event.method,
                "path": event.path,
                "detail": event.detail,
                "prev_hash": self._prev_hash,
            }
            record_str = json.dumps(record, sort_keys=True, ensure_ascii=False)
            record_hash = hmac.new(
                self._hmac_key, record_str.encode(), hashlib.sha256
            ).hexdigest()
            record["record_hash"] = record_hash
            self._prev_hash = record_hash

        line = json.dumps(record, ensure_ascii=False) + "\n"
        self._writer.put(self._path, line)

    def verify(self) -> bool:
        try:
            lines = _with_audit_text(self._path, lambda f: f.readlines())
            prev_hash = ""
            for line in lines:
                record = json.loads(line.strip())
                expected_prev = record.get("prev_hash", "")
                if expected_prev != prev_hash:
                    log.error(f"audit chain broken at record: {record.get('ts')}")
                    return False
                record_hash = record.get("record_hash", "")
                check = {k: v for k, v in record.items() if k != "record_hash"}
                check_str = json.dumps(check, sort_keys=True, ensure_ascii=False)
                expected_hash = hmac.new(
                    self._hmac_key, check_str.encode(), hashlib.sha256
                ).hexdigest()
                if record_hash != expected_hash:
                    log.error(f"audit record hash mismatch at: {record.get('ts')}")
                    return False
                prev_hash = record_hash
            return True
        except Exception as e:
            log.error(f"audit verify failed: {e}")
            return False

    def get_events_by_task(self, task_id: str) -> list[dict]:
        from .alert import _AlertConstants

        if not task_id or not os.path.exists(self._path):
            return []
        result: list[dict] = []
        count = 0
        try:
            return _scan_audit_events(self._path, task_id)
        except AuditLogUnreadable as e:
            log.error(f"get_events_by_task failed: {e}")
            return []

    def _load_or_create_key(self) -> bytes:
        key_path = self._path + ".hmac"
        if os.path.exists(key_path):
            with open(key_path, "rb") as f:
                return f.read()
        key = os.urandom(32)
        with open(key_path, "wb") as f:
            f.write(key)
        os.chmod(key_path, 0o600)
        return key

    def _load_prev_hash(self) -> str:
        if not os.path.exists(self._path):
            return ""
        try:
            encoding, text = _read_audit_log(self._path)
        except Exception as e:
            log.warning(f"audit log read failed ({type(e).__name__}): {self._path}")
            return ""
        if not _is_utf8(encoding):
            text = _migrate_legacy_audit_log(self._path)
        return _last_record_hash(text)
