"""发布前一致性断言拦截指标（Issue #4446）：可安装收集器 + 无副作用 observe + 滑动窗口告警。

背景：`release_guard` 的拦截在生产 24h 达 526 次（issues comment 345 / issues update 94 /
pulls 87），但落地面只有 `src/api/git_repo_api.py` 一句 `log.warning("release guard
blocked ...")`——四种因由（target/anchor/title/related）混在同一行里，没有任何计数与
告警，值守只能靠人肉 grep。本模块把「拦截」升级成可按 `branch` 聚合的指标，并给
「短时突增」一条不依赖 Prometheus 的告警通道。

分层约束（与 `src/kernel/comment_metrics.py`、`src/kernel/org_metrics.py` 同口径）：
- kernel 不 import domains（check-arch R1 HARD）；
- `CollectorRegistry` 由 insight 域持有，这里只定义「可安装收集器」，由
  `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`，
  未安装时所有 observe 是 no-op；
- 一个进程可以注册进多个 registry（各测试 new 一个），observe 对**所有已注册**的
  收集器同步计数，互不影响；
- 突增告警不依赖 Prometheus：worker 进程不暴露 /metrics，因此达阈值时同时打一条
  ERROR 结构化日志 `RELEASE_GUARD_ALERT`（Loki 可检索），两条通道都不断。
- Issue #6690：告警按 `(branch, operation_key)` 分桶去重——同一分桶一个窗口内最多
  一条 ERROR（计数作字段），窗口不区分 operation 的全局单窗口会让一处噪音操作
  污染全局、其他 operation 连带报警。

branch 限枚举（控制标签基数）：target / anchor / title / related，未知一律 other。
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

BRANCHES = ("target", "anchor", "title", "related")
OTHER_BRANCH = "other"

BLOCKED_TOTAL_METRIC = "grape_release_guard_blocked_total"

# fail-open 计数（Issue #6811）：任务 Issue 查询失败导致跨单写守卫静默放行时累加。
# 按 backend 限枚举打标签，控制基数；session_key 只留在进程内计数，不进指标标签。
FAIL_OPEN_TOTAL_METRIC = "grape_release_guard_fail_open_total"
FAIL_OPEN_BACKENDS = ("mysql", "sqlite", "unknown")

# 突增告警：默认 15 分钟窗口内 >20 次（Issue #4446 spec 口径），夹到 1..100000 防误配
ALERT_THRESHOLD_ENV = "GRAPE_RELEASE_GUARD_ALERT_THRESHOLD"
DEFAULT_ALERT_THRESHOLD = 20


def _env_window_seconds() -> float:
    """告警滑动窗口秒（`GRAPE_RELEASE_GUARD_ALERT_WINDOW_S`，默认 900）。"""
    try:
        v = float(os.environ.get("GRAPE_RELEASE_GUARD_ALERT_WINDOW_S", "900") or 900)
        return v if v > 0 else 900.0
    except (TypeError, ValueError):
        return 900.0


DEFAULT_WINDOW_SECONDS = _env_window_seconds()
_MAX_THRESHOLD = 100000

_ALERT_LOG_TAG = "RELEASE_GUARD_ALERT"

_LOCK = threading.Lock()
# 已注册的 registry 及其收集器：[{"registry", "blocked"}]
_INSTALLS: list[dict] = []
# 滑动窗口：进程内最近 WINDOW 秒的拦截时间戳（monotonic），用于 window_count 汇总
_WINDOW: deque = deque()
# 每个 branch 的窗口内计数（便于日志/测试直接读取，不依赖 Prometheus 抓取）
_BRANCH_WINDOW: dict[str, int] = {}
# fail-open 进程内计数（按 backend）；指标未安装时也可读取，便于测试/诊断。
_FAIL_OPEN_COUNTS: dict[str, int] = {}
# 告警去重状态（Issue #6690）：键 (branch, operation_key) → {"events": deque, "alerted": bool}。
# 同一窗口内首次越阈发一条 ERROR，后续拦截每次以 INFO 记一条（仅降级、不采样）；
# 键的事件全部出窗后状态随之清除，窗口滚动后可再次告警。
_KEY_WINDOWS: dict[tuple[str, str], dict] = {}


def _operation_key(operation_kind: str, operation: str) -> str:
    """告警分桶键（Issue #6690）：优先结构化 operation_kind，缺省由 operation 前缀归一。"""
    kind = (operation_kind or "").strip()
    if kind:
        return kind
    text = (operation or "").strip()
    head = text.split("#", 1)[0].strip() if text else ""
    return "_".join(head.split()) if head else ""


def install(registry: Any) -> bool:
    """把拦截指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False（不重复建收集器）。
    注册失败（重名等）只降级为 no-op，不影响写主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "blocked": Counter(
                    BLOCKED_TOTAL_METRIC,
                    "Pre-release issue consistency rejections by branch "
                    "(target/anchor/title/related).",
                    ["branch"],
                    registry=registry,
                ),
                "fail_open": Counter(
                    FAIL_OPEN_TOTAL_METRIC,
                    "Release guard task-issue lookup fail-open events by backend.",
                    ["backend"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_branch(branch) -> str:
    b = (branch or "").strip().lower()
    return b if b in BRANCHES else OTHER_BRANCH


def _norm_fail_open_backend(backend) -> str:
    b = (backend or "").strip().lower()
    return b if b in FAIL_OPEN_BACKENDS else "unknown"


def observe_fail_open(backend) -> int:
    """记录一次 fail-open（守卫降级），返回该 backend 的进程内累计计数。

    计数写所有已安装 registry；未安装时只累加进程内计数。按 backend 限枚举打标签，
    不含 session_key，避免标签基数随会话数膨胀。
    """
    b = _norm_fail_open_backend(backend)
    with _LOCK:
        _FAIL_OPEN_COUNTS[b] = _FAIL_OPEN_COUNTS.get(b, 0) + 1
        n = _FAIL_OPEN_COUNTS[b]
        for inst in _INSTALLS:
            inst["fail_open"].labels(backend=b).inc()
    return n


def fail_open_count(backend=None) -> int:
    """进程内 fail-open 累计计数；给 backend 时只该 backend 的计数。"""
    with _LOCK:
        if backend is None:
            return sum(_FAIL_OPEN_COUNTS.values())
        return _FAIL_OPEN_COUNTS.get(_norm_fail_open_backend(backend), 0)


def alert_threshold() -> int:
    """突增告警阈值（环境变量可配，缺省 20，夹到 1..100000）。"""
    raw = os.environ.get(ALERT_THRESHOLD_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ALERT_THRESHOLD
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ALERT_THRESHOLD
    return max(1, min(_MAX_THRESHOLD, v))


def _prune(now: float) -> None:
    """丢弃窗口外的时间戳（调用方持锁）。"""
    while _WINDOW and now - _WINDOW[0] > DEFAULT_WINDOW_SECONDS:
        _WINDOW.popleft()


def observe_blocked(branch, operation: str = "", operation_kind: str = "",
                    target_ident: str = "", threshold: int | None = None) -> dict:
    """记录一次拦截，返回 {branch, operation_key, window_count, threshold, alert}。

    计数写所有已安装 registry；滑动窗口按 (branch, operation_key) 分桶（Issue #6690：
    进程级单窗口会让一处噪音操作污染全局，其他 operation 连带报警）。同桶首次越阈
    打一条 `RELEASE_GUARD_ALERT` ERROR（计数作字段），同窗口后续拦截仅以 INFO 采样
    更新计数，不再重复 ERROR；窗口滚动后分桶状态清零、可再次告警。
    """
    b = _norm_branch(branch)
    op_key = _operation_key(operation_kind, operation)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    now = time.monotonic()
    emitted = False
    with _LOCK:
        for inst in _INSTALLS:
            inst["blocked"].labels(branch=b).inc()
        _prune(now)
        _WINDOW.append(now)
        _BRANCH_WINDOW[b] = _BRANCH_WINDOW.get(b, 0) + 1
        bucket = _KEY_WINDOWS.setdefault((b, op_key), {"events": deque(), "alerted": False})
        events = bucket["events"]
        while events and now - events[0] > DEFAULT_WINDOW_SECONDS:
            events.popleft()
        if not events and bucket["alerted"]:
            bucket["alerted"] = False  # 分桶事件已全部出窗：窗口滚动，去重状态清零
        events.append(now)
        n = len(events)
        emitted = n > thr and not bucket["alerted"]
        if emitted:
            bucket["alerted"] = True
    result = {"branch": b, "operation_key": op_key, "window_count": n,
              "threshold": thr, "alert": emitted}
    if emitted:
        try:
            from src.kernel.config import log

            log.error(
                f"{_ALERT_LOG_TAG} release guard blocked {n} times in "
                f"{DEFAULT_WINDOW_SECONDS}s (threshold>{thr}) "
                f"branch={b} operation_key={op_key or '-'} "
                f"operation={operation or '-'} target_ident={target_ident or '-'} "
                f"window_count={n}"
            )
        except Exception:  # pragma: no cover - 日志不可用不得影响主流程
            pass
    elif n > thr:
        try:
            from src.kernel.config import log

            log.info(
                f"{_ALERT_LOG_TAG} release guard blocked {n} times in "
                f"{DEFAULT_WINDOW_SECONDS}s (threshold>{thr}) "
                f"branch={b} operation_key={op_key or '-'} "
                f"operation={operation or '-'} target_ident={target_ident or '-'} "
                f"window_count={n} (deduped: alert already raised this window)"
            )
        except Exception:  # pragma: no cover - 日志不可用不得影响主流程
            pass
    return result


def window_count(branch=None) -> int:
    """当前窗口内累计拦截次数；给 branch 时只该 branch 的窗口内计数。"""
    now = time.monotonic()
    with _LOCK:
        _prune(now)
        if branch is None:
            return len(_WINDOW)
        return _BRANCH_WINDOW.get(_norm_branch(branch), 0)


def reset_window() -> None:
    """清空滑动窗口与分 branch/operation 计数（测试与运维复位用）。"""
    with _LOCK:
        _WINDOW.clear()
        _BRANCH_WINDOW.clear()
        _KEY_WINDOWS.clear()
        _FAIL_OPEN_COUNTS.clear()


def reset_installs() -> None:
    """移除已注册的收集器（仅测试用；生产进程只 install 一次）。"""
    with _LOCK:
        _INSTALLS.clear()