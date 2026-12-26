"""Issue #6743：引擎非零退出的证据落盘、分类打点与启动健康检查。

引擎非零退出在日志里只表现为 "exit=N with empty stderr"，无法区分平台 kill 与
引擎自身崩溃，且崩溃现场不落盘、事后无法复盘。本模块把两类分开并补齐证据链：

- ``classify_engine_exit``：-9/-15 = killed（平台 kill）；其它非零 = crash（引擎
  自身崩溃）；0 = 无打点（只重置连续计数）。
- ``write_engine_exit_artifact``：非零退出统一落盘 artifacts（exit_code、完整
  stderr、stdout 尾部、引擎版本与启动 argv）。stderr/stdout 尾只收调用方能拿到
  的一手证据：CLI 引擎是进程管道原文，ACP 引擎是协议层回传的 process_results
  尾部与 done.errors，差异写进 ``capture_basis``。
- ``record_engine_exit``：分类打点（prometheus Counter + ``engine_exit_killed``/
  ``engine_exit_crash`` 日志签名）+ ``exit!=0 且 stderr 为空`` 的单独告警（保留
  session id）+ 同仓连续崩溃升级 ERROR。
- ``engine_startup_health_check``：引擎适配层启动健康检查（``<binary> --version``），
  启动即失败在适配层暴露并随 artifacts 带出版本；健康结果按 binary 缓存。

落盘失败只降级 debug，绝不阻断任务（口径同 executor 的
``_record_contract_missing``）。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

log = logging.getLogger("devops-bot")

__all__ = [
    "KILLED_EXIT_CODES",
    "EXIT_KIND_KILLED",
    "EXIT_KIND_CRASH",
    "ENGINE_EXIT_NO_STDERR_LOG_TAG",
    "STDOUT_TAIL_LINES",
    "STDOUT_TAIL_MAX_BYTES",
    "classify_engine_exit",
    "cap_stdout_tail",
    "write_engine_exit_artifact",
    "record_engine_exit",
    "engine_startup_health_check",
    "cached_engine_version",
    "reset_engine_exit_streak",
]

KILLED_EXIT_CODES = (-9, -15)
EXIT_KIND_KILLED = "killed"
EXIT_KIND_CRASH = "crash"

# 来源=五源登记：<undecided: 需要引擎崩溃现场 stdout 尾部所需的行数与字节数测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
STDOUT_TAIL_LINES = 200
STDOUT_TAIL_MAX_BYTES = 64 * 1024

ENGINE_EXIT_NO_STDERR_LOG_TAG = "engine_exit_no_stderr"

# 来源=五源登记：<undecided: 需要同仓连续空 stderr 崩溃升级阈值测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
_ENGINE_EXIT_STREAK_ALERT_DEFAULT = 2

# 来源=五源登记：<undecided: 需要引擎 --version 启动探活的耗时分布测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
_ENGINE_STARTUP_CHECK_TIMEOUT_DEFAULT = 5.0

# 来源=五源登记：<undecided: 需要启动探活失败重试在任务生命周期内的命中率测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
_ENGINE_STARTUP_RETRY_TTL_DEFAULT = 60.0

# 来源=五源登记：<undecided: 需要引擎退出 artifacts 磁盘预算与保留窗口测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
_ARTIFACTS_MAX_FILES_DEFAULT = 500
_ARTIFACTS_MAX_AGE_HOURS_DEFAULT = 72


def _env_positive_int(name: str, default: int) -> int:
    try:
        v = int(str(os.environ.get(name, default)).strip())
        return v if v >= 1 else default
    except (TypeError, ValueError):
        return default


def _env_positive_float(name: str, default: float) -> float:
    try:
        v = float(str(os.environ.get(name, default)).strip())
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def classify_engine_exit(exit_code) -> str | None:
    """非零退出分类：-9/-15 → killed；其它非零 → crash；0/None → None。"""
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return None
    if code == 0:
        return None
    if code in KILLED_EXIT_CODES:
        return EXIT_KIND_KILLED
    return EXIT_KIND_CRASH


def _artifacts_root() -> str:
    override = str(os.environ.get("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR") or "").strip()
    if override:
        return override
    base = os.environ.get("GRAPE_WORKER_CONFIG_DIR") or os.path.expanduser("~/.grape")
    return os.path.join(base, "engine_exit")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def cap_stdout_tail(lines: list) -> list:
    """原地裁剪 stdout 尾采至 ≤200 行 / ≤64KB（超长行截头，崩溃栈在末尾）。

    artifacts 落盘与 executor 实时缓冲共用本函数，尾部口径只有这一处。
    单次线性扫描：ACP 的 done.text 可能上万行，逐行弹头会退化成平方级。
    """
    total_bytes = sum(len(ln) for ln in lines)
    drop = 0
    while (drop < len(lines)
           and (len(lines) - drop > STDOUT_TAIL_LINES
                or total_bytes > STDOUT_TAIL_MAX_BYTES)):
        total_bytes -= len(lines[drop])
        drop += 1
    if drop:
        del lines[:drop]
    return lines


def write_engine_exit_artifact(exit_code, *, backend: str = "", repo: str = "",
                               task_id: str = "", session_id: str = "",
                               stderr: str = "", stdout_tail: list | None = None,
                               argv: list | None = None, binary: str = "",
                               engine_version: str = "", cwd: str = "",
                               capture_basis: dict | None = None,
                               stderr_truncated: bool = False) -> str:
    """非零退出证据统一落盘（原子写，返回写入路径，失败返回 ``""``）。

    内容 = exit_code / 完整 stderr / stdout 尾部（≤200 行）/ argv / 引擎版本。
    stderr 与 argv 由调用方负责脱敏（argv 还须移除内联 prompt），本模块不重复
    脱敏也不打印任何凭据。``capture_basis`` 记录 stderr/stdout 尾的取证来源
    （协议层不回传原始管道时看这里，别把空缺读成「引擎没输出」）。
    落盘失败只降级 debug。
    """
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if code == 0:
        return ""
    payload = {
        "exit_code": code,
        "kind": classify_engine_exit(code) or "",
        "backend": str(backend or "")[:40],
        "binary": str(binary or ""),
        "engine_version": str(engine_version or ""),
        "argv": [str(a) for a in (argv or [])],
        "repo": str(repo or "")[:120],
        "task_id": str(task_id or "")[:64],
        "session_id": str(session_id or "")[:64],
        "cwd": str(cwd or ""),
        "stderr": str(stderr or ""),
        "stderr_empty": not str(stderr or "").strip(),
        "stderr_truncated": bool(stderr_truncated),
        "stdout_tail": cap_stdout_tail([str(ln) for ln in (stdout_tail or [])]),
        "capture_basis": {str(k): str(v)[:40] for k, v in (capture_basis or {}).items()
                          if str(v or "").strip()},
        "captured_at": _now_iso(),
    }
    try:
        root = _artifacts_root()
        os.makedirs(root, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        name = f"{(str(backend or 'engine').replace('/', '_'))}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
        path = os.path.join(root, name)
        tmp = os.path.join(root, f".{name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        _prune_artifacts(root)
        return path
    except Exception as exc:
        log.debug(f"engine_exit artifact persist skipped: {type(exc).__name__}")
        return ""


def _prune_artifacts(root: str) -> None:
    """按数量与年龄轮转 artifacts，避免 ``engine_exit`` 目录只增不减。

    只看本模块产出的 ``*.json``（忽略写入中的 ``.tmp``）；删除失败静默——轮转
    是磁盘保护，不是任务路径。
    """
    try:
        max_files = _env_positive_int("GRAPE_ENGINE_EXIT_ARTIFACTS_MAX_FILES",
                                      _ARTIFACTS_MAX_FILES_DEFAULT)
        max_age_h = _env_positive_int("GRAPE_ENGINE_EXIT_ARTIFACTS_MAX_AGE_HOURS",
                                      _ARTIFACTS_MAX_AGE_HOURS_DEFAULT)
        cutoff = time.time() - max_age_h * 3600
        entries = []
        with os.scandir(root) as it:
            for entry in it:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                try:
                    entries.append((entry.stat().st_mtime, entry.path))
                except OSError:
                    log.debug("suppressed exception")
                    continue
        entries.sort()
        expired = [p for m, p in entries if m < cutoff]
        keep = [(m, p) for m, p in entries if m >= cutoff]
        excess = [p for _m, p in keep[:max(0, len(keep) - max_files)]]
        for p in set(expired) | set(excess):
            try:
                os.remove(p)
            except OSError:
                log.debug("suppressed exception")
                continue
    except Exception:
        return


_exit_streak: dict[tuple, int] = {}
_exit_streak_lock = threading.Lock()


def reset_engine_exit_streak() -> None:
    """清空同仓连续 crash 计数（测试 seam / 进程内告警重置）。"""
    with _exit_streak_lock:
        _exit_streak.clear()


def _forward_metric(kind: str, backend: str, agent_type: str,
                    stderr_empty: bool) -> None:
    try:
        from src.domains.insight.observability import record_engine_exit_metric
        record_engine_exit_metric(backend=backend, agent_type=agent_type,
                                  kind=kind, stderr_empty=stderr_empty)
    except Exception as exc:
        log.debug(f"engine_exit metric forward failed: {exc}")


def _protocol_stderr_unobservable(capture_basis: dict | None) -> bool:
    if not isinstance(capture_basis, dict):
        return False
    return str(capture_basis.get("stderr") or "").startswith("acp_protocol_no_raw")


def record_engine_exit(exit_code, *, backend: str = "", repo: str = "",
                       agent_type: str = "", task_id: str = "",
                       session_id: str = "", stderr: str = "",
                       stdout_tail: list | None = None, argv: list | None = None,
                       binary: str = "", capture_basis: dict | None = None,
                       stderr_truncated: bool = False) -> dict:
    """引擎退出统一收口：分类打点 + 证据落盘 + 空 stderr 告警 + 连续升级。

    exit=0 只重置同仓连续计数（不打点、不落盘）；观测全部 best-effort，
    任何异常都不得影响任务收口。stderr 为空时 artifacts/告警按下文字面的空
    处理；协议层拿不到原始 stderr 的调用方须先用 done.errors 兜底再传进来，
    否则空告警会把「不回传」误报成「引擎无遗言」。
    返回 ``{"kind":…, "artifact":…, "escalated":…}``。
    """
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    with feature_span("runtime.engine_exit.record",
                      {"backend": backend or "", "agent_type": agent_type or ""}), \
            feature_profile({"feature": "engine_exit_evidence",
                             "operation": "record_engine_exit"}):
        out = {"kind": None, "artifact": "", "escalated": False}
        kind = classify_engine_exit(exit_code)
        if kind is None:
            with _exit_streak_lock:
                _exit_streak.pop((str(repo or ""), str(backend or "")), None)
            return out
        out["kind"] = kind
        stderr_text = str(stderr or "")
        stderr_empty = (not stderr_text.strip()
                        and not _protocol_stderr_unobservable(capture_basis))
        engine_version = cached_engine_version(binary) or ""
        artifact = write_engine_exit_artifact(
            exit_code, backend=backend, repo=repo, task_id=task_id,
            session_id=session_id, stderr=stderr_text,
            stdout_tail=stdout_tail, argv=argv, binary=binary,
            engine_version=engine_version, capture_basis=capture_basis,
            stderr_truncated=stderr_truncated)
        out["artifact"] = artifact
        _forward_metric(kind, backend, agent_type, stderr_empty)
        _dims = (f"exit={exit_code} backend={backend or '-'} repo={repo or '-'} "
                 f"task_id={task_id or '-'} agent_type={agent_type or '-'} "
                 f"session_id={session_id or '-'}")
        _artifact_note = f" artifact={artifact}" if artifact else ""
        if kind == EXIT_KIND_KILLED:
            log.info(f"engine_exit_killed: {_dims}{_artifact_note} "
                      f"(platform kill, #6674 scope)")
        else:
            log.warning(f"engine_exit_crash: {_dims}{_artifact_note}")
        if kind == EXIT_KIND_CRASH and stderr_empty:
            log.warning(f"{ENGINE_EXIT_NO_STDERR_LOG_TAG}: {_dims} "
                        f"stdout_tail_lines={len(stdout_tail or [])} — engine died "
                        f"without last words; reproduce via session {session_id or '-'}")
        escalated = _bump_crash_streak(kind, repo, backend, stderr_empty)
        out["escalated"] = escalated
        return out


def _bump_crash_streak(kind: str, repo: str, backend: str,
                       stderr_empty: bool) -> bool:
    """同仓连续「空 stderr 崩溃」计数与升级。

    只有 crash 且 stderr 空才累计（killed 属平台动作、带遗言的 crash 自有归因，
    均不动计数；exit=0 由 ``record_engine_exit`` 上层重置）。
    """
    if kind != EXIT_KIND_CRASH or not stderr_empty:
        return False
    limit = max(1, _env_positive_int("GRAPE_ENGINE_EXIT_STREAK_ALERT",
                                      _ENGINE_EXIT_STREAK_ALERT_DEFAULT))
    key = (str(repo or ""), str(backend or ""))
    with _exit_streak_lock:
        streak = _exit_streak.get(key, 0) + 1
        _exit_streak[key] = streak
    if streak >= limit and streak % limit == 0:
        log.error(
            f"engine_exit_crash_streak: repo={repo or '-'} backend={backend or '-'} "
            f"consecutive={streak} — same-repo repeated empty-stderr crashes "
            f"(Issue #6743); check engine version / wrapper args (#6739 #6738) "
            f"/ usage collection (#6542) and recent engine upgrades")
        return True
    return False


_startup_check_cache: dict[str, dict] = {}
_startup_cache_lock = threading.Lock()


def _resolve_probe_target(binary: str) -> tuple[str, dict | None]:
    """把调用方给的 binary 归一到可直接 exec 的路径。

    返回 ``(path, early_result)``：路径可执行时 early_result 为 None；文件存在但
    不可执行时直接返回 fail（确定失败，fail-fast）；解析不到时返回 skip（缺失
    由 find_cli 负责报错，探活不重复判死）。
    """
    key = str(binary or "").strip()
    if not key:
        return "", {"status": "skip", "version": "", "detail": "empty binary"}
    if os.path.exists(key):
        if os.path.isfile(key) and os.access(key, os.X_OK):
            return key, None
        return "", {"status": "fail", "version": "",
                    "detail": f"binary not executable: {key}"}
    resolved = shutil.which(key)
    if resolved and os.path.isfile(resolved):
        if os.access(resolved, os.X_OK):
            return resolved, None
        return "", {"status": "fail", "version": "",
                    "detail": f"binary not executable: {resolved}"}
    return "", {"status": "skip", "version": "",
                "detail": "binary not found (resolved via PATH)"}


def engine_startup_health_check(binary: str, *,
                                timeout: float | None = None) -> dict:
    """引擎适配层启动健康检查：``<binary> --version``。

    - rc=0 → ok（版本取末个非空行，随退出 artifacts 一并落盘）；
    - rc!=0 / 超时 → fail（调用方提前暴露，不等任务中途崩溃）；
    - 归一后仍不可执行 → skip（缺失已由 find_cli+Popen 路径负责报错，
      探活不重复判死）；
    - 其它异常（探活机制本身出错）→ unknown，不据此 fail-fast。

    ok 结果按 binary 永久缓存；skip/fail 结果按 TTL 过期重探，引擎修复后自动恢复。
    """
    target, early = _resolve_probe_target(binary)
    if early is not None:
        return early
    key = str(binary or "").strip()
    with _startup_cache_lock:
        cached = _startup_check_cache.get(key)
        if cached is not None:
            if cached.get("status") == "ok":
                return dict(cached)
            ttl = _env_positive_float("GRAPE_ENGINE_STARTUP_RETRY_TTL",
                                      _ENGINE_STARTUP_RETRY_TTL_DEFAULT)
            if time.time() - float(cached.get("checked_at") or 0) < ttl:
                return dict(cached)
    result = _probe_engine_version(target, timeout=timeout)
    result["checked_at"] = time.time()
    with _startup_cache_lock:
        _startup_check_cache[key] = dict(result)
    return result


def _probe_engine_version(binary: str, *, timeout: float | None = None) -> dict:
    to = timeout if timeout is not None else _env_positive_float(
        "GRAPE_ENGINE_STARTUP_CHECK_TIMEOUT", _ENGINE_STARTUP_CHECK_TIMEOUT_DEFAULT)
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True,
                               text=True, timeout=to)
    except FileNotFoundError as exc:
        return {"status": "fail", "version": "", "detail": f"binary not found: {exc}"}
    except PermissionError as exc:
        return {"status": "fail", "version": "", "detail": f"binary not executable: {exc}"}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "version": "",
                "detail": f"version probe timed out after {to}s"}
    except OSError as exc:
        return {"status": "fail", "version": "", "detail": f"os error: {exc}"}
    if proc.returncode != 0:
        return {"status": "fail", "version": "",
                "detail": f"version probe rc={proc.returncode}: "
                          f"{(proc.stderr or '')[:200]}"}
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return {"status": "ok", "version": lines[-1] if lines else "",
            "detail": ""}


def cached_engine_version(binary: str) -> str:
    """进程内缓存的引擎版本（来自启动健康检查；未探过返回空串）。"""
    with _startup_cache_lock:
        entry = _startup_check_cache.get(str(binary or "").strip())
    return str((entry or {}).get("version") or "")
