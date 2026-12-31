from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
from functools import wraps
from typing import Protocol

from src.kernel.batch_fault_metrics import fault_inc

log = logging.getLogger("devops-bot")


def _cgroup_observed(op: str):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                from src.kernel.otel import feature_span
                from src.kernel.profiling import feature_profile
            except ImportError:
                return fn(*args, **kwargs)
            with feature_span(f"cgroup.{op}", {"op": op}), feature_profile({
                "feature": "cgroup_isolation",
                "operation": op,
                "domain": "runtime",
            }):
                return fn(*args, **kwargs)
        return wrapper
    return deco


class ResourceLimiter(Protocol):

    def prepare(self) -> None:
        ...

    def wrap_self_attach(self, cmd: list[str]) -> list[str]:
        ...

    def release(self) -> None:
        ...

_MEM_SUFFIX = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
               "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4}

_ENGINE_LIMITS = {
    "hermes": {"mem_mb": 2048, "cpu_quota": 1000, "max_pids": 128},
    "opencode": {"mem_mb": 1024, "cpu_quota": 1000, "max_pids": 128},
    "codearts": {"mem_mb": 1024, "cpu_quota": 1000, "max_pids": 128},
    "codex": {"mem_mb": 1024, "cpu_quota": 1000, "max_pids": 128},
}
_DEFAULT_LIMITS = {"mem_mb": 1024, "cpu_quota": 1000, "max_pids": 128}

_CGROUP_NAME_RE = re.compile(r"^grape-sandbox-[A-Za-z0-9_-]+$")
_CGROUP_SUBSYSTEMS = ("memory", "cpu", "pids")
_CGROUP_V2_FILES = frozenset({"memory.max", "memory.high", "cpu.max", "pids.max",
                              "cgroup.procs", "tasks"})
_CGROUP_V1_FILES = {
    "memory": frozenset({"memory.limit_in_bytes", "tasks", "cgroup.procs"}),
    "cpu": frozenset({"cpu.cfs_quota_us", "cpu.cfs_period_us", "tasks", "cgroup.procs"}),
    "pids": frozenset({"pids.max", "tasks", "cgroup.procs"}),
}
_VALUE_PATTERNS = {
    "memory.max": r"max|\d+",
    "memory.high": r"max|\d+",
    "memory.limit_in_bytes": r"max|\d+",
    "cpu.max": r"(?:max|\d+) \d+",
    "cpu.cfs_quota_us": r"-?\d+",
    "cpu.cfs_period_us": r"\d+",
    "pids.max": r"max|\d+",
    "cgroup.procs": r"\d+",
    "tasks": r"\d+",
}
_SUBTREE_CONTROLLERS = frozenset({"+memory", "+cpu", "+pids"})
_SUBTREE_MAX_CONTROL = "cgroup.subtree_control"


def parse_memory(s: str) -> int:
    s = s.strip()
    if s.isdigit():
        return int(s) // (1024 * 1024)
    for suffix, mult in _MEM_SUFFIX.items():
        if s.endswith(suffix):
            num = s[:-len(suffix)].strip()
            if num.isdigit():
                return int(num) * mult // (1024 * 1024)
    if s.isdigit():
        return int(s)
    log.warning(f"cgroup: invalid memory format '{s}'")
    return 0


def parse_cpu(s: str) -> int:
    s = s.strip()
    if s.endswith("m"):
        num = s[:-1].strip()
        if num.isdigit():
            return int(num)
    try:
        return int(float(s) * 1000)
    except ValueError:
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


def _strict_isolation_default() -> bool:
    try:
        from ..config_sync import get_config_sync
        return str(get_config_sync().get("sandbox_mode")).strip().lower() == "required"
    except Exception as e:
        log.warning(f"cgroup: strict mode resolve failed, failing closed: {e}")
        return True


class CgroupLimiter:

    def __init__(self, exec_backend: str = "", *, strict: bool | None = None,
                 cgroup_root: str = "/sys/fs/cgroup",
                 worker_uid: int | None = None, worker_gid: int | None = None):
        limits = _ENGINE_LIMITS.get(exec_backend, _DEFAULT_LIMITS)
        self._mem_limit = limits["mem_mb"]
        self._cpu_quota = limits["cpu_quota"]
        self._max_pids = limits["max_pids"]
        self._exec_backend = exec_backend
        self._strict = _strict_isolation_default() if strict is None else bool(strict)
        self._cgroup_root = os.path.normpath(cgroup_root)
        self._worker_uid = os.getuid() if worker_uid is None else int(worker_uid)
        self._worker_gid = os.getgid() if worker_gid is None else int(worker_gid)

        import hashlib
        _safe = re.sub(r"[^a-zA-Z0-9_-]", "", exec_backend)[:16]
        _hash = hashlib.sha256(exec_backend.encode()).hexdigest()[:8]
        self._name = f"grape-sandbox-{_safe}-{_hash}"

        self._created = False
        self._has_sudo = shutil.which("sudo") is not None
        self._cgroup_version = _detect_cgroup_version()

    @_cgroup_observed("prepare")
    def prepare(self) -> None:
        if not self._has_sudo:
            msg = "cgroup: sudo not available, resource limits disabled (ulimit only)"
            log.error(msg)
            fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
            if self._strict:
                raise RuntimeError(msg)
            return
        if self._cgroup_version == 2:
            self._create_v2()
        elif self._cgroup_version == 1:
            self._create_v1()
        else:
            msg = "cgroup: neither v2 nor v1 detected, resource limits disabled"
            log.error(msg)
            fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
            if self._strict:
                raise RuntimeError(msg)

    def _attach_paths(self) -> list[str]:
        if self._cgroup_version == 2:
            return [os.path.join(self._cgroup_root, self._name, "cgroup.procs")]
        if self._cgroup_version == 1:
            return [os.path.join(self._cgroup_root, sub, self._name, "tasks")
                    for sub in _CGROUP_SUBSYSTEMS]
        return []

    @_cgroup_observed("wrap_self_attach")
    def wrap_self_attach(self, cmd: list[str]) -> list[str]:
        ulimit_str = 'ulimit -u 128 -v 1048576 -f 102400 -n 256 2>/dev/null'
        paths = self._attach_paths() if self._created else []
        if not paths:
            return ["sh", "-c",
                    f'{ulimit_str}; exec "$@"',
                    "--"] + cmd
        for path in paths:
            self._check_attach_writable(path)
        if self._strict:
            failure = 'echo "cgroup: self-attach failed" >&2; exit 1'
        else:
            failure = 'echo "cgroup: self-attach failed (continuing without cgroup limits)" >&2'
        writes = "; ".join(f'echo $$ > {shlex.quote(path)} || {{ {failure}; }}' for path in paths)
        script = f'{writes}; {ulimit_str}; exec "$@"'
        return ["sh", "-c", script, "--"] + cmd

    @_cgroup_observed("release")
    def release(self) -> None:
        if not self._created:
            return
        self._created = False
        if self._cgroup_version == 2:
            self._destroy_v2()
        elif self._cgroup_version == 1:
            self._destroy_v1()

    def _check_attach_writable(self, path: str) -> None:
        if os.path.exists(path) and os.access(path, os.W_OK):
            return
        msg = f"cgroup: self-attach path not writable: {path}"
        log.error(msg)
        fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
        if self._strict:
            raise RuntimeError(msg)

    def _create_v2(self):
        base = os.path.join(self._cgroup_root, self._name)
        try:
            controllers = []
            if self._mem_limit > 0:
                controllers.append("+memory")
            if self._cpu_quota > 0:
                controllers.append("+cpu")
            if self._max_pids > 0:
                controllers.append("+pids")
            if controllers:
                try:
                    self._write(os.path.join(self._cgroup_root, _SUBTREE_MAX_CONTROL),
                                " ".join(controllers))
                except Exception as e:
                    log.warning(f"cgroup v2: enable controllers failed: {e}")
            self._mkdir(base)
            if self._mem_limit > 0:
                self._write(os.path.join(base, "memory.max"), str(self._mem_limit * 1024 * 1024))
                high = self._mem_limit * 1024 * 1024 * 90 // 100
                try:
                    self._write(os.path.join(base, "memory.high"), str(high))
                except Exception as e:
                    log.warning(f"cgroup v2: set memory.high failed: {e}")
            if self._cpu_quota > 0:
                quota_us = self._cpu_quota * 100
                self._write(os.path.join(base, "cpu.max"), f"{quota_us} 100000")
            if self._max_pids > 0:
                self._write(os.path.join(base, "pids.max"), str(self._max_pids))
            self._created = True
            log.info(f"cgroup v2: slice created at {base}")
        except Exception as e:
            log.error(f"cgroup v2: create failed: {e}")
            fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
            self._destroy_v2()
            if self._strict:
                raise RuntimeError(f"cgroup v2: create failed: {e}") from e

    def _destroy_v2(self):
        path = os.path.join(self._cgroup_root, self._name)
        if os.path.isdir(path):
            try:
                self._sudo("rmdir", "--", path)
            except Exception as e:
                log.warning(f"cgroup v2: destroy failed for {path}: {e}")

    def _create_v1(self):
        base_mem = os.path.join(self._cgroup_root, "memory", self._name)
        base_cpu = os.path.join(self._cgroup_root, "cpu", self._name)
        base_pids = os.path.join(self._cgroup_root, "pids", self._name)
        try:
            self._mkdir(base_mem)
            if self._mem_limit > 0:
                self._write(os.path.join(base_mem, "memory.limit_in_bytes"),
                            str(self._mem_limit * 1024 * 1024))
            self._mkdir(base_cpu)
            if self._cpu_quota > 0:
                quota_us = self._cpu_quota * 100
                self._write(os.path.join(base_cpu, "cpu.cfs_quota_us"), str(quota_us))
                self._write(os.path.join(base_cpu, "cpu.cfs_period_us"), "100000")
            self._mkdir(base_pids)
            if self._max_pids > 0:
                self._write(os.path.join(base_pids, "pids.max"), str(self._max_pids))
            self._created = True
            log.info(f"cgroup v1: slice created for {self._name}")
        except Exception as e:
            log.error(f"cgroup v1: create failed: {e}")
            fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
            self._destroy_v1()
            if self._strict:
                raise RuntimeError(f"cgroup v1: create failed: {e}") from e

    def _destroy_v1(self):
        for sub in _CGROUP_SUBSYSTEMS:
            path = os.path.join(self._cgroup_root, sub, self._name)
            if os.path.isdir(path):
                try:
                    self._sudo("rmdir", "--", path)
                except Exception as e:
                    log.warning(f"cgroup v1: destroy failed for {path}: {e}")

    def _relative_parts(self, path: str) -> list[str]:
        if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
            raise ValueError(f"cgroup: invalid path: {path!r}")
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts[1:]):
            raise ValueError(f"cgroup: path traversal not allowed: {path!r}")
        norm = os.path.normpath(path)
        if norm != path:
            raise ValueError(f"cgroup: path not normalized: {path!r}")
        prefix = self._cgroup_root.rstrip("/") + "/"
        if not norm.startswith(prefix):
            raise ValueError(f"cgroup: path outside cgroup root: {path!r}")
        rel = norm[len(prefix):]
        if not rel:
            raise ValueError(f"cgroup: path is cgroup root: {path!r}")
        return rel.split("/")

    def _validate_cgroup_dir(self, path: str) -> None:
        relparts = self._relative_parts(path)
        if len(relparts) == 1:
            if not _CGROUP_NAME_RE.match(relparts[0]):
                raise ValueError(f"cgroup: invalid cgroup name: {relparts[0]!r}")
            return
        if len(relparts) == 2 and relparts[0] in _CGROUP_SUBSYSTEMS:
            if not _CGROUP_NAME_RE.match(relparts[1]):
                raise ValueError(f"cgroup: invalid cgroup name: {relparts[1]!r}")
            return
        raise ValueError(f"cgroup: path not in allowlist: {path!r}")

    def _validate_write_path(self, path: str) -> str:
        relparts = self._relative_parts(path)
        if relparts == [_SUBTREE_MAX_CONTROL]:
            return _SUBTREE_MAX_CONTROL
        if len(relparts) == 2:
            name, fname = relparts
            if not _CGROUP_NAME_RE.match(name) or fname not in _CGROUP_V2_FILES:
                raise ValueError(f"cgroup: path not in allowlist: {path!r}")
            return fname
        if len(relparts) == 3 and relparts[0] in _CGROUP_SUBSYSTEMS:
            subsystem, name, fname = relparts
            if (not _CGROUP_NAME_RE.match(name)
                    or fname not in _CGROUP_V1_FILES.get(subsystem, ())):
                raise ValueError(f"cgroup: path not in allowlist: {path!r}")
            return fname
        raise ValueError(f"cgroup: path not in allowlist: {path!r}")

    def _validate_value(self, fname: str, value: str) -> str:
        if not isinstance(value, str) or "\n" in value or "\x00" in value:
            raise ValueError(f"cgroup: invalid value for {fname}")
        if fname == _SUBTREE_MAX_CONTROL:
            tokens = value.split()
            if not tokens or " ".join(tokens) != value or any(
                    tok not in _SUBTREE_CONTROLLERS for tok in tokens):
                raise ValueError(f"cgroup: invalid controllers value: {value!r}")
            return value
        pattern = _VALUE_PATTERNS.get(fname)
        if not pattern or re.fullmatch(pattern, value) is None:
            raise ValueError(f"cgroup: invalid value for {fname}: {value!r}")
        if fname == "cpu.max":
            quota, period = value.split()
            if int(period) <= 0 or (quota != "max" and int(quota) <= 0):
                raise ValueError(f"cgroup: invalid value for {fname}: {value!r}")
        if fname == "cpu.cfs_period_us" and int(value) <= 0:
            raise ValueError(f"cgroup: invalid value for {fname}: {value!r}")
        if fname == "cpu.cfs_quota_us" and int(value) < -1:
            raise ValueError(f"cgroup: invalid value for {fname}: {value!r}")
        return value

    def _delegate_write(self, dir_path: str) -> None:
        targets = [os.path.join(dir_path, fname)
                   for fname in ("cgroup.procs", "tasks")
                   if os.path.exists(os.path.join(dir_path, fname))]
        if not targets:
            msg = f"cgroup: no attachable files under {dir_path}"
            log.error(msg)
            fault_inc("cgroup_attach_failed", detail=self._exec_backend or "default")
            if self._strict:
                raise RuntimeError(msg)
            return
        owner = f"{self._worker_uid}:{self._worker_gid}"
        for target in targets:
            self._sudo("chown", owner, target)

    def _write(self, path: str, value: str):
        fname = self._validate_write_path(path)
        checked = self._validate_value(fname, value)
        self._sudo("tee", "--", path, input_data=checked + "\n")

    def _mkdir(self, path: str):
        self._validate_cgroup_dir(path)
        self._sudo("mkdir", "--", path)
        self._delegate_write(path)

    def _sudo(self, *args: str, input_data: str | None = None):
        if not args:
            raise ValueError("cgroup: sudo command args required")
        if args[0] in ("sh", "bash", "/bin/sh", "/bin/bash") or "-c" in args:
            raise ValueError("cgroup: shell invocation via sudo is not allowed")
        if not self._has_sudo:
            raise RuntimeError("sudo not available")
        subprocess.run(["sudo"] + list(args),
                       input=input_data.encode() if input_data is not None else None,
                       check=True, capture_output=True, timeout=5)



class NullResourceLimiter:

    def prepare(self) -> None: pass
    def wrap_self_attach(self, cmd: list[str]) -> list[str]: return cmd
    def release(self) -> None: pass
