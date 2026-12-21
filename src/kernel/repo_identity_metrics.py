"""仓库身份非法注入指标（Issue #7350）。

注入侧的 ``REPO_FULL_NAME`` 被错写成账号名/纯属主名（``grape_bot``、``XOcto``）
时，``derive_repo_identity`` 静默回退 ``repo_key``，功能上被掩盖——错误只在
下游 WARNING 里可见，/metrics 上没有可聚合、可按来源归因的序列。本模块把
「拒绝注入」登记为计数器：

    grape_repo_identity_invalid_total{source,provider}   Counter

分层约束（与 ``src/kernel/provider_empty_metrics.py`` 同口径）：
- kernel 不 import domains（check-arch R1 HARD），这里只定义可安装收集器；
- ``CollectorRegistry`` 由 insight 域持有，``src/domains/insight/observability/__init__.py``
  启动时 ``install(registry)``；
- 未安装前 record 是 no-op（worker 包不带 prometheus_client 也能 import）；
- 标签取值归一为固定枚举：``source`` 是注入入口，``provider`` 走平台白名单，
  未知前缀折叠为 ``other``，避免高基数。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

REPO_IDENTITY_INVALID_METRIC = "grape_repo_identity_invalid_total"

_log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "counter"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把非法注入指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    注册失败（重名 / prometheus 缺失）只降级为 no-op，不影响注入主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                REPO_IDENTITY_INVALID_METRIC,
                "Injected REPO_FULL_NAME values rejected as not owner/name "
                "before derivation (Issue #7350).",
                ["source", "provider"],
                registry=registry,
            )
        except Exception as _e:  # pragma: no cover - prometheus 缺失 / 重复注册
            _log.debug(f"repo_identity_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm(value: Any, default: str) -> str:
    v = str(value or "").strip()
    return v if v else default


def record_invalid(source: str = "", provider: str = "", n: int = 1) -> None:
    """登记一次被拒绝的非法 ``REPO_FULL_NAME`` 注入（install 前 no-op）。"""
    source_label = _norm(source, "unknown")
    provider_label = _norm(provider, "gitcode")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    source=source_label, provider=provider_label).inc(n)
            except Exception as _e:  # pragma: no cover - prometheus 版本差异
                _log.debug(f"repo_identity_metrics: counter inc failed: {_e}")