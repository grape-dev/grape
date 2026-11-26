"""runs 端点与 PR 审查去重守卫指标（Issue #4362/#4385，架构闸 B-4）。

背景：`GET /api/runs/{run_id}` 反查端点与 `claim_pr_review_dedupe_guard`
原子抢占此前只有日志（失败 WARNING、成功零记录），线上 4xx/5xx 率与
去重命中/误杀率无面板（架构守护 B-4 finding）。

本模块提供两个计数器（收集器定义在 kernel：kernel 不依赖 domains，由
insight 域的 registry 调 ``install(registry)`` 注入，口径与
``src/kernel/claim_metrics.py`` / ``src/kernel/webhook_metrics.py`` 一致）：

    grape_runs_status_total{outcome}      Counter  runs 反查结果
                                            （200 / run_not_found / repo_forbidden /
                                             lookup_error）
    grape_pr_review_dedupe_total{outcome} Counter  去重守卫抢占结果
                                            （claimed / duplicate_hit / steal_failed /
                                             error）

标签基数有界：``outcome`` 取自固定枚举。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_RUNS: Any = None
_DEDUPE: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把 runs/dedupe 指标注册到 prometheus_client CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换一个 registry（测试里常见）则重新绑定，避免旧 registry 的计数继续被读到
    （与 ``claim_metrics.install`` 同口径）。
    """
    global _RUNS, _DEDUPE, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _RUNS is not None:
        return
    try:
        _new_runs = Counter(
            "grape_runs_status_total",
            "GET /api/runs/{run_id} outcomes (Issue #4362).",
            ["outcome"],
            registry=registry,
        )
        _new_dedupe = Counter(
            "grape_pr_review_dedupe_total",
            "PR review fan-out dedupe guard claim outcomes (Issue #4385).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _RUNS, _DEDUPE, _INSTALL_REGISTRY = _new_runs, _new_dedupe, registry


def runs_inc(outcome: str, n: int = 1) -> None:
    """runs 反查计数（install 前 no-op）。"""
    if _RUNS is not None:
        try:
            _RUNS.labels(outcome=outcome).inc(n)
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass


def dedupe_inc(outcome: str, n: int = 1) -> None:
    """去重守卫计数（install 前 no-op）。"""
    if _DEDUPE is not None:
        try:
            _DEDUPE.labels(outcome=outcome).inc(n)
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass
