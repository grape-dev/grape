"""任务行创建/入队失败指标（Issue #6048）：结构化归因 + 连续失败告警。

背景
----
``agent_tasks`` 创建/装配/入队失败时，历史上只有一条 WARNING/ERROR，事件停在
``running`` 由 sweeper 按超时兜底判死，根因永久丢失（窗口内 7 条），且没有可巡检
的失败计数。本模块把创建/入队失败升级为可按 reason 聚合的指标，并对连续失败打
一条结构化 ERROR 告警行（Loki 可检索），两条通道互不依赖。

分层约束（与 ``src/kernel/comment_metrics.py`` / ``cascade_converge_metrics.py``
同口径）：
- kernel 不 import domains（``scripts/check-arch.py`` R1）；
- ``CollectorRegistry`` 由 insight 域持有，这里只定义「可安装收集器」，启动时
  ``install(registry)``；未安装时所有 observe 是 no-op（worker 进程不受影响）；
- reason 限枚举，控制标签基数。
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

FAILED_TOTAL_METRIC = "grape_create_task_failed_total"
CONSECUTIVE_METRIC = "grape_create_task_consecutive_failures"

#: 失败原因（枚举）：插入失败 / 入队失败 / prompt 装配失败 / 派发前 env 注入失败 /
#: 失败收口自身写库失败 / 未知
FAIL_REASONS = (
    "insert_failed", "enqueue_failed", "prompt_failed", "task_env_inject_failed",
    "fail_event_write_failed", "unknown",
)

ALERT_THRESHOLD_ENV = "GRAPE_CREATE_TASK_FAIL_ALERT_THRESHOLD"
# <undecided: 需连续失败告警的运营需求/误报率测量>（docs/issue-6048/pending-values.md）
# 当前 5 为临时工作值，env 可覆盖。
DEFAULT_ALERT_THRESHOLD = 5
ALERT_MAX_THRESHOLD_ENV = "GRAPE_CREATE_TASK_FAIL_ALERT_MAX_THRESHOLD"
# <undecided: 同上，阈值上限需与误报率测量一起定案>（同上登记处）
# 当前 1000 为临时工作值，env 可覆盖。
_MAX_THRESHOLD = 1000

# 脱敏：异常摘要里出现常见凭据形态时替换，避免把 token 带进日志/库。
_SECRET_PATTERNS = (
    re.compile(r"\btk_[A-Za-z0-9._-]+"),
    re.compile(r"\b(?:AK|SK|ak|sk)[=: ]+[A-Za-z0-9/+=._-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"\bgrape_[A-Za-z0-9._-]{8,}"),
)

_LOCK = threading.Lock()
# 连续失败计数带时间窗与容量上限（CS4-22，复用 repo_archive_watch._ALERT_STATE
# 的窗口清理手法）：窗口外计数归零，超容量时淘汰过期条目，防 per-repo 键无界增长。
_STREAK_WINDOW_ENV = "GRAPE_CREATE_TASK_STREAK_WINDOW_SECONDS"
# <undecided: 需仓库基数峰值与连续失败告警时效实测>（docs/issue-6048/pending-values.md）
# 当前 3600.0 为临时工作值，env 可覆盖。
_STREAK_WINDOW_S = 3600.0
_STREAK_STATE_CAP = 4096
_STREAK_STATE_CAP_ENV = "GRAPE_CREATE_TASK_STREAK_STATE_CAP"
# key -> (连续失败次数, 最近一次失败 monotonic 时间戳)
_STREAKS: dict[str, tuple[int, float]] = {}
# 已注册的 registry 及其收集器：[{"registry", "failed", "consecutive"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把创建任务失败指标注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            _inst = {
                "registry": registry,
                "failed": Counter(
                    FAILED_TOTAL_METRIC,
                    "agent_tasks create/enqueue failures by enum reason "
                    "(insert_failed/enqueue_failed/prompt_failed/"
                    "task_env_inject_failed/fail_event_write_failed/unknown).",
                    ["reason"],
                    registry=registry,
                ),
                "consecutive": Gauge(
                    CONSECUTIVE_METRIC,
                    "Consecutive agent_tasks create/enqueue failures per repo "
                    "(reset on success).",
                    ["repo_key"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in FAIL_REASONS else "unknown"


def redact_summary(detail, limit: int = 200) -> str:
    """异常摘要脱敏 + 截断；除凭据形态外不改写内容。"""
    text = str(detail or "").strip()
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


def alert_threshold() -> int:
    """连续失败告警阈值（环境变量可配，缺省 5，夹到 1..上限）。"""
    return max(1, min(_max_threshold(),
                      env_int(ALERT_THRESHOLD_ENV, DEFAULT_ALERT_THRESHOLD)))


def _max_threshold() -> int:
    """阈值上限（环境变量可配，缺省 1000，下限 1）。"""
    return env_int(ALERT_MAX_THRESHOLD_ENV, _MAX_THRESHOLD, minimum=1)


def _streak_window_s() -> float:
    """连续失败计数的时效窗口（秒，env 可覆盖，下限 1.0）。"""
    return env_float(_STREAK_WINDOW_ENV, _STREAK_WINDOW_S, minimum=1.0)


def _streak_state_cap() -> int:
    """连续失败状态表容量上限（env 可覆盖，缺省 4096，下限 16）。"""
    return env_int(_STREAK_STATE_CAP_ENV, _STREAK_STATE_CAP, minimum=16)


def _streak_key(repo_key) -> str:
    return str(repo_key or "").strip() or "unknown"


def observe_failure(reason, repo_key: str = "", threshold: int | None = None) -> dict:
    """记录一次创建/入队失败，返回 {reason, consecutive, threshold, alert}。"""
    r = _norm_reason(reason)
    key = _streak_key(repo_key)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    now = time.monotonic()
    window = _streak_window_s()
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(reason=r).inc()
            except Exception as e:  # pragma: no cover - prometheus 版本差异
                log.debug(f"create_task_metrics: failed counter inc skipped: {e}")
        prev_n, prev_ts = _STREAKS.get(key, (0, now))
        n = prev_n + 1 if now - prev_ts <= window else 1
        _STREAKS[key] = (n, now)
        cap = _streak_state_cap()
        if len(_STREAKS) > cap:
            # 先淘汰窗口外过期键；仍超限则按最旧时间戳强制淘汰至 cap
            # （CS-02：窗口内全新鲜也要淘汰最旧，否则 per-repo 键无界增长）。
            for stale in [k for k, (_c, ts) in _STREAKS.items()
                          if now - ts > window]:
                _STREAKS.pop(stale, None)
            if len(_STREAKS) > cap:
                for oldest in sorted(_STREAKS, key=lambda _k: _STREAKS[_k][1])[
                        : len(_STREAKS) - cap]:
                    _STREAKS.pop(oldest, None)
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(n)
            except Exception as e:  # pragma: no cover - prometheus 版本差异
                log.debug(f"create_task_metrics: consecutive gauge set skipped: {e}")
    return {"reason": r, "consecutive": n, "threshold": thr, "alert": n >= thr}


def observe_success(repo_key: str = "") -> None:
    """一次成功创建/入队 → 该仓库连续失败计数清零。"""
    key = _streak_key(repo_key)
    with _LOCK:
        _STREAKS[key] = (0, time.monotonic())
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(0)
            except Exception as e:  # pragma: no cover - prometheus 版本差异
                log.debug(f"create_task_metrics: consecutive gauge reset skipped: {e}")


def consecutive_failures(repo_key: str = "") -> int:
    """当前连续失败次数（0 = 上次成功、从未失败或已过时效窗口）。"""
    with _LOCK:
        n, ts = _STREAKS.get(_streak_key(repo_key), (0, 0.0))
        if time.monotonic() - ts > _streak_window_s():
            return 0
        return n


def reset_streaks() -> None:
    """清空连续失败计数（测试用）。"""
    with _LOCK:
        _STREAKS.clear()
        for inst in _INSTALLS:
            try:
                inst["consecutive"].clear()
            except Exception as e:  # pragma: no cover - prometheus 版本差异
                log.debug(f"create_task_metrics: consecutive gauge clear skipped: {e}")
