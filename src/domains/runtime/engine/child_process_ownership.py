from __future__ import annotations

import gc
import os
import subprocess
import threading

_owned_lock = threading.RLock()
_owned: dict[int, subprocess.Popen] = {}


def spawn_popen(*args, **kwargs):
    with _owned_lock:
        proc = subprocess.Popen(*args, **kwargs)
        register_popen(proc)
        return proc


def register_popen(proc) -> None:
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return
    with _owned_lock:
        _owned[pid] = proc


def release_popen(proc) -> None:
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int):
        return
    with _owned_lock:
        if _owned.get(pid) is not proc:
            return
        if getattr(proc, "returncode", None) is None:
            poll = getattr(proc, "poll", None)
            if not callable(poll):
                return
            try:
                if poll() is None:
                    return
            except Exception:
                return
        _owned.pop(pid, None)


def owned_pids() -> set[int]:
    with _owned_lock:
        return set(_owned)


def _registry_owns(pid: int) -> bool:
    owner = _owned.get(pid)
    if owner is None:
        return False
    if getattr(owner, "returncode", None) is not None:
        _owned.pop(pid, None)
        return False
    return True


def _live_popen_owns(pid: int) -> bool:
    for obj in gc.get_objects():
        if not isinstance(obj, subprocess.Popen):
            continue
        if getattr(obj, "pid", None) != pid:
            continue
        if getattr(obj, "returncode", None) is None:
            return True
    return False


def reap_orphan_zombies(proc_root: str = "/proc") -> int:
    if os.name != "posix" or not hasattr(os, "waitpid") or not hasattr(os, "WNOHANG"):
        return 0
    try:
        if not os.path.isdir(proc_root):
            return 0
        entries = os.listdir(proc_root)
    except OSError:
        return 0
    my_pid = os.getpid()
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    reaped = 0
    with _owned_lock:
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid <= 0 or pid == my_pid or _registry_owns(pid):
                continue
            try:
                with open(os.path.join(proc_root, entry, "stat"), "r",
                          encoding="utf-8", errors="replace") as f:
                    fields = f.read().rsplit(") ", 1)[-1].split()
            except OSError:
                continue
            if len(fields) < 2 or fields[0] != "Z" or fields[1] != str(my_pid):
                continue
            if my_uid is not None:
                try:
                    if os.stat(os.path.join(proc_root, entry)).st_uid != my_uid:
                        continue
                except OSError:
                    continue
            if _live_popen_owns(pid):
                continue
            try:
                waited_pid, _status = os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, ProcessLookupError):
                continue
            except OSError:
                continue
            if waited_pid == pid:
                reaped += 1
    return reaped
