from __future__ import annotations

import os
import shutil

from src.kernel.config import log

_BWRAP_CANDIDATES = [
    "bwrap",
    "/usr/bin/bwrap",
    "/usr/local/bin/bwrap",
    "/opt/bubblewrap/bin/bwrap",
]


def detect_capabilities(env: dict | None = None) -> dict:
    bwrap_ok = has_bwrap_binary()
    if not bwrap_ok:
        log.error(
            "bwrap not found in PATH or candidate paths "
            f"({_BWRAP_CANDIDATES})——sandbox will degrade to NullSandbox. "
            "Install: yum install bubblewrap")
    return {
        "bwrap_available": bwrap_ok,
        "landlock_available": has_landlock(),
        "landlock_abi_version": _landlock_abi_version(),
        "cgroup_version": _detect_cgroup_version(),
        "sudo_available": shutil.which("sudo") is not None,
    }


def has_bwrap_binary() -> bool:
    for candidate in _BWRAP_CANDIDATES:
        if os.path.basename(candidate) == candidate:
            if shutil.which(candidate):
                return True
        else:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return True
    return False


def has_landlock() -> bool:
    return _landlock_abi_version() >= 1


def _landlock_abi_version() -> int:
    try:
        import ctypes
        libc = ctypes.CDLL(None)
        abi = libc.landlock_create_ruleset(None, 0, 1)
        return max(abi, 0)
    except Exception:
        return 0


def _detect_cgroup_version() -> int:
    try:
        with open("/proc/mounts") as f:
            mounts = f.read()
        if "cgroup2" in mounts:
            return 2
        if "cgroup" in mounts:
            return 1
    except Exception:
        pass
    if os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        return 2
    if os.path.isdir("/sys/fs/cgroup/memory"):
        return 1
    return 0
