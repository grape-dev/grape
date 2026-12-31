from __future__ import annotations

import hashlib
import logging
import os
import shutil
import signal
import sys
import threading
import time
from typing import Any, Callable

from ..api import Sandbox, SandboxProvider
from ..types import SandboxState, IsolationLevel, AlertSeverity, ExecutionMode
from ..errors import SandboxUnavailableError
from ..credential import CredentialStrategy, NullCredentialStrategy
from ..isolation.network import NetworkIsolation, NullNetworkIsolation
from ..isolation.resource import ResourceLimiter, NullResourceLimiter, CgroupLimiter
from ..isolation.seccomp import SeccompProgram, NullSeccompProgram
from ..alert import (
    AlertEngine, NullAlertEngine, SecurityCircuitBreaker,
    get_alert_stream_hub, wrap_streaming_audit,
)
from src.domains.runtime.agents.common.audit import AuditListener, NullAuditLogger, AuditEvent, AuditKind

from .. import env_policy

log = logging.getLogger("devops-bot")


_ENGINE_PATH_CACHE: dict[str, tuple[str, ...]] = {}

_SANDBOX_HOME_BASE = os.path.join(os.path.expanduser("~"), ".cache", "grape-sandbox")

_SANDBOX_HOME = _SANDBOX_HOME_BASE

BWRAP_KILL_GRACE_S = 1.0
BWRAP_KILL_POLL_INTERVAL_S = 0.02

__all__ = ["sandbox_home_for", "build_bwrap_argv", "resolve_engine_runtime_paths",
           "hermes_overlay_path", "BwrapSandbox", "BwrapProvider"]


def sandbox_home_for(engine_type: str = "", task_id: str = "") -> str:
    parts = [_SANDBOX_HOME_BASE]
    if engine_type:
        parts.append(engine_type)
    if task_id:
        parts.append(task_id)
    return os.path.join(*parts)


def resolve_engine_runtime_paths(binary: str) -> list[str]:
    if binary in _ENGINE_PATH_CACHE:
        return list(_ENGINE_PATH_CACHE[binary])

    paths: list[str] = []

    entry = shutil.which(binary)
    if not entry:
        log.warning(f"resolve_engine_runtime_paths: binary '{binary}' not found in PATH")
        return []

    real = os.path.realpath(entry)

    paths.append(entry)

    found_prefix = False
    if entry != real:
        cur = os.path.dirname(real)
        for _ in range(8):
            if cur == "/" or cur == os.path.dirname(cur):
                break
            bin_path = os.path.join(cur, "bin")
            lib_path = os.path.join(cur, "lib")
            if os.path.isdir(bin_path) and os.path.isdir(lib_path):
                paths.append(cur)
                found_prefix = True
                break
            cur = os.path.dirname(cur)

        if not found_prefix:
            paths.append(real)

    seen = set()
    result = []
    for p in paths:
        if p in seen:
            continue
        if not os.path.isabs(p) or len(p) <= 1 or p.startswith("//"):
            log.warning(f"resolve_engine_runtime_paths: unsafe path '{p}', skipping")
            continue
        if os.path.exists(p):
            seen.add(p)
            result.append(p)
        else:
            log.warning(f"resolve_engine_runtime_paths: path '{p}' does not exist, skipping")

    log.info(f"resolve_engine_runtime_paths: binary={binary!r} entry={entry} real={real} "
             f"found_prefix={found_prefix} paths={result}")

    _ENGINE_PATH_CACHE[binary] = tuple(result)
    return result


def hermes_overlay_path(cwd: str) -> str:
    import hashlib
    _h = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
    return os.path.join(os.path.expanduser("~"), ".cache", "hermes-acp-homes", _h)


def build_bwrap_argv(
    cwd: str,
    exec_backend: str,
    network: NetworkIsolation,
    safe_env: dict[str, str],
    seccomp_fd: int = -1,
    proc_env: dict[str, str] | None = None,
    engine_type: str = "",
    task_id: str = "",
) -> list[str] | None:
    bwrap_bin = None
    from src.domains.runtime.agents.sandbox.detect import _BWRAP_CANDIDATES
    for candidate in _BWRAP_CANDIDATES:
        if os.path.basename(candidate) == candidate:
            bwrap_bin = shutil.which(candidate)
        elif os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            bwrap_bin = candidate
        if bwrap_bin:
            break
    if not bwrap_bin:
        return None
    if not cwd or not os.path.isdir(cwd):
        return None

    opts = [bwrap_bin, "--die-with-parent",
            "--unshare-user", "--unshare-uts",
            "--unshare-net",
            "--dev", "/dev", "--proc", "/proc"]


    _all_env_keys = set(os.environ.keys())
    if proc_env:
        _all_env_keys |= set(proc_env.keys())
    for k in _all_env_keys:
        opts += ["--unsetenv", k]
    _task_rw_raw = (proc_env or {}).get("GRAPE_TASK_RW_DIRS", "")
    if proc_env is not None:
        for k in safe_env:
            if k == "GRAPE_TASK_RW_DIRS":
                continue
            proc_env.pop(k, None)
    for k, v in safe_env.items():
        if k == "GRAPE_TASK_RW_DIRS":
            continue
        opts += ["--setenv", k, v]

    if seccomp_fd >= 0:
        opts += ["--seccomp", str(seccomp_fd)]

    uds_path = getattr(network, '_socket_path', None)


    from src.kernel.config import BWRAP_RO_SYSTEM, BWRAP_RO_ENGINE_COMMON
    for p in BWRAP_RO_SYSTEM:
        if p and os.path.isdir(p):
            opts += ["--ro-bind", p, p]

    from src.domains.runtime.agents.executor import get_backend_or_none
    backend = get_backend_or_none(engine_type) if engine_type else None
    ro_paths = [os.path.expanduser(p) for p in getattr(backend, "sandbox_ro_paths", ())]
    rw_paths = [os.path.expanduser(p) for p in getattr(backend, "sandbox_rw_paths", ())]

    _engine_binary = getattr(backend, "binary", "") or exec_backend
    if _engine_binary:
        _auto_ro = resolve_engine_runtime_paths(_engine_binary)
        ro_paths.extend(_auto_ro)


    try:
        server_url = os.environ.get("GRAPE_SERVER_URL", "") or os.environ.get("RUNTIME_SERVER_URL", "")
        token = os.environ.get("RUNTIME_TOKEN", "")
        if server_url and token:
            import requests as _requests
            resp = _requests.get(
                f"{server_url}/api/runtime/sandbox-paths",
                params={"backend_name": engine_type or exec_backend},
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
            if resp.status_code == 200:
                for item in resp.json().get("paths", []):
                    expanded = os.path.expanduser(item.get("path", ""))
                    if item.get("access") == "ro":
                        ro_paths.append(expanded)
                    else:
                        rw_paths.append(expanded)
        else:
            raise Exception("no server_url/token, fallback to DB")
    except Exception:
        try:
            from src.domains.mgmt import public as _mg_paths
            rows = _mg_paths.engine_sandbox_paths_of(exec_backend)
            for path, access in rows:
                expanded = os.path.expanduser(path)
                if access == 'ro':
                    ro_paths.append(expanded)
                else:
                    rw_paths.append(expanded)
        except Exception:
            pass

    _ro = [os.path.expanduser(x) for x in BWRAP_RO_ENGINE_COMMON] + ro_paths
    _sandbox_home_path = safe_env.get("HOME", "") or _SANDBOX_HOME
    _real_home = os.path.expanduser("~")
    _post_tmpfs_binds: list[tuple[str, str, str]] = []
    _seen = set()
    _mounted_dirs: list[str] = []
    for p in _ro:
        if not p or p in _seen:
            continue
        if os.path.isdir(p):
            _seen.add(p)
            _mounted_dirs.append(p)
            _target = p
            if p.startswith(_real_home + "/"):
                opts += ["--ro-bind", p, p]
                continue
            opts += ["--ro-bind", p, _target]
        elif os.path.isfile(p):
            _covered = False
            for d in _mounted_dirs:
                if p.startswith(d + "/"):
                    _covered = True
                    break
            if _covered:
                continue
            _seen.add(p)
            _post_tmpfs_binds.append((p, p, "ro"))


    _task_rw_dirs = {}
    if _task_rw_raw:
        import json as _json
        try:
            for pair in _json.loads(_task_rw_raw):
                _mode = pair.get("mode", "rw")
                _task_rw_dirs[pair["target"]] = (pair["source"], _mode)
            log.info(f"GRAPE_TASK_RW_DIRS: {_task_rw_dirs}")
        except Exception as _e:
            log.warning(f"GRAPE_TASK_RW_DIRS parse failed: {_e}")
    _post_targets = {target for _src, target, _mode in _post_tmpfs_binds}
    for p in rw_paths:
        if not p:
            continue
        if p.startswith(_real_home + "/"):
            if p in _seen:
                continue
            if os.path.exists(p) and p not in _post_targets:
                _post_tmpfs_binds.append((p, p, "ro"))
                _post_targets.add(p)
            continue
        if os.path.isdir(p):
            opts += ["--bind", p, p]

    _handled_targets = set()
    for p in rw_paths:
        if p and p.startswith(_real_home + "/"):
            _handled_targets.add(p)
    for target, (source, mode) in _task_rw_dirs.items():
        if target not in _handled_targets:
            _post_tmpfs_binds.append((source, target, mode))
            log.info(f"Task bind (sub-path): {source} -> {target} ({mode})")

    _home = sandbox_home_for(engine_type, task_id)
    os.makedirs(_home, exist_ok=True)
    opts += ["--bind", _home, _home]

    opts += ["--tmpfs", "/tmp"]
    for src, target, mode in _post_tmpfs_binds:
        if mode == "ro":
            _parent = os.path.dirname(target)
            _dirs_to_create = []
            _p = _parent
            while _p and _p != "/" and _p not in _dirs_to_create:
                _dirs_to_create.append(_p)
                _p = os.path.dirname(_p)
            for _d in reversed(_dirs_to_create):
                opts += ["--dir", _d]
            opts += ["--ro-bind", src, target]
        elif mode == "dir":
            opts += ["--dir", target]
        else:
            _parent = os.path.dirname(target)
            _dirs_to_create = []
            _p = _parent
            while _p and _p != "/" and _p not in _dirs_to_create:
                _dirs_to_create.append(_p)
                _p = os.path.dirname(_p)
            for _d in reversed(_dirs_to_create):
                opts += ["--dir", _d]
            opts += ["--bind", src, target]
    if uds_path and os.path.exists(uds_path):
        _uds_dir = os.path.dirname(uds_path)
        if _uds_dir and os.path.isdir(_uds_dir):
            opts += ["--bind", _uds_dir, _uds_dir]

    _all_binds = []
    for i in range(len(opts)-1):
        if opts[i] in ('--bind','--ro-bind','--dir','--tmpfs') and i+1 < len(opts):
            _all_binds.append(f"{opts[i]} {opts[i+1]}")
    log.info(f"BWRAP all binds: {_all_binds}")


    _issues_idx = cwd.find("/issues/")
    if _issues_idx > 0:
        _codebase = os.path.join(cwd[:_issues_idx], "codebase")
        if os.path.isdir(_codebase):
            opts += ["--bind", _codebase, _codebase]

    opts += ["--bind", cwd, cwd, "--chdir", cwd]

    _add_git_shields(opts, cwd)

    stage2_src = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage2.py"))
    if os.path.exists(stage2_src):
        stage2_mount = os.path.join(cwd, "_grape_stage2.py")
        opts += ["--ro-bind", stage2_src, stage2_mount]

    return opts


def _shield_empty_dir() -> str:
    path = os.path.join(_SANDBOX_HOME_BASE, ".git-shield-empty")
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, 0o555)
    except OSError as _e:
        log.debug(f"chmod git shield dir failed {path}: {_e}")
    return path


def _shield_path(opts: list[str], path: str) -> None:
    if not path or not os.path.exists(path):
        return
    if os.path.isdir(path):
        opts += ["--ro-bind", _shield_empty_dir(), path]
    else:
        opts += ["--ro-bind", "/dev/null", path]


def _resolve_common_git_dir(git_dir: str) -> str | None:
    commondir_file = os.path.join(git_dir, "commondir")
    if not os.path.isfile(commondir_file):
        return None
    try:
        with open(commondir_file) as f:
            raw = f.read().strip()
    except OSError as _e:
        log.debug(f"read git commondir failed {commondir_file}: {_e}")
        return None
    if not raw:
        return None
    if not os.path.isabs(raw):
        raw = os.path.join(git_dir, raw)
    return os.path.normpath(raw)


def _git_dirs_for(worktree: str) -> list[str]:
    git_dir = _resolve_git_dir(worktree)
    if not git_dir or not os.path.isdir(git_dir):
        return []
    dirs = [git_dir]
    common = _resolve_common_git_dir(git_dir)
    if common and common not in dirs and os.path.isdir(common):
        dirs.append(common)
    return dirs


def _add_git_shields(opts: list[str], cwd: str):
    for git_dir in _git_dirs_for(cwd):
        for sub in ("hooks", "config"):
            _shield_path(opts, os.path.join(git_dir, sub))
    _shield_path(opts, os.path.join(cwd, ".gitmodules"))

    _issues_idx = cwd.find("/issues/")
    if _issues_idx > 0:
        _codebase = os.path.join(cwd[:_issues_idx], "codebase")
        if os.path.isdir(_codebase):
            for git_dir in _git_dirs_for(_codebase):
                for sub in ("hooks", "config"):
                    _shield_path(opts, os.path.join(git_dir, sub))
            _shield_path(opts, os.path.join(_codebase, ".gitmodules"))

    _real_home = os.path.expanduser("~")
    _xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_real_home, ".config")
    _shield_path(opts, os.path.join(_real_home, ".gitconfig"))
    _shield_path(opts, os.path.join(_xdg_config, "git", "config"))


def _resolve_git_dir(cwd: str) -> str | None:
    git_path = os.path.join(cwd, ".git")
    if not os.path.exists(git_path):
        return None
    if os.path.isdir(git_path):
        return git_path
    try:
        with open(git_path) as f:
            line = f.read().strip()
        if line.startswith("gitdir: "):
            real = line[8:]
            if not os.path.isabs(real):
                real = os.path.join(cwd, real)
            return os.path.normpath(real)
    except Exception:
        pass
    return None


class BwrapSandbox:

    execution_mode = ExecutionMode.LOCAL_BWRAP

    def __init__(self, cwd, exec_backend, task_id="", runtime_id=None,
                 network: NetworkIsolation = NullNetworkIsolation(),
                 limiter: ResourceLimiter = NullResourceLimiter(),
                 audit: AuditListener = NullAuditLogger(),
                 credential: CredentialStrategy = NullCredentialStrategy(),
                 seccomp: SeccompProgram = NullSeccompProgram(),
                 alert_engine: AlertEngine | NullAlertEngine | None = None,
                 engine_type: str = ""):
        self._network = network
        self._limiter = limiter
        self._audit = wrap_streaming_audit(audit)
        self._credential = credential
        self._seccomp = seccomp
        self._alert_engine = alert_engine
        self._cwd = cwd
        self._exec_backend = exec_backend
        self._engine_type = engine_type
        self._task_id = task_id
        self._runtime_id = runtime_id
        self._state = SandboxState.PREPARED
        self._cleanup_paths: list[str] = []
        self._opts_cache: list[str] | None = None
        self._processes: list[Any] = []
        self._pgids: list[int] = []
        self._lock = threading.RLock()
        self._killed = False
        self._security_breaker = None
        if alert_engine is not None and self._task_id:
            self._security_breaker = SecurityCircuitBreaker(
                self._task_id, alert_engine,
                kill=self.kill, audit=self._audit)

    @property
    def state(self) -> SandboxState:
        return self._state

    def __enter__(self) -> "BwrapSandbox":
        if self._state == SandboxState.CLEANED:
            raise RuntimeError("Sandbox already cleaned")
        try:
            self._network.start(self._task_id)
        except Exception as e:
            self._network.stop()
            raise SandboxUnavailableError(f"network isolation failed: {e}") from e
        try:
            self._limiter.prepare()
        except Exception as e:
            self._network.stop()
            raise SandboxUnavailableError(f"resource limiter failed: {e}") from e
        self._state = SandboxState.ACTIVE
        self._register_security_breaker()
        return self

    def _register_security_breaker(self) -> None:
        if self._security_breaker is not None and self._task_id:
            get_alert_stream_hub().register(self._task_id, self._security_breaker)

    def _unregister_security_breaker(self) -> None:
        if self._security_breaker is not None and self._task_id:
            get_alert_stream_hub().unregister(self._task_id, self._security_breaker)
            self._security_breaker.close()

    def register_process(self, proc) -> None:
        pid = getattr(proc, "pid", None)
        if pid is None and isinstance(proc, int):
            pid = proc
        if not pid:
            return
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            pgid = int(pid)
        with self._lock:
            if proc not in self._processes:
                self._processes.append(proc)
            if pgid not in self._pgids:
                self._pgids.append(pgid)

    def register_process_group(self, pgid: int) -> None:
        if not pgid or pgid <= 1:
            return
        with self._lock:
            if pgid not in self._pgids:
                self._pgids.append(pgid)

    def spawn(self, cmd, **popen_kwargs):
        from src.domains.runtime.engine.child_process_ownership import spawn_popen
        proc = spawn_popen(cmd, **popen_kwargs)
        self.register_process(proc)
        return proc

    def _reap_processes(self) -> None:
        with self._lock:
            processes = list(self._processes)
        for proc in processes:
            poll = getattr(proc, "poll", None)
            if callable(poll):
                try:
                    poll()
                except Exception as e:
                    log.debug(f"bwrap reap process failed: {e}")

    def _terminate_processes(self) -> bool:
        with self._lock:
            pgids = list(self._pgids)
            processes = list(self._processes)
        if not pgids and not processes:
            return False
        ok = True
        for pgid in pgids:
            if pgid <= 1:
                continue
            if not self._kill_process_group(pgid):
                ok = False
        for proc in processes:
            try:
                poll = getattr(proc, "poll", None)
                if callable(poll):
                    if poll() is not None:
                        continue
                    proc.kill()
                    poll()
                elif callable(getattr(proc, "kill", None)):
                    proc.kill()
            except ProcessLookupError:
                continue
            except Exception as e:
                log.warning(f"bwrap track process kill failed: {e}")
                ok = False
        with self._lock:
            self._pgids = [p for p in self._pgids if self._pgid_alive(p)]
            self._processes = [p for p in self._processes if not self._proc_gone(p)]
        return ok

    @staticmethod
    def _proc_gone(proc) -> bool:
        poll = getattr(proc, "poll", None)
        if callable(poll):
            try:
                return poll() is not None
            except Exception:
                return True
        return False

    @staticmethod
    def _pgid_alive(pgid: int) -> bool:
        if pgid <= 1:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _kill_process_group(self, pgid: int) -> bool:
        if not self._pgid_alive(pgid):
            return True
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except Exception as e:
            log.warning(f"bwrap SIGTERM process group {pgid} failed: {e}")
            return False
        deadline = time.monotonic() + BWRAP_KILL_GRACE_S
        while time.monotonic() < deadline:
            self._reap_processes()
            if not self._pgid_alive(pgid):
                return True
            time.sleep(BWRAP_KILL_POLL_INTERVAL_S)
        self._reap_processes()
        if not self._pgid_alive(pgid):
            return True
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except Exception as e:
            log.warning(f"bwrap SIGKILL process group {pgid} failed: {e}")
            return False
        deadline = time.monotonic() + BWRAP_KILL_GRACE_S
        while time.monotonic() < deadline:
            self._reap_processes()
            if not self._pgid_alive(pgid):
                return True
            time.sleep(BWRAP_KILL_POLL_INTERVAL_S)
        self._reap_processes()
        return not self._pgid_alive(pgid)

    def _release_filesystem(self) -> bool:
        ok = True
        _home = sandbox_home_for(self._engine_type, self._task_id)
        if _home and os.path.isdir(_home):
            try:
                shutil.rmtree(_home)
                log.info(f"cleaned sandbox home: {_home}")
            except Exception as e:
                log.warning(f"failed to clean sandbox home {_home}: {e}")
                ok = False
        for path in self._cleanup_paths:
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
            except Exception as e:
                log.warning(f"failed to clean sandbox path {path}: {e}")
                ok = False
        return ok

    def prepare_env(self, env: dict[str, str], engine_backend: "Any", resource_stack: "Any" = None) -> None:
        if self._state == SandboxState.CLEANED:
            raise RuntimeError("Sandbox already cleaned")
        _home = sandbox_home_for(self._engine_type, self._task_id)
        os.makedirs(_home, exist_ok=True)
        env["HOME"] = _home
        if engine_backend and hasattr(engine_backend, "prepare_task_env"):
            try:
                engine_backend.prepare_task_env(self._task_id, env, resource_stack)
            except Exception as e:
                log.warning(f"engine prepare_task_env failed: {e}")

    def wrap(self, cmd: list[str], proc_env: dict[str, str] | None = None) -> list[str]:
        if self._state == SandboxState.CLEANED:
            raise RuntimeError("Sandbox already cleaned")

        seccomp_fd = self._seccomp.open()

        if self._opts_cache is None:
            self._opts_cache = build_bwrap_argv(
                self._cwd, self._exec_backend, self._network,
                self._build_env(proc_env), seccomp_fd, proc_env,
                engine_type=self._engine_type, task_id=self._task_id)

        if self._opts_cache is None:
            self._audit.log(AuditEvent(
                ts=self._now(), task_id=self._task_id,
                kind=AuditKind.SANDBOX_ACCESS, outcome="deny",
                detail={"provider": "bwrap", "reason": "build_bwrap_argv returned None (cwd invalid or bwrap binary missing)"}))
            raise SandboxUnavailableError(
                f"bwrap 不可用：cwd='{self._cwd}' 非法或 bwrap 二进制缺失，拒绝裸执行")

        final_cmd = self._limiter.wrap_self_attach(cmd)
        if self._opts_cache:
            import shlex
            uds_path = getattr(self._network, '_socket_path', '')
            if uds_path and os.path.exists(uds_path):
                _stage2_log = os.path.join(self._cwd, f'_grape_stage2_{self._task_id or "default"}.log')
                stage2_script = (
                    f"python3 {shlex.quote(os.path.join(self._cwd, '_grape_stage2.py'))} 8888 {shlex.quote(uds_path)} >/dev/null 2>{shlex.quote(_stage2_log)} & "
                    f"sleep 1; "
                    f"exec {' '.join(shlex.quote(c) for c in final_cmd)}"
                )
                final_cmd = self._opts_cache + ["--", "bash", "-c", stage2_script]
            else:
                final_cmd = self._opts_cache + ["--"] + final_cmd

        self._audit.log(AuditEvent(
            ts=self._now(), task_id=self._task_id,
            kind=AuditKind.SANDBOX_ACCESS, outcome="allow",
            detail={"provider": "bwrap", "exec_backend": self._exec_backend}))

        return final_cmd

    def popen_kwargs(self) -> dict:
        fd = self._seccomp.open()
        if fd >= 0:
            return {"pass_fds": (fd,)}
        return {}

    def cleanup(self) -> None:
        if self._state == SandboxState.CLEANED:
            return
        _home = sandbox_home_for(self._engine_type, self._task_id)
        if _home and os.path.isdir(_home):
            import shutil as _shutil
            try:
                _shutil.rmtree(_home, ignore_errors=True)
                log.info(f"cleaned sandbox home: {_home}")
            except Exception as _e:
                log.warning(f"failed to clean sandbox home {_home}: {_e}")
        self._network.stop()
        self._limiter.release()
        self._terminate_processes()
        try:
            self._seccomp.close()
        except Exception as e:
            log.warning(f"bwrap cleanup seccomp close failed: {e}")
        self._audit.log(AuditEvent(
            ts=self._now(), task_id=self._task_id,
            kind=AuditKind.SANDBOX_ACCESS, outcome="stopped",
            detail={"action": "cleanup"}))

        if self._alert_engine is not None:
            try:
                if hasattr(self._audit, "flush"):
                    try:
                        self._audit.flush()
                    except Exception:
                        pass
                events = self._get_task_events()
                if events:
                    alerts = self._alert_engine.analyze(self._task_id, events)
                    for alert in alerts:
                        self._audit.log(AuditEvent(
                            ts=self._now(), task_id=self._task_id,
                            kind=AuditKind.SECURITY_ALERT,
                            outcome=alert.severity.value,
                            detail={
                                "rule": alert.rule,
                                "description": alert.description,
                                "fingerprint": alert.fingerprint,
                                "related_events": len(alert.events),
                            }))
                        if alert.severity == AlertSeverity.CRITICAL:
                            log.error(
                                f"SECURITY ALERT [CRITICAL] task={self._task_id} "
                                f"rule={alert.rule} desc={alert.description}")
            except Exception as e:
                log.error(f"alert engine scan failed (suppressed): {e}")

        for path in self._cleanup_paths:
            try:
                shutil.rmtree(path, ignore_errors=True)
            except Exception as e:
                log.debug(f"bwrap cleanup path failed: {e}")
        self._state = SandboxState.CLEANED
        self._unregister_security_breaker()

    def is_active(self) -> bool:
        return self._state == SandboxState.ACTIVE

    def ingest_security_event(self, event: dict) -> bool:
        if self._security_breaker is None:
            return False
        return self._security_breaker.process_event(event)

    def kill(self) -> bool:
        with self._lock:
            if self._killed:
                return True
            if self._state == SandboxState.CLEANED:
                return False
        ok = True
        if not self._terminate_processes():
            ok = False
        try:
            self._network.stop()
        except Exception as e:
            log.error(f"bwrap kill network stop failed task={self._task_id}: {e}")
            ok = False
        try:
            self._limiter.release()
        except Exception as e:
            log.error(f"bwrap kill limiter release failed task={self._task_id}: {e}")
            ok = False
        try:
            self._seccomp.close()
        except Exception as e:
            log.error(f"bwrap kill seccomp close failed task={self._task_id}: {e}")
            ok = False
        if not self._release_filesystem():
            ok = False
        with self._lock:
            if ok:
                self._killed = True
                self._state = SandboxState.CLEANED
        try:
            self._audit.log(AuditEvent(
                ts=self._now(), task_id=self._task_id,
                kind=AuditKind.SANDBOX_ACCESS,
                outcome="stopped" if ok else "deny",
                detail={"action": "kill", "ok": ok}))
        except Exception as e:
            log.warning(f"bwrap kill audit write failed: {e}")
        if ok:
            self._unregister_security_breaker()
        return ok

    def __exit__(self, *exc) -> None:
        self.cleanup()

    def _build_env(self, proc_env: dict[str, str] | None = None) -> dict[str, str]:
        env = {}
        env["HOME"] = (proc_env or {}).get("HOME", "") or os.environ.get("HOME", "/")
        for k in ("PATH", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"):
            if k in os.environ:
                env[k] = os.environ[k]
        env["OTEL_TRACES_EXPORTER"] = "none"
        env["OTEL_LOGS_EXPORTER"] = "none"
        env["OTEL_METRICS_EXPORTER"] = "none"
        env.update(env_policy.build_agent_env(proc_env or {}))
        env.pop("GIT_SSH_COMMAND", None)
        env.update(self._network.env())
        env.pop("GRAPE_TASK_RW_DIRS", None)
        env = self._credential.protect(env, self._get_credentials())
        return env

    def _get_credentials(self) -> dict:
        return {}

    def _get_task_events(self) -> list[dict]:
        if hasattr(self._audit, "get_events_by_task"):
            return self._audit.get_events_by_task(self._task_id)
        return []

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()


class BwrapProvider:

    name = "bwrap"

    def __init__(self, audit: AuditListener = NullAuditLogger(),
                 credential: CredentialStrategy = NullCredentialStrategy(),
                 seccomp: SeccompProgram = NullSeccompProgram(),
                 alert_engine=None):
        self._audit = wrap_streaming_audit(audit)
        self._credential = credential
        self._seccomp = seccomp
        self._alert_engine = alert_engine

    def is_available(self) -> bool:
        from src.domains.runtime.agents.sandbox.detect import has_bwrap_binary
        return has_bwrap_binary()

    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.PROCESS

    def create_sandbox(
        self, cwd: str, exec_backend: str, task_id: str = "",
        runtime_id: int | None = None, **kwargs,
    ) -> BwrapSandbox:
        from ..isolation.network import NetworkProxy
        from src.domains.runtime.agents.executor import get_backend_or_none
        engine_type = kwargs.get("engine_type", "")
        whitelist = self._get_whitelist(exec_backend, engine_type=engine_type)
        _backend = get_backend_or_none(engine_type) if engine_type else None
        _gw = getattr(_backend, "local_gateway", None) if _backend else None
        skill_name = kwargs.get("skill_name", "")
        skill_id = kwargs.get("skill_id", 0)
        egress_policy = None
        rate_limiter = None
        if skill_name:
            from ..isolation.policy import load_skill_egress
            egress_policy = load_skill_egress(skill_name, skill_id, cwd=cwd)
            if egress_policy:
                from ..isolation.rate_limiter import RateLimiter
                rate_limiter = RateLimiter(task_id)
        network = NetworkProxy(whitelist=whitelist, audit_log=self._audit,
                               local_gateway=_gw, egress_policy=egress_policy,
                               rate_limiter=rate_limiter)
        return BwrapSandbox(
            cwd=cwd, exec_backend=exec_backend, task_id=task_id,
            runtime_id=runtime_id,
            network=network,
            limiter=NullResourceLimiter(),
            audit=self._audit,
            credential=self._credential,
            seccomp=self._seccomp,
            alert_engine=self._alert_engine,
            engine_type=engine_type,
        )

    @staticmethod
    def _get_whitelist(exec_backend: str, engine_type: str = "") -> list[str]:
        server_url = os.environ.get("GRAPE_SERVER_URL", "http://127.0.0.1:3000")
        from urllib.parse import urlparse
        host = urlparse(server_url).hostname or "127.0.0.1"
        wl = [host]
        try:
            from src.domains.runtime.agents.executor import get_backend_or_none
            backend = get_backend_or_none(engine_type) if engine_type else None
            if backend:
                for domain in backend.llm_api_domains:
                    if domain and domain not in wl:
                        wl.append(domain)
        except Exception:
            pass
        return wl


class BwrapAdapter:
    platform = "bwrap"
    display_name = "Bwrap (本地)"
    priority = 999
    is_cloud = False

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config=None):
        return BwrapProvider(
            audit=audit, credential=credential,
            seccomp=seccomp, alert_engine=alert_engine)

    def parse_config_file(self, raw: dict):
        from .api import ParsedConfig
        return ParsedConfig(endpoint="", api_key="")
    def normalize_db_config(self, db_row: dict): return {}
    def prepare_artifacts(self, config, workdir, provider_id) -> None: pass
    def validate_extra_config(self, raw: dict): return {}
    def health_check(self, config: dict) -> tuple: return (True, "")
    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool: return True
    def ui_schema(self):
        from .api import FormSchema
        return FormSchema()
    def cleanup(self, provider_id: int, workdir: str) -> None: pass


PROVIDER = BwrapProvider
ADAPTER = BwrapAdapter()
