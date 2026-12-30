from __future__ import annotations

from src.kernel import agentsphere_metrics as _metrics


def install(registry) -> None:
    _metrics.install(registry)


__all__ = ["install"]
