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

#: 逻辑请求口径：同一令牌对象（= 一次调用链，如一次全量翻页）最多 +1。
#: 翻页会让 METRIC 按 HTTP 次数放大，告警必须挂这一条，否则「5 次/10m」会被
#: 单个用户的 3 页评论凑满（业界把这叫 attempt amplification：attempt 与
#: logical call 是两层指标，见 OpenTelemetry http.request.resend_count）。
REQUEST_METRIC = "grape_pat_403_oauth_fallback_request_total"

OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
#: 403 + 令牌是 PAT + 有备用令牌，但上游报文不像「匿名」→ 不重试。
#: 上游改文案时该序列会涨而 ok/failed 不动，是判据漂移的唯一信号。
OUTCOME_UNMATCHED = "unmatched"

OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED, OUTCOME_UNMATCHED)
REQUEST_OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED)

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
            request_counter = Counter(
                REQUEST_METRIC,
                "PAT 403 -> OAuth fallback per logical request (Issue #7347)",
                ("outcome",),
                registry=registry,
            )
        except ValueError as e:
            # 同进程重复注册同名 collector（测试里多次 install 不同 registry 之外的场景）
            log.debug(f"pat_fallback_metrics: register skipped: {e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter,
                          "request_counter": request_counter})
        return True


def _inc(field: str, outcome: str) -> bool:
    """把一次观测打到指定计数器；未 install 或取值非法时 no-op。"""
    with _LOCK:
        installs = list(_INSTALLS)
    if not installs:
        return False
    _hit = False
    for inst in installs:
        try:
            inst[field].labels(outcome=outcome).inc()
            _hit = True
        except Exception as e:  # noqa: BLE001 - 指标失败绝不阻断业务
            log.debug(f"pat_fallback_metrics: record failed: {e}")
    return _hit


def record(outcome: str) -> bool:
    """记一次回落尝试（ok/failed/unmatched）。attempt 口径，一次 HTTP 回落 +1。"""
    _outcome = str(outcome or "").strip().lower()
    if _outcome not in OUTCOMES:
        return False
    return _inc("counter", _outcome)


def record_request(outcome: str) -> bool:
    """记一次「受影响的逻辑请求」（ok/failed）。同一令牌对象只应调一次。"""
    _outcome = str(outcome or "").strip().lower()
    if _outcome not in REQUEST_OUTCOMES:
        return False
    return _inc("request_counter", _outcome)
