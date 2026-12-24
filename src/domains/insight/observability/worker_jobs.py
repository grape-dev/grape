from __future__ import annotations

import logging

from src.kernel import sandbox_worker_metrics as _metrics

log = logging.getLogger("devops-bot")


def install(registry) -> None:
    _metrics.install(registry)


def collect_sandbox_worker_job_metrics() -> None:
    try:
        from src.domains.mgmt.public import refresh_sandbox_worker_job_gauges
    except Exception as e:
        log.debug(f"sandbox worker job metrics collector skipped: "
                  f"{type(e).__name__}: {e}")
        return
    try:
        refresh_sandbox_worker_job_gauges()
    except Exception as e:
        log.debug(f"sandbox worker job metrics refresh skipped: "
                  f"{type(e).__name__}: {e}")


__all__ = ["collect_sandbox_worker_job_metrics", "install"]
