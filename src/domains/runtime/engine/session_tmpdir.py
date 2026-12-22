from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile

from src.kernel.config import log

ENV_TASK_TMPDIR = "TASK_TMPDIR"
ENV_SESSION_DIR = "SESSION_DIR"
ENV_TASK_TMPDIR_MSYS = "GRAPE_TASK_TMPDIR_MSYS"
ENV_SESSION_DIR_MSYS = "GRAPE_SESSION_DIR_MSYS"
# 标准临时目录变量：`mktemp`、Python `tempfile`、`git` 等默认读 `TMPDIR`（Windows 读
# `TMP`/`TEMP`），只注入 TASK_TMPDIR/SESSION_DIR 时它们仍落到共享 `/tmp`，同主机并行
# 任务会用同一路径互相覆写（Issue #6896）。任务目录必须同时写进这些标准变量，隔离才生效。
ENV_TMPDIR = "TMPDIR"
ENV_TMP_WIN = "TMP"
ENV_TEMP_WIN = "TEMP"
ENV_STANDARD_TMP_KEYS = (ENV_TMPDIR, ENV_TMP_WIN, ENV_TEMP_WIN)
ENV_SESSION_KEY = "GRAPE_SESSION_TMP_KEY"
ENV_FALLBACK = "GRAPE_SESSION_TMPDIR_FALLBACK"
ENV_SCOPE = "GRAPE_SESSION_TMPDIR_SCOPE"
ENV_ORIGINAL = "GRAPE_TASK_TMPDIR_ORIGINAL"
ENV_WORKSPACE = "GRAPE_SESSION_TMPDIR_WORKSPACE"
# 任务所用引擎名：由 executor/agent 在启动前写入，切换/初始化事件据此归属构建。
ENV_ENGINE = "GRAPE_ENGINE_NAME"
STAGING_DIR_NAME = "opencode"
WORKSPACE_TMP_DIR_NAME = ".tmp"
_MARKER_NAME = ".grape-session-tmpdir"
# Issue #6285：跨 bash 块持久性探针。`/tmp` 可能「存在且可写」却在两次准备之间被清空，
# 仅在声明路径写标记、下次准备前校验标记，才能识别「可写但不持久」。
_PERSIST_PROBE_NAME = ".grape-session-persist-probe"
_PERSIST_EXPECT_NAME = ".grape-session-persist-expect"
_NONPERSIST_FLAG_NAME = ".grape-session-nonpersist"
# 切换原因字面量：Python（日志/回退）与 shell 复校验尾段共用同一份，避免两处判定分叉。
_REASON_CLEARED = "cleared-between-calls"
_REASON_TMPFS = "sandbox-tmpfs"
# Issue #7146：声明目录可写但接近满盘时，写探针能通过、链路中途才 ENOSPC。注入前按
# 剩余空间/占用率阈值探测，不足即走既有回退链；阈值可经环境变量按机型覆盖。
ENV_MIN_FREE_MB = "GRAPE_SESSION_TMPDIR_MIN_FREE_MB"
ENV_MAX_USED_PCT = "GRAPE_SESSION_TMPDIR_MAX_USED_PCT"
# 数值五源（架构守护 MR !4413 B2，pending-values 登记：
#   docs/issue-7146/pending-values.md）——单会话最低剩余空间：
#   1. 取值来源：Issue #7146 空间预检新增，非既有配置迁移
#   2. 上游约束：节点级 claim 磁盘守卫（service.py Issue #4374）口径为
#      `_DEFAULT_MIN_DISK_AVAIL_BYTES = 2 GiB`；会话 tmpdir 是单任务级暂存，
#      取节点级阈值的 1/4 量级（2 GiB / 4 = 512 MiB）
#   3. 影响面：剩余 < 512 MiB 即走既有回退链（fallback），任务不中断只换目录；
#      阈值过高会使大容量机型也频繁回退，过低则接近满盘仍照常注入
#   4. 回退路径：env `GRAPE_SESSION_TMPDIR_MIN_FREE_MB` 可按机型覆盖
#   5. 定案证据：<undecided: 需要会话暂存目录实际写入量分布（p95）与
#      各机型宿主盘可用量实测来收敛>
DEFAULT_MIN_FREE_MB = 512  # <undecided: pending-values>
# 数值五源（同上登记：docs/issue-7146/pending-values.md）——占用率上限：
#   1. 取值来源：Issue #7146 空间预检新增
#   2. 上游约束：仓库既有水位口径——deploy/alerts.yml Issue #4374 节点根分区
#      90% warning / 95% critical 两级（alerts.py 同名规则同口径），95% 即
#      「ENOSPC 失败风险高」的 critical 侧；Linux 常规约定同向——ext4 默认
#      保留 5% 块（mkfs -m 5），非 root 写入在已用 ~95% 时即 ENOSPC
#   3. 影响面：已用率 ≥ 95% 即回退；与节点 critical 告警同值，盘到该水位时
#      告警与预检同时动作，口径不漂移
#   4. 回退路径：env `GRAPE_SESSION_TMPDIR_MAX_USED_PCT` 可覆盖（>100 按 100 封顶）
#   5. 定案证据：<undecided: 需要宿主盘容量分布与会话写入峰值实测来收敛>
DEFAULT_MAX_USED_PCT = 95.0  # <undecided: pending-values>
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
# 切换后回写到持久目录的状态文件名（与探针同目录，供外部巡检与下一次调用判读）。
_STATE_NAME = ".grape-session-tmpdir-state"
_PROBE_SEEN: dict[str, str] = {}
_EXPECT_DIRS: dict[str, str] = {}
# 本进程内已创建的会话目录（task key → 实际路径）。worker 结束清理通常直接读 env；
# direct 执行路径的 finally 可能拿不到 env，用该登记表兜底清理，避免回退 mktemp 目录泄漏。
_CREATED: dict[str, str] = {}
# Issue #6017：工作区 `<workspace>/.tmp` 回退路径。它不属于系统临时暂存根，
# 清理白名单需单独登记（真源），且交付判定已把 `.tmp/` 当平台物化产物排除。
_WORKSPACE_CREATED: set[str] = set()


def _is_windows_platform() -> bool:
    try:
        from src.domains.runtime.engine.os_adapter import is_windows
        return bool(is_windows())
    except Exception:
        return os.name == "nt"


def _platform_type() -> str:
    try:
        from src.domains.runtime.engine.os_adapter import platform_type
        return str(platform_type() or sys.platform or "unknown")
    except Exception:
        if _is_windows_platform():
            return "windows"
        return sys.platform or os.name or "unknown"


def _normalize_tmp_path(path: str) -> str:
    if not path:
        return path
    try:
        from src.domains.runtime.engine.os_adapter import normalize_temp_path
        return normalize_temp_path(path)
    except Exception:
        return path


def _msys_path(path: str) -> str:
    if not path:
        return path
    try:
        from src.domains.runtime.engine.os_adapter import to_msys_path
        return to_msys_path(path)
    except Exception:
        return path


def _write_tmpdir_vars(env: dict, path: str) -> None:
    env[ENV_TASK_TMPDIR] = path
    env[ENV_SESSION_DIR] = path
    for key in ENV_STANDARD_TMP_KEYS:
        env[key] = path
    if _is_windows_platform():
        msys = _msys_path(path)
        env[ENV_TASK_TMPDIR_MSYS] = msys
        env[ENV_SESSION_DIR_MSYS] = msys


def _self_check_dir_writable(path: str) -> bool:
    try:
        from src.domains.runtime.engine.os_adapter import dir_writable
        return bool(dir_writable(path, create=True))
    except Exception:
        return False


def _worker_temp_root(root: str | None = None) -> str:
    if root:
        return root
    try:
        from src.domains.runtime.engine.os_adapter import temp_dir
        return temp_dir()
    except Exception:
        return tempfile.gettempdir()


def staging_base(root: str | None = None) -> str:
    return os.path.join(_worker_temp_root(root), STAGING_DIR_NAME)


def _safe_name(task_id: str) -> str:
    raw = str(task_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._-")
    return safe or f"anon-{os.getpid()}"


def platform_tmpdir(task_id: str, root: str = "/tmp") -> str:
    root_norm = _normalize_tmp_path(root)
    path = os.path.join(root_norm, STAGING_DIR_NAME, _safe_name(task_id))
    return _normalize_tmp_path(path)


def workspace_tmpdir(workspace: str) -> str:
    return os.path.join(str(workspace), WORKSPACE_TMP_DIR_NAME)


def workspace_session_tmpdir(workspace: str, task_id: str) -> str:
    return os.path.join(workspace_tmpdir(workspace), _safe_name(task_id))


def inject_session_tmpdir_env(env: dict, task_id: str, *, root: str | None = None) -> dict:
    if env is None:
        env = {}
    # Issue #6872：声明根取 worker 临时根（_worker_temp_root → os_adapter.temp_dir/TMPDIR），
    # 不硬编码 /tmp——否则 TMPDIR 被重定向时注入值与环境里真实临时根不一致。
    windows = _is_windows_platform()
    if windows:
        declared_before = _declared_path(env)
        if declared_before:
            raw_path = declared_before
        else:
            raw_path = os.path.join(
                _worker_temp_root(root), STAGING_DIR_NAME, _safe_name(task_id))
        path = _normalize_tmp_path(raw_path)
    else:
        raw_path = platform_tmpdir(task_id, root=_worker_temp_root(root))
        path = raw_path
    if windows and path != raw_path:
        # Issue #7691：Windows 上 POSIX/MSYS 声明值必须先归一为原生路径，原始值留档可查。
        env.setdefault(ENV_ORIGINAL, raw_path)
        _emit_tmpdir_event(
            "normalized", task_id=task_id, task_key=_safe_name(task_id),
            original=raw_path, new=path, env=env, reason="posix-path-normalized",
            level="info", extra={"platform": _platform_type()})
    _write_tmpdir_vars(env, path)
    env[ENV_SESSION_KEY] = _safe_name(task_id)
    # 注入即登记初始决策，供跨调用事实源（任务环境文件）落盘，避免下游只看到路径而无 scope/fallback。
    env.setdefault(ENV_SCOPE, "declared")
    env.setdefault(ENV_FALLBACK, "0")
    if windows and not _self_check_dir_writable(path):
        # Issue #7691：Windows 装配期创建+写探针失败时显式报错，避免长链路跑到落盘阶段才暴露。
        _emit_tmpdir_event(
            "unavailable", task_id=task_id, task_key=_safe_name(task_id),
            original=raw_path, new=path, env=env, reason=FAILURE_FALLBACK_FAILED,
            level="error", extra={"platform": _platform_type(),
                                  "resolved_path": path,
                                  "detail": "临时目录不可写"})
        raise SessionTmpdirFallbackError(
            task_id, raw_path, FAILURE_FALLBACK_FAILED,
            platform=_platform_type(), resolved_path=path)
    return env


def _declared_path(env: dict) -> str:
    for key in (ENV_TASK_TMPDIR, ENV_SESSION_DIR):
        val = str((env or {}).get(key) or "").strip()
        if val:
            return val
    return ""


class SessionTmpdirFallbackError(RuntimeError):
    """声明目录失效且全部回退档都不可用时，向调用方返回的显式失败。

    静默返回一个已消失/不可写的路径会让下游只看到 `cannot stat`，任务在错误的
    临时根上继续跑。异常携带决策字段，调用方可落任务错误并保留可检索事件。
    """

    def __init__(self, task_id: str, original: str, reason: str = "", *,
                 probes: list | None = None,
                 platform: str = "", resolved_path: str = "") -> None:
        self.task_id = str(task_id or "")
        self.original = str(original or "")
        self.reason = str(reason or FAILURE_FALLBACK_FAILED)
        self.probes = list(probes or [])
        self.platform = str(platform or _platform_type())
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
            "detail": "临时目录不可写",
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
        from src.kernel.worker_package import worker_code_version
        return str(worker_code_version() or "")
    except Exception:
        return ""


def _engine_of(env: dict) -> str:
    return str((env or {}).get(ENV_ENGINE) or os.environ.get(ENV_ENGINE) or "").strip()


def _emit_tmpdir_event(event: str, *, task_id: str = "", task_key: str = "",
                       original: str = "", new: str = "", reason: str = "",
                       scope: str = "", fallback: str = "", env: dict | None = None,
                       level: str = "warning", extra: dict | None = None) -> None:
    """写结构化会话临时目录事件（component=worker）。

    迁移排查依赖 obs logs 按 task_id 或 `session tmpdir` 回查；字段名固定，
    值只放路径/原因码，不放 env 内容。
    """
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
    # Issue #7320：可写性判定收口到 os_adapter（存在 ≠ 可写），避免回退到
    # 「可 stat 但写不进去」的目录后才在工具调用里暴露 ENOSPC/EACCES。
    try:
        from src.domains.runtime.engine.os_adapter import dir_writable
        if not dir_writable(path, create=True, mode=mode):
            return False
        if private:
            os.chmod(path, 0o700)
    except Exception:
        # os_adapter 不可用（极早启动/测试替身）时保持原有探测语义。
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
        # Issue #6872 A3 / #7320：切换必须产结构化告警（task_id + 原路径 + 新路径 +
        # 原因三分类），不让下游 `cannot stat` 成为第一现场。
        _emit_tmpdir_event(
            "switched", task_id=task_id or key, task_key=key,
            original=env.get(ENV_ORIGINAL) or "", new=path,
            reason=reason or "unclassified", scope=scope,
            fallback=env.get(ENV_FALLBACK) or "", env=env)
    else:
        # Issue #7320 A5：初始化事件与切换同字段口径，可按 task_id 反查构建。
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
    """锚点缺失时先在工作区持久目录写探针，成功返回可写目录，失败留结构化原因。

    锚点（期望令牌/探针文件）缺失只说明本任务没读到令牌，不能据此认定会话只读：
    目录可能只是被回收后重建、或在换挂载。持久目录写入探针成功即可继续按可写会话
    执行；只有写入失败才回落只读，并写 ``anchor-missing-probe-failed`` 事件供检索。
    """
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
    # 回写声明目录：它若仍可写就用同一令牌恢复锚点，下一轮准备无需再切；已被回收则
    # 本次继续落在持久目录，探针与期望令牌已建立。
    if declared:
        _try_write_persist_probe(declared, token)
    _emit_tmpdir_event(
        "anchor recovered", task_id=label, task_key=key, original=declared,
        new=ws_tmp, env=env, reason=_REASON_ANCHOR_MISSING,
        extra={"detail": "workspace anchor probe writable, session stays writable",
               "trigger": trigger or "unknown", "readonly": False})
    return ws_tmp


def _sandbox_tmpfs_nonpersistent(path: str) -> bool:
    if not path:
        return False
    raw = (os.environ.get("GRAPE_AGENT_SANDBOX") or "").strip().lower()
    if raw not in ("1", "true", "on", "yes"):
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
    windows = _is_windows_platform()
    declared = _declared_path(env)
    if declared and windows:
        normalized = _normalize_tmp_path(declared)
        if normalized and normalized != declared:
            # Issue #7691：外部下发的 POSIX/MSYS 声明值在 Windows 装配期归一为原生路径。
            env.setdefault(ENV_ORIGINAL, declared)
            declared = normalized
            _emit_tmpdir_event(
                "normalized", task_id=task_id, task_key=key,
                original=str(env.get(ENV_ORIGINAL) or ""), new=declared, env=env,
                reason="posix-path-normalized", level="info",
                extra={"platform": _platform_type(),
                       "raw": str(env.get(ENV_ORIGINAL) or "")})
        if declared:
            _write_tmpdir_vars(env, declared)
    ws_tmp = workspace_session_tmpdir(workspace, key) if (declared and workspace) else ""
    if workspace:
        env[ENV_WORKSPACE] = workspace
    prior_nonpersist = _workspace_marked_nonpersist(ws_tmp)
    fallback_reason = ""
    probes: list[dict] = []

    if declared and not prior_nonpersist:
        if _sandbox_tmpfs_nonpersistent(declared):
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
            # Issue #7691：Windows 装配期可写自检失败必须显式报错，携带平台类型与解析后路径。
            original = str(env.get(ENV_ORIGINAL) or declared)
            _emit_tmpdir_event(
                "unavailable", task_id=task_id, task_key=key, original=original,
                new=declared, env=env, reason=FAILURE_FALLBACK_FAILED, level="error",
                extra={"platform": _platform_type(), "resolved_path": declared,
                       "detail": "临时目录不可写"})
            raise SessionTmpdirFallbackError(
                task_id, original, FAILURE_FALLBACK_FAILED,
                platform=_platform_type(), resolved_path=declared)
        else:
            fallback_reason = "unusable"
            probes.append({"tier": "declared", "path": declared, "ok": False,
                           "reason": "unusable"})
    elif prior_nonpersist:
        fallback_reason = "nonpersistent-previous"

    workspace_probe = None
    if fallback_reason == "cleared-between-prepares":
        # Issue #7492：锚点缺失先在工作区持久目录写探针——写成功即按可写会话继续；
        # 只有写探针失败才进入回退链的不可用分支，并已留下 anchor-missing-probe-failed。
        recovered = _probe_workspace_anchor(
            env, key, declared, ws_tmp, task_id=task_id, trigger="ensure")
        if recovered:
            # Issue #7146：恢复出的工作区同样要过空间预检，近满目录不得注入。
            workspace_probe = _space_probe(recovered, task_id=task_id, tier="workspace")
            probes.append(workspace_probe)
            if workspace_probe["ok"]:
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
            probes=probes, mark_nonpersist=True)
    return _resolve_fallback(
        env, task_id, key, declared, workspace=workspace or "", root=root,
        fallback_reason=fallback_reason, probes=probes,
        mark_nonpersist=fallback_reason in (
            "cleared-between-prepares", _REASON_TMPFS, _REASON_LOW_SPACE))


def _resolve_fallback(env: dict, task_id: str, key: str, declared: str, *,
                      workspace: str = "", root: str | None = None,
                      fallback_reason: str = "", mark_nonpersist: bool = False,
                      probes: list | None = None) -> dict:
    """声明目录不可用时逐档回退：工作区 `.tmp` → worker 本地 → mktemp。

    每档先 `dir_writable` 探针（存在 ≠ 可写），失败结构化记 fallback failed。工作区档
    随 worktree 持久，是同任务多次调用共享同一路径的首选；全部档不可用时抛
    SessionTmpdirFallbackError，绝不把死路径交给下游。
    """
    probes = list(probes or [])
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

    # 第三档：worker 本地确定性会话目录 `{临时目录}/opencode/{task_id}`——会话唯一
    # （不与固定名平铺文件共享），可被 sweeper 覆盖、也可按 task key 清理。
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

    # 第四档：worker 临时目录不可写时用 mkdtemp（唯一路径仍然满足并发隔离）。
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
    if not expected:
        # Issue #7492：锚点（期望令牌）缺失不等于只读。先在工作区持久目录写探针，
        # 写入成功即恢复锚点并按可写会话继续；写入失败已记 anchor-missing-probe-failed。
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
                    probes=[probe])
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
                probes=[probe], mark_nonpersist=True)
        _mark_workspace_nonpersist(expect_dir, path)
        env[ENV_ORIGINAL] = path
        _emit_tmpdir_event(
            "non-persistent (pre-exec verify)", task_id=key, task_key=key,
            original=path, new=expect_dir, env=env, reason=_REASON_CLEARED,
            extra={"detail": "declared dir cleared before execution"})
        return _apply_fallback(env, key, expect_dir, "workspace", task_id=key,
                               reason=_REASON_CLEARED)
    # Issue #7320：预执行校验已确认声明目录消失。回退链与 ensure 同口径逐档尝试，
    # 全部不可用时抛 SessionTmpdirFallbackError——不能把死路径静默交给下游工具调用。
    _emit_tmpdir_event(
        "non-persistent (pre-exec verify)", task_id=key, task_key=key,
        original=path, new=expect_dir, env=env, reason=_REASON_CLEARED,
        extra={"detail": "declared dir cleared before execution"})
    return _resolve_fallback(
        env, key, key, path, workspace=ws, root=root,
        fallback_reason=_REASON_CLEARED, mark_nonpersist=True)


def session_tmpdir_fact_items(env: dict) -> dict:
    """Issue #6872 A1：跨调用事实源（任务环境文件）要落盘的决策项。

    只落已决定好的路径与 scope/fallback，值必须与当次真实目录一致；调用方把它并入
    任务环境文件 items，使 shell 工具调用的 BASH_ENV 与外部巡检读到同一份决策。
    """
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
    单一开关），切换时向 stderr 输出结构化告警并回写状态文件；对 agent 透明（仅改环境变量）。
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
    # Issue #7492：锚点缺失时先在工作区持久目录写探针；令牌缺失则先在本次渲染定一个，
    # 探针与期望令牌写入成功即按可写会话继续，写入失败才记只读原因。
    token = expect or _new_probe_token()
    fallback_probe = os.path.join(fallback, _PERSIST_PROBE_NAME)
    fallback_expect = os.path.join(fallback, _PERSIST_EXPECT_NAME)
    q = shlex.quote
    engine = _engine_of(env)
    worker_version = _worker_version()
    anchor_missing_event = (
        "        printf '{\"event\":\"session tmpdir anchor missing\",\"class\":\""
        + FAILURE_FALLBACK_FAILED + "\",\"component\":\"worker\",\"task_id\":\"%s\","
        "\"task_key\":\"%s\",\"original\":\"%s\",\"new\":\"%s\",\"reason\":\""
        + _REASON_ANCHOR_PROBE_FAILED + "\",\"scope\":\"declared\",\"fallback\":\"1\","
        "\"readonly\":true,\"engine\":\"%s\",\"worker_version\":\"%s\","
        "\"detail\":\"workspace anchor probe write failed\",\"issue\":7492}\\n' "
        '"$__grape_task_id" "$__grape_task_id" "$__grape_declared" '
        '"$__grape_fallback" "$__grape_engine" "$__grape_worker_version" >&2'
    )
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
        "      printf '{\"event\":\"session tmpdir switched\",\"class\":\"%s\","
        "\"component\":\"worker\",\"task_id\":\"%s\",\"task_key\":\"%s\","
        "\"original\":\"%s\",\"new\":\"%s\",\"reason\":\"%s\","
        "\"scope\":\"workspace\",\"fallback\":\"1\",\"engine\":\"%s\","
        "\"worker_version\":\"%s\",\"issue\":7320}\\n' "
        '"$__grape_class" "$__grape_task_id" "$__grape_task_id" "$__grape_declared" '
        '"$__grape_fallback" "$__grape_reason" "$__grape_engine" "$__grape_worker_version" >&2',
        '      export TASK_TMPDIR="$__grape_fallback" SESSION_DIR="$__grape_fallback" '
        'GRAPE_TASK_TMPDIR_ORIGINAL="$__grape_declared" GRAPE_SESSION_TMPDIR_SCOPE=workspace '
        "GRAPE_SESSION_TMPDIR_FALLBACK=1",
        "      printf 'TASK_TMPDIR=%s\\nSESSION_DIR=%s\\nGRAPE_SESSION_TMPDIR_SCOPE=workspace\\n"
        "GRAPE_SESSION_TMPDIR_FALLBACK=1\\nGRAPE_TASK_TMPDIR_ORIGINAL=%s\\n' "
        '"$__grape_fallback" "$__grape_fallback" "$__grape_declared" '
        "> " + q(state_file) + " 2>/dev/null || true",
        "      else",
        anchor_missing_event,
        "      fi",
        "    else",
        "      printf '{\"event\":\"session tmpdir switch failed\",\"class\":\"%s\","
        "\"component\":\"worker\",\"task_id\":\"%s\",\"task_key\":\"%s\","
        "\"original\":\"%s\",\"new\":\"%s\",\"reason\":\"%s\","
        "\"engine\":\"%s\",\"worker_version\":\"%s\","
        "\"detail\":\"fallback dir not creatable\",\"issue\":7320}\\n' "
        '"$__grape_class" "$__grape_task_id" "$__grape_task_id" "$__grape_declared" '
        '"$__grape_fallback" "$__grape_reason" "$__grape_engine" "$__grape_worker_version" >&2',
        "    fi",
        "  fi",
        "fi",
        "unset __grape_task_id __grape_declared __grape_fallback __grape_expect "
        "__grape_scope __grape_probe __grape_probe_file __grape_fstype __grape_reason "
        "__grape_engine __grape_worker_version __grape_class __grape_fb_probe "
        "__grape_fb_expect __grape_token __grape_anchor_ok 2>/dev/null || true",
    ]
    return "\n".join(lines) + "\n"


def shell_guard_dir(env: dict, *, root: str | None = None,
                    workspace: str | None = None) -> str:
    """shell 复校验垫片所在目录：优先工作区 `.tmp`（跨块持久），否则 worker 暂存根。"""
    key = str((env or {}).get(ENV_SESSION_KEY) or "").strip()
    ws = str(workspace or (env or {}).get(ENV_WORKSPACE) or "").strip()
    if not key:
        return ""
    base = workspace_session_tmpdir(ws, key) if ws else platform_tmpdir(
        key, root=_worker_temp_root(root))
    return os.path.join(base, _SHELL_GUARD_DIR_NAME)


def install_shell_guards(env: dict, *, root: str | None = None,
                         workspace: str | None = None) -> str:
    """Issue #7320：让非 bash 解释器（sh/dash/zsh/ksh）也在每次调用前复校验。

    BASH_ENV 只覆盖 bash 非交互启动；工具层用 `sh -c`/`dash` 时声明目录消失不会触发
    切换。这里在任务持久目录下生成同名 shell 垫片并置于 PATH 首位：垫片先 source
    任务环境文件（含复校验尾段）再 exec 真实解释器，复校验与 shell 初始化解耦。
    返回垫片目录（未安装时为空串）；安装失败不阻断执行，由调用方留痕。
    """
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
    # 垫片落在工作区 `.tmp` 下；登记除外规则，避免 agent 的 `git status` 把它当未跟踪
    # 产物（用户仓不一定自带 `.tmp/` 忽略项）。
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
    # 垫片目录在任务工作区 `.tmp` 下时登记，会话结束随回退目录一起回收。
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
    # Issue #6017：工作区 `.tmp` 回退目录由本模块创建并登记，允许清理（仅限登记过的
    # 确切路径，避免把工作区里其它 `.tmp` 内容误删）。`_WORKSPACE_CREATED` 是进程内
    # 登记，跨进程/重启后为空；此时仅允许清理 `<workspace>/.tmp/<task-key>` 这种带
    # 本模块 marker 的会话子目录（父目录名为 `.tmp`），不碰 `.tmp` 根与其它内容。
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
