from __future__ import annotations

import json
import math
import ntpath
import os
import re
import shlex
import shutil
import tempfile

from src.domains.runtime.engine import os_adapter
from src.kernel.config import log

ENV_TASK_TMPDIR = "TASK_TMPDIR"
ENV_SESSION_DIR = "SESSION_DIR"
ENV_TASK_TMPDIR_MSYS = "GRAPE_TASK_TMPDIR_MSYS"
ENV_SESSION_DIR_MSYS = "GRAPE_SESSION_DIR_MSYS"
ENV_TMPDIR = "TMPDIR"
ENV_TMP_WIN = "TMP"
ENV_TEMP_WIN = "TEMP"
ENV_STANDARD_TMP_KEYS = (ENV_TMPDIR, ENV_TMP_WIN, ENV_TEMP_WIN)
ENV_SESSION_KEY = "GRAPE_SESSION_TMP_KEY"
ENV_FALLBACK = "GRAPE_SESSION_TMPDIR_FALLBACK"
ENV_SCOPE = "GRAPE_SESSION_TMPDIR_SCOPE"
ENV_ORIGINAL = "GRAPE_TASK_TMPDIR_ORIGINAL"
ENV_WORKSPACE = "GRAPE_SESSION_TMPDIR_WORKSPACE"
# Issue #7580：任务级持久日志目录。长时命令（如全量门禁）的后台日志写在这里，
# 它在会话工作区内、随任务生命周期持久，与 TASK_TMPDIR「每执行块重建」的语义解耦：
# 日志目录按任务标识独立命名，任务结束（含失败/取消）随工作区暂存目录一并回收。
ENV_TASK_LOG_DIR = "GRAPE_TASK_LOG_DIR"
ENV_ENGINE = "GRAPE_ENGINE_NAME"
STAGING_DIR_NAME = "opencode"
WORKSPACE_TMP_DIR_NAME = ".tmp"
WORKSPACE_LOG_DIR_NAME = "logs"
_MARKER_NAME = ".grape-session-tmpdir"
_PERSIST_PROBE_NAME = ".grape-session-persist-probe"
_PERSIST_EXPECT_NAME = ".grape-session-persist-expect"
_NONPERSIST_FLAG_NAME = ".grape-session-nonpersist"
_REASON_CLEARED = "cleared-between-calls"
_REASON_TMPFS = "sandbox-tmpfs"
_REASON_POSIX_NORMALIZED = "posix-normalized"
_DETAIL_TMPDIR_UNWRITABLE = "tmpdir-not-writable"
# Issue #7146：声明目录可写但接近满盘时，写探针能通过、链路中途才 ENOSPC。注入前按
# 剩余空间/占用率阈值探测，不足即走既有回退链；阈值可经环境变量按机型覆盖。
_REASON_OUTSIDE_WORKSPACE = "outside-workspace"
ENV_MIN_FREE_MB = "GRAPE_SESSION_TMPDIR_MIN_FREE_MB"
ENV_MAX_USED_PCT = "GRAPE_SESSION_TMPDIR_MAX_USED_PCT"
DEFAULT_MIN_FREE_MB = 512
DEFAULT_MAX_USED_PCT = 95.0
_REASON_LOW_SPACE = "low-space"
_REASON_HIGH_USED = "high-used"
_REASON_LOW_FREE = "low-free"
_REASON_SPACE_STAT_FAILED = "space-stat-failed"
_SPACE_FALLBACK_TOTAL = 0
_HIGH_USAGE_TOTAL = 0
_UNAVAILABLE_TOTAL = 0
# Issue #7492：锚点（持久探针令牌）缺失不等于只读。先在工作区持久目录写探针证明可写，
# 成功即按可写继续；探针写入失败才回落只读并记该原因，供 obs 按 task_id 回查。
_REASON_ANCHOR_MISSING = "anchor-missing"
_REASON_ANCHOR_PROBE_FAILED = "anchor-missing-probe-failed"
# 失效原因分类（Issue #7320）：结构事件与 obs 检索共用这一份字面量。
FAILURE_DECLARED_RECLAIMED = "declared_reclaimed"
FAILURE_TMPFS_NONPERSISTENT = "tmpfs_nonpersistent"
FAILURE_FALLBACK_FAILED = "fallback_failed"
# Issue #7146：空间预检失败单独归类，便于巡检区分「声明目录被回收」与「剩余空间不足」。
FAILURE_SPACE_PREFLIGHT = "space_preflight"
_SHELL_GUARD_DIR_NAME = ".grape-shell-guard"
_SHELL_NAMES = ("sh", "dash", "zsh", "ksh")
_STATE_NAME = ".grape-session-tmpdir-state"
# Issue #7935 / #7877：shell 守卫事件专用日志 sink。事件不得写入命令 stdout/stderr，
# 避免被工具输出采集合并后注入命令结果或被编辑文件首行。
_EVENTS_NAME = ".grape-session-tmpdir-events.jsonl"
_PROBE_SEEN: dict[str, str] = {}
_EXPECT_DIRS: dict[str, str] = {}
_CREATED: dict[str, str] = {}
_WORKSPACE_CREATED: set[str] = set()


def _write_tmpdir_vars(env: dict, path: str) -> None:
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    for key in ENV_STANDARD_TMP_KEYS:
        env[key] = path
    if os_adapter.is_windows():
        msys = os_adapter.to_msys_path(path)
        env[ENV_TASK_TMPDIR_MSYS] = msys
        env[ENV_SESSION_DIR_MSYS] = msys


def _worker_temp_root(root: str | None = None) -> str:
    if root:
        return root
    return os_adapter.temp_dir()


def staging_base(root: str | None = None) -> str:
    return os.path.join(_worker_temp_root(root), STAGING_DIR_NAME)


def _safe_name(task_id: str) -> str:
    raw = str(task_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._-")
    return safe or f"anon-{os.getpid()}"


def platform_tmpdir(task_id: str, root: str = "/tmp") -> str:
    root_norm = os_adapter.normalize_temp_path(root)
    path = os.path.join(root_norm, STAGING_DIR_NAME, _safe_name(task_id))
    return os_adapter.normalize_temp_path(path)


def workspace_tmpdir(workspace: str) -> str:
    return os.path.join(str(workspace), WORKSPACE_TMP_DIR_NAME)


def workspace_session_tmpdir(workspace: str, task_id: str) -> str:
    return os.path.join(workspace_tmpdir(workspace), _safe_name(task_id))


def workspace_task_logdir(workspace: str, task_id: str) -> str:
    return os.path.join(workspace_session_tmpdir(workspace, task_id), WORKSPACE_LOG_DIR_NAME)

def session_tmpdir_events_path(env: dict) -> str:
    env = env if isinstance(env, dict) else {}
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    ws = str(env.get(ENV_WORKSPACE) or "").strip()
    if not (key and ws):
        return ""
    return os.path.join(workspace_session_tmpdir(ws, key), _EVENTS_NAME)


def inject_session_tmpdir_env(env: dict, task_id: str, *, root: str | None = None) -> dict:
    if env is None:
        env = {}
    windows = os_adapter.is_windows()
    if windows:
        declared_before = _declared_path(env)
        if declared_before:
            raw_path = declared_before
        else:
            raw_path = os.path.join(
                _worker_temp_root(root), STAGING_DIR_NAME, _safe_name(task_id))
        path = os_adapter.normalize_temp_path(raw_path)
    else:
        raw_path = platform_tmpdir(task_id, root=_worker_temp_root(root))
        path = raw_path
    if windows and path != raw_path:
        env.setdefault(ENV_ORIGINAL, raw_path)
        _emit_tmpdir_event(
            "normalized", task_id=task_id, task_key=_safe_name(task_id),
            original=raw_path, new=path, env=env, reason=_REASON_POSIX_NORMALIZED,
            level="info", extra={"platform": os_adapter.platform_type()})
    _write_tmpdir_vars(env, path)
    env[ENV_SESSION_KEY] = _safe_name(task_id)
    env.setdefault(ENV_SCOPE, "declared")
    env.setdefault(ENV_FALLBACK, "0")
    if windows and not os_adapter.dir_writable(path, create=True):
        _emit_tmpdir_event(
            "unavailable", task_id=task_id, task_key=_safe_name(task_id),
            original=raw_path, new=path, env=env, reason=FAILURE_FALLBACK_FAILED,
            level="error", extra={"platform": os_adapter.platform_type(),
                                  "resolved_path": path,
                                  "detail": _DETAIL_TMPDIR_UNWRITABLE})
        raise SessionTmpdirFallbackError(
            task_id, raw_path, FAILURE_FALLBACK_FAILED,
            platform=os_adapter.platform_type(), resolved_path=path)
    return env


def _declared_path(env: dict) -> str:
    for key in (ENV_TASK_TMPDIR, ENV_SESSION_DIR):
        val = str((env or {}).get(key) or "").strip()
        if val:
            return val
    return ""


class SessionTmpdirFallbackError(RuntimeError):

    def __init__(self, task_id: str, original: str, reason: str = "",
                 probes: list | None = None,
                 platform: str = "", resolved_path: str = "") -> None:
        self.task_id = str(task_id or "")
        self.original = str(original or "")
        self.reason = str(reason or FAILURE_FALLBACK_FAILED)
        self.probes = list(probes or [])
        self.platform = str(platform or os_adapter.platform_type())
        self.resolved_path = str(resolved_path or self.original)
        detail = {
            "event": "session tmpdir unavailable",
            "task_id": self.task_id,
            "task_key": _safe_name(task_id),
            "original": self.original,
            "resolved_path": self.resolved_path,
            "platform": self.platform,
            "reason": self.reason,
            "class": FAILURE_FALLBACK_FAILED,
            "detail": _DETAIL_TMPDIR_UNWRITABLE,
            "component": "worker",
        }
        if self.probes:
            detail["probes"] = self.probes
        self.detail = detail
        super().__init__(json.dumps(detail, ensure_ascii=False, sort_keys=True))


def failure_class(reason: str) -> str:
    """把内部原因归一到分类：声明目录回收 / tmpfs 不可持久 / 空间预检失败 / 回退失败。"""
    text = str(reason or "").strip()
    if text in (FAILURE_FALLBACK_FAILED, _REASON_ANCHOR_PROBE_FAILED):
        return FAILURE_FALLBACK_FAILED
    if text in (_REASON_TMPFS, "nonpersistent-previous", FAILURE_TMPFS_NONPERSISTENT):
        return FAILURE_TMPFS_NONPERSISTENT
    if text in (_REASON_LOW_SPACE, _REASON_LOW_FREE, _REASON_HIGH_USED,
                _REASON_SPACE_STAT_FAILED):
        return FAILURE_SPACE_PREFLIGHT
    return FAILURE_DECLARED_RECLAIMED


def _env_positive(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        log.warning("session tmpdir: invalid %s=%r, using default %s (issue #7146)",
                    name, raw, default)
        return default
    if not math.isfinite(value) or value <= 0:
        log.warning("session tmpdir: %s=%r not a finite positive number, using default %s "
                    "(issue #7146)", name, raw, default)
        return default
    return value


def _space_thresholds() -> tuple[int, float]:
    min_free_mb = _env_positive(ENV_MIN_FREE_MB, DEFAULT_MIN_FREE_MB)
    max_used_pct = min(_env_positive(ENV_MAX_USED_PCT, DEFAULT_MAX_USED_PCT), 100.0)
    return int(min_free_mb * 1024 * 1024), float(max_used_pct)


def _disk_usage(path: str):
    return shutil.disk_usage(path)


def _filesystem_type(path: str) -> str:
    """返回 path 所在挂载的文件系统类型；仅 Linux /proc/mounts 可得，其余返回空串。"""
    try:
        real = os.path.realpath(path)
    except Exception:
        return ""
    best, best_len = "", -1
    try:
        with open("/proc/mounts", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount = (parts[1].replace("\\040", " ").replace("\\011", "\t")
                         .replace("\\012", "\n").replace("\\134", "\\"))
                if real == mount or real.startswith(mount.rstrip("/") + os.sep):
                    if len(mount) > best_len:
                        best, best_len = parts[2], len(mount)
    except Exception:
        return ""
    return best


def _emit_space_event(task_id: str, probe: dict) -> None:
    payload = {"event": "session tmpdir space preflight", "task_id": str(task_id or "")}
    payload.update(probe)
    log.warning(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _space_probe(path: str, *, task_id: str, tier: str) -> dict:
    """注入前探测候选目录剩余空间与占用率。

    可写探针只能证明「能写少量字节」；tmpfs 接近满盘时仍会通过，链路中途才 ENOSPC。
    这里用 ``disk_usage`` 判定剩余空间与占用率，不足即返回 ok=False 让调用方继续回退。
    """
    global _SPACE_FALLBACK_TOTAL, _HIGH_USAGE_TOTAL
    min_free, max_used_pct = _space_thresholds()
    probe = {
        "tier": str(tier or ""),
        "path": str(path or ""),
        "ok": False,
        "reason": "",
        "total_bytes": None,
        "free_bytes": None,
        "used_pct": None,
        "min_free_bytes": int(min_free),
        "max_used_pct": max_used_pct,
        "fstype": "",
    }
    if not path:
        probe["reason"] = "no-path"
        return probe
    try:
        usage = _disk_usage(path)
        total = int(getattr(usage, "total", 0) or 0)
        free = int(getattr(usage, "free", 0) or 0)
    except Exception as e:
        probe["reason"] = _REASON_SPACE_STAT_FAILED
        probe["detail"] = str(e)[:200]
        _SPACE_FALLBACK_TOTAL += 1
        _emit_space_event(task_id, probe)
        return probe
    used = max(total - free, 0)
    used_pct = (used / total * 100.0) if total > 0 else 0.0
    probe.update(total_bytes=total, free_bytes=free, used_pct=round(used_pct, 2))
    probe["fstype"] = _filesystem_type(path)
    if used_pct >= max_used_pct:
        probe["reason"] = _REASON_HIGH_USED
    elif free < min_free:
        probe["reason"] = _REASON_LOW_FREE
    else:
        probe["ok"] = True
        return probe
    _SPACE_FALLBACK_TOTAL += 1
    if probe["reason"] == _REASON_HIGH_USED:
        _HIGH_USAGE_TOTAL += 1
    _emit_space_event(task_id, probe)
    return probe


def _unavailable(task_id: str, original: str, reason: str,
                 probes: list | None = None) -> SessionTmpdirFallbackError:
    global _UNAVAILABLE_TOTAL
    _UNAVAILABLE_TOTAL += 1
    exc = SessionTmpdirFallbackError(task_id, original, reason, probes)
    log.error("session tmpdir unavailable: %s (issue #7146)", exc)
    return exc


def session_tmpdir_metrics_snapshot() -> dict:
    return {
        "session_tmpdir_space_fallback_total": int(_SPACE_FALLBACK_TOTAL),
        "session_tmpdir_high_usage_total": int(_HIGH_USAGE_TOTAL),
        "session_tmpdir_unavailable_total": int(_UNAVAILABLE_TOTAL),
    }


def _worker_version() -> str:
    explicit = (os.environ.get("GRAPE_WORKER_VERSION") or "").strip()
    if explicit:
        return explicit
    try:
        from src.kernel.worker_package import published_worker_version
        return str(published_worker_version() or "")
    except Exception:
        return ""


def _engine_of(env: dict) -> str:
    return str((env or {}).get(ENV_ENGINE) or os.environ.get(ENV_ENGINE) or "").strip()


def _emit_tmpdir_event(event: str, *, task_id: str = "", task_key: str = "",
                       original: str = "", new: str = "", reason: str = "",
                       scope: str = "", fallback: str = "", env: dict | None = None,
                       level: str = "warning", extra: dict | None = None) -> None:
    env = env if isinstance(env, dict) else {}
    payload = {
        "event": "session tmpdir %s" % event,
        "class": (failure_class(reason)
                  if (event in ("switched", "switch failed", "unavailable")
                      or event.startswith("fallback")
                      or event.startswith("non-persistent")
                      or event.startswith("anchor")
                      or event.startswith("shell guard"))
                  else ""),
        "component": "worker",
        "task_id": str(task_id or ""),
        "task_key": str(task_key or _safe_name(task_id)),
        "original": str(original or ""),
        "new": str(new or ""),
        "reason": str(reason or ""),
        "scope": str(scope or env.get(ENV_SCOPE) or ""),
        "fallback": str(fallback if fallback != "" else env.get(ENV_FALLBACK) or ""),
        "engine": _engine_of(env),
        "worker_version": _worker_version(),
        "issue": 7320,
    }
    if extra:
        payload.update({str(k): v for k, v in extra.items()})
    line = "session tmpdir %s %s" % (event, json.dumps(payload, ensure_ascii=False, sort_keys=True))
    writer = getattr(log, level, None) or log.warning
    writer(line)


def _try_prepare(path: str, *, private: bool = False) -> bool:
    if not path:
        return False
    mode = 0o700 if private else 0o777
    try:
        from src.domains.runtime.engine.os_adapter import dir_writable
        if not dir_writable(path, create=True, mode=mode):
            return False
        if private:
            os.chmod(path, 0o700)
    except Exception:
        try:
            os.makedirs(path, mode=mode, exist_ok=True)
            if private:
                os.chmod(path, 0o700)
            probe = os.path.join(path, f".grape-write-probe-{os.getpid()}")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.remove(probe)
        except Exception:
            return False
    try:
        marker = os.path.join(path, _MARKER_NAME)
        if not os.path.isfile(marker):
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("issue-2225\n")
        return True
    except Exception:
        return False


def _apply_fallback(env: dict, key: str, path: str, scope: str, *,
                    task_id: str = "", reason: str = "") -> dict:
    _write_tmpdir_vars(env, path)
    env[ENV_SESSION_KEY] = key
    env[ENV_FALLBACK] = "0" if scope == "declared" else "1"
    env[ENV_SCOPE] = scope
    _CREATED[key] = path
    if scope != "declared":
        _emit_tmpdir_event(
            "switched", task_id=task_id or key, task_key=key,
            original=env.get(ENV_ORIGINAL) or "", new=path,
            reason=reason or "unclassified", scope=scope,
            fallback=env.get(ENV_FALLBACK) or "", env=env)
    else:
        _emit_tmpdir_event(
            "ready", task_id=task_id or key, task_key=key, new=path,
            reason="declared", scope=scope, fallback=env.get(ENV_FALLBACK) or "",
            env=env, level="info")
    return env


def _new_probe_token() -> str:
    return f"{os.getpid()}-{os.urandom(8).hex()}"


def _try_write_persist_probe(path: str, token: str) -> bool:
    if not path or not token:
        return False
    try:
        probe = os.path.join(path, _PERSIST_PROBE_NAME)
        tmp = probe + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, probe)
        return True
    except Exception:
        return False


def _read_persist_probe(path: str) -> str:
    try:
        with open(os.path.join(path, _PERSIST_PROBE_NAME), encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _declared_persistent(path: str, expect_dir: str = "") -> bool:
    real = os.path.realpath(path)
    if expect_dir:
        expected = _read_expect(expect_dir)
    else:
        expected = _PROBE_SEEN.get(real, "")
    if not expected:
        token = _new_probe_token()
        if not _try_write_persist_probe(path, token):
            log.warning(
                "session tmpdir persist probe failed, keep declared path: %s "
                "(task dir, issue #6285)", path)
            return True
        if expect_dir:
            if not _write_expect(expect_dir, token):
                log.warning(
                    "session tmpdir persist expect token failed, keep declared path: %s "
                    "(task dir, issue #6285)", expect_dir)
        else:
            _PROBE_SEEN[real] = token
        return True
    if _read_persist_probe(path) == expected:
        return True
    return False


def _expect_path(expect_dir: str) -> str:
    return os.path.join(expect_dir, _PERSIST_EXPECT_NAME)


def _read_expect(expect_dir: str) -> str:
    try:
        with open(_expect_path(expect_dir), encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _write_expect(expect_dir: str, token: str) -> bool:
    if not expect_dir or not token:
        return False
    try:
        path = _expect_path(expect_dir)
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _ensure_expect_dir(ws_tmp: str, key: str = "") -> str:
    if not ws_tmp:
        return ""
    if _try_prepare(ws_tmp, private=True):
        _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
        if key:
            _EXPECT_DIRS[key] = ws_tmp
        return ws_tmp
    return ""


def _probe_workspace_anchor(env: dict, key: str, declared: str, ws_tmp: str, *,
                            task_id: str = "", trigger: str = "") -> str:
    label = task_id or key
    if not ws_tmp or not _try_prepare(ws_tmp, private=True):
        _emit_tmpdir_event(
            "anchor missing", task_id=label, task_key=key, original=declared,
            new=ws_tmp, env=env, reason=_REASON_ANCHOR_PROBE_FAILED,
            extra={"detail": "workspace dir not writable for anchor probe",
                   "trigger": trigger or "unknown", "readonly": True})
        return ""
    token = _new_probe_token()
    if not _try_write_persist_probe(ws_tmp, token) or not _write_expect(ws_tmp, token):
        _emit_tmpdir_event(
            "anchor missing", task_id=label, task_key=key, original=declared,
            new=ws_tmp, env=env, reason=_REASON_ANCHOR_PROBE_FAILED,
            extra={"detail": "workspace anchor probe write failed",
                   "trigger": trigger or "unknown", "readonly": True})
        return ""
    _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
    _EXPECT_DIRS[key] = ws_tmp
    _emit_tmpdir_event(
        "anchor recovered", task_id=label, task_key=key, original=declared,
        new=ws_tmp, env=env, reason=_REASON_ANCHOR_MISSING,
        extra={"detail": "workspace anchor probe writable, session stays writable",
               "trigger": trigger or "unknown", "readonly": False})
    return ws_tmp


def _sandbox_criterion_verdict(env: dict | None, loader_name: str,
                               log_label: str) -> bool:
    engine = _engine_of(env or {})
    try:
        from src.domains.runtime.agents.sandbox import config_sync
        return bool(getattr(config_sync, loader_name)(engine))
    except Exception as e:
        log.warning(
            "session tmpdir %s lookup failed, fail-closed to sandbox-on "
            "(engine=%r): %s (issue #8247)", log_label, engine, e)
        return True


def _sandbox_on(env: dict | None = None) -> bool:
    """Issue #8247: resolve sandbox confinement from ConfigSync, fail-closed.

    Engine name missing must not short-circuit to sandbox-off: fall back to the
    ConfigSync global default criterion (``agent_sandbox``, default ``off``).
    Any lookup failure is treated as sandbox enabled so callers keep the
    in-workspace confinement and never fall back outside the writable root.
    """
    return _sandbox_criterion_verdict(env, "sandbox_enabled_for",
                                      "sandbox criterion")


def _bwrap_sandbox_on(env: dict | None = None) -> bool:
    return _sandbox_criterion_verdict(env, "bwrap_sandbox_enabled",
                                      "bwrap sandbox")


def _outside_workspace(path: str, workspace: str) -> bool:
    if not path or not workspace:
        return False
    try:
        if os_adapter.is_windows():
            real_path = ntpath.normcase(ntpath.normpath(ntpath.realpath(path)))
            real_ws = ntpath.normcase(ntpath.normpath(ntpath.realpath(workspace)))
            sep = ntpath.sep
        else:
            real_path = os.path.normcase(os.path.normpath(os.path.realpath(path)))
            real_ws = os.path.normcase(os.path.normpath(os.path.realpath(workspace)))
            sep = os.sep
    except Exception as e:
        # Issue #8247: path resolution failure must not be read as "inside".
        log.warning(
            "session tmpdir workspace path compare failed, treating %r as outside %r: "
            "%s (issue #8247)", path, workspace, e)
        return True
    real_ws = real_ws.rstrip(sep)
    return real_path != real_ws and not real_path.startswith(real_ws + sep)


def _sandbox_tmpfs_nonpersistent(path: str, env: dict | None = None) -> bool:
    if not path:
        return False
    if not _bwrap_sandbox_on(env):
        return False
    try:
        real = os.path.realpath(path)
        tmp_root = os.path.realpath(tempfile.gettempdir())
        return real == tmp_root or real.startswith(tmp_root + os.sep) \
            or real.startswith("/tmp" + os.sep)
    except Exception:
        return False


def _nonpersist_flag_path(ws_tmp: str) -> str:
    return os.path.join(ws_tmp, _NONPERSIST_FLAG_NAME)


def _mark_workspace_nonpersist(ws_tmp: str, declared: str) -> None:
    try:
        with open(_nonpersist_flag_path(ws_tmp), "w", encoding="utf-8") as fh:
            fh.write(declared)
    except Exception as e:
        log.warning("session tmpdir nonpersist flag write failed %s: %s (issue #6285)",
                    ws_tmp, e)


def _workspace_marked_nonpersist(ws_tmp: str) -> bool:
    return bool(ws_tmp) and os.path.isfile(_nonpersist_flag_path(ws_tmp))


def ensure_session_tmpdir(env: dict, task_id: str, *, root: str | None = None,
                          workspace: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    key = _safe_name(task_id)
    windows = os_adapter.is_windows()
    declared = _declared_path(env)
    if declared and windows:
        normalized = os_adapter.normalize_temp_path(declared)
        if normalized and normalized != declared:
            env.setdefault(ENV_ORIGINAL, declared)
            declared = normalized
            _emit_tmpdir_event(
                "normalized", task_id=task_id, task_key=key,
                original=str(env.get(ENV_ORIGINAL) or ""), new=declared, env=env,
                reason=_REASON_POSIX_NORMALIZED, level="info",
                extra={"platform": os_adapter.platform_type(),
                       "raw": str(env.get(ENV_ORIGINAL) or "")})
        if declared:
            _write_tmpdir_vars(env, declared)
    ws_tmp = workspace_session_tmpdir(workspace, key) if (declared and workspace) else ""
    if workspace:
        env[ENV_WORKSPACE] = workspace
    # Issue #7580：持久日志目录优先落会话工作区（与工作区同生命周期），工作区不可写时
    # 才回退到任务暂存目录下的 `logs/`；两条路径都经环境变量下发，长时命令据此定位。
    log_dir = ""
    if workspace:
        candidate = workspace_task_logdir(workspace, key)
        if _try_prepare(candidate, private=True):
            # 日志目录位于 <workspace>/.tmp/<key>/logs，任务结束由
            # cleanup_session_tmpdir 回收 <workspace>/.tmp/<key>。父目录未准备/登记时
            # is_staging_path 拒绝删除它，logs/ 会残留；因此创建日志目录时同步准备
            # 父目录（写入 marker）并登记，使同进程与跨进程清理都能删除该目录。
            parent = workspace_session_tmpdir(workspace, key)
            if _try_prepare(parent, private=True):
                _WORKSPACE_CREATED.add(os.path.realpath(parent))
            log_dir = candidate
    if not log_dir and declared:
        candidate = os.path.join(declared, WORKSPACE_LOG_DIR_NAME)
        if _try_prepare(candidate, private=True):
            log_dir = candidate
    if log_dir:
        env[ENV_TASK_LOG_DIR] = log_dir
    prior_nonpersist = _workspace_marked_nonpersist(ws_tmp)
    fallback_reason = ""
    probes: list[dict] = []
    sandbox_on = _sandbox_on(env)
    confined = bool(sandbox_on and workspace and declared)

    if declared and not prior_nonpersist:
        if sandbox_on and _outside_workspace(declared, workspace or ""):
            fallback_reason = _REASON_OUTSIDE_WORKSPACE
        elif _sandbox_tmpfs_nonpersistent(declared, env):
            fallback_reason = _REASON_TMPFS
        elif _try_prepare(declared):
            # Issue #7146：可写只说明能写少量字节；接近满盘仍会中途 ENOSPC。先过剩余
            # 空间阈值，不足即回退，后续档位同样复检。
            probe = _space_probe(declared, task_id=task_id, tier="declared")
            probes.append(probe)
            if not probe["ok"]:
                fallback_reason = _REASON_LOW_SPACE
            # Issue #6285：写入可写探针后再做「执行前校验」——比对工作区持久化的期望
            # 令牌与声明目录探针；不清空则保持既有优先级，清空（跨块/跨进程）则回退。
            elif _declared_persistent(declared, _ensure_expect_dir(ws_tmp, key)):
                return _apply_fallback(env, key, declared, "declared", task_id=task_id)
            else:
                fallback_reason = "cleared-between-prepares"
        elif windows:
            original = str(env.get(ENV_ORIGINAL) or declared)
            _emit_tmpdir_event(
                "unavailable", task_id=task_id, task_key=key, original=original,
                new=declared, env=env, reason=FAILURE_FALLBACK_FAILED, level="error",
                extra={"platform": os_adapter.platform_type(), "resolved_path": declared,
                       "detail": _DETAIL_TMPDIR_UNWRITABLE})
            raise SessionTmpdirFallbackError(
                task_id, original, FAILURE_FALLBACK_FAILED,
                platform=os_adapter.platform_type(), resolved_path=declared)
        else:
            fallback_reason = "unusable"
            probes.append({"tier": "declared", "path": declared, "ok": False,
                           "reason": "unusable"})
    elif prior_nonpersist:
        fallback_reason = "nonpersistent-previous"

    workspace_probe = None
    if fallback_reason == "cleared-between-prepares":
        recovered = _probe_workspace_anchor(
            env, key, declared, ws_tmp, task_id=task_id, trigger="ensure")
        if recovered:
            # Issue #7146：恢复出的工作区同样要过空间预检，近满目录不得注入。
            workspace_probe = _space_probe(recovered, task_id=task_id, tier="workspace")
            probes.append(workspace_probe)
            if workspace_probe["ok"]:
                _mark_workspace_nonpersist(recovered, declared)
                env[ENV_ORIGINAL] = declared
                return _apply_fallback(env, key, recovered, "workspace",
                                       task_id=task_id, reason=_REASON_ANCHOR_MISSING)

    if not declared:
        _emit_tmpdir_event(
            "missing", task_id=task_id, task_key=key, env=env,
            reason="not-injected", extra={"detail": "TASK_TMPDIR/SESSION_DIR not injected"})
    elif fallback_reason == "cleared-between-prepares":
        _emit_tmpdir_event(
            "non-persistent", task_id=task_id, task_key=key, original=declared,
            env=env, reason="cleared-between-prepares",
            extra={"detail": "declared dir was cleared between prepares"})
    elif fallback_reason == _REASON_TMPFS:
        _emit_tmpdir_event(
            "non-persistent", task_id=task_id, task_key=key, original=declared,
            env=env, reason=_REASON_TMPFS,
            extra={"detail": "declared dir lives on sandbox tmpfs (/tmp)"})
    elif fallback_reason == "nonpersistent-previous":
        _emit_tmpdir_event(
            "non-persistent", task_id=task_id, task_key=key, original=declared,
            env=env, reason="nonpersistent-previous",
            extra={"detail": "workspace fallback already marked for this task"})
    else:
        _emit_tmpdir_event(
            "fallback", task_id=task_id, task_key=key, original=declared,
            env=env, reason=fallback_reason or "unusable",
            extra={"detail": "declared dir unusable; trying workspace .tmp then worker-local"})

    # Issue #6017 / #6285 / #7320：声明目录不可用时的回退链。
    if workspace_probe is not None:
        # Issue #7146：工作区恢复目标已探测且空间不足，跳过该档继续剩余候选。
        return _resolve_fallback(
            env, task_id, key, declared, workspace="", root=root,
            fallback_reason=workspace_probe.get("reason") or _REASON_LOW_SPACE,
            probes=probes, mark_nonpersist=True, confined=confined)
    return _resolve_fallback(
        env, task_id, key, declared, workspace=workspace or "", root=root,
        fallback_reason=fallback_reason, probes=probes,
        mark_nonpersist=fallback_reason in (
            "cleared-between-prepares", _REASON_TMPFS, _REASON_LOW_SPACE,
            _REASON_OUTSIDE_WORKSPACE),
        confined=confined)


def _confined_fallback_failure(task_id: str, key: str, declared: str, env: dict,
                               probes: list) -> None:
    _emit_tmpdir_event(
        "unavailable", task_id=task_id, task_key=key, original=declared,
        env=env, reason=FAILURE_FALLBACK_FAILED, level="error",
        extra={"detail": "workspace .tmp unavailable; refusing fallback outside workspace under sandbox",
               "probes": probes})
    raise _unavailable(task_id, declared, FAILURE_FALLBACK_FAILED, probes)


def _resolve_fallback(env: dict, task_id: str, key: str, declared: str, *,
                      workspace: str = "", root: str | None = None,
                      fallback_reason: str = "", mark_nonpersist: bool = False,
                      probes: list | None = None, confined: bool = False) -> dict:
    """声明目录不可用时逐档回退：工作区 `.tmp` → worker 本地 → mktemp。

    每档先 `dir_writable` 探针（存在 ≠ 可写），失败结构化记 fallback failed。工作区档
    随 worktree 持久，是同任务多次调用共享同一路径的首选；全部档不可用时抛
    SessionTmpdirFallbackError，绝不把死路径交给下游。
    """
    probes = list(probes or [])
    if confined and not (declared and workspace):
        _confined_fallback_failure(task_id, key, declared, env, probes)
    # 第二档（Issue #6017）：平台变量已注入但不可写（典型：只读卷）→ 回退到任务
    # 工作区 `.tmp`。它随 worktree 持久，保证同任务多次 bash 调用共享同一路径。
    # Issue #6285：可写但跨块被清空 / 沙箱 tmpfs 同样回退到此，并留持久标记。
    if declared and workspace:
        ws_tmp = workspace_session_tmpdir(workspace, key)
        if _try_prepare(ws_tmp, private=True):
            _WORKSPACE_CREATED.add(os.path.realpath(ws_tmp))
            probe = _space_probe(ws_tmp, task_id=task_id, tier="workspace")
            probes.append(probe)
            if probe["ok"]:
                if mark_nonpersist:
                    _mark_workspace_nonpersist(ws_tmp, declared)
                env[ENV_ORIGINAL] = declared
                _emit_tmpdir_event(
                    "fallback to workspace dir", task_id=task_id, task_key=key,
                    original=declared, new=ws_tmp, env=env,
                    reason=fallback_reason or "workspace")
                return _apply_fallback(env, key, ws_tmp, "workspace", task_id=task_id,
                                       reason=fallback_reason or "workspace")
            # Issue #7146：工作区 `.tmp` 可写但空间不足时继续尝试下一档，并留探测明细。
            _emit_tmpdir_event(
                "fallback failed", task_id=task_id, task_key=key, original=declared,
                new=ws_tmp, env=env, reason=FAILURE_FALLBACK_FAILED,
                extra={"detail": "workspace .tmp below space threshold", "probe": probe})
        # Issue #7320：工作区 `.tmp/<task-key>` 不可建/不可写时不得静默跳到下一档，
        # 结构化记 fallback_failed（含原路径与失败原因），便于按 task_id 回查。
        else:
            # Issue #7146：写探针失败的档位也要留明细，否则 fail-fast 的 probes 只剩
            # mktemp 一条，无法判断是哪一档被拒。
            probes.append({"tier": "workspace", "path": ws_tmp, "ok": False,
                           "reason": "unusable"})
            _emit_tmpdir_event(
                "fallback failed", task_id=task_id, task_key=key, original=declared,
                new=ws_tmp, env=env, reason=FAILURE_FALLBACK_FAILED,
                extra={"detail": "workspace .tmp not creatable/writable"})
        if confined:
            _confined_fallback_failure(task_id, key, declared, env, probes)

    local = platform_tmpdir(key, root=_worker_temp_root(root))
    if _try_prepare(local):
        probe = _space_probe(local, task_id=task_id, tier="worker-local")
        probes.append(probe)
        if probe["ok"]:
            if declared:
                env[ENV_ORIGINAL] = declared
            _emit_tmpdir_event(
                "fallback to worker-local dir", task_id=task_id, task_key=key,
                original=declared, new=local, env=env,
                reason=fallback_reason or "unusable")
            return _apply_fallback(env, key, local, "worker-local", task_id=task_id,
                                   reason=fallback_reason or "unusable")
    else:
        probes.append({"tier": "worker-local", "path": local, "ok": False,
                       "reason": "unusable"})

    try:
        fallback = tempfile.mkdtemp(prefix=f"opencode-{key}-")
    except Exception as e:
        probes.append({"tier": "mktemp", "path": "", "ok": False,
                       "reason": "mktemp-failed", "detail": str(e)[:200]})
        _emit_tmpdir_event(
            "unavailable", task_id=task_id, task_key=key, original=declared,
            env=env, reason=FAILURE_FALLBACK_FAILED, level="error",
            extra={"detail": "mktemp failed: %s" % e})
        raise _unavailable(task_id, declared, FAILURE_FALLBACK_FAILED, probes) from e
    if _try_prepare(fallback):
        probe = _space_probe(fallback, task_id=task_id, tier="mktemp")
        probes.append(probe)
        if probe["ok"]:
            if declared:
                env[ENV_ORIGINAL] = declared
            _emit_tmpdir_event(
                "fallback to mktemp", task_id=task_id, task_key=key,
                original=declared, new=fallback, env=env,
                reason=fallback_reason or "unusable")
            return _apply_fallback(env, key, fallback, "mktemp", task_id=task_id,
                                   reason=fallback_reason or "unusable")
    else:
        probes.append({"tier": "mktemp", "path": fallback, "ok": False,
                       "reason": "unusable"})
    _emit_tmpdir_event(
        "unavailable", task_id=task_id, task_key=key, original=declared,
        new=fallback, env=env, reason=FAILURE_FALLBACK_FAILED, level="error",
        extra={"detail": "mktemp dir not writable or below space threshold"})
    # Issue #7146：候选目录全不可用不得 return env 带病启动——抛出结构化失败（原路径、
    # 探测明细、原因码），由调用方在任务启动前阻断。
    _remove_session_dir(fallback, root=root)
    raise _unavailable(task_id, declared, FAILURE_FALLBACK_FAILED, probes)


def verify_session_tmpdir(env: dict, *, root: str | None = None,
                          workspace: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    path = _declared_path(env)
    ws = str(workspace or env.get(ENV_WORKSPACE) or "").strip()
    if not (path and key and ws):
        return env
    if str(env.get(ENV_SCOPE) or "") not in ("", "declared"):
        return env
    expect_dir = workspace_session_tmpdir(ws, key)
    expected = _read_expect(expect_dir)
    confined = bool(_sandbox_on(env) and ws and path)
    if not expected:
        recovered = _probe_workspace_anchor(
            env, key, path, expect_dir, task_id=key, trigger="pre-exec-verify")
        if recovered and _read_persist_probe(path) != _read_expect(expect_dir):
            # 声明目录的锚点没能恢复（已回收/不可写）→ 本次改用持久目录。
            probe = _space_probe(recovered, task_id=key, tier="workspace")
            if not probe["ok"]:
                # 恢复目标空间不足时继续尝试剩余档位，不能在这里直接失败。
                return _resolve_fallback(
                    env, key, key, path, workspace="", root=root,
                    fallback_reason=probe.get("reason") or _REASON_LOW_SPACE,
                    probes=[probe], confined=confined)
            env[ENV_ORIGINAL] = path
            return _apply_fallback(env, key, recovered, "workspace",
                                   task_id=key, reason=_REASON_ANCHOR_MISSING)
        return env
    if _read_persist_probe(path) == expected:
        return env
    if _ensure_expect_dir(expect_dir, key):
        # Issue #7146：切换目标同样过硬空间阈值——工作区近满时切过去仍会中途 ENOSPC，
        # 不足即转剩余档位（worker-local / mktemp），全部不可用才在启动前失败。
        probe = _space_probe(expect_dir, task_id=key, tier="workspace")
        if not probe["ok"]:
            return _resolve_fallback(
                env, key, key, path, workspace="", root=root,
                fallback_reason=probe.get("reason") or _REASON_LOW_SPACE,
                probes=[probe], mark_nonpersist=True, confined=confined)
        _mark_workspace_nonpersist(expect_dir, path)
        env[ENV_ORIGINAL] = path
        _emit_tmpdir_event(
            "non-persistent (pre-exec verify)", task_id=key, task_key=key,
            original=path, new=expect_dir, env=env, reason=_REASON_CLEARED,
            extra={"detail": "declared dir cleared before execution"})
        return _apply_fallback(env, key, expect_dir, "workspace", task_id=key,
                               reason=_REASON_CLEARED)
    _emit_tmpdir_event(
        "non-persistent (pre-exec verify)", task_id=key, task_key=key,
        original=path, new=expect_dir, env=env, reason=_REASON_CLEARED,
        extra={"detail": "declared dir cleared before execution"})
    return _resolve_fallback(
        env, key, key, path, workspace=ws, root=root,
        fallback_reason=_REASON_CLEARED, mark_nonpersist=True, confined=confined)


def session_tmpdir_fact_items(env: dict) -> dict:
    env = env if isinstance(env, dict) else {}
    path = _declared_path(env)
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    if not path or not key:
        return {}
    items = {
        ENV_TASK_TMPDIR: path,
        ENV_SESSION_DIR: str(env.get(ENV_SESSION_DIR) or path),
        ENV_SESSION_KEY: key,
        ENV_SCOPE: str(env.get(ENV_SCOPE) or "declared"),
        ENV_FALLBACK: str(env.get(ENV_FALLBACK) or "0"),
    }
    ws = str(env.get(ENV_WORKSPACE) or "").strip()
    if ws:
        items[ENV_WORKSPACE] = ws
    log_dir = str(env.get(ENV_TASK_LOG_DIR) or "").strip()
    if log_dir:
        items[ENV_TASK_LOG_DIR] = log_dir
    original = str(env.get(ENV_ORIGINAL) or "").strip()
    if original:
        items[ENV_ORIGINAL] = original
    for key_name in (ENV_TASK_TMPDIR_MSYS, ENV_SESSION_DIR_MSYS):
        msys_val = str(env.get(key_name) or "").strip()
        if msys_val:
            items[key_name] = msys_val
    return items


def render_session_tmpdir_guard(env: dict) -> str:
    """Issue #6872 A2/A3/A5：供任务环境文件（BASH_ENV）在**每次** shell 工具调用前复校验。

    执行准备阶段的 verify 只跑一次；跨 bash 块的私有 tmpfs / 每次调用新命名空间要
    在每个调用进程内部重新识别，才能发现声明目录消失并切到工作区持久目录。这里渲染一段
    POSIX sh：用持久探针令牌 + `stat -f` 文件系统类型判定（不依赖 GRAPE_AGENT_SANDBOX
    单一开关），切换时向专用事件 sink 输出结构化告警并回写状态文件；对 agent 透明（仅改环境变量）。
    """
    env = env if isinstance(env, dict) else {}
    key = str(env.get(ENV_SESSION_KEY) or "").strip()
    ws = str(env.get(ENV_WORKSPACE) or "").strip()
    path = _declared_path(env)
    if not (key and ws and path):
        return ""
    declared = str(env.get(ENV_ORIGINAL) or path)
    fallback = workspace_session_tmpdir(ws, key)
    expect = _read_expect(fallback)
    scope = str(env.get(ENV_SCOPE) or "declared")
    probe_file = os.path.join(declared, _PERSIST_PROBE_NAME)
    state_file = os.path.join(fallback, _STATE_NAME)
    token = expect or _new_probe_token()
    fallback_probe = os.path.join(fallback, _PERSIST_PROBE_NAME)
    fallback_expect = os.path.join(fallback, _PERSIST_EXPECT_NAME)
    q = shlex.quote
    engine = _engine_of(env)
    worker_version = _worker_version()
    events_file = os.path.join(fallback, _EVENTS_NAME)
    anchor_missing_fmt = (
        '{"event":"session tmpdir anchor missing","class":"' + FAILURE_FALLBACK_FAILED
        + '","component":"worker","task_id":"%s","task_key":"%s","original":"%s",'
        '"new":"%s","reason":"' + _REASON_ANCHOR_PROBE_FAILED
        + '","scope":"declared","fallback":"1","readonly":true,"engine":"%s",'
        '"worker_version":"%s","detail":"workspace anchor probe write failed",'
        '"issue":7492}\\n'
    )
    switched_fmt = (
        '{"event":"session tmpdir switched","class":"%s","component":"worker",'
        '"task_id":"%s","task_key":"%s","original":"%s","new":"%s","reason":"%s",'
        '"scope":"workspace","fallback":"1","engine":"%s","worker_version":"%s",'
        '"issue":7320}\\n'
    )
    switch_failed_fmt = (
        '{"event":"session tmpdir switch failed","class":"%s","component":"worker",'
        '"task_id":"%s","task_key":"%s","original":"%s","new":"%s","reason":"%s",'
        '"engine":"%s","worker_version":"%s","detail":"fallback dir not creatable",'
        '"issue":7320}\\n'
    )

    def _emit_call(fmt: str, args: str) -> str:
        return "__grape_emit %s %s" % (q(fmt), args)

    switched_args = ('"$__grape_class" "$__grape_task_id" "$__grape_task_id" '
                     '"$__grape_declared" "$__grape_fallback" "$__grape_reason" '
                     '"$__grape_engine" "$__grape_worker_version"')
    anchor_missing_args = ('"$__grape_task_id" "$__grape_task_id" "$__grape_declared" '
                           '"$__grape_fallback" "$__grape_engine" "$__grape_worker_version"')
    switch_failed_args = switched_args
    # 每一行都以 if/fi 收口（不用 `[ ] && cmd`），避免复校验段在 `set -e` 的 shell 里
    # 因条件为假返回非零而中断本次工具调用。
    lines = [
        "# Issue #6872 / #7320: re-verify session tmpdir before every shell tool call.",
        "__grape_task_id=%s" % q(key),
        "__grape_declared=%s" % q(declared),
        "__grape_fallback=%s" % q(fallback),
        "__grape_expect=%s" % q(expect),
        "__grape_scope=%s" % q(scope),
        "__grape_probe_file=%s" % q(probe_file),
        "__grape_fb_probe=%s" % q(fallback_probe),
        "__grape_fb_expect=%s" % q(fallback_expect),
        "__grape_token=%s" % q(token),
        "__grape_engine=%s" % q(engine),
        "__grape_worker_version=%s" % q(worker_version),
        "__grape_events=%s" % q(events_file),
        "__grape_state=%s" % q(state_file),
        "__grape_emit() {",
        '__grape_fmt="$1"; shift',
        'if printf "$__grape_fmt" "$@" >> "$__grape_events" 2>/dev/null; then return 0; fi',
        'printf "$__grape_fmt" "$@" >&2',
        "}",
        'if [ "$__grape_scope" = "workspace" ]; then',
        '  if [ ! -d "$__grape_fallback" ]; then mkdir -p -m 700 "$__grape_fallback" 2>/dev/null || true; fi',
        "else",
        '  __grape_probe=""',
        '  if [ -f "$__grape_probe_file" ]; then __grape_probe="$(cat "$__grape_probe_file" 2>/dev/null)"; fi',
        '  __grape_fstype="$(stat -f -c %T "$__grape_declared" 2>/dev/null || true)"',
        '  if [ "$__grape_probe" != "$__grape_expect" ] || [ "$__grape_expect" = "" ] '
        '|| [ "$__grape_fstype" = "tmpfs" ]; then',
        '    __grape_reason=%s' % q(_REASON_CLEARED),
        '    __grape_class=%s' % q(FAILURE_DECLARED_RECLAIMED),
        '    if [ "$__grape_fstype" = "tmpfs" ]; then '
        '__grape_reason=%s; __grape_class=%s; fi'
        % (q(_REASON_TMPFS), q(FAILURE_TMPFS_NONPERSISTENT)),
        '    if mkdir -p -m 700 "$__grape_fallback" 2>/dev/null; then',
        '      __grape_anchor_ok=0',
        "      if printf '%s' \"$__grape_token\" > \"$__grape_fb_probe\" 2>/dev/null; then",
        "        if printf '%s' \"$__grape_token\" > \"$__grape_fb_expect\" 2>/dev/null; "
        'then __grape_anchor_ok=1; fi',
        '      fi',
        '      if [ "$__grape_anchor_ok" = "1" ]; then',
        '      export TASK_TMPDIR="$__grape_fallback" SESSION_DIR="$__grape_fallback" '
        'GRAPE_TASK_TMPDIR_ORIGINAL="$__grape_declared" GRAPE_SESSION_TMPDIR_SCOPE=workspace '
        "GRAPE_SESSION_TMPDIR_FALLBACK=1",
        "      __grape_new_state=\"$(printf 'TASK_TMPDIR=%s\\nSESSION_DIR=%s\\n"
        "GRAPE_SESSION_TMPDIR_SCOPE=workspace\\nGRAPE_SESSION_TMPDIR_FALLBACK=1\\n"
        "GRAPE_TASK_TMPDIR_ORIGINAL=%s' \"$__grape_fallback\" \"$__grape_fallback\" "
        "\"$__grape_declared\")\"",
        '      __grape_old_state=""',
        '      if [ -f "$__grape_state" ]; then __grape_old_state="$(cat "$__grape_state" 2>/dev/null)"; fi',
        "      printf '%s\\n' \"$__grape_new_state\" > \"$__grape_state\" 2>/dev/null || true",
        '      if [ "$__grape_new_state" != "$__grape_old_state" ]; then',
        "        " + _emit_call(switched_fmt, switched_args),
        "      fi",
        "      else",
        "        " + _emit_call(anchor_missing_fmt, anchor_missing_args),
        "      fi",
        "    else",
        "      " + _emit_call(switch_failed_fmt, switch_failed_args),
        "    fi",
        "  fi",
        "fi",
        "unset __grape_task_id __grape_declared __grape_fallback __grape_expect "
        "__grape_scope __grape_probe __grape_probe_file __grape_fstype __grape_reason "
        "__grape_engine __grape_worker_version __grape_class __grape_fb_probe "
        "__grape_fb_expect __grape_token __grape_anchor_ok __grape_events __grape_state "
        "__grape_new_state __grape_old_state __grape_fmt 2>/dev/null || true",
        "unset -f __grape_emit 2>/dev/null || true",
    ]
    return "\n".join(lines) + "\n"


def shell_guard_dir(env: dict, *, root: str | None = None,
                    workspace: str | None = None) -> str:
    key = str((env or {}).get(ENV_SESSION_KEY) or "").strip()
    ws = str(workspace or (env or {}).get(ENV_WORKSPACE) or "").strip()
    if not key:
        return ""
    base = workspace_session_tmpdir(ws, key) if ws else platform_tmpdir(
        key, root=_worker_temp_root(root))
    return os.path.join(base, _SHELL_GUARD_DIR_NAME)


def install_shell_guards(env: dict, *, root: str | None = None,
                         workspace: str | None = None) -> str:
    if os.name == "nt":
        return ""
    env = env if isinstance(env, dict) else {}
    guard = str(env.get("GRAPE_TASK_ENV_FILE") or "").strip()
    if not guard or not os.path.isfile(guard):
        return ""
    target = shell_guard_dir(env, root=root, workspace=workspace)
    if not target:
        return ""
    q = shlex.quote
    try:
        os.makedirs(target, mode=0o700, exist_ok=True)
        os.chmod(target, 0o700)
    except Exception as exc:
        _emit_tmpdir_event(
            "shell guard install failed", task_id=str(env.get(ENV_SESSION_KEY) or ""),
            env=env, reason=FAILURE_FALLBACK_FAILED, new=target,
            extra={"detail": str(exc)})
        return ""
    real_dir = os.path.realpath(target)
    ws = str(workspace or (env or {}).get(ENV_WORKSPACE) or "").strip()
    if ws:
        try:
            from src.domains.runtime.engine.task_env_file import register_git_exclude
            register_git_exclude(ws, ["%s/" % WORKSPACE_TMP_DIR_NAME])
        except Exception as exc:
            log.debug("session tmpdir: workspace .tmp exclude skipped: %s", exc)
    for name in _SHELL_NAMES:
        real = shutil.which(name)
        if not real:
            continue
        real = os.path.realpath(real)
        if os.path.dirname(real) == real_dir:
            continue
        script = (
            "#!/bin/sh\n"
            "# Issue #7320: shell-independent session tmpdir re-verify before each tool call.\n"
            "if [ -r %s ]; then . %s || true; fi\n"
            "exec %s \"$@\"\n" % (q(guard), q(guard), q(real))
        )
        try:
            path = os.path.join(target, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(script)
            os.chmod(path, 0o755)
        except Exception as exc:
            _emit_tmpdir_event(
                "shell guard install failed", task_id=str(env.get(ENV_SESSION_KEY) or ""),
                env=env, reason=FAILURE_FALLBACK_FAILED, new=target,
                extra={"detail": "shell=%s: %s" % (name, exc)})
    _WORKSPACE_CREATED.add(real_dir)
    env["PATH"] = target + os.pathsep + str(env.get("PATH") or "")
    return target


def _staging_roots(root: str | None = None) -> list[str]:
    roots = {
        os.path.realpath(staging_base(root)),
        os.path.realpath(os.path.join("/tmp", STAGING_DIR_NAME)),
    }
    return [r for r in roots if r]


def is_staging_path(path: str, *, root: str | None = None) -> bool:
    if not path:
        return False
    real = os.path.realpath(path)
    if real in _WORKSPACE_CREATED:
        return True
    if (os.path.basename(os.path.dirname(real)) == WORKSPACE_TMP_DIR_NAME
            and os.path.isfile(os.path.join(real, _MARKER_NAME))):
        return True
    for base in _staging_roots(root):
        if real == base:
            return False
        if real.startswith(base + os.sep):
            return True
    tmp_root = os.path.realpath(tempfile.gettempdir())
    if os.path.dirname(real) == tmp_root and os.path.basename(real).startswith("opencode-"):
        return True
    return False


def _workspace_expect_dir(env: dict) -> str:
    ws = str((env or {}).get(ENV_WORKSPACE) or "").strip()
    key = str((env or {}).get(ENV_SESSION_KEY) or "").strip()
    if not ws or not key:
        return ""
    return workspace_session_tmpdir(ws, key)


def _remove_session_dir(path: str, *, root: str | None = None) -> bool:
    if not path:
        return False
    if not is_staging_path(path, root=root):
        log.warning("session tmpdir cleanup refused outside staging roots: %s (issue #2225)", path)
        return False
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        log.warning("session tmpdir cleanup failed %s: %s (issue #2225)", path, e)
        return False
    _WORKSPACE_CREATED.discard(os.path.realpath(path))
    _PROBE_SEEN.pop(os.path.realpath(path), None)
    return True


def cleanup_session_tmpdir(env: dict, *, root: str | None = None) -> bool:
    env = env if isinstance(env, dict) else {}
    path = _declared_path(env)
    ws_expect = _workspace_expect_dir(env)
    cleaned = False
    if path:
        cleaned = _remove_session_dir(path, root=root) or cleaned
    if ws_expect and os.path.realpath(ws_expect) != os.path.realpath(path or ""):
        cleaned = _remove_session_dir(ws_expect, root=root) or cleaned
    _EXPECT_DIRS.pop(str(env.get(ENV_SESSION_KEY) or ""), None)
    _CREATED.pop(str(env.get(ENV_SESSION_KEY)
                    or (_safe_name(os.path.basename(path)) if path else "")), None)
    env.pop(ENV_TASK_TMPDIR, None)
    env.pop(ENV_SESSION_DIR, None)
    env.pop(ENV_SESSION_KEY, None)
    for tmp_key in ENV_STANDARD_TMP_KEYS:
        env.pop(tmp_key, None)
    env.pop(ENV_TASK_TMPDIR_MSYS, None)
    env.pop(ENV_SESSION_DIR_MSYS, None)
    env.pop(ENV_SCOPE, None)
    env.pop(ENV_ORIGINAL, None)
    env.pop(ENV_WORKSPACE, None)
    env.pop(ENV_TASK_LOG_DIR, None)
    return cleaned


def cleanup_session_tmpdir_by_key(task_id: str, *, root: str | None = None) -> bool:
    key = _safe_name(task_id)
    path = _CREATED.pop(key, None)
    ws_expect = _EXPECT_DIRS.pop(key, None)
    cleaned = False
    if path:
        cleaned = _remove_session_dir(path, root=root) or cleaned
    if ws_expect and os.path.realpath(ws_expect) != os.path.realpath(path or ""):
        cleaned = _remove_session_dir(ws_expect, root=root) or cleaned
    return cleaned
