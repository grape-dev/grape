"""Worker 拉取式管理任务（§10.23）与 Provider 凭据校验的可观测性接线。

收集器定义在 ``src.kernel.sandbox_worker_metrics``（kernel 不依赖 domains；
mgmt 业务代码只调 ``record_*``，install 前为 no-op，worker 包不带
prometheus_client 也能 import）。本模块只做两件事：

1. ``install(registry)``：把 kernel 收集器注册进 observability 的 registry；
2. ``collect_sandbox_worker_job_metrics()``：抓取时用 DB 现算队列积压与过期
   租约。只在 enqueue/claim 时刷新的 gauge 会在队列排空后停在旧深度（假积压），
   所以必须有一个抓取侧刷新点，且按 job_type 显式归零。

采样异常一律吞掉：/metrics 绝不能因为一次 DB 抖动而 500。
"""
from __future__ import annotations

import logging

from src.kernel import sandbox_worker_metrics as _metrics

log = logging.getLogger("devops-bot")


def install(registry) -> None:
    """注册 worker job / provider 校验指标（委托 kernel，幂等）。"""
    _metrics.install(registry)


def collect_sandbox_worker_job_metrics() -> None:
    """抓取时刷新队列深度 / 过期租约 gauge（缺表或 DB 抖动时跳过）。"""
    try:
        from src.domains.mgmt.public import refresh_sandbox_worker_job_gauges
    except Exception as e:  # noqa: BLE001 - worker 包路径没有 mgmt
        log.debug(f"sandbox worker job metrics collector skipped: "
                  f"{type(e).__name__}: {e}")
        return
    try:
        refresh_sandbox_worker_job_gauges()
    except Exception as e:  # noqa: BLE001 - 采样异常不得拖垮 /metrics
        log.debug(f"sandbox worker job metrics refresh skipped: "
                  f"{type(e).__name__}: {e}")


__all__ = ["collect_sandbox_worker_job_metrics", "install"]