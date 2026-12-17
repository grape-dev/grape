"""PAT 403 → 同用户 OAuth 回落指标（Issue #7347，架构守护 A13）。

背景：回落是**静默兜底**——命中时错误码不变、换一条凭据再打一次上游、成功即把 403 吞成
200。此前只有一行 WARNING 与一条 `credential_usage_log` 审计行：

- 审计行走异步队列且「洪峰丢最旧（审计可容忍）」，`credential_id` 恒为空串，只能到用户级；
- 既有 `grape_credential_health_total` 由托管仓推送凭据的健康回流写入，vcs 读路径的用户
  403 根本不进该计数器。

于是「这条兜底是否真的在生效 / 命中率多少 / 失败率是否上升」在 `/metrics` 上不可见，
也就无从设置告警、无从判断何时可以安全关闭 `GRAPE_PAT_403_OAUTH_FALLBACK`。

本模块把每次回落尝试变成一条计数：

    grape_pat_403_oauth_fallback_total{outcome}

    outcome = ok / failed（有界；用户名、令牌、仓库键一律不进 label）

明细仍落日志与 `credential_usage_log`（含 user_id / repo_key）。install 前全部 no-op
（worker 包不带 prometheus_client 也能 import），口径与
`src/kernel/credential_health_metrics.py` 一致；收集器由
`src/domains/insight/observability/__init__.py` 启动时 `install(registry)`。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_pat_403_oauth_fallback_total"

OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"

OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把回落计数注册进给定 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        # 幂等判定只是字典取值 + 身份比较，不会抛；此前的 try/except 属 over-guard，
        # 会把异常吞成 continue，且触发仓库静默 except 棘轮（架构守护 F2）。
        if any(inst.get("registry") is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
        except Exception as e:  # noqa: BLE001 - 无 prometheus_client 时保持 no-op
            log.debug(f"pat_fallback_metrics: prometheus_client unavailable: {e}")
            return False
        try:
            counter = Counter(
                METRIC,
                "PAT 403 -> same-user OAuth fallback attempts (Issue #7347)",
                ("outcome",),
                registry=registry,
            )
        except ValueError as e:
            # 同进程重复注册同名 collector（测试里多次 install 不同 registry 之外的场景）
            log.debug(f"pat_fallback_metrics: register skipped: {e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def record(outcome: str) -> bool:
    """记一次回落尝试（ok/failed）。未 install 或取值非法时 no-op 返回 False。"""
    _outcome = str(outcome or "").strip().lower()
    if _outcome not in OUTCOMES:
        return False
    with _LOCK:
        installs = list(_INSTALLS)
    if not installs:
        return False
    _hit = False
    for inst in installs:
        try:
            inst["counter"].labels(outcome=_outcome).inc()
            _hit = True
        except Exception as e:  # noqa: BLE001 - 指标失败绝不阻断业务
            log.debug(f"pat_fallback_metrics: record failed: {e}")
    return _hit
