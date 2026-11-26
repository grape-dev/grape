"""建单前置查重失败指标（Issue #4450）：可安装收集器 + 无副作用 observe。

背景：`POST /api/issues/{owner}/{repo}` 的前置查重把上游 403/超时全部折叠成
502 并硬阻断建单（24h 4 次建单 502、上游 GitCode 403 66 次），且当时只有
2 条 ERROR 访问日志、无告警。#4450 把查重失败升级为可按 code 聚合的指标：
- 401/403 → 凭据问题（403 修复后按语义码返回，不再 502）；
- 429 → 上游限流；
- 5xx / nocode → 上游不可用（降级建单 dedup_skipped，但失败事实仍要计数）；
- 4xx → 其它客户端错误（控基数兜底枚举）。

分层约束（与 `src/kernel/comment_metrics.py` 同口径）：
- kernel 不 import domains（check-arch R1 HARD）；
- `CollectorRegistry` 由 insight 域持有，这里只定义「可安装收集器」，
  由 `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`，
  未安装时所有 observe 是 no-op；
- 一个进程可以注册进多个 registry，observe 对**所有已注册**收集器同步计数。

code 限枚举（控制标签基数）：401 / 403 / 429 / 4xx / 5xx / nocode
（Spec `issue_create_dedup_failed{code=401|403|429|5xx|nocode}`，另加 `4xx`
兜底枚举避免零散码涨基数）。
"""
from __future__ import annotations

import threading
from typing import Any

# 指标导出名：grape_ 前缀 + _total 后缀（Prometheus Counter 规范，与仓内
# grape_webhook_token_mismatch_total 等一致）；Grafana 查询
# `grape_issue_create_dedup_failed_total{code="403"}`。
DEDUP_FAILED_METRIC = "grape_issue_create_dedup_failed_total"

# code 标签枚举（控基数）：401/403/429 单列（各有独立处置文案），
# 5xx 折叠、4xx 兜底、nocode = 超时/网络等非 HTTP 故障。
DEDUP_FAIL_CODES = ("401", "403", "429", "4xx", "5xx", "nocode")

_LOCK = threading.Lock()
# 已注册的 registry 及其 Counter：[{"registry", "failed"}]
_INSTALLS: list[dict] = []


def normalize_dedup_fail_code(code) -> str:
    """上游 HTTP 状态码（0/None = 无码）→ 指标 code 标签（枚举外一律兜底）。"""
    try:
        c = int(code or 0)
    except (TypeError, ValueError):
        c = 0
    if c == 401:
        return "401"
    if c == 403:
        return "403"
    if c == 429:
        return "429"
    if 500 <= c < 600:
        return "5xx"
    if 400 <= c < 500:
        return "4xx"
    return "nocode"


def install(registry: Any) -> bool:
    """把查重失败 Counter 注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False；
    注册失败（重名等）只降级为 no-op，不影响建单主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "failed": Counter(
                    DEDUP_FAILED_METRIC,
                    "Issue-create preflight dedup probe failures by upstream code "
                    "(401/403/429/4xx/5xx/nocode).",
                    ["code"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def observe_dedup_failed(code) -> str:
    """记录一次查重探针失败（按归一后的 code 标签计数），返回归一标签。

    计数口径：**按探针失败次数**——一次请求最多计 2 次（初探失败 + 退避重试
    仍失败）；降级建单（dedup_skipped）也是一次已发生的探针失败，照计。
    未安装收集器时 no-op（worker 包不带 prometheus_client）。
    """
    label = normalize_dedup_fail_code(code)
    with _LOCK:
        for inst in _INSTALLS:
            inst["failed"].labels(code=label).inc()
    return label
