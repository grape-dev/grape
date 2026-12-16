"""Issue #6743：引擎非零退出的证据落盘、分类打点与启动健康检查。

近 24h worker 侧 107 次引擎非零退出里 14 次是 exit=1 真实崩溃（stderr 恒空），
其余 93 次是平台 kill——两类在日志形态上几乎一致（"exit=N with empty stderr"），
真实崩溃被淹没且证据不落盘。本模块把两类分开并补齐证据链：

- ``classify_engine_exit``：-9/-15 = killed（平台 kill，#6674 域）；其它非零 =
  crash（引擎自身崩溃）；0 = 无打点（只重置连续计数）。
- ``write_engine_exit_artifact``：非零退出统一落盘 artifacts（exit_code、完整
  stderr、stdout 尾部 200 行、引擎版本与启动 argv）。
- ``record_engine_exit``：分类打点（prometheus Counter + ``engine_exit_killed``/
  ``engine_exit_crash`` 日志签名）+ ``exit!=0 且 stderr 为空`` 的单独告警（保留
  session id）+ 同仓连续崩溃升级 ERROR。
- ``engine_startup_health_check``：引擎适配层一次性健康检查（进程内每 binary
  一次），启动即失败提前暴露，不等到任务中途以 exit=1 空 stderr 形态死亡。

全部 best-effort：观测失败降级 debug，绝不阻断任务（口径同
executor 的 ``_record_contract_missing``）。
"""
from __future__ import annotations

import json
import logging
import os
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
    "write_engine_exit_artifact",
    "record_engine_exit",
    "engine_startup_health_check",
    "cached_engine_version",
    "reset_engine_exit_streak",
]

KILLED_EXIT_CODES = (-9, -15)
EXIT_KIND_KILLED = "killed"
EXIT_KIND_CRASH = "crash"

#: stdout 尾采行数（Issue #6743 建议一：尾部 200 行；字节上限防极端长行撑爆盘）
STDOUT_TAIL_LINES = 200
STDOUT_TAIL_MAX_BYTES = 64 * 1024

#: 空 stderr 告警日志签名（Loki/值班可按文本检索）
ENGINE_EXIT_NO_STDERR_LOG_TAG = "engine_exit_no_stderr"

#: 同仓连续 crash 升级 ERROR 的阈值（默认 2：首次 WARNING、连续再现即 ERROR；
#: 可运维覆盖）
_ENGINE_EXIT_STREAK_ALERT_DEFAULT = 2

#: 启动健康检查超时（秒）；只探 --version，正常引擎毫秒级返回
_ENGINE_STARTUP_CHECK_TIMEOUT_DEFAULT = 5.0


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


def _cap_stdout_tail(lines: list) -> list:
    """stdout 尾采 ≤200 行 / ≤64KB（超长行截头，崩溃栈在末尾）。"""
    tail = list(lines)
    while tail and (len(tail) > STDOUT_TAIL_LINES
                    or sum(len(ln) for ln in tail) > STDOUT_TAIL_MAX_BYTES):
        tail.pop(0)
    return tail


def write_engine_exit_artifact(exit_code, *, backend: str = "", repo: str = "",
                               task_id: str = "", session_id: str = "",
                               stderr: str = "", stdout_tail: list | None = None,
                               argv: list | None = None, binary: str = "",
                               engine_version: str = "", cwd: str = "") -> str:
    """非零退出证据统一落盘（原子写，best-effort；返回写入路径，失败返回 ``""``）。

    内容 = exit_code / 完整 stderr / stdout 尾部（≤200 行）/ argv / 引擎版本。
    stderr 与 argv 由调用方负责脱敏（executor 侧经 ``_redact``），本模块不重复
    脱敏也不打印任何凭据。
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
        "stdout_tail": _cap_stdout_tail([str(ln) for ln in (stdout_tail or [])]),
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
        return path
    except Exception as exc:  # noqa: BLE001 - 落盘失败不阻断任务收口
        log.debug(f"engine_exit artifact persist skipped: {type(exc).__name__}")
        return ""


# 同仓连续 crash 计数：按 (repo, backend) 分桶，exit=0 重置（健康信号）；
# killed 不动计数（平台动作既非崩溃也非恢复）。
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
    except Exception as exc:  # noqa: BLE001 - 指标失败只降级 debug
        log.debug(f"engine_exit metric forward failed: {exc}")


def record_engine_exit(exit_code, *, backend: str = "", repo: str = "",
                       agent_type: str = "", task_id: str = "",
                       session_id: str = "", stderr: str = "",
                       stdout_tail: list | None = None, argv: list | None = None,
                       binary: str = "", label: str = "") -> dict:
    """引擎退出统一收口：分类打点 + 证据落盘 + 空 stderr 告警 + 连续升级。

    exit=0 只重置同仓连续计数（不打点、不落盘）；观测全部 best-effort，
    任何异常都不得影响任务收口。返回 ``{"kind":…, "artifact":…, "escalated":…}``。
    """
    out = {"kind": None, "artifact": "", "escalated": False}
    kind = classify_engine_exit(exit_code)
    if kind is None:
        with _exit_streak_lock:
            _exit_streak.pop((str(repo or ""), str(backend or "")), None)
        return out
    out["kind"] = kind
    stderr_text = str(stderr or "")
    stderr_empty = not stderr_text.strip()
    artifact = ""
    engine_version = cached_engine_version(binary) or ""
    try:
        artifact = write_engine_exit_artifact(
            exit_code, backend=backend, repo=repo, task_id=task_id,
            session_id=session_id, stderr=stderr_text,
            stdout_tail=stdout_tail, argv=argv, binary=binary,
            engine_version=engine_version)
    except Exception as exc:  # noqa: BLE001 - 落盘失败不阻断
        log.debug(f"engine_exit artifact skipped: {exc}")
    out["artifact"] = artifact
    _forward_metric(kind, backend, agent_type, stderr_empty)
    _dims = (f"exit={exit_code} backend={backend or '-'} repo={repo or '-'} "
             f"task_id={task_id or '-'} agent_type={agent_type or '-'} "
             f"session_id={session_id or '-'}")
    _artifact_note = f" artifact={artifact}" if artifact else ""
    if kind == EXIT_KIND_KILLED:
        # 平台 kill（静默续期上限/超时强杀）属正常运维动作：INFO 打点即可，
        # 与 crash 分开计数是本单的核心诉求
        log.info(f"engine_exit_killed: {_dims}{_artifact_note} "
                  f"(platform kill, #6674 scope)")
    else:
        log.warning(f"engine_exit_crash: {_dims}{_artifact_note}")
    if kind == EXIT_KIND_CRASH and stderr_empty:
        # Issue #6743 建议三：exit!=0 且 stderr 为空的"无遗言"死亡单独告警，
        # 保留 session id 便于按 session 复现
        log.warning(f"{ENGINE_EXIT_NO_STDERR_LOG_TAG}: {_dims} "
                    f"stdout_tail_lines={len(stdout_tail or [])} — engine died "
                    f"without last words; reproduce via session {session_id or '-'}")
    escalated = _bump_crash_streak(kind, repo, backend, stderr_empty)
    out["escalated"] = escalated
    return out


def _bump_crash_streak(kind: str, repo: str, backend: str,
                       stderr_empty: bool) -> bool:
    """同仓连续「空 stderr 崩溃」计数与升级（Issue #6743 建议三）。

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


# 启动健康检查缓存：进程内每 binary 只跑一次（Issue #6743 建议四"一次性"）
_startup_check_cache: dict[str, dict] = {}
_startup_cache_lock = threading.Lock()


def engine_startup_health_check(binary: str, *, backend: str = "",
                                 timeout: float | None = None) -> dict:
    """引擎适配层一次性启动健康检查：``<binary> --version``。

    - rc=0 → ok（版本取末个非空行，随退出 artifacts 一并落盘）；
    - rc!=0 / 超时 → fail（调用方提前暴露，不等任务中途崩溃）；
    - 二进制不存在 / 不可执行 → skip（缺失已由 find_cli+Popen 路径负责报错，
      探活不重复判死）；
    - 其它异常（探活机制本身出错）→ unknown，不据此 fail-fast。

    结果按 binary 缓存于进程内；后续调用直接回缓存。
    """
    key = str(binary or "").strip()
    if not key:
        return {"status": "skip", "version": "", "detail": "empty binary"}
    if not (os.path.isfile(key) and os.access(key, os.X_OK)):
        return {"status": "skip", "version": "",
                "detail": "binary not directly executable (resolved via PATH/shell)"}
    with _startup_cache_lock:
        cached = _startup_check_cache.get(key)
        if cached is not None:
            return dict(cached)
    result = _probe_engine_version(key, timeout=timeout)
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
