"""Worker 并发上限按宿主机内存推导（Issue #4515）。

单任务引擎实测约 0.6GiB，按每 1.5GiB 一个并发槽留余量；上限 20 防止大内存节点
把内存压力集中到一个 worker。``RUNTIME_MAX_CONCURRENT_TASKS`` 显式设置时原样采用，
运维覆盖优先于推导。
"""

from __future__ import annotations

import logging
log = logging.getLogger(__name__)

import os

# 来源=五源登记：<undecided: 需要每 worker 在候选并发上限下的内存压力实测>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
MAX_CONCURRENT_CAP = 20
# 来源=五源登记：<undecided: 需要单任务引擎内存占用与并发余量测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
BYTES_PER_SLOT = int(1.5 * 1024 ** 3)


def derive_max_concurrent(mem_total_bytes: int | None) -> int:
    """按总内存推导默认并发；内存未知时回落上限，避免误把大节点压到 1。"""
    if not mem_total_bytes or mem_total_bytes <= 0:
        return MAX_CONCURRENT_CAP
    return max(1, min(MAX_CONCURRENT_CAP, int(mem_total_bytes // BYTES_PER_SLOT)))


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
    """显式 env 优先，否则按本机内存推导。"""
    raw = os.environ.get("RUNTIME_MAX_CONCURRENT_TASKS", "") if env_value is None else env_value
    raw = str(raw or "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            log.debug("suppressed exception")
    return derive_max_concurrent(host_mem_total_bytes())
