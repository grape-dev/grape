"""Worker 并发上限按宿主机规格推导（Issue #4515 / #4516）。

取 CPU、内存与 nproc 约束的较小值：min(cores*2, MemTotal//1.5GiB, 20, min(20, max(2, cores)))，下限 2。
``RUNTIME_MAX_CONCURRENT_TASKS`` 显式设置 >=1 时原样采用。
"""

from __future__ import annotations

import logging
log = logging.getLogger(__name__)

import os

MAX_CONCURRENT_CAP = 20
MIN_CONCURRENT = 2
BYTES_PER_SLOT = int(1.5 * 1024 ** 3)


def derive_max_concurrent(mem_total_bytes: int | None, cores: int | None = None) -> int:
    if not mem_total_bytes or mem_total_bytes <= 0:
        return MAX_CONCURRENT_CAP
    if cores is None:
        cores = host_cpu_count()
    if not cores or cores <= 0:
        return MAX_CONCURRENT_CAP
    by_cpu = cores * 2
    by_mem = int(mem_total_bytes // BYTES_PER_SLOT)
    by_nproc = min(MAX_CONCURRENT_CAP, max(MIN_CONCURRENT, cores))
    return max(MIN_CONCURRENT, min(by_cpu, by_mem, MAX_CONCURRENT_CAP, by_nproc))


def shard_max_concurrent(per_engine_quota: int, engine_count: int) -> int:
    try:
        quota = int(per_engine_quota)
        count = int(engine_count)
    except (TypeError, ValueError):
        return MIN_CONCURRENT
    if count <= 1:
        return quota if quota > 0 else MIN_CONCURRENT
    if quota <= 0:
        return MIN_CONCURRENT
    return max(MIN_CONCURRENT, quota // count)


def host_cpu_count() -> int | None:
    try:
        count = os.cpu_count()
    except Exception:
        return None
    return count if count and count > 0 else None


def host_mem_total_bytes() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        log.debug("suppressed exception")
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        log.debug("suppressed exception")
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullTotalPhys)
        except Exception:
            return None
    return None


def resolve_max_concurrent(env_value: str | None = None) -> int:
    """显式 env 优先，否则按本机 CPU 与内存规格推导。"""
    raw = os.environ.get("RUNTIME_MAX_CONCURRENT_TASKS", "") if env_value is None else env_value
    raw = str(raw or "").strip()
    if raw:
        try:
            value = int(raw)
            if value >= 1:
                return value
        except ValueError:
            log.debug("suppressed exception")
    return derive_max_concurrent(host_mem_total_bytes(), host_cpu_count())
