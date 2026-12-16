"""日志轮转原语（Issue #6708）。

worker 宿主的 ``worker.log`` 由启动脚本以 ``>>`` 重定向写入，无法交给进程内 handler
滚动；``devops-bot.log`` 由进程内 handler 直写。两类写盘的轮转方式不同：

- **进程内 handler**：``DailySizeRotatingFileHandler``——按日（midnight）+ 按大小
  双触发滚动，备份名带日期时间，``backupCount`` 限制总量（时间维度与大小上限并存）；
- **copytruncate**：重定向到文件的 stdout/stderr fd 无法被 handler 重新打开，按
  ``maxBytes`` 截断需先复制到 ``.1`` 再原地清零（``rotate_copytruncate``）——与
  logrotate 的 ``copytruncate`` 同算法，进程无 fs 句柄可重开时是标准做法。

两者共用 ``WORKER_LOG_MAX_BYTES`` / ``WORKER_LOG_BACKUP_COUNT``（默认 256MB / 5）。
kernel 不依赖 domains；仅标准库。
"""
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
    """``devops-bot.log`` 备份份数（默认比 worker.log 的 5 份多，独立 env 可调）。"""
    try:
        raw = (os.environ.get(BOT_BACKUP_COUNT_ENV) or "").strip()
        val = int(raw) if raw else DEFAULT_BOT_BACKUP_COUNT
    except (TypeError, ValueError):
        val = DEFAULT_BOT_BACKUP_COUNT
    return max(1, val)


class DailySizeRotatingFileHandler(logging.handlers.BaseRotatingHandler):
    """按日（midnight）+ 按大小滚动；备份名带日期时间，超 ``backupCount`` 删最旧。

    单日多轮大小滚动时备份名仍唯一（时间戳含秒）；按名排序即按时间序。
    """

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
    """进程内日志文件 handler：midnight + maxBytes 双触发滚动（时间维度不丢）。"""
    return DailySizeRotatingFileHandler(
        path, backup_count=backup_count, max_bytes=max_bytes, encoding=encoding)


def rotate_copytruncate(path: str, *, max_bytes: int | None = None,
                        backup_count: int | None = None) -> bool:
    """对重定向写入的日志做 copytruncate 轮转；未超阈值或失败返回 False。

    失败（stat/复制/截断异常）只返回 False，由调用方按需告警，不抛出——日志轮转
    不得打断 sweeper。
    """
    limit = max_bytes if max_bytes is not None else max_bytes_default()
    keep = max(1, backup_count if backup_count is not None else backup_count_default())
    try:
        if not os.path.isfile(path):
            return False
        if os.path.getsize(path) < max(0, int(limit)):
            return False
        # 备份位移：.N → .N+1（丢弃最旧），再把当前内容复制为 .1，最后原地清零。
        for idx in range(keep - 1, 0, -1):
            src = f"{path}.{idx}"
            dst = f"{path}.{idx + 1}"
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        shutil.copyfile(path, f"{path}.1")
        # copytruncate：原地截断，O_APPEND 写者继续从当前 EOF（0）追加，不丢后续行。
        with open(path, "r+", encoding="utf-8", errors="ignore") as fh:
            fh.truncate(0)
        return True
    except OSError:
        return False