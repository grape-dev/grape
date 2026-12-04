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
from typing import Any

FAILED_TOTAL_METRIC = "grape_create_task_failed_total"
CONSECUTIVE_METRIC = "grape_create_task_consecutive_failures"

#: 失败原因（枚举）：插入失败 / 入队失败 / prompt 装配失败 / 失败收口自身写库失败 / 未知
FAIL_REASONS = (
    "insert_failed", "enqueue_failed", "prompt_failed",
    "fail_event_write_failed", "unknown",
)

ALERT_THRESHOLD_ENV = "GRAPE_CREATE_TASK_FAIL_ALERT_THRESHOLD"
DEFAULT_ALERT_THRESHOLD = 5
_MAX_THRESHOLD = 1000

# 脱敏：异常摘要里出现常见凭据形态时替换，避免把 token 带进日志/库。
_SECRET_PATTERNS = (
    re.compile(r"\btk_[A-Za-z0-9._-]+"),
    re.compile(r"\b(?:AK|SK|ak|sk)[=: ]+[A-Za-z0-9/+=._-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"\bgrape_[A-Za-z0-9._-]{8,}"),
)

_LOCK = threading.Lock()
# 已注册的 registry 及其收集器：[{"registry", "failed", "consecutive"}]
_INSTALLS: list[dict] = []
_STREAKS: dict[str, int] = {}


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
                    "fail_event_write_failed/unknown).",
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


def classify_reason(detail, default: str = "unknown") -> str:
    """按异常文本归到枚举 reason（未知一律精确 default）。"""
    text = str(detail or "")
    low = text.lower()
    if "prompt" in low:
        return "prompt_failed"
    if "enqueue" in low or "入队" in text:
        return "enqueue_failed"
    if "insert" in low:
        return "insert_failed"
    return _norm_reason(default)


def redact_summary(detail, limit: int = 200) -> str:
    """异常摘要脱敏 + 截断；除凭据形态外不改写内容。"""
    text = str(detail or "").strip()
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


def alert_threshold() -> int:
    """连续失败告警阈值（环境变量可配，缺省 5，夹到 1..1000）。"""
    raw = os.environ.get(ALERT_THRESHOLD_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ALERT_THRESHOLD
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ALERT_THRESHOLD
    return max(1, min(_MAX_THRESHOLD, v))


def _streak_key(repo_key) -> str:
    return str(repo_key or "").strip() or "unknown"


def observe_failure(reason, repo_key: str = "", threshold: int | None = None) -> dict:
    """记录一次创建/入队失败，返回 {reason, consecutive, threshold, alert}。"""
    r = _norm_reason(reason)
    key = _streak_key(repo_key)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(reason=r).inc()
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
        n = _STREAKS.get(key, 0) + 1
        _STREAKS[key] = n
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(n)
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
    return {"reason": r, "consecutive": n, "threshold": thr, "alert": n >= thr}


def observe_success(repo_key: str = "") -> None:
    """一次成功创建/入队 → 该仓库连续失败计数清零。"""
    key = _streak_key(repo_key)
    with _LOCK:
        _STREAKS[key] = 0
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(0)
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass


def consecutive_failures(repo_key: str = "") -> int:
    """当前连续失败次数（0 = 上次成功或从未失败）。"""
    with _LOCK:
        return _STREAKS.get(_streak_key(repo_key), 0)


def reset_streaks() -> None:
    """清空连续失败计数（测试用）。"""
    with _LOCK:
        _STREAKS.clear()
        for inst in _INSTALLS:
            try:
                inst["consecutive"].clear()
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass