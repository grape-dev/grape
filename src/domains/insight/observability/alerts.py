
from __future__ import annotations

import os
import re
import time
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from src.kernel.config import log
from src.kernel.env_values import env_positive_float, env_positive_int

from src.domains.runtime import public as _rt_alerts
from src.domains.mgmt import public as _mgmt_alerts
from src.domains.insight.observability import alert_policy as _policy
from src.domains.runtime import public as _rt_timeout
_TIMEOUT_FAIL_SIGNATURE = _rt_timeout.timeout_fail_signature()

SANDBOX_SETUP_WINDOW_SEC = 300

JOINT_RULE_NAME = "db_lock_5xx_joint"
JOINT_LEDGER_TABLE = "grape_t_obs_incident_issues"
JOINT_FAMILY_LOOKBACK_SEC = 6 * 3600
_joint_fallback_last_hour: str = ""

SERIAL_PR_AGE_WARNING_HOURS = 24.0
SERIAL_PR_AGE_SEVERE_HOURS = 72.0
SERIAL_PR_AGE_CRITICAL_HOURS = 168.0
SERIAL_PR_AGE_TIERS = (SERIAL_PR_AGE_WARNING_HOURS,
                       SERIAL_PR_AGE_SEVERE_HOURS,
                       SERIAL_PR_AGE_CRITICAL_HOURS)

_SHORT_CACHE_LOCK = threading.RLock()
_SHORT_CACHE_TTL: float = env_positive_float("OBS_ALERT_SHORT_CACHE_TTL", 10.0)
_SHORT_CACHE_MAX: int = env_positive_int("OBS_ALERT_SHORT_CACHE_MAX", 512)
_SHORT_CACHE: Dict[str, Dict[Any, Tuple[float, Any]]] = {"rules": {}, "firing": {}}


def _short_cache_get(bucket: str, key: Any) -> Tuple[Any, bool]:
    with _SHORT_CACHE_LOCK:
        hit = _SHORT_CACHE[bucket].get(key)
        if hit is None:
            return None, False
        if (time.monotonic() - hit[0]) > _SHORT_CACHE_TTL:
            _SHORT_CACHE[bucket].pop(key, None)
            return None, False
        return hit[1], True


def _short_cache_put(bucket: str, key: Any, val: Any) -> Any:
    now = time.monotonic()
    with _SHORT_CACHE_LOCK:
        table = _SHORT_CACHE[bucket]
        table[key] = (now, val)
        stale = [k for k, (ts, _) in list(table.items()) if (now - ts) > _SHORT_CACHE_TTL]
        for k in stale:
            table.pop(k, None)
        while len(table) > _SHORT_CACHE_MAX:
            table.pop(next(iter(table)))
    return val


def _short_cache_clear(bucket: str) -> None:
    with _SHORT_CACHE_LOCK:
        _SHORT_CACHE[bucket].clear()


SEED_RULES: List[Dict[str, Any]] = [
    {
        "name": "task_stuck", "kind": "metric", "level": "user", "metric": "task_stuck",
        "comparator": "gt", "threshold": 0, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskStuck",
        "description": "有任务运行超过派生卡住阈值且持续无进展（双下界：运行时长 + 无进展时长，"
                       "阈值随任务超时配置派生，口径同 grape_task_stuck 指标）",
    },
    {
        "name": "task_failure_rate", "kind": "metric", "level": "user", "metric": "task_failure_rate",
        "comparator": "gt", "threshold": 0.5, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskFailureRateHigh",
        "description": "近 5 分钟终态任务失败率超过 50%",
    },
    {
        "name": "task_timeout", "kind": "metric", "level": "user", "metric": "task_timeout",
        "comparator": "gt", "threshold": 0, "window_sec": 600, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskTimeout",
        "description": "近 10 分钟有任务因超时被强制失败（timed out after），建议预拆分长任务或上调该 skill/仓库超时配置",
    },
    {
        "name": "task_model_config_alert", "kind": "metric", "level": "user",
        "metric": "task_model_config_alert",
        "comparator": "gt", "threshold": 0, "window_sec": 86400, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeModelConfigFault",
        "description": "近 24h 有任务因「同一 task 内 Model not found ≥2 次」升级为配置故障"
                       "（网关模型清单 vs 引擎配置模型名错位），需运维核对 /v1/models 与引擎默认模型",
    },
    {
        "name": "sandbox_setup_failed", "kind": "metric", "level": "user",
        "metric": "sandbox_setup_failed",
        "comparator": "gte", "threshold": 2, "window_sec": SANDBOX_SETUP_WINDOW_SEC, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeSandboxSetupFailed",
        "description": "近 5 分钟同一仓库云沙箱建箱失败 ≥2 次（reason/provider 维度见告警详情字段），"
                       "容量类（no_more_resource/quota_exceeded）会先自动退避重试；持续失败说明平台容量不足或模板/凭据配置错误",
    },
    {
        "name": "sandbox_resource_requeued", "kind": "metric", "level": "user",
        "metric": "sandbox_resource_requeued",
        "comparator": "gte", "threshold": 2, "window_sec": SANDBOX_SETUP_WINDOW_SEC, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeSandboxResourceRequeued",
        "description": "近 5 分钟同一仓库沙箱平台限流/资源不足回队 ≥2 次（ProcessKilled/throttled、"
                       "CubeMaster 130597/no more resource）；任务不判死、不计引擎健康分，"
                       "持续出现说明平台容量不足，需扩容或排查泄漏沙箱",
    },
    {
        "name": "sandbox_setup_retry_exhausted", "kind": "metric", "level": "user",
        "metric": "sandbox_setup_retry_exhausted",
        "comparator": "gt", "threshold": 0, "window_sec": SANDBOX_SETUP_WINDOW_SEC, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeSandboxSetupRetryExhausted",
        "description": "近 5 分钟有任务云沙箱建箱容量类失败退避重试耗尽（retry_exhausted），需扩容 CubeMaster 配额或排查泄漏沙箱",
    },
    {
        "name": "sandbox_setup_queued_long", "kind": "metric", "level": "user",
        "metric": "sandbox_setup_queued_long",
        "comparator": "gte", "threshold": 1, "window_sec": SANDBOX_SETUP_WINDOW_SEC, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeSandboxSetupQueuedLong",
        "description": "近 5 分钟有任务因云沙箱容量不足排队 >900s（只告警不判死，任务留在池中）；"
                       "持续出现说明 provider 容量缺口或泄漏沙箱，需扩容排查",
    },
    {
        "name": "sandbox_capacity_inconsistent", "kind": "metric", "level": "user",
        "metric": "sandbox_capacity_inconsistent",
        "comparator": "gt", "threshold": 0, "window_sec": SANDBOX_SETUP_WINDOW_SEC, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeSandboxCapacityInconsistent",
        "description": "近 5 分钟 provider 声明 max_sandboxes 与实际池容量不一致（声明有余量却"
                       "仍 no_more_resource），需核对 max_sandboxes 或扩容 CubeMaster 池",
    },
    {
        "name": "serial_pr_blocked", "kind": "metric", "level": "user",
        "metric": "serial_pr_blocked",
        "comparator": "gt", "threshold": 0, "window_sec": 1800, "for_sec": 1800,
        "severity": "warning", "seed_source": "GrapeSerialPRBlocked",
        "description": "同仓库存在超过阈值（默认 4h）仍未合入/关闭的在途 PR，后序 issue 被串行阻塞；"
                       "可开启 GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT 超时解除串行，或调人工放行端点"
                       "（POST /api/obs/alerts/serial-pr/release）",
    },
    {
        "name": "serial_pr_max_age_24h", "kind": "metric", "level": "user",
        "metric": "serial_pr_max_age_hours",
        "comparator": "gte", "threshold": SERIAL_PR_AGE_WARNING_HOURS,
        "window_sec": 1800, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeSerialPRMaxAge24h",
        "description": "串行 PR 最长阻塞超过 24 小时（分级第一档）——待 review 的在途 PR 已拖过一天，"
                       "需仓库责任人跟进",
    },
    {
        "name": "serial_pr_max_age_72h", "kind": "metric", "level": "user",
        "metric": "serial_pr_max_age_hours",
        "comparator": "gte", "threshold": SERIAL_PR_AGE_SEVERE_HOURS,
        "window_sec": 1800, "for_sec": 0,
        "severity": "severe", "seed_source": "GrapeSerialPRMaxAge72h",
        "description": "串行 PR 最长阻塞超过 72 小时（分级第二档）——后序 issue 已被串行卡住三天，"
                       "需责任人升级处理",
    },
    {
        "name": "serial_pr_max_age_168h", "kind": "metric", "level": "user",
        "metric": "serial_pr_max_age_hours",
        "comparator": "gte", "threshold": SERIAL_PR_AGE_CRITICAL_HOURS,
        "window_sec": 1800, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeSerialPRMaxAge168h",
        "description": "串行 PR 最长阻塞超过 7 天（分级第三档）——串行发布门形同卡死，"
                       "需人工放行或关闭该 PR",
    },
    {
        "name": "task_queue_backlog", "kind": "metric", "level": "user", "metric": "task_queued",
        "comparator": "gt", "threshold": 10, "window_sec": 600, "for_sec": 600,
        "severity": "warning", "seed_source": "GrapeTaskQueueBacklog",
        "description": "排队任务超过 10 个且持续 10 分钟",
    },
    {
        "name": "task_waiting_claim", "kind": "metric", "level": "user",
        "metric": "task_waiting_claim",
        "comparator": "gt", "threshold": 0, "window_sec": 600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeTaskWaitingClaim",
        "description": "有任务派发后超过等待阈值（默认 900s，WAITING_CLAIM_TIMEOUT_SECONDS 可调）"
                       "仍未被引擎认领，或认领后超过无会话阈值（默认 600s）未建立执行会话"
                       "（排队/认领段超时盲区，Issue #4471；串行占槽不告警）",
    },
    {
        "name": "all_runtimes_offline", "kind": "metric", "level": "platform",
        "metric": "runtimes_online",
        "comparator": "lte", "threshold": 0, "window_sec": 300, "for_sec": 600,
        "severity": "critical", "seed_source": "GrapeAllRuntimesOffline",
        "description": "全部引擎离线（平台级，L2 健康中心可见）",
    },
    {
        "name": "runtime_disk_pressure_warning", "kind": "metric", "level": "platform",
        "metric": "runtime_disk_max_used_percent", "comparator": "gte", "threshold": 90,
        "window_sec": 300, "for_sec": 300, "severity": "warning",
        "seed_source": "GrapeRuntimeDiskPressureWarning",
        "description": "有 worker 节点根分区已用超过 90%（host 见 /metrics 标签）",
    },
    {
        "name": "runtime_disk_pressure_critical", "kind": "metric", "level": "platform",
        "metric": "runtime_disk_max_used_percent", "comparator": "gte", "threshold": 95,
        "window_sec": 300, "for_sec": 300, "severity": "critical",
        "seed_source": "GrapeRuntimeDiskPressureCritical",
        "description": "有 worker 节点根分区已用超过 95%，ENOSPC 失败风险高（需清理/扩容或摘流）",
    },
    {
        "name": "db_pool_usage", "kind": "metric", "level": "platform", "metric": "db_pool_usage",
        "comparator": "gt", "threshold": 0.8, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeDBPoolUsageHigh",
        "description": "MySQL 连接使用率超过 80%（平台级）",
    },
    {
        "name": "db_aborted_connects", "kind": "metric", "level": "platform",
        "metric": "db_aborted_delta",
        "comparator": "gt", "threshold": 5, "window_sec": 600, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeDBAbortedConnects",
        "description": "MySQL 中止连接 10 分钟内新增超过 5（平台级）",
    },
    {
        "name": "http_error_rate_5xx_warning", "kind": "metric", "level": "platform",
        "metric": "http_5xx_rate",
        "comparator": "gt", "threshold": 0.005, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeHTTPErrorRateWarning",
        "description": "HTTP 5xx 占比超过 0.5%（发布窗口可容忍上限，与 deploy/alerts.yml "
                       "GrapeHTTPErrorRateWarning / scripts/deploy-drain.sh 同口径）",
    },
    {
        "name": "http_error_rate_5xx_critical", "kind": "metric", "level": "platform",
        "metric": "http_5xx_rate",
        "comparator": "gt", "threshold": 0.02, "window_sec": 300, "for_sec": 120,
        "severity": "critical", "seed_source": "GrapeHTTPErrorRateCritical",
        "description": "HTTP 5xx 占比超过 2%（需立即回滚，与 deploy/alerts.yml "
                       "GrapeHTTPErrorRateCritical 同口径）",
    },
    {
        "name": "runtime_silent", "kind": "gap", "level": "user", "metric": "gap_runtime",
        "comparator": "gt", "threshold": 900, "window_sec": 0, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGapRuntimeSilent",
        "description": "引擎/设备超过静默阈值没有心跳上报（可能是 worker 掉线或网络被挡）；"
                       "从未上报过的凭证不算缺失，超过 7 天没上报视为已退役不再报",
    },
    {
        "name": "repo_silent", "kind": "gap", "level": "user", "metric": "gap_repo",
        "comparator": "gt", "threshold": 3600, "window_sec": 21600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGapRepoSilent", "enabled": 0,
        "description": "近 6 小时有任务活动的仓库，最近 1 小时没有任何任务活动"
                       "（默认关闭：低活跃仓库天然长期无任务，开启前先看该仓库历史频率）",
    },
    {
        "name": "logs_last_seen_at", "kind": "gap", "level": "platform",
        "metric": "gap_logs_last_seen_at", "comparator": "gt", "threshold": 900,
        "window_sec": 900, "for_sec": 0, "severity": "warning",
        "seed_source": "GrapeLogsLastSeenAt",
        "description": "obs_log 最新日志行距现在超过阈值且窗口内仍有任务终态"
                       "（日志采集/入库可能断流）",
    },
    {
        "name": "task_success_rate_drop", "kind": "metric", "level": "user",
        "metric": "task_success_rate_mutation",
        "comparator": "lt", "threshold": -0.2, "window_sec": 1800, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeTaskSuccessRateDrop",
        "description": "任务成功率环比上一窗口下跌超过 20 个百分点"
                       "（两个 30 分钟窗口各需 ≥3 个终态任务，样本不足不出指标）",
    },
    {
        "name": "agent_tasks_rows_high", "kind": "metric", "level": "platform",
        "metric": "agent_tasks_rows",
        "comparator": "gt", "threshold": 500000, "window_sec": 3600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeAgentTasksRowsHigh",
        "description": "agent_tasks 表行数超过 50 万"
                       "（Issue #463：90 天终态删行后应回落，持续超限说明删行未生效）",
    },
    {
        "name": "agent_tasks_size_high", "kind": "metric", "level": "platform",
        "metric": "agent_tasks_mb",
        "comparator": "gt", "threshold": 2048, "window_sec": 3600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeAgentTasksSizeHigh",
        "description": "agent_tasks 表体积超过 2GB"
                       "（Issue #463：7 天置空大字段 + 90 天删行后应回落）",
    },
    {
        "name": "webhook_token_mismatch_rate", "kind": "metric", "level": "user",
        "metric": "webhook_token_mismatch",
        "comparator": "gt", "threshold": 10, "window_sec": 60, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeWebhookTokenMismatch",
        "description": "同仓库 webhook token 不匹配近 60s 超 10 次并持续 5 分钟"
                       "（多为该仓库残留旧 secret / 测试 hook 仍在发事件，事件已被 403 丢弃）",
    },
    {
        "name": "runtime_credential_rejected_repeat", "kind": "metric", "level": "platform",
        "metric": "runtime_credential_rejected",
        "comparator": "gt", "threshold": 5, "window_sec": 600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeRuntimeCredentialRejectByReason",
        "description": "同一 runtime 凭据指纹 + 同一来源 IP 在 10 分钟内被拒超过 5 次"
                       "（未注册/残留 worker 用失效 rta_ 凭据持续重试，需定位主机并回收凭据）",
    },
    {
        "name": "completed_no_handoff", "kind": "metric", "level": "user",
        "metric": "completed_no_handoff",
        "comparator": "gt", "threshold": 0, "window_sec": 3600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeCompletedNoHandoff",
        "description": "近 1 小时同仓库有任务自报完成但既没交下一棒、也没挂待审核/待澄清，"
                       "且没有被原会话续跑兜底自愈（已自愈不计入）；持续升高说明续跑"
                       "不可用/被跳过或补派失败，需人工核查",
    },
    {
        "name": "issue_awaiting_input_stale_warning", "kind": "metric", "level": "user",
        "metric": "issue_awaiting_input_stale_24h",
        "comparator": "gt", "threshold": 0, "window_sec": 300, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeIssueAwaitingInputStale24h",
        "description": "同仓库有需求停在 awaiting_input 超过 24 小时（等待用户输入超告警线，"
                       "需核对是否真有待答问题并跟进指派人）",
    },
    {
        "name": "issue_awaiting_input_stale_critical", "kind": "metric", "level": "user",
        "metric": "issue_awaiting_input_stale_72h",
        "comparator": "gt", "threshold": 0, "window_sec": 300, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeIssueAwaitingInputStale72h",
        "description": "同仓库有需求停在 awaiting_input 超过 72 小时（超过 SLA）：无待答问题的单"
                       "由超时推进自动续办，确有待答问题的单需升级指派人/创建人处理",
    },
    {
        "name": "gsb_write_ambiguous_repeat", "kind": "metric", "level": "platform",
        "metric": "gsb_write_ambiguous",
        "comparator": "gt", "threshold": 10, "window_sec": 600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGsbWriteAmbiguous",
        "description": "10 分钟窗口内 GSB 写歧义（非幂等写读超时）超过 10 次"
                       "（写结果不可判定，需回读目标表对账/补偿）",
    },
    {
        "name": "gsb_write_ambiguous_brownout", "kind": "metric", "level": "platform",
        "metric": "gsb_write_ambiguous_instances",
        "comparator": "gt", "threshold": 1, "window_sec": 600, "for_sec": 300,
        "severity": "important", "seed_source": "GrapeGsbWriteAmbiguousBrownout",
        "description": "写歧义发生在 ≥2 个 GSB 实例（跨实例 brownout，非单实例劣化）",
    },
    {
        "name": JOINT_RULE_NAME, "kind": "joint", "level": "platform",
        "metric": "db_lock_5xx_joint",
        "comparator": "gt", "threshold": 0, "window_sec": 600, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeDbLock5xxJoint",
        "description": "10 分钟窗口内网关 5xx 超 1,000 条且 db_lock 长持有（≥120s）采样 ≥3 次"
                       "（联合事故：全局锁长持有把多上游一起拖成 5xx，需按事故建档处理）",
    },
]

COMPLETED_NO_HANDOFF_LEGACY_DESC = (
    "近 1 小时同仓库有任务自报完成但既没交下一棒、也没挂待审核/待澄清"
    "（平台默认已自动补派下游；计数持续升高说明补派失败或无托管身份，需人工核查）")

_COMPARATORS = {
    "gt": lambda v, t: v > t,
    "gte": lambda v, t: v >= t,
    "lt": lambda v, t: v < t,
    "lte": lambda v, t: v <= t,
}

_pending: Dict[str, float] = {}
_baseline: Dict[str, Any] = {}

EVENT_RETENTION_DAYS = 90
def _stale_window_default() -> int:
    raw = str(os.environ.get("GRAPE_OBS_ALERT_STALE_SECONDS") or "").strip()
    if not raw:
        return 6 * 3600
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        log.warning(f"GRAPE_OBS_ALERT_STALE_SECONDS={raw!r} 非法，回落默认 6h")
        return 6 * 3600
    if v < 600:
        log.warning(f"GRAPE_OBS_ALERT_STALE_SECONDS={v} 过小，按下限 600s 处理")
        return 600
    return v


STALE_FIRING_SECONDS = _stale_window_default()
_SWEEP_UPDATE_CHUNK = 500

_RULE_DESCRIPTION_ALIGNMENT = {
    "task_stuck": (
        re.compile(r"^有任务运行超过\s*[0-9]+\s*分钟（worker 默认单任务超时 1h，提前预警）$"),
    ),
}

FAILURE_WINDOW_SEC = 300
MUTATION_WINDOW_SEC = 1800
MUTATION_MIN_SAMPLES = 3
MODEL_CONFIG_ALERT_WINDOW_SEC = 24 * 3600
COMPLETED_NO_HANDOFF_WINDOW_SEC = 3600
COMPLETED_NO_HANDOFF_PRESENCE_SEC = 2 * 3600
WEBHOOK_REJECT_WINDOW_SEC = 60
WEBHOOK_REJECT_PRESENCE_SEC = 900
RUNTIME_CRED_REJECT_WINDOW_SEC = 600
PLATFORM_DIM_LIMIT = 200
FOLDED_DIM_KEY = "dim:folded"
_folded_counts: Dict[tuple, int] = {}
RUNTIME_CRED_REJECT_PRESENCE_SEC = 1800


def _event_source(rule: Dict[str, Any]) -> str:
    if (rule.get("kind") or "metric") == "gap":
        return "gap"
    return "mutation" if str(rule.get("metric") or "").endswith("_mutation") else "monitor"


_SERIAL_PR_LOG_STATE: Dict[str, Tuple[frozenset, int]] = {}


def _serial_pr_age_tier(max_age_hours: float) -> int:
    """Issue #6704：阻塞年龄落入的分级档位（0=未过 24h；1/2/3=24h/72h/7d）。"""
    tier = 0
    for t in SERIAL_PR_AGE_TIERS:
        if float(max_age_hours or 0) >= t:
            tier += 1
    return tier


SERIAL_PR_RULE_NAMES = frozenset({
    "serial_pr_blocked", "serial_pr_max_age_24h", "serial_pr_max_age_72h",
    "serial_pr_max_age_168h"})


def _serial_pr_detail_text(repo_m: Dict[str, Dict], repo_key: str) -> str:
    items = (repo_m.get(repo_key) or {}).get("_serial_pr_detail") or []
    if not items:
        return ""
    parts = []
    for it in items[:10]:
        parts.append(
            f"issue={it.get('issue_id') or '?'} pr={it.get('pr_number') or '-'} "
            f"reason={it.get('reason') or '?'} age={it.get('age_hours') or 0}h")
    more = f" 等 {len(items)} 条" if len(items) > 10 else ""
    return "阻塞明细: " + "; ".join(parts) + more


def pr_family_alert_rows(rows: List[Dict[str, Any]], age_threshold_hours: float,
                         promotion_threshold_hours: float) -> List[Dict[str, Any]]:
    from src.domains.insight.observability import pr_family as _pf
    alerts: List[Dict[str, Any]] = []
    rows = list(rows or [])
    for r in rows:
        codes = list(r.get("blocking_codes") or [])
        non_age = [c for c in codes if c != _pf.BLOCK_AGE]
        age = float(r.get("age") or 0.0)
        if r.get("parent_pr"):
            continue
        base = {
            "repo_key": r.get("repo_key") or "", "pr": int(r.get("pr") or 0),
            "issue": r.get("issue") or "", "base": r.get("base") or "",
            "head": r.get("head") or "", "age": r.get("age"),
            "blocking_codes": codes, "needs_action_by": r.get("needs_action_by") or "",
        }
        if r.get("is_parent"):
            if age > float(promotion_threshold_hours) or non_age:
                blocked = sorted(int(x.get("pr") or 0) for x in rows
                                  if x.get("parent_pr") == r.get("pr")
                                  and x.get("repo_key") == r.get("repo_key"))
                alerts.append({**base, "kind": "escalate", "blocked_children": blocked})
        elif age > float(age_threshold_hours) and non_age:
            alerts.append({**base, "kind": "pr_blocked"})
    alerts.sort(key=lambda a: (-float(a.get("age") or 0.0), a["pr"], a["repo_key"]))
    return alerts



def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(raw: Any) -> Optional[datetime]:
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()



def seed_rules() -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    n = 0
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT id, threshold FROM obs_alert_rules "
                      "WHERE name='http_error_rate_5xx' AND enabled=1")
            legacy = c.fetchone()
            if legacy and abs(float(legacy[1]) - 0.1) < 1e-9:
                c.execute(
                    "UPDATE obs_alert_rules SET enabled=0, description=? WHERE id=? AND enabled=1",
                    ("已弃用：Issue #3847 拆分为 http_error_rate_5xx_warning（0.5%）/"
                     "http_error_rate_5xx_critical（2%），与 deploy/alerts.yml 对齐",
                     legacy[0]))
                if c.rowcount:
                    log.warning("obs alert legacy rule http_error_rate_5xx disabled "
                                "(split into warning 0.5% / critical 2%)")
                    n += 1
        except Exception as e:
            log.warning(f"obs seed rule legacy migrate failed: {e}")
        try:
            c.execute("SELECT id, description FROM obs_alert_rules "
                      "WHERE name='completed_no_handoff'")
            stale = c.fetchone()
            current = next((r["description"] for r in SEED_RULES
                            if r["name"] == "completed_no_handoff"), "")
            if stale and current and stale[1] == COMPLETED_NO_HANDOFF_LEGACY_DESC:
                c.execute("UPDATE obs_alert_rules SET description=? WHERE id=?",
                          (current, stale[0]))
                if c.rowcount:
                    log.warning("obs alert rule completed_no_handoff description migrated")
                    n += 1
        except Exception as e:
            log.warning(f"obs seed rule completed_no_handoff migrate failed: {e}")
        for r in SEED_RULES:
            try:
                c.execute("SELECT id FROM obs_alert_rules WHERE name=?", (r["name"],))
                if c.fetchone():
                    continue
                c.execute(
                    "INSERT INTO obs_alert_rules (name, kind, level, metric, comparator, threshold,"
                    " window_sec, for_sec, severity, dim_filter, enabled, notify_channels,"
                    " description, seed_source, escalate_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,'',?,?,?,?,?)",
                    (r["name"], r.get("kind") or "metric", r["level"], r["metric"],
                     r["comparator"], r["threshold"], r["window_sec"], r["for_sec"],
                     r["severity"], int(r.get("enabled", 1)),
                     r.get("notify_channels") or "", r["description"], r["seed_source"],
                     r.get("escalate_json") or ""))
                n += 1
            except Exception as e:
                log.warning(f"obs seed rule {r['name']} failed: {e}")
        for r in SEED_RULES:
            patterns = _RULE_DESCRIPTION_ALIGNMENT.get(r["name"])
            if not patterns:
                continue
            try:
                c.execute("SELECT id, description FROM obs_alert_rules WHERE name=?",
                          (r["name"],))
                for rid, desc in c.fetchall():
                    if not any(p.match(desc or "") for p in patterns):
                        continue
                    c.execute("UPDATE obs_alert_rules SET description=?, updated_at=?"
                              " WHERE id=? AND description=?",
                              (r["description"], _iso(_now()), rid, desc))
            except Exception as e:
                log.warning(f"obs align rule {r['name']} description failed: {e}")
        db.commit()
    return n


def list_rules(level: str = "") -> List[Dict[str, Any]]:
    cached, hit = _short_cache_get("rules", level)
    if hit:
        return [dict(r) for r in cached]
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: List[Dict[str, Any]] = []
    sql = ("SELECT id, name, kind, level, metric, comparator, threshold, window_sec, for_sec,"
           " severity, enabled, notify_channels, description, seed_source,"
           " repeat_sec, aggregate_mode, aggregate_window_sec, notify_window_json, escalate_json"
           " FROM obs_alert_rules")
    params: tuple = ()
    if level:
        sql += " WHERE level=?"
        params = (level,)
    sql += " ORDER BY level DESC, id"
    try:
        with db_lock:
            c = db.cursor()
            c.execute(sql, params)
            cols = [d[0] for d in c.description]
            out = [dict(zip(cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"obs list_rules failed: {e}")
        return out
    _short_cache_put("rules", level, out)
    return [dict(r) for r in out]


def set_rule_enabled(rule_id: int, enabled: bool) -> bool:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE obs_alert_rules SET enabled=?, updated_at=? WHERE id=?",
                      (1 if enabled else 0, _iso(_now()), int(rule_id)))
            db.commit()
        _short_cache_clear("rules")
        return True
    except Exception as e:
        log.warning(f"obs set_rule_enabled failed: {e}")
        return False


def set_rule_threshold(rule_id: int, threshold: float) -> bool:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE obs_alert_rules SET threshold=?, updated_at=? WHERE id=?",
                      (float(threshold), _iso(_now()), int(rule_id)))
            db.commit()
        _short_cache_clear("rules")
        return True
    except Exception as e:
        log.warning(f"obs set_rule_threshold failed: {e}")
        return False


def set_rule_notify(rule_id: int, channels: str) -> bool:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE obs_alert_rules SET notify_channels=?, updated_at=? WHERE id=?",
                      (channels or "", _iso(_now()), int(rule_id)))
            db.commit()
        _short_cache_clear("rules")
        return True
    except Exception as e:
        log.warning(f"obs set_rule_notify failed: {e}")
        return False


def get_rule(rule_id: int) -> Dict[str, Any]:
    for r in list_rules():
        if int(r.get("id") or 0) == int(rule_id):
            return r
    return {}


def set_rule_policy(rule_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    from src.domains.insight.observability.alert_policy import sanitize_policy
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    rule = get_rule(rule_id)
    if not rule:
        return {"ok": False, "errors": ["rule not found"], "applied": {}}
    clean, errors = sanitize_policy(payload or {}, rule)
    if errors:
        return {"ok": False, "errors": errors, "applied": {}}
    if not clean:
        return {"ok": True, "errors": [], "applied": {}}
    sets = ", ".join(f"{k}=?" for k in clean)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"UPDATE obs_alert_rules SET {sets}, updated_at=? WHERE id=?",
                      tuple(clean.values()) + (_iso(_now()), int(rule_id)))
            db.commit()
        _short_cache_clear("rules")
        log.info(f"obs alert policy updated: rule={rule_id} {clean}")
        return {"ok": True, "errors": [], "applied": clean}
    except Exception as e:
        log.warning(f"obs set_rule_policy failed: {e}")
        return {"ok": False, "errors": [str(e)], "applied": {}}


def _default_repo_dims() -> dict[str, float]:
    """仓库维度指标的默认全零底账（Issue #4890）。

    任何一个维度建立（仓库本轮有活动）就必须带上 `task_timeout` / `task_model_config_alert`
    两键的 0.0——对齐 ②d `webhook_token_mismatch`（#3750）已验证口径「存在期内一律写 0.0」：
    若无命中即键缺失，`evaluate_rules()` 会把该维度当"缺省"跳过，已 firing 的事件永远等不到
    resolved（#4890 幽灵 firing 4–25 天的根因）。现有规则均为 `gt` 且阈值 ≥ 0，全 0 不会触发。
    """
    return {"task_stuck": 0.0, "task_queued": 0.0,
            "task_timeout": 0.0, "task_model_config_alert": 0.0,
            "issue_awaiting_input_stale_24h": 0.0,
            "issue_awaiting_input_stale_72h": 0.0,
            "_done": 0.0, "_bad": 0.0,
            "_mut0_tot": 0.0, "_mut0_bad": 0.0,
            "_mut1_tot": 0.0, "_mut1_bad": 0.0}


def _repo_metrics_state() -> tuple[Dict[str, Dict[str, float]], bool, Dict[str, bool]]:
    from src.kernel.owner_db import db_pair
    from src.kernel.config import (get_stuck_threshold_minutes,
                                   get_task_no_progress_threshold_minutes)
    db, db_lock = db_pair("insight")
    now = _now()
    sources_ok: Dict[str, bool] = {}
    stuck_bound = _iso(now - timedelta(minutes=get_stuck_threshold_minutes()))
    progress_bound = _iso(now - timedelta(minutes=get_task_no_progress_threshold_minutes()))
    fail_cutoff = _iso(now - timedelta(seconds=FAILURE_WINDOW_SEC))
    mut0_cutoff = _iso(now - timedelta(seconds=MUTATION_WINDOW_SEC))
    mut1_cutoff = _iso(now - timedelta(seconds=2 * MUTATION_WINDOW_SEC))
    model_config_cutoff = _iso(now - timedelta(seconds=MODEL_CONFIG_ALERT_WINDOW_SEC))

    ok = True

    def _row(m: Dict[str, float]) -> Dict[str, float]:
        return m

    out: Dict[str, Dict[str, float]] = {}
    try:
        for repo_key, queued, stuck in _rt_alerts.alerts_task_inflight(
                stuck_bound, progress_bound):
            m = out.setdefault(repo_key, _default_repo_dims())
            _row(m)
            m["task_queued"] += float(queued or 0)
            m["task_stuck"] += float(stuck or 0)
        try:
            from src.domains.runtime.engine.waiting_claim import sweep_enabled
            if sweep_enabled():
                _wc_wait, _wc_no_session = _rt_alerts.waiting_claim_thresholds()
                for repo_key, n in _rt_alerts.alerts_task_waiting_claim(
                        _iso(now - timedelta(seconds=_wc_wait)),
                        _iso(now - timedelta(seconds=_wc_no_session))):
                    m = out.setdefault(repo_key, _default_repo_dims())
                    m["task_waiting_claim"] = (m.get("task_waiting_claim", 0.0)
                                               + float(n or 0))
        except Exception as _e:
            ok = False
            log.warning(f"obs waiting-claim metric skipped: {_e}")
        for repo_key, status, n in _rt_alerts.alerts_task_terminal(fail_cutoff):
            m = out.setdefault(repo_key, _default_repo_dims())
            cnt = float(n or 0)
            m["_done"] += cnt
            if (status or "").lower() != "completed":
                m["_bad"] += cnt
        for repo_key, n in _rt_alerts.alerts_task_timeout(fail_cutoff, _TIMEOUT_FAIL_SIGNATURE):
            m = out.setdefault(repo_key, _default_repo_dims())
            m["task_timeout"] = m.get("task_timeout", 0.0) + float(n or 0)
        for repo_key, n in _rt_alerts.alerts_task_model_config_alert(model_config_cutoff):
            m = out.setdefault(repo_key, _default_repo_dims())
            m["task_model_config_alert"] = m.get("task_model_config_alert", 0.0) + float(n or 0)
        try:
            for repo_key, n in _rt_alerts.alerts_completed_no_handoff_split(
                    _iso(now - timedelta(seconds=COMPLETED_NO_HANDOFF_WINDOW_SEC)),
                    _iso(now - timedelta(seconds=COMPLETED_NO_HANDOFF_PRESENCE_SEC))):
                m = out.setdefault(repo_key, _default_repo_dims())
                m["completed_no_handoff"] = m.get("completed_no_handoff", 0.0) + float(n or 0)
        except Exception as cz:
            ok = False
            log.warning(f"obs repo metric completed_no_handoff failed: {cz}")
        try:
            from src.domains.insight.observability import webhook_rejects as _wr
            with db_lock:
                _split = _wr.count_recent_split(db.cursor(), WEBHOOK_REJECT_WINDOW_SEC,
                                                WEBHOOK_REJECT_PRESENCE_SEC)
            for repo_key, _n in _split.items():
                m = out.setdefault(repo_key, _default_repo_dims())
                m["webhook_token_mismatch"] = float(_n or 0)
        except Exception as _e:
            ok = False
            log.warning(f"obs webhook reject metrics skipped: {_e}")
        try:
            _sb_cutoff = _iso(now - timedelta(seconds=SANDBOX_SETUP_WINDOW_SEC))
            for (repo_key, _reason, _provider, _failed, _retry, _exh) in \
                    _rt_alerts.alerts_sandbox_setup_metrics(_sb_cutoff):
                m = out.setdefault(repo_key, _default_repo_dims())
                m["sandbox_setup_failed"] = m.get("sandbox_setup_failed", 0.0) + float(_failed or 0)
                m["sandbox_setup_retry_total"] = (m.get("sandbox_setup_retry_total", 0.0)
                                                  + float(_retry or 0))
                m["sandbox_setup_retry_exhausted"] = (m.get("sandbox_setup_retry_exhausted", 0.0)
                                                      + float(_exh or 0))
        except Exception as _e:
            ok = False
            log.warning(f"obs sandbox setup metrics skipped: {_e}")
        try:
            _sr_cutoff = _iso(now - timedelta(seconds=SANDBOX_SETUP_WINDOW_SEC))
            for (repo_key, _reason, _provider, _rq, _thr, _res) in \
                    _rt_alerts.alerts_sandbox_resource_metrics(_sr_cutoff):
                m = out.setdefault(repo_key, _default_repo_dims())
                m["sandbox_resource_requeued"] = (
                    m.get("sandbox_resource_requeued", 0.0) + float(_rq or 0))
        except Exception as _e:
            ok = False
            log.warning(f"obs sandbox resource metrics skipped: {_e}")
        try:
            _ci_cutoff = _iso(now - timedelta(seconds=SANDBOX_SETUP_WINDOW_SEC))
            for (repo_key, _provider, _n) in \
                    _rt_alerts.alerts_sandbox_capacity_inconsistent(_ci_cutoff):
                m = out.setdefault(repo_key, _default_repo_dims())
                m["sandbox_capacity_inconsistent"] = (
                    m.get("sandbox_capacity_inconsistent", 0.0) + float(_n or 0))
        except Exception as _e:
            ok = False
            log.warning(f"obs sandbox capacity inconsistent metrics skipped: {_e}")
        for repo_key, status, n0, n1 in _rt_alerts.alerts_task_mutation(mut0_cutoff, mut1_cutoff):
            m = out.setdefault(repo_key, _default_repo_dims())
            bad = (status or "").lower() != "completed"
            m["_mut0_tot"] += float(n0 or 0)
            m["_mut1_tot"] += float(n1 or 0)
            if bad:
                m["_mut0_bad"] += float(n0 or 0)
                m["_mut1_bad"] += float(n1 or 0)
    except Exception as e:
        ok = False
        log.warning(f"obs repo metrics failed: {e}")
    try:
        _serial_metrics = _rt_alerts.serial_pr_block_metrics()
        if _serial_metrics is not None:
            _sum_repos = 0
            _sum_prs = 0
            _oldest_repo = ""
            _oldest_age = 0.0
            for _rk, _sm in _serial_metrics.items():
                m = out.setdefault(_rk, _default_repo_dims())
                m["serial_pr_blocked"] = float(_sm.get("serial_pr_blocked") or 0)
                m["serial_pr_max_age_hours"] = float(_sm.get("max_age_hours") or 0)
                m["_serial_pr_detail"] = _sm.get("blocked_items") or []
                if m["serial_pr_blocked"] > 0:
                    _items = m["_serial_pr_detail"]
                    _age = float(_sm.get("max_age_hours") or 0)
                    _sum_repos += 1
                    _sum_prs += int(m["serial_pr_blocked"])
                    if _age > _oldest_age:
                        _oldest_age = _age
                        _oldest_repo = _rk
                    _fp = frozenset(
                        (it.get("pr_number"), it.get("reason")) for it in _items)
                    _tier = _serial_pr_age_tier(_age)
                    _prev = _SERIAL_PR_LOG_STATE.get(_rk)
                    _line = (f"serial_pr_blocked: repo={_rk} "
                             f"count={int(m['serial_pr_blocked'])} "
                             f"prs={_sm.get('pr_numbers') or []} "
                             f"issues={[it.get('issue_id') for it in _items if it.get('issue_id')]} "
                             f"reasons={sorted({it.get('reason') for it in _items if it.get('reason')})} "
                             f"oldest_pr={_sm.get('oldest_pr') or 0} "
                             f"oldest_age_hours={_age} "
                             f"release_on_timeout={_rt_alerts.serial_pr_release_allowed()}")
                    if _prev is not None and _tier > _prev[1]:
                        log.warning(_line)
                    elif _prev is None or _fp != _prev[0]:
                        log.info(_line)
                    _SERIAL_PR_LOG_STATE[_rk] = (_fp, _tier)
                else:
                    _SERIAL_PR_LOG_STATE.pop(_rk, None)
            if _sum_repos:
                log.info(
                    f"serial_pr_blocked_summary: blocked_repos={_sum_repos} "
                    f"blocked_prs={_sum_prs} oldest_repo={_oldest_repo} "
                    f"oldest_age_hours={_oldest_age} "
                    f"release_on_timeout={_rt_alerts.serial_pr_release_allowed()}")
            _seen = set(_serial_metrics.keys())
            for _stale_rk in [k for k in _SERIAL_PR_LOG_STATE if k not in _seen]:
                _SERIAL_PR_LOG_STATE.pop(_stale_rk, None)
            for _m in out.values():
                _m.setdefault("serial_pr_blocked", 0.0)
                _m.setdefault("serial_pr_max_age_hours", 0.0)
                _m.setdefault("_serial_pr_detail", [])
        else:
            ok = False
    except Exception as _e:
        ok = False
        log.warning(f"obs serial pr block metric skipped: {_e}")
    try:
        _aw_stale = _rt_alerts.alerts_issue_awaiting_input_stale()
        if _aw_stale is not None:
            for _metric in _REPO_DIM_METRICS:
                sources_ok[_metric] = True
            for _rk, _aw in _aw_stale.items():
                m = out.setdefault(_rk, _default_repo_dims())
                m["issue_awaiting_input_stale_24h"] = float(_aw.get("over_warn") or 0)
                m["issue_awaiting_input_stale_72h"] = float(_aw.get("over_sla") or 0)
            for _m in out.values():
                _m.setdefault("issue_awaiting_input_stale_24h", 0.0)
                _m.setdefault("issue_awaiting_input_stale_72h", 0.0)
    except Exception as _e:  # noqa: BLE001
        log.warning(f"obs awaiting-input stale metric skipped: {_e}")
    for m in out.values():
        tot = m["_done"]
        m["task_failure_rate"] = round(m["_bad"] / tot, 4) if tot else 0.0
        if m["_mut0_tot"] >= MUTATION_MIN_SAMPLES and m["_mut1_tot"] >= MUTATION_MIN_SAMPLES:
            r0 = 1.0 - m["_mut0_bad"] / m["_mut0_tot"]
            r1 = 1.0 - m["_mut1_bad"] / m["_mut1_tot"]
            m["task_success_rate_mutation"] = round(r0 - r1, 4)
        else:
            m.pop("task_success_rate_mutation", None)
    for _m in out.values():
        _m.setdefault("completed_no_handoff", 0.0)
    return out, ok, sources_ok


def _repo_metrics() -> Dict[str, Dict[str, float]]:
    """采集仓库维度指标（保留模块级状态镜像以兼容既有调用方与测试）。"""
    global _repo_metrics_ok
    out, ok, sources_ok = _repo_metrics_state()
    _repo_metrics_ok = ok
    _repo_metric_sources_ok.clear()
    _repo_metric_sources_ok.update(sources_ok)
    return out


_repo_metrics_ok = True


def _pool_usage(threads_connected, max_connections) -> float:
    try:
        tc = int(threads_connected or 0)
        mc = int(max_connections or 0)
    except (TypeError, ValueError):
        return 0.0
    if mc <= 0:
        return 0.0
    return round(tc / mc, 6)


def _platform_metrics() -> Dict[str, float]:
    vals: Dict[str, float] = {}
    now_ts = time.time()

    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        from src.domains.runtime.public import derive_runtime_health
        online = 0
        for status, last_seen in _rt_alerts.alerts_credential_heartbeats():
            try:
                if derive_runtime_health(status or "offline", last_seen, now_ts) == "online":
                    online += 1
            except Exception:
                pass
        vals["runtimes_online"] = float(online)
    except Exception as e:
        log.warning(f"obs platform runtimes_online failed: {e}")

    try:
        from src.domains.insight.observability import node_disk as _node_disk
        _disk_pct = _node_disk.max_used_percent()
        if _disk_pct is not None:
            vals["runtime_disk_max_used_percent"] = float(_disk_pct)
    except Exception as e:
        log.debug(f"obs platform runtime disk metrics skipped: {e}")

    try:
        from src.kernel.session_manager import _is_mysql_backend
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        if _is_mysql_backend():
            with db_lock:
                c = db.cursor()
                c.execute("SHOW STATUS WHERE Variable_name IN "
                          "('Threads_connected','Max_used_connections','Aborted_connects')")
                status = {r[0]: int(r[1]) for r in c.fetchall()}
                _max_conn = 0
                try:
                    c.execute("SHOW VARIABLES WHERE Variable_name='max_connections'")
                    _r = c.fetchone()
                    _max_conn = int(_r[1]) if _r and _r[1] is not None else 0
                except Exception:
                    _max_conn = 0
            tc = status.get("Threads_connected", 0)
            vals["db_pool_usage"] = _pool_usage(tc, _max_conn)
            if _max_conn <= 0:
                log.warning("obs alert: 读不到 MySQL max_connections，db_pool_usage 记 0（不告警）")
            ab = status.get("Aborted_connects", 0)
            base = _baseline.get("aborted")
            if base and now_ts - base[0] >= 600:
                vals["db_aborted_delta"] = float(max(0, ab - base[1]))
                _baseline["aborted"] = (now_ts, ab)
            elif not base:
                _baseline["aborted"] = (now_ts, ab)
    except Exception as e:
        log.warning(f"obs platform db metrics failed: {e}")

    try:
        from src.domains.insight.observability import HTTP_REQUESTS_TOTAL
        c5x = tot = 0
        for labels, counter in list(HTTP_REQUESTS_TOTAL._metrics.items()):
            st = str(labels[2]) if len(labels) > 2 else ""
            v = counter._value.get()
            tot += v
            if st.startswith("5"):
                c5x += v
        base = _baseline.get("http")
        if base and now_ts - base[0] >= 300:
            d_tot = tot - base[1]
            d_5x = c5x - base[2]
            vals["http_5xx_rate"] = round(d_5x / d_tot, 4) if d_tot > 0 else 0.0
            _baseline["http"] = (now_ts, tot, c5x)
        elif not base:
            _baseline["http"] = (now_ts, tot, c5x)
    except Exception as e:
        log.debug(f"obs platform http metrics skipped: {e}")

    try:
        from src.kernel.session_manager import _is_mysql_backend
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        vals["agent_tasks_rows"] = float(_rt_alerts.alerts_task_rows_total())
        if _is_mysql_backend():
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT (DATA_LENGTH + INDEX_LENGTH) / 1024 / 1024"
                    " FROM information_schema.TABLES"
                    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'agent_tasks'")
                r = c.fetchone()
            if r and r[0] is not None:
                vals["agent_tasks_mb"] = round(float(r[0]), 2)
        else:
            with db_lock:
                c = db.cursor()
                c.execute("PRAGMA page_count")
                pc = c.fetchone()[0]
                c.execute("PRAGMA page_size")
                ps = c.fetchone()[0]
            vals["agent_tasks_mb"] = round((pc or 0) * (ps or 0) / 1024 / 1024, 2)
    except Exception as e:
        log.warning(f"obs platform agent_tasks metrics failed: {e}")

    try:
        from src.kernel.gsb import metrics as _gsb_metrics
        snapshot = _gsb_metrics.write_ambiguous_snapshot()
        vals["gsb_write_ambiguous"] = float(snapshot.get("total") or 0)
        vals["gsb_write_ambiguous_instances"] = float(snapshot.get("instances") or 0)
    except Exception as e:
        log.debug(f"obs platform gsb write ambiguity metrics skipped: {e}")

    return vals




def _platform_dim_metrics() -> Dict[str, Dict[str, float]]:
    global _platform_dim_metrics_ok
    _platform_dim_metrics_ok = True
    out: Dict[str, Dict[str, float]] = {}
    try:
        from src.domains.insight.observability import runtime_credential_rejects as _rr
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        with db_lock:
            counts = _rr.count_recent_split(db.cursor(), RUNTIME_CRED_REJECT_WINDOW_SEC,
                                            RUNTIME_CRED_REJECT_PRESENCE_SEC)
        if counts:
            out["runtime_credential_rejected"] = {k: float(v) for k, v in counts.items()}
    except Exception as e:
        _platform_dim_metrics_ok = False
        log.warning(f"obs runtime credential reject metrics skipped: {e}")
    return out


_platform_dim_metrics_ok = True
_PLATFORM_DIM_METRICS = frozenset({"runtime_credential_rejected"})
_SILENCE_RESOLVE_USER_METRICS = frozenset({"task_timeout", "task_model_config_alert"})
_REPO_DIM_METRICS = frozenset({"issue_awaiting_input_stale_24h",
                               "issue_awaiting_input_stale_72h"})
_repo_metric_sources_ok: dict[str, bool] = {}


def cleanup_events(days: int = EVENT_RETENTION_DAYS) -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    cutoff = _iso(_now() - timedelta(days=days))
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM obs_alert_events WHERE status='resolved'"
                      " AND resolved_at IS NOT NULL AND resolved_at != '' AND resolved_at < ?",
                      (cutoff,))
            n = int(c.rowcount or 0)
            extra = 0
            for table, col in (
                ("grape_t_obs_incident_windows", "bucket_start"),
                ("grape_t_obs_incident_issues", "created_at"),
            ):
                try:
                    c.execute(f"DELETE FROM {table} WHERE {col} IS NOT NULL"
                              f" AND {col} != '' AND {col} < ?", (cutoff,))
                    extra += int(c.rowcount or 0)
                except Exception as te:
                    log.debug(f"obs cleanup skipped {table}: {te}")
            db.commit()
        total = n + extra
        if total:
            log.info(f"obs cleanup: removed {n} resolved events + {extra} incident rows "
                     f"older than {days}d")
        return total
    except Exception as e:
        log.warning(f"obs alert events cleanup failed: {e}")
        return 0


def _source_of(row: Dict[str, Any]) -> str:
    return str((row or {}).get("source") or "").strip().lower()


def resolve_stale_events(max_stale_sec: Optional[int] = None,
                         now: Optional[datetime] = None) -> Dict[str, int]:
    from src.kernel.owner_db import db_pair
    if max_stale_sec is None:
        max_stale_sec = STALE_FIRING_SECONDS
    now = now or _now()
    now_iso = _iso(now)
    cutoff_dt = now - timedelta(seconds=int(max_stale_sec))
    orphan = stale = 0
    hit: List[int] = []
    out = {"orphan": 0, "stale": 0, "total": 0, "skipped": 0}
    try:
        db, db_lock = db_pair("insight")
        c = db.cursor()
        with db_lock:
            c.execute("SELECT id, dim_key, last_seen_at, source FROM obs_alert_events"
                      " WHERE status='firing' AND level='user' ORDER BY id ASC")
        rows = [dict(zip(("id", "dim_key", "last_seen_at", "source"), r)) for r in c.fetchall()]
        if not rows:
            return out

        _seen = [_dt(r.get("last_seen_at")) for r in rows]
        _fresh = [d for d in _seen if d is not None]
        evaluator_alive = bool(_fresh) and max(_fresh) >= cutoff_dt
        if not evaluator_alive:
            log.warning("obs alert sweep: newest firing last_seen is older than the stale window "
                        f"({len(rows)} rows) — evaluator looks stalled, skipping stale resolve")
            out["skipped"] = len(rows)

        from src.domains.runtime import public as _rt
        _alive_cache: Dict[str, bool] = {}
        try:
            _ids_fn = getattr(_rt, "credential_ids_any", None)
            if callable(_ids_fn):
                _live_creds = {str(_id) for _id, _st in _ids_fn()
                               if str(_st or "") != "revoked"}
            else:
                _live_creds = {str(r[0]) for r in _rt.list_credential_rows()
                               if str((r[6] if len(r) > 6 else "") or "") != "revoked"}
        except Exception as e:
            _live_creds = None
            log.warning(f"obs alert sweep: credential list failed, skip orphan check: {e}")

        def _alive(dim: str) -> bool:
            if dim in _alive_cache:
                return _alive_cache[dim]
            ok = True
            if dim.startswith("runtime:") and _live_creds is not None:
                _cid = dim.split(":", 1)[1].strip()
                ok = bool(_cid) and _cid in _live_creds
            _alive_cache[dim] = ok
            return ok

        for r, seen_at in zip(rows, _seen):
            dim = str(r.get("dim_key") or "")
            if not _alive(dim):
                orphan += 1
                hit.append(int(r["id"]))
                continue
            if _source_of(r) == "slo":
                continue
            if evaluator_alive and seen_at is not None and seen_at < cutoff_dt:
                stale += 1
                hit.append(int(r["id"]))
        updated = 0
        if hit:
            with db_lock:
                c2 = db.cursor()
                for i in range(0, len(hit), _SWEEP_UPDATE_CHUNK):
                    _chunk = hit[i:i + _SWEEP_UPDATE_CHUNK]
                    ph = ",".join("?" * len(_chunk))
                    c2.execute(f"UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                               f" last_seen_at=?, updated_at=? WHERE id IN ({ph})"
                               f" AND status='firing'",
                               tuple([now_iso, now_iso, now_iso] + _chunk))
                    updated += int(getattr(c2, "rowcount", 0) or 0)
                db.commit()
        out["total"] = updated
        if updated:
            log.info(f"obs alert stale sweep: resolved {updated} firing events "
                     f"(orphan={orphan}, stale={stale}, candidates={len(hit)})")
        out.update({"orphan": orphan, "stale": stale})
        return out
    except Exception as e:
        log.warning(f"obs alert stale sweep failed (updated={out.get('total', 0)}): {e}")
        out.update({"orphan": orphan, "stale": stale})
        return out


def _open_events_cache(rule_ids: Optional[List[int]] = None) -> Dict[Tuple[int, str], Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: Dict[Tuple[int, str], Dict[str, Any]] = {}
    try:
        with db_lock:
            c = db.cursor()
            sql = ("SELECT id, rule_id, dim_key, repo_key, first_fired_at, last_seen_at, value,"
                   " silenced_until, last_notified_at, escalated_at, notify_deferred, notify_count"
                   " FROM obs_alert_events WHERE status='firing'")
            params: List[Any] = []
            if rule_ids:
                ph = ",".join("?" * len(rule_ids))
                sql += f" AND rule_id IN ({ph})"
                params = [int(x) for x in rule_ids]
            sql += " ORDER BY id ASC"
            c.execute(sql, tuple(params))
            for row in c.fetchall():
                out[(int(row[1]), str(row[2]))] = {
                    "id": row[0], "dim_key": row[2], "repo_key": row[3], "first_fired_at": row[4],
                    "last_seen_at": row[5], "value": row[6], "silenced_until": row[7] or "",
                    "last_notified_at": row[8] or "", "escalated_at": row[9] or "",
                    "notify_deferred": int(row[10] or 0), "notify_count": int(row[11] or 0)}
    except Exception as e:
        log.warning(f"obs open events prefetch failed: {e}")
    return out


def _open_event(c, rule_id: int, dim_key: str,
                cache: Optional[Dict[Tuple[int, str], Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    if cache is not None:
        return cache.get((int(rule_id), str(dim_key)))
    c.execute("SELECT id, first_fired_at, last_seen_at, value, silenced_until,"
              " last_notified_at, escalated_at, notify_deferred, notify_count"
              " FROM obs_alert_events WHERE rule_id=? AND dim_key=? AND status='firing'"
              " ORDER BY id DESC LIMIT 1", (int(rule_id), dim_key))
    row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "first_fired_at": row[1], "last_seen_at": row[2],
            "value": row[3], "silenced_until": row[4] or "",
            "last_notified_at": row[5] or "", "escalated_at": row[6] or "",
            "notify_deferred": int(row[7] or 0), "notify_count": int(row[8] or 0)}


def _resolve_open(c, rule_id: int, dim_key: str, now: datetime,
                  cache: Optional[Dict[Tuple[int, str], Dict[str, Any]]] = None) -> bool:
    if cache is not None:
        ev = cache.pop((int(rule_id), str(dim_key)), None)
        row = (ev["id"],) if ev else None
    else:
        c.execute("SELECT id FROM obs_alert_events WHERE rule_id=? AND dim_key=? AND status='firing'"
                  " ORDER BY id DESC LIMIT 1", (int(rule_id), dim_key))
        row = c.fetchone()
    if not row:
        return False
    now_iso = _iso(now)
    c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?, last_seen_at=?,"
              " updated_at=? WHERE id=?", (now_iso, now_iso, now_iso, int(row[0])))
    return True


def _resolve_open_event(c, rule_id: int, dim_key: str, ev_id, now_iso: str,
                        open_cache: dict, open_by_rule: dict,
                        seen_ids: set | None = None) -> None:
    """开放事件收口共口（#3750 val=None / else 未命中 / #3751 平台维兜底 / #4890
    用户面静默兜底四处同型收敛）：置 resolved（仅动 status/resolved_at/last_seen_at/
    updated_at，first_fired_at 历史口径不动）并同步本轮预取缓存；兜底路径传
    seen_ids 时记入本轮已见集合（防同 tick 重复提名）。"""
    c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?, last_seen_at=?,"
              " updated_at=? WHERE id=?", (now_iso, now_iso, now_iso, int(ev_id)))
    open_cache.pop((rule_id, dim_key), None)
    open_by_rule.get(rule_id, {}).pop(dim_key, None)
    if seen_ids is not None:
        seen_ids.add(int(ev_id))


def _scan_open_event_policy(rule: Dict[str, Any], open_evs: Dict[str, Dict[str, Any]],
                            new_events: List[Dict[str, Any]], seen_ids: set,
                            now: datetime, detail_fn=None) -> None:
    name = rule["name"]
    metric = rule["metric"]
    thr = float(rule["threshold"])
    for _cached in list(open_evs.values()):
        open_ev = dict(_cached)
        open_ev.update({"rule_name": name, "level": rule.get("level") or "user",
                        "metric": metric, "threshold": thr,
                        "severity": rule.get("severity") or "warning"})
        if int(open_ev["id"]) in seen_ids:
            continue
        esc = _policy.escalation_due(rule, open_ev, now)
        if esc:
            open_ev["escalated"] = True
            open_ev["severity"] = esc["severity"]
            open_ev["_escalate_channels"] = esc.get("channels") or ""
            if detail_fn:
                open_ev["detail"] = detail_fn(open_ev.get("repo_key") or "")
            seen_ids.add(int(open_ev["id"]))
            new_events.append(open_ev)
            log.info(f"obs alert escalated: rule={name} dim={open_ev['dim_key']} "
                     f"after={esc['after_sec']}s → {esc['severity']}")
            continue
        renominate = False
        if int(open_ev.get("notify_deferred") or 0) == 1:
            renominate = (not open_ev.get("last_notified_at")) and \
                _policy.in_notify_window(
                    _policy.parse_notify_window(rule.get("notify_window_json")), now)
        elif _policy.repeat_due(rule, open_ev, now):
            renominate = True
        if renominate:
            if detail_fn:
                open_ev["detail"] = detail_fn(open_ev.get("repo_key") or "")
            seen_ids.add(int(open_ev["id"]))
            new_events.append(open_ev)



def _joint_rule_row() -> Optional[Dict[str, Any]]:
    try:
        for r in list_rules():
            if r.get("name") == JOINT_RULE_NAME and int(r.get("enabled") or 0) == 1:
                return r
    except Exception as e:
        log.warning(f"obs joint rule load failed: {e}")
    return None


_joint_sink_installed: bool = False


def _flush_joint_windows() -> int:
    global _joint_sink_installed
    from src.domains.insight.observability import metric_rollup as _mr
    if not _joint_sink_installed:
        try:
            from src.kernel import db_lock_metrics as _dlm
            _dlm.register_sample_sink(_mr.record_lock_hold_sample)
            _joint_sink_installed = True
        except Exception as e:
            log.warning(f"obs joint sample sink install failed: {e}")
    try:
        total = _mr.http_5xx_totals_now()
        if total is not None:
            _mr.observe_http_5xx_total(total)
        return _mr.flush_closed_windows()
    except Exception as e:
        log.warning(f"obs joint windows flush failed: {e}")
        return 0


def _joint_firing_events(c, rule_id: int) -> List[Dict[str, Any]]:
    c.execute("SELECT id, dim_key, value FROM obs_alert_events WHERE rule_id=? AND status='firing'",
              (int(rule_id),))
    return [{"id": int(r[0]), "dim_key": str(r[1] or ""), "value": r[2]} for r in c.fetchall()]


def _joint_ledger_row(c, dedup_key: str) -> Optional[Dict[str, Any]]:
    c.execute(f"SELECT id, replay_count, event_id, linked_issue FROM {JOINT_LEDGER_TABLE}"
              " WHERE dedup_key=?", (str(dedup_key),))
    row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "replay_count": int(row[1] or 0), "event_id": int(row[2] or 0),
            "linked_issue": str(row[3] or "")}


def _covering_issue_link(c, bucket_start: str, first_upstream: str) -> str:
    try:
        dt = _dt(bucket_start)
        if not dt:
            return ""
        cutoff = _iso(dt - timedelta(seconds=JOINT_FAMILY_LOOKBACK_SEC))
        c.execute(f"SELECT linked_issue FROM {JOINT_LEDGER_TABLE} "
                  "WHERE first_upstream=? AND linked_issue<>'' AND bucket_start>=? "
                  "ORDER BY bucket_start DESC LIMIT 1",
                  (str(first_upstream), cutoff))
        row = c.fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception as e:
        log.warning(f"obs joint covering issue lookup failed: {e}")
        return ""


def _joint_detail_text(inputs: Dict[str, Any], dedup: str, link: str) -> str:
    text = (f"10min 5xx={inputs['http_5xx']}（首个上游 {inputs['first_upstream']}），"
            f"锁长持有(≥120s) {inputs['lock_over']} 次、p99={inputs['lock_p99']}s；"
            f"事故台账 {dedup}（同窗口二次命中只累计不新建）")
    if link:
        text += f"；已覆盖 issue：{link}"
    return text


def register_incident_issue(dedup_key: str, issue_url: str) -> int:
    from src.kernel.owner_db import db_pair
    url = str(issue_url or "").strip()
    if not url:
        return 0
    n = 0
    try:
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT bucket_start, first_upstream FROM {JOINT_LEDGER_TABLE} "
                      "WHERE dedup_key=?", (str(dedup_key),))
            row = c.fetchone()
            if not row:
                return 0
            dt = _dt(row[0])
            cutoff = _iso(dt - timedelta(seconds=JOINT_FAMILY_LOOKBACK_SEC)) if dt else ""
            c.execute(f"UPDATE {JOINT_LEDGER_TABLE} SET linked_issue=?, updated_at=? "
                      "WHERE linked_issue='' AND (dedup_key=? OR (first_upstream=? "
                      "AND bucket_start>=?))",
                      (url, _iso(_now()), str(dedup_key), str(row[1] or ""), cutoff))
            n = c.rowcount
            db.commit()
    except Exception as e:
        log.warning(f"obs incident issue register failed: {e}")
        return 0
    return int(n or 0)


def _joint_dim_key(bucket_start: str, first_upstream: str) -> str:
    return f"joint:{_policy.joint_dedup_key(bucket_start, first_upstream)}"


def _joint_bucket_stats(bucket_dt) -> Dict[str, Any]:
    from src.domains.insight.observability import metric_rollup as _mr
    http_rows = _mr.http_5xx_windows(bucket_dt, bucket_dt)
    lock_rows = _mr.lock_hold_windows(bucket_dt, bucket_dt)
    http_5xx = sum(int(r.get("cnt") or 0) for r in http_rows)
    lock_over = sum(int(r.get("holds_over_threshold") or 0) for r in lock_rows)
    lock_p99 = max((float(r.get("lock_hold_p99") or 0) for r in lock_rows), default=0.0)
    first_upstream = ""
    for r in sorted(http_rows, key=lambda x: (-int(x.get("cnt") or 0), x.get("service") or "")):
        first_upstream = str(r.get("service") or "")
        break
    return {"http_5xx": http_5xx, "lock_over": lock_over, "lock_p99": round(lock_p99, 3),
            "first_upstream": first_upstream}


def evaluate_joint_incident(now: Optional[datetime] = None, lock_lost=None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    now = now or _now()
    stats: Dict[str, Any] = {"bucket": "", "http_5xx": 0, "lock_over": 0, "hit": False,
                             "alert_new": 0, "ledger_new": 0, "replay": 0}
    new_events: List[Dict[str, Any]] = []
    rule = _joint_rule_row()
    if not rule:
        return stats, new_events
    from src.domains.insight.observability import metric_rollup as _mr
    from src.kernel.owner_db import db_pair
    from src.domains.insight.observability.loop_leader import LeaseLostError

    def _check_lease() -> None:
        if lock_lost is not None and lock_lost():
            log.warning("obs joint incident aborted: leader lease lost")
            if new_events:
                defer_unnotified_events(new_events, _iso(now))
            raise LeaseLostError("obs joint incident lost leader lease")
    try:
        db, db_lock = db_pair("insight")
    except Exception as e:
        log.warning(f"obs joint evaluate unavailable: {e}")
        return stats, new_events
    bucket_dt = _mr.floor_ten_min(now) - timedelta(seconds=_mr.WINDOW_TEN_MIN_SEC)
    bucket_iso = _mr._iso(bucket_dt)
    stats["bucket"] = bucket_iso
    inputs = _joint_bucket_stats(bucket_dt)
    stats["http_5xx"] = inputs["http_5xx"]
    stats["lock_over"] = inputs["lock_over"]
    hit = _policy.joint_incident_hit(inputs["http_5xx"], inputs["lock_over"])
    stats["hit"] = hit
    cur_dim = _joint_dim_key(bucket_iso, inputs["first_upstream"]) if hit else ""
    now_iso = _iso(now)
    try:
        _check_lease()
        with db_lock:
            c = db.cursor()
            _check_lease()
            for ev in _joint_firing_events(c, int(rule["id"])):
                if hit and ev["dim_key"] == cur_dim:
                    c.execute("UPDATE obs_alert_events SET value=?, last_seen_at=?, updated_at=?"
                              " WHERE id=?", (float(inputs["http_5xx"]), now_iso, now_iso, ev["id"]))
                    continue
                c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                          " last_seen_at=?, updated_at=? WHERE id=?",
                          (now_iso, now_iso, now_iso, ev["id"]))
            if not hit:
                _check_lease()
                db.commit()
                return stats, new_events
            dedup = _policy.joint_dedup_key(bucket_iso, inputs["first_upstream"])
            import uuid as _uuid
            ledger = _joint_ledger_row(c, dedup)
            if ledger:
                if not ledger["linked_issue"]:
                    _link = _covering_issue_link(c, bucket_iso, inputs["first_upstream"])
                    if _link:
                        c.execute(f"UPDATE {JOINT_LEDGER_TABLE} SET linked_issue=?,"
                                  " updated_at=? WHERE id=? AND linked_issue=''",
                                  (_link, now_iso, ledger["id"]))
                c.execute(f"UPDATE {JOINT_LEDGER_TABLE} SET replay_count=replay_count+1,"
                          " updated_at=? WHERE id=?", (now_iso, ledger["id"]))
                stats["replay"] += 1
                _check_lease()
                db.commit()
                return stats, new_events
            link = _covering_issue_link(c, bucket_iso, inputs["first_upstream"])
            _check_lease()
            c.execute(
                "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
                " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
                " last_seen_at) VALUES (?,?,?,?,'firing',?,?,?,?,?,?,?,?)",
                (int(rule["id"]), JOINT_RULE_NAME, rule.get("level") or "platform",
                 rule.get("severity") or "critical", "monitor", "db_lock_5xx_joint",
                 float(inputs["http_5xx"]), float(_policy.JOINT_HTTP_5XX_THRESHOLD),
                 cur_dim, "", now_iso, now_iso))
            ev_id = c.lastrowid
            c.execute(
                f"INSERT INTO {JOINT_LEDGER_TABLE} (id, dedup_key, bucket_start, first_upstream,"
                " http_5xx, lock_over, lock_p99, event_id, linked_issue, replay_count, source,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,0,'joint',?,?)",
                (_uuid.uuid4().hex, dedup, bucket_iso, inputs["first_upstream"],
                 int(inputs["http_5xx"]), int(inputs["lock_over"]), float(inputs["lock_p99"]),
                 int(ev_id or 0), link, now_iso, now_iso))
            _check_lease()
            db.commit()
            stats["alert_new"] += 1
            stats["ledger_new"] += 1
            if ev_id:
                new_events.append({
                    "id": ev_id, "rule_name": JOINT_RULE_NAME, "level": rule.get("level") or "platform",
                    "severity": rule.get("severity") or "critical", "metric": "db_lock_5xx_joint",
                    "value": float(inputs["http_5xx"]), "threshold": float(_policy.JOINT_HTTP_5XX_THRESHOLD),
                    "dim_key": cur_dim, "repo_key": "", "metric_name": "db_lock_5xx_joint",
                    "detail": _joint_detail_text(inputs, dedup, link),
                    "first_fired_at": now_iso, "silenced_until": "",
                })
    except LeaseLostError:
        try:
            db.rollback()
        except Exception as rb_err:
            log.warning(f"obs joint evaluate rollback failed: {rb_err}")
        raise
    except Exception as e:
        log.warning(f"obs joint evaluate failed: {e}")
    return stats, new_events


def fallback_scan_6h(now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    out: Dict[str, Any] = {"window_start": "", "peak_bucket": "",
                            "lock_over_total": 0, "hits": 0, "created": 0, "skipped": 0}
    from src.domains.insight.observability import metric_rollup as _mr
    out["window_start"] = _mr._iso(now - timedelta(seconds=_mr.FALLBACK_LOOKBACK_SEC))
    rule = _joint_rule_row()
    if not rule:
        return out
    from src.kernel.owner_db import db_pair
    try:
        db, db_lock = db_pair("insight")
    except Exception as e:
        log.warning(f"obs joint fallback unavailable: {e}")
        return out
    try:
        with db_lock:
            c = db.cursor()
            http_rows = _mr.http_5xx_windows(now - timedelta(seconds=_mr.FALLBACK_LOOKBACK_SEC), now)
            by_bucket: Dict[str, list] = {}
            for r in http_rows:
                by_bucket.setdefault(str(r.get("bucket") or ""), []).append(r)
            peaks = []
            for bucket, rows in by_bucket.items():
                total = sum(int(r.get("cnt") or 0) for r in rows)
                if total <= _policy.JOINT_HTTP_5XX_THRESHOLD:
                    continue
                head = min(rows, key=lambda r: (-int(r.get("cnt") or 0), str(r.get("service") or "")))
                peaks.append({"bucket": bucket, "total": total,
                              "first_upstream": str(head.get("service") or "")})
            peaks.sort(key=lambda p: p["bucket"])
            out["hits"] = len(peaks)
            if peaks:
                out["peak_bucket"] = max(peaks, key=lambda p: p["total"])["bucket"]
            now_iso = _iso(now)
            import uuid as _uuid
            for p in peaks:
                bucket = p["bucket"]
                service = p["first_upstream"]
                dedup = _policy.joint_dedup_key(bucket, service)
                _led = _joint_ledger_row(c, dedup)
                if _led:
                    if not _led["linked_issue"]:
                        _link = _covering_issue_link(c, bucket, service)
                        if _link:
                            c.execute(f"UPDATE {JOINT_LEDGER_TABLE} SET linked_issue=?,"
                                      " updated_at=? WHERE dedup_key=? AND linked_issue=''",
                                      (_link, now_iso, dedup))
                    out["skipped"] += 1
                    continue
                link = _covering_issue_link(c, bucket, service)
                dt = _dt(bucket)
                lock_rows = _mr.lock_hold_windows(dt, dt) if dt else []
                lock_over = sum(int(x.get("holds_over_threshold") or 0) for x in lock_rows)
                lock_p99 = max((float(x.get("lock_hold_p99") or 0) for x in lock_rows), default=0.0)
                out["lock_over_total"] += lock_over
                dim = _joint_dim_key(bucket, service)
                c.execute("SELECT id FROM obs_alert_events WHERE rule_id=? AND dim_key=?"
                          " AND status='firing' ORDER BY id DESC LIMIT 1",
                          (int(rule["id"]), dim))
                row = c.fetchone()
                ev_id = 0
                if not row:
                    c.execute(
                        "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity,"
                        " status, source, metric, value, threshold, dim_key, repo_key,"
                        " first_fired_at, last_seen_at) VALUES (?,?,?,?,'firing','monitor',"
                        "?,?,?,?,?,?,?)",
                        (int(rule["id"]), JOINT_RULE_NAME, rule.get("level") or "platform",
                         rule.get("severity") or "critical", "db_lock_5xx_joint",
                         float(p["total"]), float(_policy.JOINT_HTTP_5XX_THRESHOLD),
                         dim, "", now_iso, now_iso))
                    ev_id = int(c.lastrowid or 0)
                else:
                    ev_id = int(row[0]) if row else 0
                c.execute(
                    f"INSERT OR IGNORE INTO {JOINT_LEDGER_TABLE} (id, dedup_key, bucket_start,"
                    " first_upstream, http_5xx, lock_over, lock_p99, event_id, linked_issue,"
                    " replay_count, source, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,0,'fallback',?,?)",
                    (_uuid.uuid4().hex, dedup, bucket, service, int(p["total"]),
                     int(lock_over), round(lock_p99, 3), int(ev_id or 0), link, now_iso, now_iso))
                out["created"] += 1
            db.commit()
    except Exception as e:
        log.warning(f"obs joint fallback failed: {e}")
    return out


def _scan_gap_open_events(rules: List[Dict[str, Any]],
                          open_cache: Dict[Tuple[int, str], Dict[str, Any]],
                          new_events: List[Dict[str, Any]], seen_ids: set,
                          now: datetime) -> None:
    by_rule: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for (_rid, _dim), _ev in open_cache.items():
        by_rule.setdefault(_rid, {})[_dim] = _ev
    for r in rules:
        if (r.get("kind") or "metric") != "gap":
            continue
        _scan_open_event_policy(
            r, by_rule.get(int(r["id"]), {}), new_events, seen_ids, now)


def count_firing_alert_events(ids: tuple[int, ...]) -> int:
    """Count still-firing alert events among the given ids."""
    from src.kernel.owner_db import db_pair
    from src.kernel.session_manager import _is_mysql_backend
    ids = tuple(int(i) for i in ids)
    if not ids:
        return 0
    db, db_lock = db_pair("insight")
    placeholders = ",".join("?" for _ in ids)
    with db_lock:
        c = db.cursor()
        if _is_mysql_backend():
            c.execute("SELECT 1 FROM information_schema.tables "
                      "WHERE table_schema=DATABASE() AND table_name='obs_alert_events'")
        else:
            c.execute("SELECT 1 FROM sqlite_master WHERE name='obs_alert_events' "
                      "AND type IN ('table','view')")
        if c.fetchone() is None:
            return 0
        c.execute(
            f"SELECT COUNT(*) FROM obs_alert_events WHERE id IN ({placeholders})"
            " AND status='firing'", ids)
        row = c.fetchone()
    return int(row[0] or 0) if row else 0


def defer_unnotified_events(events: List[Dict[str, Any]], now_iso: Optional[str] = None) -> int:
    ids = sorted({int(e.get("id") or 0) for e in (events or []) if int(e.get("id") or 0) > 0})
    if not ids:
        return 0
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    stamp = now_iso or _iso(_now())
    changed = 0
    try:
        with db_lock:
            c = db.cursor()
            for eid in ids:
                c.execute(
                    "UPDATE obs_alert_events SET notify_deferred=1, updated_at=?"
                    " WHERE id=? AND status='firing'"
                    " AND (last_notified_at IS NULL OR last_notified_at='')",
                    (stamp, eid))
                changed += int(getattr(c, "rowcount", 0) or 0)
            db.commit()
    except Exception as e:
        log.warning(f"obs alert mark deferred failed: {e}")
    return changed


def evaluate_rules(lock_lost=None) -> Dict[str, Any]:
    global _joint_fallback_last_hour, _repo_metrics_ok
    from src.kernel.owner_db import db_pair
    from src.domains.insight.observability.loop_leader import LeaseLostError

    def _check_lease() -> None:
        if lock_lost is not None and lock_lost():
            log.warning("obs alert evaluation aborted: leader lease lost")
            if new_events:
                defer_unnotified_events(new_events, now_iso)
            raise LeaseLostError("obs alert evaluation lost leader lease")

    db, db_lock = db_pair("insight")
    now = _now()
    now_iso = _iso(now)
    fired = resolved = 0
    evaluated = skipped = 0
    new_events: List[Dict[str, Any]] = []
    _seen_ids: set = set()

    try:
        rules = [r for r in list_rules() if int(r.get("enabled") or 0) == 1]
    except Exception as e:
        log.warning(f"obs evaluate: load rules failed: {e}")
        return {"fired": 0, "resolved": 0, "evaluated": 0, "skipped": 0}

    repo_m, _repo_ok, _repo_src_ok = _repo_metrics_state()
    _repo_metrics_ok = _repo_ok
    _repo_metric_sources_ok.clear()
    _repo_metric_sources_ok.update(_repo_src_ok)
    plat_m = _platform_metrics()
    plat_dims = _platform_dim_metrics()

    _enabled_ids = [int(r["id"]) for r in rules]
    _open_cache = _open_events_cache(_enabled_ids)
    _open_by_rule: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for (_rid, _dim), _ev in _open_cache.items():
        _open_by_rule.setdefault(_rid, {})[_dim] = _ev

    with db_lock:
        c = db.cursor()
        for r in rules:
            _check_lease()
            if (r.get("kind") or "metric") not in ("metric",):
                continue
            name = r["name"]
            rule_id = int(r["id"])
            metric = r["metric"]
            thr = float(r["threshold"])
            cmp_fn = _COMPARATORS.get(r["comparator"] or "gt")
            if not cmp_fn:
                skipped += 1
                continue

            _pdims = (plat_dims.get(metric) or {}) if r.get("level") == "platform" else {}
            if r.get("level") == "platform":
                _dims_values: Dict[str, float] = dict(_pdims)
                if len(_dims_values) > PLATFORM_DIM_LIMIT:
                    _ranked = sorted(_dims_values.items(), key=lambda kv: (-float(kv[1]), kv[0]))
                    _keep = max(1, PLATFORM_DIM_LIMIT - 1)
                    _head = dict(_ranked[:_keep])
                    _folded = _ranked[_keep:]
                    _head[FOLDED_DIM_KEY] = float(sum(float(v) for _, v in _folded))
                    _folded_counts[(name, FOLDED_DIM_KEY)] = len(_folded)
                    log.warning(f"obs alert dims folded: rule={name} kept={_keep} "
                                f"folded={len(_folded)}")
                    _dims_values = _head
                else:
                    _folded_counts.pop((name, FOLDED_DIM_KEY), None)
                dims = [(dk, "") for dk in _dims_values] if _dims_values else [("global", "")]
            else:
                _dims_values = {}
                dims = [(f"repo:{rk}", rk) for rk in repo_m.keys()]

            _evaluated_dims: set = set()
            _evaluated_dim_keys: set = set()
            for dim_key, repo_key in dims:
                _check_lease()
                if r.get("level") == "platform":
                    val = _dims_values.get(dim_key) if _dims_values else plat_m.get(metric)
                else:
                    val = repo_m.get(repo_key, {}).get(metric)
                evaluated += 1
                key = f"{name}|{dim_key}"
                _evaluated_dims.add(key)
                _evaluated_dim_keys.add(dim_key)

                if val is None:
                    _pending.pop(key, None)
                    open_ev = _open_event(c, rule_id, dim_key, _open_cache)
                    if (open_ev is not None and r.get("level") != "platform"
                            and _repo_ok):
                        _resolve_open_event(c, rule_id, dim_key, open_ev["id"], now_iso,
                                            _open_cache, _open_by_rule)
                        resolved += 1
                    skipped += 1
                    continue

                hit = cmp_fn(float(val), thr)
                if hit:
                    first = _pending.get(key)
                    if first is None:
                        _pending[key] = now.timestamp()
                        first = _pending[key]
                    open_ev = _open_event(c, rule_id, dim_key, _open_cache)
                    if open_ev is None:
                        if now.timestamp() - first >= float(r["for_sec"] or 0):
                            c.execute(
                                "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity,"
                                " status, source, metric, value, threshold, dim_key, repo_key,"
                                " first_fired_at, last_seen_at) VALUES (?,?,?,?,'firing',?,?,?,?,?,?,?,?)",
                                (rule_id, name, r.get("level") or "user", r.get("severity") or "warning",
                                 _event_source(r), metric, float(val), thr, dim_key, repo_key,
                                 now_iso, now_iso))
                            fired += 1
                            ev_id = c.lastrowid
                            db.commit()
                            if ev_id:
                                _open_cache[(rule_id, dim_key)] = {
                                    "id": ev_id, "dim_key": dim_key, "repo_key": repo_key,
                                    "first_fired_at": now_iso, "last_seen_at": now_iso,
                                    "value": float(val), "silenced_until": "",
                                    "last_notified_at": "", "escalated_at": "",
                                    "notify_deferred": 0, "notify_count": 0}
                                _open_by_rule.setdefault(rule_id, {})[dim_key] = _open_cache[(rule_id, dim_key)]
                            if ev_id:
                                _seen_ids.add(int(ev_id))
                            new_events.append({
                                "id": ev_id, "rule_name": name, "level": r.get("level") or "user",
                                "severity": r.get("severity") or "warning", "metric": metric,
                                "value": float(val), "threshold": thr, "dim_key": dim_key,
                                "repo_key": repo_key, "metric_name": metric,
                                "detail": (_serial_pr_detail_text(repo_m, repo_key)
                                           if metric == "serial_pr_blocked" else ""),
                                "first_fired_at": now_iso, "silenced_until": "",
                            })
                    else:
                        c.execute("UPDATE obs_alert_events SET value=?, last_seen_at=?, updated_at=?"
                                  " WHERE id=?", (float(val), now_iso, now_iso, open_ev["id"]))
                else:
                    _pending.pop(key, None)
                    open_ev = _open_event(c, rule_id, dim_key, _open_cache)
                    if open_ev is not None and (r.get("level") == "platform" or _repo_ok):
                        _resolve_open_event(c, rule_id, dim_key, open_ev["id"], now_iso,
                                            _open_cache, _open_by_rule)
                        resolved += 1

            _prefix = f"{name}|"
            for _stale in [k for k in _pending
                           if k.startswith(_prefix) and k not in _evaluated_dims]:
                _pending.pop(_stale, None)

            if (r.get("level") == "platform" and metric in _PLATFORM_DIM_METRICS
                    and _platform_dim_metrics_ok):
                for _odim, _oev in list(_open_by_rule.get(rule_id, {}).items()):
                    if _odim in _evaluated_dim_keys:
                        continue
                    _resolve_open_event(c, rule_id, _odim, _oev["id"], now_iso,
                                        _open_cache, _open_by_rule, _seen_ids)
                    resolved += 1

            if (r.get("level") != "platform" and metric in _SILENCE_RESOLVE_USER_METRICS
                    and _repo_ok):
                for _odim, _oev in list(_open_by_rule.get(rule_id, {}).items()):
                    if _odim in _evaluated_dim_keys:
                        continue
                    _resolve_open_event(c, rule_id, _odim, _oev["id"], now_iso,
                                        _open_cache, _open_by_rule, _seen_ids)
                    resolved += 1

            if (r.get("level") != "platform" and metric in _REPO_DIM_METRICS
                    and _repo_src_ok.get(metric)):
                for _odim, _oev in list(_open_by_rule.get(rule_id, {}).items()):
                    if _odim in _evaluated_dim_keys:
                        continue
                    _resolve_open_event(c, rule_id, _odim, _oev["id"], now_iso,
                                        _open_cache, _open_by_rule, _seen_ids)
                    resolved += 1

            try:
                for _cached in list(_open_by_rule.get(rule_id, {}).values()):
                    open_ev = dict(_cached)
                    open_ev.update({"rule_name": name, "level": r.get("level") or "user",
                                    "metric": metric, "threshold": thr,
                                    "severity": r.get("severity") or "warning"})
                    if int(open_ev["id"]) in _seen_ids:
                        continue
                    esc = _policy.escalation_due(r, open_ev, now)
                    if esc:
                        c.execute("UPDATE obs_alert_events SET escalated_at=?, updated_at=?"
                                  " WHERE id=?", (now_iso, now_iso, int(open_ev["id"])))
                        open_ev["escalated"] = True
                        open_ev["severity"] = esc["severity"]
                        open_ev["_escalate_channels"] = esc.get("channels") or ""
                        if metric == "serial_pr_blocked":
                            open_ev["detail"] = _serial_pr_detail_text(
                                repo_m, open_ev.get("repo_key") or "")
                        _seen_ids.add(int(open_ev["id"]))
                        new_events.append(open_ev)
                        log.info(f"obs alert escalated: rule={name} dim={open_ev['dim_key']} "
                                 f"after={esc['after_sec']}s → {esc['severity']}")
                        continue
                    renominate = False
                    if int(open_ev.get("notify_deferred") or 0) == 1:
                        renominate = (not open_ev.get("last_notified_at")) and \
                            _policy.in_notify_window(
                                _policy.parse_notify_window(r.get("notify_window_json")), now)
                    elif _policy.repeat_due(r, open_ev, now):
                        renominate = True
                    if renominate:
                        if metric == "serial_pr_blocked":
                            open_ev["detail"] = _serial_pr_detail_text(
                                repo_m, open_ev.get("repo_key") or "")
                        _seen_ids.add(int(open_ev["id"]))
                        new_events.append(open_ev)
            except Exception as e:
                log.warning(f"obs alert policy scan failed (rule={name}): {e}")
        db.commit()

    if fired or resolved:
        log.info(f"obs alerts: evaluated={evaluated} fired={fired} resolved={resolved}")

    _check_lease()
    gap_stats = {"gap_fired": 0, "gap_resolved": 0, "gap_evaluated": 0}
    try:
        from src.domains.insight.observability import gap as _gap
        gap_stats = _gap.probe_all(_open_cache)
    except Exception as e:
        log.warning(f"obs gap probe failed: {e}")
    _check_lease()
    _gap_events = gap_stats.get("events") or []
    for _ge in _gap_events:
        if int(_ge.get("id") or 0):
            _seen_ids.add(int(_ge["id"]))
    new_events.extend(_gap_events)
    try:
        _scan_gap_open_events(rules, _open_cache, new_events, _seen_ids, now)
    except Exception as e:
        log.warning(f"obs alert policy scan failed (gap): {e}")

    _check_lease()
    joint_stats: Dict[str, Any] = {"bucket": "", "http_5xx": 0, "lock_over": 0, "hit": False,
                                    "alert_new": 0, "ledger_new": 0, "replay": 0}
    fallback_stats: Dict[str, Any] = {}
    try:
        _flush_joint_windows()
        joint_stats, joint_new = evaluate_joint_incident(now, lock_lost=lock_lost)
        new_events.extend(joint_new)
        _hour_key = now.strftime("%Y%m%d%H")
        if (not joint_new and fired == 0 and not gap_stats.get("gap_fired")
                and _joint_fallback_last_hour != _hour_key):
            _joint_fallback_last_hour = _hour_key
            fallback_stats = fallback_scan_6h(now)
    except LeaseLostError:
        if new_events:
            defer_unnotified_events(new_events, now_iso)
        raise
    except Exception as e:
        log.warning(f"obs joint incident stage failed: {e}")
    if joint_stats:
        log.info("obs joint incident: bucket={bucket} http_5xx={http_5xx} lock_over={lock_over} "
                 "hit={hit} alert_new={alert_new} ledger_new={ledger_new} replay={replay}"
                 .format(**joint_stats))
    if fallback_stats:
        log.info("obs joint fallback6h: window={window_start} peak_bucket={peak_bucket} "
                 "lock_over={lock_over_total} hits={hits} created={created} skipped={skipped}"
                 .format(**fallback_stats))

    _check_lease()
    return {"fired": fired + gap_stats.get("gap_fired", 0),
            "resolved": resolved + gap_stats.get("gap_resolved", 0),
            "evaluated": evaluated + gap_stats.get("gap_evaluated", 0),
            "skipped": skipped, "new_events": new_events,
            "metric_fired": fired, "metric_resolved": resolved,
            "gap_fired": gap_stats.get("gap_fired", 0),
            "gap_resolved": gap_stats.get("gap_resolved", 0),
            "joint": joint_stats, "fallback_6h": fallback_stats}



def _rule_by_name(name: str) -> Dict[str, Any]:
    for r in list_rules():
        if r.get("name") == name:
            return r
    return {}


def _normalize_alert_uids(values) -> list[Any]:
    from src.kernel.user_ids import has_user_id, norm_uid
    out: list[Any] = []
    seen = set()
    for value in values:
        uid = norm_uid(value)
        if not has_user_id(uid):
            continue
        key = str(uid)
        if key in seen:
            continue
        seen.add(key)
        out.append(uid)
    return out


def _owner_uid_from_username(owner_name: Any) -> Any:
    username = str(owner_name or "").strip()
    if username.lower().startswith("admin:"):
        username = username.split(":", 1)[1].strip()
    if not username:
        return None
    uids = _normalize_alert_uids([_mgmt_alerts.active_account_id_by_username(username)])
    return uids[0] if uids else None


def _recipient_scopes(event: dict[str, Any]) -> list[tuple[str, str]]:
    if "_scopes" in event:
        return [(str(rk or ""), str(dk or "")) for rk, dk in (event.get("_scopes") or [])]
    repo_key = str(event.get("repo_key") or "").strip()
    dim_key = str(event.get("dim_key") or "").strip()
    if dim_key:
        return [(repo_key, dim_key)]
    if repo_key:
        return [(repo_key, "")]
    return [(str(rk or "").strip(), "") for rk in (event.get("repo_keys") or [])
            if str(rk or "").strip()]


def _recipient_uids_for_event(event: dict[str, Any],
                              rule: dict[str, Any] | None = None) -> tuple[list[Any], bool]:
    try:
        level = str((rule or {}).get("level") or event.get("level") or "").strip().lower()
        if level == "platform":
            return _normalize_alert_uids(_mgmt_alerts.platform_admin_user_ids()), False
        if level != "user":
            return [], False
        repo_keys = set()
        runtime_ids = set()
        want_admins = False
        for repo_key, dim_key in _recipient_scopes(event):
            if dim_key.startswith("runtime:"):
                try:
                    runtime_id = int(dim_key.split(":", 1)[1])
                except (TypeError, ValueError):
                    continue
                if runtime_id > 0:
                    runtime_ids.add(runtime_id)
                continue
            if dim_key.startswith("cred:"):
                continue
            if dim_key.startswith("repo:"):
                repo_key = dim_key.split(":", 1)[1].strip() or repo_key
            if repo_key:
                repo_keys.add(repo_key)
        uids: list[Any] = []
        if repo_keys:
            uids.extend(_mgmt_alerts.repo_member_user_ids(sorted(repo_keys)))
        if runtime_ids:
            owners = _rt_alerts.runtime_credential_alert_owners(sorted(runtime_ids))
            for runtime_id in sorted(runtime_ids):
                owner = owners.get(runtime_id)
                if not owner:
                    continue
                scope, owner_name, cred_repo = owner
                scope = str(scope or "").strip().lower()
                if scope == "global":
                    want_admins = True
                elif scope == "repo" and cred_repo:
                    uids.extend(_mgmt_alerts.repo_member_user_ids([cred_repo]))
                else:
                    uid = _owner_uid_from_username(owner_name)
                    if uid is not None:
                        uids.append(uid)
        if want_admins:
            uids.extend(_mgmt_alerts.platform_admin_user_ids())
        return _normalize_alert_uids(uids), False
    except Exception as e:
        log.warning(f"obs alert recipients lookup failed: {e}")
        return [], True


def _recipients_for_event(event: dict[str, Any],
                          rule: dict[str, Any] | None = None) -> list[tuple]:
    from src.domains.runtime.issues_center import _get_feishu_open_id_by_user_id
    uids, lookup_failed = _recipient_uids_for_event(event, rule)
    out: List[tuple] = []
    for uid in uids:
        try:
            oid = _get_feishu_open_id_by_user_id(uid)
        except Exception as e:
            lookup_failed = True
            log.warning(f"obs alert feishu open_id lookup failed for user={uid}: {e}")
            continue
        if oid:
            out.append((uid, oid))
    return out, lookup_failed


def _mark_notified(event_ids: List[int], now_iso: str) -> None:
    if not event_ids:
        return
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            for eid in event_ids:
                c.execute("UPDATE obs_alert_events SET notify_count=notify_count+1,"
                          " last_notified_at=?, notify_deferred=0, updated_at=? WHERE id=?",
                          (now_iso, now_iso, int(eid)))
            db.commit()
    except Exception as e:
        log.warning(f"obs mark notified failed: {e}")


def _mark_escalated(event_ids: List[int], now_iso: str) -> None:
    if not event_ids:
        return
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            for eid in event_ids:
                c.execute("UPDATE obs_alert_events SET escalated_at=?, updated_at=? WHERE id=?",
                          (now_iso, now_iso, int(eid)))
            db.commit()
    except Exception as e:
        log.warning(f"obs mark escalated failed: {e}")


def _mark_deferred(event_id: int, now_iso: str) -> None:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE obs_alert_events SET notify_deferred=1, updated_at=? WHERE id=?",
                      (now_iso, int(event_id)))
            db.commit()
    except Exception as e:
        log.warning(f"obs mark deferred failed: {e}")


def _mark_escalation_undeliverable(event_ids: List[int], rule_name: Any,
                                   dim_key: Any, now_iso: str) -> None:
    _mark_escalated(event_ids, now_iso)
    log.info(f"obs alert escalation undeliverable: {rule_name} {dim_key}")


def escalation_pending(rule: Dict[str, Any], ev: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    return _policy.escalation_pending(rule, ev, now)


async def _send_event_text(rule: Dict[str, Any], ev: Dict[str, Any], text: str,
                           stats: Dict[str, int]) -> bool:
    chans = (rule.get("notify_channels") or "").strip()
    did_send = False
    if "feishu" in chans:
        recipients, lookup_failed = _recipients_for_event(ev, rule)
        if lookup_failed:
            stats["failed"] += 1
        if not recipients:
            if not lookup_failed:
                stats["no_recipient"] += 1
                target = (ev.get("repo_key") or ev.get("dim_key")
                          or rule.get("level") or "unscoped")
                log.info(f"obs alert feishu: 无可用收件人（范围 {target}），仅记录: {text}")
        for uid, open_id in recipients:
            try:
                from src.domains.runtime.issues_center import _resolve_user_chat_bot
                from src.domains.runtime.public import feishu_api
                ctx = _resolve_user_chat_bot(None, uid)
                api = feishu_api(ctx.app_id) if ctx else None
                if not ctx or not api:
                    stats["skipped"] += 1
                    log.info(f"obs alert feishu: user={uid} 未配置/未连接本人 chat bot，跳过")
                    continue
                mid = await api.send_text_to_user(ctx, open_id, text)
                if mid:
                    stats["sent"] += 1
                    did_send = True
                else:
                    stats["failed"] += 1
            except Exception as e:
                stats["failed"] += 1
                log.warning(f"obs alert feishu send to user={uid} failed: {e}")
    if "webhook" in chans:
        try:
            _notify_webhook(rule, ev, text=text)
            did_send = True
        except Exception as e:
            stats["failed"] += 1
            log.warning(f"obs alert webhook failed: {e}")
    return did_send


async def notify_fired_events(events: List[Dict[str, Any]], lock_lost=None) -> Dict[str, int]:
    stats = {"sent": 0, "failed": 0, "skipped": 0, "no_recipient": 0,
             "deferred": 0, "aggregated": 0}
    if not events:
        return stats
    now = _now()
    now_iso = _iso(now)

    for idx, ev in enumerate(events):
        if lock_lost is not None and lock_lost():
            defer_unnotified_events(events[idx:], now_iso)
            from src.domains.insight.observability.loop_leader import LeaseLostError
            log.warning("obs alert notify aborted: leader lease lost")
            raise LeaseLostError("obs alert notify lost leader lease")
        rule = _rule_by_name(ev.get("rule_name") or "")
        if ev.get("_escalate_channels"):
            rule = {**rule, "notify_channels": ev["_escalate_channels"]}
        action, reason = _policy.decide_notify(rule, ev, now)
        if action == "skip":
            stats["skipped"] += 1
            if reason == "no_channel" and int(ev.get("id") or 0):
                _mark_notified([], now_iso)
                try:
                    from src.kernel.owner_db import db_pair as _db_pair
                    _db, _lock = _db_pair("insight")
                    with _lock:
                        _c = _db.cursor()
                        _c.execute("UPDATE obs_alert_events SET notify_deferred=0 WHERE id=?",
                                   (int(ev["id"]),))
                        _db.commit()
                except Exception:
                    pass
                if ev.get("escalated"):
                    _mark_escalation_undeliverable([int(ev["id"])], ev.get("rule_name"),
                                                    ev.get("dim_key"), now_iso)
            continue
        if action == "defer":
            stats["deferred"] += 1
            if int(ev.get("id") or 0):
                _mark_deferred(int(ev["id"]), now_iso)
            log.info(f"obs alert deferred (通知时段外，仅记录): {ev.get('rule_name')} "
                     f"{ev.get('dim_key')}")
            continue
        if action == "aggregate":
            stats["aggregated"] += 1
            _policy.AGGREGATOR.add(rule, ev, now)
            continue

        text = _event_text(ev, rule)
        before_failed = int(stats.get("failed") or 0)
        did_send = await _send_event_text(rule, ev, text, stats)
        if did_send:
            log.info(f"obs alert notified: {text}")
            if int(ev.get("id") or 0):
                _mark_notified([int(ev["id"])], now_iso)
                if ev.get("escalated"):
                    _mark_escalated([int(ev["id"])], now_iso)
        elif (ev.get("escalated") and int(ev.get("id") or 0)
              and int(stats.get("failed") or 0) <= before_failed):
            _mark_escalation_undeliverable([int(ev["id"])], ev.get("rule_name"),
                                            ev.get("dim_key"), now_iso)
    return stats


async def flush_aggregates() -> Dict[str, int]:
    stats = {"sent": 0, "failed": 0, "no_recipient": 0, "summaries": 0}
    try:
        due = _policy.AGGREGATOR.due(_now())
    except Exception as e:
        log.warning(f"obs aggregate flush failed to collect: {e}")
        return stats
    if not due:
        return stats
    now_iso = _iso(_now())
    for g in due:
        rule = _rule_by_name(g.get("rule_name") or "") or {}
        if g.get("escalated") and g.get("escalate_channels"):
            rule = {**rule, "notify_channels": g["escalate_channels"]}
        if not (rule.get("notify_channels") or "").strip():
            log.info(f"obs aggregate summary (无渠道，仅记录): {_aggregate_text(g)}")
            _mark_notified([int(x) for x in (g.get("event_ids") or [])], now_iso)
            if g.get("escalated_ids"):
                _mark_escalation_undeliverable([int(x) for x in g["escalated_ids"]],
                                                g.get("rule_name"), "", now_iso)
            continue
        text = _aggregate_text(g)
        ev_like = {"_scopes": list(g.get("scopes") or []),
                   "rule_name": g.get("rule_name"), "level": g.get("level")}
        before_failed = int(stats.get("failed") or 0)
        did_send = await _send_event_text(rule, ev_like, text, stats)
        stats["summaries"] += 1
        if did_send:
            log.info(f"obs aggregate notified: {text}")
        _mark_notified([int(x) for x in (g.get("event_ids") or [])], now_iso)
        if g.get("escalated_ids"):
            if did_send:
                _mark_escalated([int(x) for x in g["escalated_ids"]], now_iso)
            elif int(stats.get("failed") or 0) <= before_failed:
                _mark_escalation_undeliverable([int(x) for x in g["escalated_ids"]],
                                                g.get("rule_name"), "", now_iso)
    return stats


def _aggregate_text(g: Dict[str, Any]) -> str:
    sev = _policy.normalize_severity(g.get("severity"))
    tag = "·升级" if g.get("escalated") else ""
    dims = g.get("dims") or []
    shown = "、".join(d.split(":", 1)[-1] for d in dims[:8])
    more = f" 等 {len(dims)} 处" if len(dims) > 8 else ""
    mode = g.get("mode")
    mode_cn = {"rule": "同规则窗口合并", "period": "周期汇总"}.get(str(mode), str(mode))
    maxv = g.get("max_value")
    return (f"[Grape 告警·汇总{tag}·{sev}] {g.get('rule_name')}（{mode_cn}）\n"
            f"受影响 {len(dims)} 个维度：{shown}{more}\n"
            f"最大当前值 {maxv}（阈值 {g.get('threshold')}）")


async def send_test_notification(user: Dict[str, Any]) -> Dict[str, Any]:
    from src.kernel.user_ids import norm_uid
    uid = norm_uid(user.get("id") or 0)
    from src.domains.runtime.issues_center import _get_feishu_open_id_by_user_id, _resolve_user_chat_bot
    open_id = ""
    try:
        open_id = _get_feishu_open_id_by_user_id(uid) or ""
    except Exception:
        open_id = ""
    if not open_id:
        return {"ok": False, "reason": "no_open_id",
                "message": "本人未绑定飞书身份（unified_user_mapping.feishu_open_id 为空）——"
                           "请先在「Chat Agent」页扫码配置飞书"}
    ctx = _resolve_user_chat_bot(None, uid)
    if not ctx:
        return {"ok": False, "reason": "no_bot",
                "message": "本人 chat bot 未配置（grape_t_channel_installation 无活跃飞书安装）——"
                           "请先在「Chat Agent」页扫码配置飞书"}
    from src.domains.runtime.public import feishu_api
    api = feishu_api(ctx.app_id)
    if not api:
        return {"ok": False, "reason": "no_api", "message": "IM 客户端未初始化"}
    text = ("[Grape 告警·测试] 这是一条测试告警，用于验证飞书通知通道。"
            f"链路：{ctx.app_id[:20]} → 你的飞书私聊。看到即可忽略。")
    try:
        mid = await api.send_text_to_user(ctx, open_id, text)
    except Exception as e:
        return {"ok": False, "reason": "send_failed", "message": f"发送异常：{e}"}
    if not mid:
        return {"ok": False, "reason": "send_failed",
                "message": "飞书接口未返回 message_id（token 或权限问题），请查服务端日志"}
    return {"ok": True, "app_id": ctx.app_id[:20], "message_id": mid,
            "message": "测试告警已发出，请查看你的飞书私聊"}


def _event_text(ev: Dict[str, Any], rule: Dict[str, Any]) -> str:
    rk = ev.get("repo_key") or ""
    where = rk.split(":", 1)[1] if ":" in rk else (rk or "平台")
    dk = str(ev.get("dim_key") or "")
    if not rk and dk.startswith("cred:"):
        where = dk
    elif not rk and dk == FOLDED_DIM_KEY:
        n = _folded_counts.get((str(ev.get("rule_name") or ""), dk))
        where = f"{dk}（已折叠 {n} 维）" if n else dk
    desc = (rule or {}).get("description") or ""
    val = ev.get("value")
    m = str(ev.get("metric") or "")
    if val is not None and ("rate" in m or "usage" in m):
        try:
            val = f"{round(float(val) * 100, 1)}%"
        except Exception:
            pass
    sev = _policy.normalize_severity(ev.get("severity"))
    tag = "·升级" if ev.get("escalated") else ""
    detail = str(ev.get("detail") or "").strip()
    return (f"[Grape 告警{tag}·{sev}] {ev.get('rule_name')} @ {where}\n"
            f"当前值 {val}（阈值 {ev.get('threshold')}）\n{desc}"
            + (f"\n{detail}" if detail else ""))


def _notify_webhook(rule: Dict[str, Any], event: Dict[str, Any], text: str = "") -> None:
    import json as _json
    import os as _os
    import urllib.request as _urlreq
    hook = (_os.environ.get("OBS_ALERT_WEBHOOK_URL") or "").strip()
    text = text or _event_text(event, rule)
    if not hook:
        log.info(f"obs alert[webhook] 未配置 OBS_ALERT_WEBHOOK_URL，仅记录: {text}")
        return
    body = _json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    req = _urlreq.Request(hook, data=body, headers={"Content-Type": "application/json"})
    _urlreq.urlopen(req, timeout=5).read()



def firing_summary(user: Dict[str, Any], repo: str = "") -> Dict[str, Any]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    empty_summary = {"firing": 0, "critical": 0, "latest": None, "escalated": 0,
                     "deferred": 0, "by_severity": {s: 0 for s in _policy.SEVERITIES}}
    where, params, empty = _event_scope(user, repo)
    if empty:
        return empty_summary
    by_sev = {s: 0 for s in _policy.SEVERITIES}
    total = critical = esc = deferred = 0
    latest = None
    try:
        c = db.cursor()
        with db_lock:
            c.execute("SELECT severity, COUNT(*),"
                      " SUM(CASE WHEN COALESCE(escalated_at,'') <> '' THEN 1 ELSE 0 END),"
                      " SUM(CASE WHEN COALESCE(notify_deferred,0) = 1 THEN 1 ELSE 0 END)"
                      f" FROM obs_alert_events WHERE {where} AND status='firing'"
                      " GROUP BY severity", tuple(params))
        for _sev, _n, _esc, _dfr in c.fetchall():
            _n = int(_n or 0)
            total += _n
            esc += int(_esc or 0)
            deferred += int(_dfr or 0)
            by_sev[_policy.normalize_severity(_sev)] += _n
            if _policy.severity_rank(_sev) <= _policy.SEVERITY_RANK["severe"]:
                critical += _n
        with db_lock:
            c.execute("SELECT id, rule_name, level, severity, status, source, metric, value,"
                      " threshold, dim_key, repo_key, first_fired_at, last_seen_at, resolved_at,"
                      " silenced_until, notify_count, last_notified_at, escalated_at, notify_deferred"
                      f" FROM obs_alert_events WHERE {where} AND status='firing'"
                      " ORDER BY last_seen_at DESC, id DESC LIMIT 1", tuple(params))
        _desc = list(getattr(c, "description", None) or [])
        row = c.fetchone()
        if row:
            latest = dict(zip([d[0] for d in _desc], row))
            _dim = str(latest.get("dim_key") or "")
            latest["scope_kind"] = "device" if _dim.startswith("runtime:") else "repo"
    except Exception as e:
        log.warning(f"obs firing_summary failed: {e}")
        return empty_summary
    return {"firing": total, "critical": critical, "latest": latest,
            "escalated": esc, "deferred": deferred, "by_severity": by_sev}


def visible_runtime_dim_keys(user: Dict[str, Any], repo_keys: List[str]) -> List[str]:
    from src.domains.insight.observability.overview import _cred_visibility
    ids: List[int] = []
    try:
        from src.domains.insight.observability.overview import is_personal_scope
        _org_id = str(user.get("org_id") or "") if isinstance(user, dict) else ""
        _is_personal = is_personal_scope(_org_id)
        ids = _rt_alerts.credential_ids_visible(
            org_id=_org_id, personal_org=_is_personal,
            uname=(user.get("username") or "") if isinstance(user, dict) else "",
            repo_keys=list(repo_keys or []))
    except Exception as e:
        log.warning(f"obs visible runtimes failed: {e}")
    return [f"runtime:{i}" for i in ids]


def _event_scope(user: Dict[str, Any], repo: str = "") -> Tuple[str, List[Any], bool]:
    from src.domains.insight.observability.overview import RepoNotVisible, visible_repo_keys
    visible = set(visible_repo_keys(user))
    if repo:
        from src.kernel.repo_key import to_repo_key
        want = {to_repo_key(repo), to_repo_key(repo, "github")}
        hit = sorted(want & visible)
        if not hit:
            raise RepoNotVisible(repo)
        visible = set(hit)
    if not visible:
        return "", [], True

    dim_keys = visible_runtime_dim_keys(user, sorted(visible))
    ph = ",".join("?" * len(visible))
    where = f"level='user' AND (repo_key IN ({ph})"
    params: List[Any] = list(sorted(visible))
    if dim_keys:
        dph = ",".join("?" * len(dim_keys))
        where += f" OR (dim_key IN ({dph}) AND substr(dim_key, 1, 8) = 'runtime:')"
        params.extend(dim_keys)
    where += ")"
    return where, params, False


def list_events(user: Dict[str, Any], status: str = "", limit: int = 50,
                repo: str = "", q: str = "") -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    where, params, empty = _event_scope(user, repo)
    if empty:
        return []
    sql = ("SELECT id, rule_name, level, severity, status, source, metric, value, threshold,"
           " dim_key, repo_key, first_fired_at, last_seen_at, resolved_at, silenced_until,"
           " notify_count, last_notified_at, escalated_at, notify_deferred"
           " FROM obs_alert_events"
           f" WHERE {where}")
    if status:
        sql += " AND status=?"
        params.append(status)
    if q:
        sql += " AND (rule_name LIKE ? OR dim_key LIKE ?)"
        params.extend([f"%{q}%"] * 2)
    sql += " ORDER BY last_seen_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    out: List[Dict[str, Any]] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            cols = [d[0] for d in c.description]
            out = [dict(zip(cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"obs list_events failed: {e}")
    for ev in out:
        _dim = str(ev.get("dim_key") or "")
        ev["scope_kind"] = "device" if _dim.startswith("runtime:") else "repo"
    return out


def list_events_all(status: str = "", limit: int = 100, repo: str = "",
                    q: str = "") -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    sql = ("SELECT id, rule_name, level, severity, status, source, metric, value, threshold,"
           " dim_key, repo_key, first_fired_at, last_seen_at, resolved_at, silenced_until,"
           " notify_count, last_notified_at, escalated_at, notify_deferred"
           " FROM obs_alert_events WHERE 1=1")
    params: List[Any] = []
    if repo:
        from src.kernel.repo_key import to_repo_key
        sql += " AND repo_key IN (?,?)"
        params.extend([to_repo_key(repo), to_repo_key(repo, "github")])
    if status:
        sql += " AND status=?"
        params.append(status)
    if q:
        sql += " AND (rule_name LIKE ? OR dim_key LIKE ?)"
        params.extend([f"%{q}%"] * 2)
    sql += " ORDER BY last_seen_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    out: List[Dict[str, Any]] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            cols = [d[0] for d in c.description]
            out = [dict(zip(cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"obs list_events_all failed: {e}")
    return out


def resolve_serial_pr_events(repo_key: str) -> int:
    """人工放行后收口该仓库的串行 PR firing 事件（Issue #6704）。返回收口条数。

    覆盖 SERIAL_PR_RULE_NAMES 家族规则（明细 + 年龄分级三档）。下一轮求值指标归 0
    也会自然 resolved，这里显式收口让放行动作立即生效（接口返回值可回显）。
    """
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now_iso = _iso(_now())
    try:
        with db_lock:
            c = db.cursor()
            ph = ",".join("?" * len(SERIAL_PR_RULE_NAMES))
            c.execute(
                "UPDATE obs_alert_events SET status='resolved', resolved_at=?, last_seen_at=?,"
                f" updated_at=? WHERE status='firing' AND rule_name IN ({ph}) AND repo_key=?",
                (now_iso, now_iso, now_iso, *sorted(SERIAL_PR_RULE_NAMES), str(repo_key or "")))
            n = int(getattr(c, "rowcount", 0) or 0)
            db.commit()
        if n:
            log.info(f"serial pr release: resolved {n} firing events repo={repo_key}")
        return n
    except Exception as e:
        log.warning(f"serial pr release: resolve events failed repo={repo_key}: {e}")
        return 0


def silence_event(event_id: int, minutes: int, user: Dict[str, Any]) -> bool:
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    visible = set(visible_repo_keys(user))
    dim_keys = set(visible_runtime_dim_keys(user, sorted(visible)))
    try:
        until = _iso(_now() + timedelta(minutes=max(1, int(minutes))))
        with db_lock:
            c = db.cursor()
            c.execute("SELECT repo_key, level, dim_key FROM obs_alert_events WHERE id=?",
                      (int(event_id),))
            row = c.fetchone()
            if not row:
                return False
            repo_key, lvl, dim_key = row[0] or "", (row[1] or "user"), row[2] or ""
            if lvl != "user":
                return False
            if repo_key not in visible and dim_key not in dim_keys:
                return False
            c.execute("UPDATE obs_alert_events SET silenced_until=?, updated_at=? WHERE id=?",
                      (until, _iso(_now()), int(event_id)))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"obs silence_event failed: {e}")
        return False
