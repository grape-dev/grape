"""通知降级事实：把未送达的通知落到 Issue 时间线并计入指标。

降级事实属于 ``runtime_blocked`` 系统留痕族，payload 携带 issue_number、user_id、
reason 与 kind，供按 Issue 与用户定位；同一 Issue 在聚合窗口内的同因降级复用已有
时间线事件。它只记录事实，不改变通知投递路径；留痕或指标失败不阻断调用方。
"""

from __future__ import annotations

import hashlib
import os
import time

from src.kernel.config import log
from src.kernel.profiling import feature_profile
from src.kernel.user_ids import norm_uid

NOTIFY_DEGRADED_EVENT_TYPE = "runtime_blocked"
NOTIFY_DEGRADED_KIND_AWAITING_INPUT = "awaiting_input"

REASON_NO_IM_TARGET = "no_im_target"
REASON_NO_USER = "no_user"
REASON_SEND_FAILED = "send_failed"
REASON_TARGET_RESOLUTION_ERROR = "target_resolution_error"
REASON_PREF_OFF = "pref_off"

_REASON_LABELS = {
    REASON_NO_IM_TARGET: "无 IM 推送目标",
    REASON_NO_USER: "无归属用户",
    REASON_SEND_FAILED: "发送失败",
    REASON_TARGET_RESOLUTION_ERROR: "目标解析失败",
    REASON_PREF_OFF: "已按通知设置静音",
}

# 同 Issue + 原因 + kind 在窗口内聚合为同一条时间线事件。
# B2 Critical：无硬编码默认值——env 未设时为 None（禁用聚合，每条降级独立落库）。
# 生产部署必须设置 NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS（见 docs/issue-7665/pending-values.md）。
_env_dedupe = os.environ.get("NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS")
try:
    NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS = (
        int(_env_dedupe) if _env_dedupe and _env_dedupe.strip() else None
    )
except (ValueError, TypeError):
    NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS = None

# B2 Critical：无硬编码默认值——env 未设时为 None（不截断）。
# 生产部署必须设置 NOTIFY_DEGRADED_SUMMARY_MAX_CHARS（见 docs/issue-7665/pending-values.md）。
_env_summary_max = os.environ.get("NOTIFY_DEGRADED_SUMMARY_MAX_CHARS")
_raw_summary_max = _env_summary_max.strip() if _env_summary_max else ""
if _raw_summary_max and _raw_summary_max.isdigit() and int(_raw_summary_max) > 0:
    _NOTIFY_SUMMARY_MAX_CHARS = int(_raw_summary_max)
else:
    if _raw_summary_max:
        log.warning(f"notify_degraded: NOTIFY_DEGRADED_SUMMARY_MAX_CHARS invalid value "
                    f"{_raw_summary_max!r}, ignoring (expected positive integer)")
    _NOTIFY_SUMMARY_MAX_CHARS = None

try:
    from src.domains.insight.observability import Counter, Gauge, Histogram, registry

    _NOTIFY_DEGRADED = Counter(
        "grape_notify_degraded_total",
        "Notifications dropped or failed to reach the recipient (Issue #7665).",
        ["reason", "kind"],
        registry=registry,
    )
    _NOTIFY_OUTCOME = Counter(
        "grape_notify_outcome_total",
        "Notify enqueue outcome by state (queued/no_target/no_user/send_failed) (Issue #7665).",
        ["state", "kind"],
        registry=registry,
    )
    _NOTIFY_DELIVERABLE = Gauge(
        "grape_notify_deliverable_targets",
        "Deliverable target count for last notify enqueue attempt (Issue #7665).",
        ["kind"],
        registry=registry,
    )
    _NOTIFY_DEGRADED_LATENCY = Histogram(
        "grape_notify_degraded_record_seconds",
        "Time to record a notify degradation event (Issue #7665).",
        ["reason"],
        registry=registry,
    )
except Exception:  # pragma: no cover - metrics unavailable in minimal deployments
    _NOTIFY_DEGRADED = None
    _NOTIFY_OUTCOME = None
    _NOTIFY_DELIVERABLE = None
    _NOTIFY_DEGRADED_LATENCY = None


def _notify_span(name: str, **attrs):
    """OpenTelemetry span context for notify degradation paths (best-effort)."""
    try:
        from opentelemetry import trace as _otel_trace
        _tracer = _otel_trace.get_tracer("grape.notify")
        return _tracer.start_as_current_span(name, attributes=attrs)
    except Exception:
        import contextlib
        return contextlib.nullcontext()


def _metric(reason: str, kind: str) -> None:
    if _NOTIFY_DEGRADED is None:
        return
    try:
        _NOTIFY_DEGRADED.labels(reason=reason or REASON_SEND_FAILED,
                                kind=kind or NOTIFY_DEGRADED_KIND_AWAITING_INPUT).inc()
    except Exception as e:  # noqa: BLE001 - 指标失败不阻断留痕
        log.debug("notify degraded metric skipped reason=%s: %s", reason, e)


def record_notify_outcome(state: str, kind: str, deliverable: int = 0) -> None:
    """Record a notify enqueue outcome metric (Issue #7665).

    Called from ``enqueue_user_notify_outcome`` for every return path so
    Grafana can track queued vs degraded ratios by kind.
    """
    if _NOTIFY_OUTCOME is None:
        return
    with _notify_span("notify.outcome", state=state or "unknown", kind=kind or "unknown"):
        try:
            _k = kind or "unknown"
            _NOTIFY_OUTCOME.labels(state=state or "unknown", kind=_k).inc()
            if _NOTIFY_DELIVERABLE is not None:
                _NOTIFY_DELIVERABLE.labels(kind=_k).set(deliverable)
        except Exception as e:  # noqa: BLE001 - 指标失败不阻断通知
            log.debug("notify outcome metric skipped state=%s: %s", state, e)


def build_degraded_text(issue_number: int, reason: str) -> str:
    label = _REASON_LABELS.get(reason, reason or "发送失败")
    head = f"待澄清通知未送达：{label}"
    if issue_number:
        return f"{head}（Issue #{issue_number}）"
    return head


def _dedupe_key(repo_key: str, issue_number: int, reason: str, kind: str) -> str:
    if NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS and NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS > 0:
        bucket = int(time.time() // NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS)
    else:
        bucket = int(time.time())  # None/0 = 禁用聚合，每条独立
    raw = f"{repo_key}|{issue_number}|{reason}|{kind}|{bucket}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"notify_degraded:{digest}"


def record_notify_degraded(*, repo_key: str, issue_number: int, user_id=0,
                           reason: str = REASON_SEND_FAILED,
                           kind: str = NOTIFY_DEGRADED_KIND_AWAITING_INPUT,
                           event_type: str = NOTIFY_DEGRADED_EVENT_TYPE,
                           idempotency_key: str = "") -> int:
    """落一条通知降级事实并返回事件 seq（失败返回 0，聚合命中返回已有 seq）。

    事件挂在 Issue 时间线上，标题写出「通知未送达」，等待卡据此有可见标识。
    """
    if not repo_key:
        return 0
    _num = int(issue_number or 0)
    _reason = str(reason or "").strip() or REASON_SEND_FAILED
    _kind = str(kind or "").strip() or NOTIFY_DEGRADED_KIND_AWAITING_INPUT
    _t0 = time.monotonic()
    with _notify_span("notify.degraded",
                      grape_repo_key=repo_key, grape_issue_number=str(_num),
                      grape_reason=_reason, grape_kind=_kind), \
         feature_profile({"feature": "notify_degraded", "operation": "record",
                          "reason": _reason, "kind": _kind}):
        text = build_degraded_text(_num, _reason)
        payload = {
            "notice": "notify_degraded",
            "issue_number": _num,
            "user_id": norm_uid(user_id or 0),
            "reason": _reason,
            "kind": _kind,
        }
        _key = idempotency_key or _dedupe_key(repo_key, _num, _reason, _kind)
        try:
            from src.domains.runtime.engine.stall_observe import record_observability_timeline
            seq = int(record_observability_timeline(
                repo_key=repo_key, issue_id=f"#{_num}" if _num else "",
                agent_type="", event_type=event_type, summary=text[:_NOTIFY_SUMMARY_MAX_CHARS],
                result=text, payload=payload, status="completed",
                idempotency_key=_key) or 0)
        except Exception as e:  # noqa: BLE001 - 留痕失败不阻断 waiting 状态迁移
            log.warning("[im-notify] record degradation failed repo=%s issue=#%s: %s",
                        repo_key, _num, e)
            return 0
        if seq < 0:
            return -seq
        log.warning("[im-notify] degraded kind=%s repo=%s issue=#%s user=%s reason=%s",
                    _kind, repo_key, _num, user_id or "", _reason)
        _metric(_reason, _kind)
        if _NOTIFY_DEGRADED_LATENCY is not None:
            try:
                _NOTIFY_DEGRADED_LATENCY.labels(reason=_reason).observe(time.monotonic() - _t0)
            except Exception:  # noqa: BLE001
                pass
        return seq
