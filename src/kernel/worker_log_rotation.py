from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import time

MAX_BYTES_ENV = "WORKER_LOG_MAX_BYTES"
BACKUP_COUNT_ENV = "WORKER_LOG_BACKUP_COUNT"
BOT_BACKUP_COUNT_ENV = "DEVOPS_BOT_LOG_BACKUP_COUNT"
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5
DEFAULT_BOT_BACKUP_COUNT = 30


def max_bytes_default() -> int:
    try:
        raw = (os.environ.get(MAX_BYTES_ENV) or "").strip()
        return int(raw) if raw else DEFAULT_MAX_BYTES
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES


def backup_count_default() -> int:
    try:
        raw = (os.environ.get(BACKUP_COUNT_ENV) or "").strip()
        val = int(raw) if raw else DEFAULT_BACKUP_COUNT
    except (TypeError, ValueError):
        val = DEFAULT_BACKUP_COUNT
    return max(1, val)


def bot_backup_count_default() -> int:
    try:
        raw = (os.environ.get(BOT_BACKUP_COUNT_ENV) or "").strip()
        val = int(raw) if raw else DEFAULT_BOT_BACKUP_COUNT
    except (TypeError, ValueError):
        val = DEFAULT_BOT_BACKUP_COUNT
    return max(1, val)


class DailySizeRotatingFileHandler(logging.handlers.BaseRotatingHandler):

    def __init__(self, filename: str, *, backup_count: int | None = None,
                 max_bytes: int | None = None, encoding: str = "utf-8"):
        super().__init__(filename, mode="a", encoding=encoding, delay=False)
        self.backupCount = max(1, backup_count if backup_count is not None
                                else backup_count_default())
        self.maxBytes = max_bytes if max_bytes is not None else max_bytes_default()
        self.nextRolloverAt = self._next_midnight(time.time())

    @staticmethod
    def _next_midnight(now: float) -> float:
        t = time.localtime(now)
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 0, 0, 0, 0, -1))

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if time.time() >= self.nextRolloverAt:
            return True
        if self.maxBytes > 0:
            if self.stream is None:
                self.stream = self._open()
            msg = f"{self.format(record)}\n"
            return self.stream.tell() + len(msg) >= self.maxBytes
        return False

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        now = time.time()
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now))
        candidate = f"{self.baseFilename}.{stamp}"
        seq = 0
        while os.path.exists(candidate):
            seq += 1
            candidate = f"{self.baseFilename}.{stamp}.{seq}"
        try:
            os.rename(self.baseFilename, candidate)
        except OSError:
            pass
        self._prune_backups()
        if not os.path.exists(self.baseFilename):
            self.mode = "a"
        self.stream = self._open()
        self.nextRolloverAt = self._next_midnight(now)

    def _prune_backups(self) -> None:
        if self.backupCount <= 0:
            return
        prefix = os.path.basename(self.baseFilename) + "."
        dirn = os.path.dirname(self.baseFilename) or "."
        try:
            names = sorted(n for n in os.listdir(dirn) if n.startswith(prefix))
        except OSError:
            return
        for name in names[:max(0, len(names) - self.backupCount)]:
            try:
                os.remove(os.path.join(dirn, name))
            except OSError:
                pass


def build_daily_rotating_handler(path: str, *, backup_count: int | None = None,
                                 max_bytes: int | None = None,
                                 encoding: str = "utf-8") -> DailySizeRotatingFileHandler:
    return DailySizeRotatingFileHandler(
        path, backup_count=backup_count, max_bytes=max_bytes, encoding=encoding)


def rotate_copytruncate(path: str, *, max_bytes: int | None = None,
                        backup_count: int | None = None) -> bool:
    limit = max_bytes if max_bytes is not None else max_bytes_default()
    keep = max(1, backup_count if backup_count is not None else backup_count_default())
    try:
        if not os.path.isfile(path):
            return False
        if os.path.getsize(path) < max(0, int(limit)):
            return False
        for idx in range(keep - 1, 0, -1):
            src = f"{path}.{idx}"
            dst = f"{path}.{idx + 1}"
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        shutil.copyfile(path, f"{path}.1")
        with open(path, "r+", encoding="utf-8", errors="ignore") as fh:
            fh.truncate(0)
        return True
    except OSError:
        return False
