"""推送凭据健康状态指标（Issue #6677）。

背景：一批托管仓的推送 PAT 同时过期/被撤权时，运维面此前只有逐仓 UI 徽标与 INFO 日志，
无法聚合、无法告警——「凭据失效不可见」在指标面仍然不可见。

本模块把每次凭据健康观测变成一条计数：

    grape_credential_health_total{provider, health}

    health = ok / expired / denied / expiring_soon / unknown / other
    provider ≈ 平台卡数量（gitcode / github / gitee ...），有界

用户名 / 登录名 / 令牌值永不进 label（无界基数且敏感）；明细落日志与
`managed_repos.host_status` / `user_credentials.health` 列。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import），口径与
`src/kernel/user_attribution_metrics.py` 一致；收集器由
`src/domains/insight/observability/__init__.py` 启动时 `install(registry)`。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_credential_health_total"

HEALTH_OK = "ok"
HEALTH_EXPIRED = "expired"
HEALTH_DENIED = "denied"
HEALTH_EXPIRING = "expiring_soon"
HEALTH_UNKNOWN = "unknown"
HEALTH_OTHER = "other"

HEALTHS = (HEALTH_OK, HEALTH_EXPIRED, HEALTH_DENIED, HEALTH_EXPIRING,
           HEALTH_UNKNOWN, HEALTH_OTHER)

#: 域侧 (credential_health.py) 用 "valid"，指标侧统一收口到 "ok"——同一健康态
#: 不能落到 other，否则健康序列缺失、告警无法按 health 聚合。
_ALIASES = {"valid": HEALTH_OK}

#: provider / repo label 的长度上界（与库列宽同口径：provider VARCHAR(32)，repo 191）
_LABEL_MAX_LEN = 32
_REPO_LABEL_MAX_LEN = 191

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把凭据健康计数注册进给定 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        for inst in _INSTALLS:
            try:
                if inst["registry"] is registry:
                    return False
            except Exception:  # pragma: no cover
                continue
        try:
            from prometheus_client import Counter
        except ImportError:  # pragma: no cover - 依赖缺失时降级 no-op
            return False
        try:
            counter = Counter(
                METRIC,
                "Push credential health observations (Issue #6677)",
                ("provider", "health"),
                registry=registry,
            )
        except ValueError:  # pragma: no cover - 同名重复注册
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _norm_health(health: Any) -> str:
    h = str(health or "").strip().lower()
    h = _ALIASES.get(h, h)
    return h if h in HEALTHS else HEALTH_OTHER


def _norm_provider(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if not p or len(p) > _LABEL_MAX_LEN or not p.isascii():
        return "other"
    return p


def record(provider: Any = "", health: Any = "") -> None:
    """记一次凭据健康观测（未安装或计数异常时 no-op，绝不影响业务）。"""
    p = _norm_provider(provider)
    h = _norm_health(health)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["counter"].labels(provider=p, health=h).inc()
        except (ValueError, TypeError, AttributeError, RuntimeError) as e:  # pragma: no cover
            log.debug(f"credential_health metric inc skipped: {e}")
