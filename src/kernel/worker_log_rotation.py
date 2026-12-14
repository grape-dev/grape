"""日志轮转原语（Issue #6708）。

worker 宿主 ``grape-logs/worker.log`` 由启动脚本的 stdout/stderr 重定向写入（``>>``），
无轮转地涨到 GB 级并参与把根盘推到 92%。进程内写盘与重定向写盘的轮转方式不同：

- **进程内 ``RotatingFileHandler``**：日志经 logger 直写文件时按 ``maxBytes`` 滚动、
  保留 ``backupCount`` 份（``build_rotating_handler``）；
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

MAX_BYTES_ENV = "WORKER_LOG_MAX_BYTES"
BACKUP_COUNT_ENV = "WORKER_LOG_BACKUP_COUNT"
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5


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


def build_rotating_handler(path: str, *, max_bytes: int | None = None,
                           backup_count: int | None = None,
                           encoding: str = "utf-8") -> logging.handlers.RotatingFileHandler:
    """按大小轮转的进程内文件 handler（超限即滚动并清理最旧备份）。"""
    handler = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=max_bytes if max_bytes is not None else max_bytes_default(),
        backupCount=backup_count if backup_count is not None else backup_count_default(),
        encoding=encoding,
    )
    return handler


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