"""observability 节点序列共用 helper（host 维度 gauge 的时效判定与摘序列）。

Issue #5370 第 5 轮 QA CS1-14/CS1-20：tmp_usage（#4445）与 codearts_tasks（#5370）
各自实现了一份「失联 host 判定 + labeled child 摘除」，且后者跨模块调用了前者的
私有函数——tmp_usage 内部改动（如时效阈值来源）会隐式改变 codearts 告警口径。
收敛为本模块单一真源，两处引用同一来源。

- ``node_metric_stale_seconds()``：节点指标时效窗（秒），``GRAPE_NODE_TMP_STALE_SECONDS``
  可调（沿用 #4445 的既有环境变量名，默认 3600 = worker 心跳间隔的 12~60 倍）。
- ``last_seen_stale(raw)``：``last_seen_at`` 是否超窗（解析不出来的值不判过期）。
- ``drop_node_series(gauges, host)``：把某 host 的序列从 registry 摘掉（不存在/无
  ``remove`` 时静默）——prometheus_client 的 labeled child 一旦 ``labels()`` 就常驻，
  ``value=0`` 与「序列不存在」在 PromQL 上语义不同（前者继续参与比较并钉住告警的
  ``for:``）。no-op 桩（worker 包）没有 ``remove``，故一律吞异常。

采样路径所有异常吞掉，埋点绝不拖垮 /metrics。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone


def node_metric_stale_seconds() -> float:
    """节点指标时效窗（秒）：``last_seen_at`` 超窗的 host 不再暴露序列。

    只过滤 ``status != 'revoked'`` 时，worker 下线/失联后 gauge 会保留最后值——
    一台曾经 92% 的节点会**永久**触发 ``GrapeWorkerTmpUsageCritical``（``for: 5m``
    对静态值无效）。默认 1h（worker 心跳间隔的 12~60 倍），
    ``GRAPE_NODE_TMP_STALE_SECONDS`` 可调。
    """
    try:
        v = float(os.environ.get("GRAPE_NODE_TMP_STALE_SECONDS", "3600") or 3600)
        return v if v > 0 else 3600.0
    except (TypeError, ValueError):
        return 3600.0


def last_seen_stale(raw) -> bool:
    """``last_seen_at`` 是否超出时效窗（解析不出来的值不判过期，保持原行为）。"""
    try:
        _s = str(raw or "").strip().replace("Z", "+00:00")
        if not _s:
            return False
        dt = datetime.fromisoformat(_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return False
    return age > node_metric_stale_seconds()


def drop_node_series(gauges, host: str) -> None:
    """把某 host 在 ``gauges``（可迭代）里的序列摘掉（不存在时静默）。"""
    for _gauge in gauges:
        _remove = getattr(_gauge, "remove", None)
        if _remove is None:
            continue
        try:
            _remove(host)
        except Exception:
            continue
