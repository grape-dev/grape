from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sys
from typing import Any, Callable

from ..api import Sandbox, SandboxProvider
from ..types import SandboxState, IsolationLevel, AlertSeverity, ExecutionMode
from ..errors import SandboxUnavailableError
from ..credential import CredentialStrategy, NullCredentialStrategy
from ..isolation.network import NetworkIsolation, NullNetworkIsolation
from ..isolation.resource import ResourceLimiter, NullResourceLimiter, CgroupLimiter
from ..isolation.seccomp import SeccompProgram, NullSeccompProgram
from ..alert import AlertEngine, NullAlertEngine
from src.domains.runtime.agents.common.audit import AuditListener, NullAuditLogger, AuditEvent, AuditKind

log = logging.getLogger("devops-bot")


# 引擎路径解析缓存——进程内 dict，key=binary 名
# 存 tuple（防调用方污染），返回 list 拷贝
_ENGINE_PATH_CACHE: dict[str, tuple[str, ...]] = {}

_SANDBOX_HOME_BASE = os.path.join(os.path.expanduser("~"), ".cache", "grape-sandbox")

_SANDBOX_HOME = _SANDBOX_HOME_BASE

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
        # 不缓存负结果——允许后续重试（长驻 worker 进程中引擎可能动态安装）
        return []

    # 2. 解析软链（多级软链 realpath 一次解析到最终 target）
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

    # 缓存存 tuple（防调用方污染）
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

    # bwrap 隔离：参考 koda-sandbox 方案
    # --unshare-net：内核级网络隔离，Agent 无法直连网络
    # UDS 桥接：bind-mount UDS 文件 + stage2 TCP→UDS 本地 bridge
    # seccomp 去掉——--unshare-net 已提供内核级网络隔离底线，stage2 需要 AF_INET
    opts = [bwrap_bin, "--die-with-parent",
            "--unshare-user", "--unshare-uts",
            "--unshare-net",
            "--dev", "/dev", "--proc", "/proc"]

    # safe_env 中的 key 也要先 unset 再 set（bwrap 0.4.1 --setenv 不覆盖已有值）

    _all_env_keys = set(os.environ.keys())
    if proc_env:
        _all_env_keys |= set(proc_env.keys())
    for k in _all_env_keys:
        opts += ["--unsetenv", k]
    # 白名单变量
    # 注意：bwrap 0.4.1 --setenv 不覆盖 Popen env 已有的值
    # 从 proc_env 删掉 safe_env 的 key，让 bwrap --setenv 成为唯一来源
    if proc_env is not None:
        for k in safe_env:
            proc_env.pop(k, None)
    for k, v in safe_env.items():
        opts += ["--setenv", k, v]

    if seccomp_fd >= 0:
        opts += ["--seccomp", str(seccomp_fd)]

    # UDS 桥接：见下方 --tmpfs /tmp 之后的 bind-mount
    # bwrap 0.4.1 不支持 --bind 直接挂载 socket 文件（报 No such device or address）
    # 改为 bind-mount socket 所在目录——但必须在 --tmpfs /tmp 之后，否则会被覆盖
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

    # codearts enc:v3 config 覆盖：用解密版本 --ro-bind 覆盖原 config 路径
    # 必须在引擎 RO 挂载之后——否则被 --ro-bind ~/.codeartsdoer 覆盖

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
    # 沙箱内 HOME：从 safe_env 读实际值（per-task 持久路径）
    # 引擎通过 HOME 找 config（如 ~/.config/opencode），HOME 前缀路径映射到沙箱 HOME
    # 但 --tmpfs /tmp 会覆盖 /tmp 下的所有 bind，所以 HOME 前缀路径必须在 --tmpfs /tmp 之后 bind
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
    # 引擎缓存 RW
    # RW 路径中的 ~ 展开为宿主机路径，但沙箱内 HOME 是 _SANDBOX_HOME（非真实 HOME）
    # 并发隔离：HOME 前缀的 RW 路径不 bind 宿主机源目录（多个任务共享同一个源目录会冲突）
    # 非 HOME 前缀的 RW 路径（如 /var/cache/bun-compile）仍 bind 宿主机目录（全局共享缓存，无冲突风险）


    _task_rw_dirs = {}
    _task_rw_raw = (proc_env or {}).get("GRAPE_TASK_RW_DIRS", "")
    if _task_rw_raw:
        import json as _json
        try:
            for pair in _json.loads(_task_rw_raw):
                _mode = pair.get("mode", "rw")
                _task_rw_dirs[pair["target"]] = (pair["source"], _mode)
            log.info(f"GRAPE_TASK_RW_DIRS: {_task_rw_dirs}")
        except Exception as _e:
            log.warning(f"GRAPE_TASK_RW_DIRS parse failed: {_e}")
    for p in rw_paths:
        if p and os.path.isdir(p):
            if p.startswith(_real_home + "/"):
                # RW 路径也不做 HOME 前缀映射——直接 bind 到宿主机路径
                # 原因：hermes 内部硬编码安装时的 HOME 路径，不走 $HOME
                # 并发隔离由 per-task 沙箱 HOME 处理，共享 RW 路径接受并发风险
                # 父目录可能不存在，放到 _post_tmpfs_binds 里逐层 --dir 后再 bind
                _post_tmpfs_binds.append((p, p, "rw"))
                continue
            opts += ["--bind", p, p]

    # GRAPE_TASK_RW_DIRS 中未被 rw_paths 覆盖的 target——子路径级别的 per-task bind
    # 例如 codearts 声明 ~/.codeartsdoer 为 RW（rw_paths 处理时走 --dir 或 shared bind），
    # 但 GRAPE_TASK_RW_DIRS 额外映射 ~/.codeartsdoer/cli-data 到 per-task 目录，
    # 需要额外 bind 这个子路径，否则 codearts 在空目录里找不到数据
    _handled_targets = set()
    for p in rw_paths:
        if p and p.startswith(_real_home + "/"):
            _handled_targets.add(p)
    for target, (source, mode) in _task_rw_dirs.items():
        if target not in _handled_targets:
            _post_tmpfs_binds.append((source, target, mode))
            log.info(f"Task bind (sub-path): {source} -> {target} ({mode})")

    # 沙箱内 HOME 目录——per-task 持久路径，RW bind
    # 统一所有引擎：~/.cache/grape-sandbox/<engine_type>/<task_id>/
    # 必须在 _post_tmpfs_binds 之前 bind——GRAPE_TASK_RW_DIRS 的 target 在 HOME 下，
    # 需要先 --bind HOME 使其可写，否则 --dir 创建子目录时 HOME 父路径是 RO（/root/.cache 被 --ro-bind）
    _home = sandbox_home_for(engine_type, task_id)
    os.makedirs(_home, exist_ok=True)
    opts += ["--bind", _home, _home]

    opts += ["--tmpfs", "/tmp"]
    # HOME 前缀的 RO/RW 路径在 --tmpfs /tmp 之后 bind——否则会被 tmpfs 覆盖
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
    # UDS 目录 bind-mount——必须在 --tmpfs /tmp 之后
    # bwrap 0.4.1 不支持 --bind socket 文件，改为 bind 目录
    # 放在 --tmpfs /tmp 之后避免被 tmpfs 覆盖（UDS 目录在 HOME 下，不在 /tmp 下）
    if uds_path and os.path.exists(uds_path):
        _uds_dir = os.path.dirname(uds_path)
        if _uds_dir and os.path.isdir(_uds_dir):
            opts += ["--bind", _uds_dir, _uds_dir]

    _all_binds = []
    for i in range(len(opts)-1):
        if opts[i] in ('--bind','--ro-bind','--dir','--tmpfs') and i+1 < len(opts):
            _all_binds.append(f"{opts[i]} {opts[i+1]}")
    log.info(f"BWRAP all binds: {_all_binds}")


    _add_git_shields(opts, cwd)

    _issues_idx = cwd.find("/issues/")
    if _issues_idx > 0:
        _codebase = os.path.join(cwd[:_issues_idx], "codebase")
        if os.path.isdir(_codebase):
            opts += ["--bind", _codebase, _codebase]

    opts += ["--bind", cwd, cwd, "--chdir", cwd]

    stage2_src = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage2.py"))
    if os.path.exists(stage2_src):
        stage2_mount = os.path.join(cwd, "_grape_stage2.py")
        opts += ["--ro-bind", stage2_src, stage2_mount]

    return opts


def _add_git_shields(opts: list[str], cwd: str):
    git_dir = _resolve_git_dir(cwd)
    if git_dir and os.path.isdir(git_dir):
        for sub in ("hooks", "config"):
            path = os.path.join(git_dir, sub)
            if os.path.exists(path):
                opts += ["--ro-bind", "/dev/null", path]
    gitmodules = os.path.join(cwd, ".gitmodules")
    if os.path.exists(gitmodules):
        opts += ["--ro-bind", "/dev/null", gitmodules]

    _issues_idx = cwd.find("/issues/")
    if _issues_idx > 0:
        _codebase = os.path.join(cwd[:_issues_idx], "codebase")
        if os.path.isdir(_codebase):
            cb_git = os.path.join(_codebase, ".git")
            if os.path.isdir(cb_git):
                for sub in ("hooks", "config"):
                    path = os.path.join(cb_git, sub)
                    if os.path.exists(path):
                        opts += ["--ro-bind", "/dev/null", path]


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
        self._audit = audit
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
        return self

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

        # seccomp fd 幂等 open
        seccomp_fd = self._seccomp.open()

        # 缓存不依赖 cmd 的中间产物（proc_env 第一次传入后缓存）
        if self._opts_cache is None:
            self._opts_cache = build_bwrap_argv(
                self._cwd, self._exec_backend, self._network,
                self._build_env(proc_env), seccomp_fd, proc_env,
                engine_type=self._engine_type, task_id=self._task_id)

        # BUG-1 修复：build_bwrap_argv 返回 None 说明 bwrap 不可用（二进制缺失或 cwd 非法）。
        # 不能静默裸执行——审计会记 "allow" 但实际无沙箱包装，安全控制失效且审计误导。
        # fail-closed：raise SandboxUnavailableError，让 manager 的 PREFERRED 降级或 REQUIRED 拒绝。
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
        self._audit.log(AuditEvent(
            ts=self._now(), task_id=self._task_id,
            kind=AuditKind.SANDBOX_ACCESS, outcome="stopped",
            detail={"action": "cleanup"}))

        # P1-5/P1-9: 任务结束后扫描审计序列
        # 异常隔离——告警扫描失败不影响资源清理和 state 转换
        if self._alert_engine is not None:
            try:
                # flush 异步写入队列，确保所有审计记录落盘后再读取
                if hasattr(self._audit, "flush"):
                    try:
                        self._audit.flush()  # type: ignore[attr-defined]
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
            except Exception:
                pass
        self._state = SandboxState.CLEANED

    def is_active(self) -> bool:
        return self._state == SandboxState.ACTIVE

    def kill(self) -> bool:
        return True

    def __exit__(self, *exc) -> None:
        self.cleanup()

    def _build_env(self, proc_env: dict[str, str] | None = None) -> dict[str, str]:
        env = {}
        env["HOME"] = (proc_env or {}).get("HOME", "") or os.environ.get("HOME", "/")
        for k in ("PATH", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"):
            if k in os.environ:
                env[k] = os.environ[k]
        env.update(self._network.env())
        env["OTEL_TRACES_EXPORTER"] = "none"
        env["OTEL_LOGS_EXPORTER"] = "none"
        env["OTEL_METRICS_EXPORTER"] = "none"
        if proc_env:
            _BLOCKED_VARS = {
                "GIT_SSH_COMMAND",
                "HOME",
                "GRAPE_TASK_RW_DIRS",
            }
            for k, v in proc_env.items():
                if k not in _BLOCKED_VARS:
                    env[k] = v
        # 凭据保护
        env = self._credential.protect(env, self._get_credentials())
        for k in list(env.keys()):
            if k.endswith(("_TOKEN", "_SECRET", "_KEY", "_PASSWORD", "_CREDENTIALS")):
                # 引擎白名单中的 token 保留（P0-3 凭据保护策略已处理）
                if k not in env:
                    continue
                # 外部 API key 不进沙箱 env——通过引擎配置文件传入（--ro-bind 只读）
                # 只保留 grape 内部 token（不是外部 API key）
                _SAFE_TOKENS = {"GRAPE_API_KEY", "GRAPE_SESSION_TOKEN",
                                "GRAPE_PROXY_TOKEN",
                                "BOT_GITCODE_TOKEN", "USER_GITCODE_TOKEN",
                                # hermes LLM Key——config.yaml 用 ${ENV_VAR} 引用，必须保留
                                "HERMES_API_KEY",
                                "HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY",
                                "OPENCODE_API_KEY",
                                "CODEARTS_API_KEY",
                                "CODEARTS_CLI_AK", "CODEARTS_CLI_SK",
                                "HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK"}
                # 平台派生 token 键（BOT_GITEE_TOKEN / BOT_GITLAB_TOKEN …）同样放行：
                # 白名单无法枚举未来平台，命名约定 BOT_/USER_ + _TOKEN 才是判据。
                _is_platform_token = (
                    (k.startswith("BOT_") or k.startswith("USER_")) and k.endswith("_TOKEN"))
                if k not in _SAFE_TOKENS and not _is_platform_token:
                    env.pop(k, None)
        return env

    def _get_credentials(self) -> dict:
        return {}

    def _get_task_events(self) -> list[dict]:
        if hasattr(self._audit, "get_events_by_task"):
            return self._audit.get_events_by_task(self._task_id)  # type: ignore[attr-defined]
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
        self._audit = audit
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
        # P0-1: 激活 NetworkProxy（白名单代理 + Unix socket 桥接）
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
