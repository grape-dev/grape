"""可观测性 · 告警中心（规则求值 + 事件生命周期 + 用户面查询）。

设计：docs/weekly-07/observability-redesign-design.md §9（规则模型 / 求值引擎）
       §5.3（三层受众边界）—— **平台级规则与事件不进用户面**。

三条铁律：
1. **用户面只出 `level='user'` 的事件，且必须落在调用者可见仓库范围内**
   （平台级：DB 池 / DB 中止连接 / 全部 runtime 离线；HTTP 5xx 仅 L2 可见）。
2. **规则是全局配置，事件按维度记账**：`dim_key = repo:<repo_key>`；开放事件按
   `(rule_id, dim_key, status='firing')` 唯一，避免每轮求值刷出一堆重复行。
3. **`for_sec` 语义**：条件需**持续满足** for_sec 才触发（抑制抖动）；期间条件恢复则清空
   计时，已触发的事件转 resolved（只通知一次）。

通知：`notify_channels` 为空时**只记录不推送**（种子默认留空，避免误推打扰）；
非空时走既有 IM 通道（飞书）。
"""

from __future__ import annotations

import os
import time
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from src.kernel.config import log

# 告警求值读运行域（任务/凭据）与 mgmt 域（收件人）：聚合原语放各域 public
from src.domains.runtime import public as _rt_alerts
from src.domains.mgmt import public as _mgmt_alerts
from src.domains.insight.observability import alert_policy as _policy
# 超时失败签名走 owner 域 public（原 import runtime.engine.task_timeout 内部模块）
from src.domains.runtime import public as _rt_timeout
_TIMEOUT_FAIL_SIGNATURE = _rt_timeout.timeout_fail_signature()

_SHORT_CACHE_LOCK = threading.RLock()
_SHORT_CACHE_TTL = 10.0
_SHORT_CACHE_MAX = 512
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

# ===== 种子规则 =====
# 与 deploy/alerts.yml 一一对应（seed_source 记原名）。Issue #3847 把原单条 10% 的
# HTTP 5xx 规则拆成 warning 0.5% / critical 2% 两条（与发布门禁同阈值）。后 3 条是
# P1-3 新增的数据缺失（kind='gap'）与突变检测（metric 以 _mutation 结尾）规则。
# level='user'   → 用户面可见（按仓库维度）
# level='platform' → 仅 L2/L3（DB/主机/全局引擎），用户面查询一律过滤掉
# kind='metric'（默认）→ 走指标阈值求值；kind='gap' → 走 gap.py 的数据缺失探测
#: Issue #4449：云沙箱建箱失败指标窗口（与种子规则 sandbox_setup_failed 的 window_sec 一致）；
#: 阈值默认 2 次（同窗口同仓库），可由 `obs_alert_rules.threshold` 调整。
SANDBOX_SETUP_WINDOW_SEC = 300
#: Issue #4471：等待段告警阈值**不写死**——求值时经 ``runtime.public.waiting_claim_thresholds``
#: 读 sweeper 同源 env（WAITING_CLAIM_TIMEOUT_SECONDS / WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS），
#: 避免「sweeper 阈值调低已发信号、告警仍按 900/600 不响」的口径分叉（默认值见 waiting_claim）。

JOINT_RULE_NAME = "db_lock_5xx_joint"
JOINT_LEDGER_TABLE = "grape_t_obs_incident_issues"
JOINT_FAMILY_LOOKBACK_SEC = 6 * 3600
_joint_fallback_last_hour: str = ""

#: Issue #6704：串行 PR 阻塞的年龄分级阈值（小时）——单源常量：种子规则
#: serial_pr_max_age_24h/72h/168h 的 threshold 与 SERIAL_PR_AGE_TIERS 均由此派生。
SERIAL_PR_AGE_WARNING_HOURS = 24.0
SERIAL_PR_AGE_SEVERE_HOURS = 72.0
SERIAL_PR_AGE_CRITICAL_HOURS = 168.0
SERIAL_PR_AGE_TIERS = (SERIAL_PR_AGE_WARNING_HOURS,
                       SERIAL_PR_AGE_SEVERE_HOURS, SERIAL_PR_AGE_CRITICAL_HOURS)

SEED_RULES: List[Dict[str, Any]] = [
    {
        "name": "task_stuck", "kind": "metric", "level": "user", "metric": "task_stuck",
        "comparator": "gt", "threshold": 0, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskStuck",
        "description": "有任务运行超过 22 分钟（worker 默认单任务超时 1h，提前预警）",
    },
    {
        "name": "task_failure_rate", "kind": "metric", "level": "user", "metric": "task_failure_rate",
        "comparator": "gt", "threshold": 0.5, "window_sec": 300, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskFailureRateHigh",
        "description": "近 5 分钟终态任务失败率超过 50%",
    },
    # Issue #516 M3：超时失败聚合告警——识别易超时仓库/场景（长任务需拆分或上调超时配置）
    {
        "name": "task_timeout", "kind": "metric", "level": "user", "metric": "task_timeout",
        "comparator": "gt", "threshold": 0, "window_sec": 600, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeTaskTimeout",
        "description": "近 10 分钟有任务因超时被强制失败（timed out after），建议预拆分长任务或上调该 skill/仓库超时配置",
    },
    # Issue #3822 轨 C：模型配置故障告警——同一 task 24h 内 `Model not found` ≥2 次即升级，
    # 不再按瞬时抖动沉默。与 #1985 引擎永久离线熔断（runtimes_online）区分：本条是
    # 「引擎配置模型名与网关 /v1/models 不一致」反复命中，修法是改模型清单/默认模型，
    # 而不是排查引擎进程。数据源：transient_retry.record_model_config_error 写入的 errors 签名。
    {
        "name": "task_model_config_alert", "kind": "metric", "level": "user",
        "metric": "task_model_config_alert",
        "comparator": "gt", "threshold": 0, "window_sec": 86400, "for_sec": 0,
        "severity": "critical", "seed_source": "GrapeModelConfigFault",
        "description": "近 24h 有任务因「同一 task 内 Model not found ≥2 次」升级为配置故障"
                       "（网关模型清单 vs 引擎配置模型名错位），需运维核对 /v1/models 与引擎默认模型",
    },
    # Issue #4449：云沙箱建箱失败（按 reason 归类后仍判死的任务）——同一仓库 5 分钟内
    # ≥2 次即告警（阈值走 obs_alert_rules.threshold，可配）。数据源：
    # sandbox_setup_retry.record_setup_failure 写入的 errors 累计条目 SANDBOX_SETUP_STATS。
    # 与 task_timeout（执行阶段超时）区分：本条是建箱阶段平台容量/配置问题。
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
    # Issue #6274 问题 3：coding 同段在途 PR 阻塞告警——同仓库存在「opened 且超过
    # GRAPE_SERIAL_PR_BLOCK_HOURS（默认 4h）未合入/未关闭」的 PR 即告警。值 = 阻塞 PR 数；
    # 开启 GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT 后超时不再计阻塞（指标归 0 → 自动 resolved）。
    # 维度 = 仓库；去重/静默走既有 obs_alert_events 生命周期。排查日志关键字
    # "serial_pr_blocked:"（含 repo / pr 列表 / oldest_age_hours）。
    # Issue #6704：明细日志按 (repo, pr, reason) 指纹 + 年龄档位去重（见 _SERIAL_PR_LOG_STATE），
    # 巡检摘要走 "serial_pr_blocked_summary:"（每轮一条，按仓聚合）。
    {
        "name": "serial_pr_blocked", "kind": "metric", "level": "user",
        "metric": "serial_pr_blocked",
        "comparator": "gt", "threshold": 0, "window_sec": 1800, "for_sec": 1800,
        "severity": "warning", "seed_source": "GrapeSerialPRBlocked",
        "description": "同仓库存在超过阈值（默认 4h）仍未合入/关闭的在途 PR，后序 issue 被串行阻塞；"
                       "可开启 GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT 超时解除串行，或调人工放行端点"
                       "（POST /api/obs/alerts/serial-pr/release）",
    },
    # Issue #6704：阻塞年龄分级升级——派生指标 serial_pr_max_age_hours（每仓最大阻塞年龄）
    # 配 24h/72h/7d 三档规则，severity 逐档递增。阻塞年龄在 PR 仍 opened 时单调递增（无抖动），
    # for_sec=0 即跨界即触发；合入/关闭/人工放行后指标归 0 → 自动 resolved。
    # threshold 由 SERIAL_PR_AGE_*_HOURS 常量派生，与 SERIAL_PR_AGE_TIERS 单源。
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
    # Issue #4471：等待段超时盲区——「已派发未认领 >900s」/「已认领未建会话 >600s」。
    # 与 task_queue_backlog（只看排队数量）区分：本规则只看**单任务等待时长**，
    # 因此 1 个任务卡住 66 分钟也会告警；只告警不判死，时间线见 /api/obs/queue-triage。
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
    # Issue #4374：节点根分区水位（90%/95% 两级，与 deploy/alerts.yml 同名规则对齐）。
    # 生产两台 worker 0 字节可用 ≥24h 仍被 claim —— 平台面必须能看见并告警。
    # 指标取「非陈旧节点中的最大已用百分比」；无数据(None) 不告警（未知≠健康，但也不造假）。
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
    # ----- P1-3：数据缺失（"该报数却没报"）-----
    {
        "name": "runtime_silent", "kind": "gap", "level": "user", "metric": "gap_runtime",
        "comparator": "gt", "threshold": 900, "window_sec": 0, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGapRuntimeSilent",
        "notify_channels": "feishu",
        "escalate_json": '{"after_sec": 86400, "severity": "critical", "channels": "feishu"}',
        "description": "引擎/设备超过 15 分钟没有心跳上报（可能是 worker 掉线或网络被挡）；"
                       "从未上报过的凭证不算缺失，超过 7 天没上报视为已退役不再报",
    },
    {
        "name": "repo_silent", "kind": "gap", "level": "user", "metric": "gap_repo",
        "comparator": "gt", "threshold": 3600, "window_sec": 21600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGapRepoSilent", "enabled": 0,
        "description": "近 6 小时有任务活动的仓库，最近 1 小时没有任何任务活动"
                       "（默认关闭：低活跃仓库天然长期无任务，开启前先看该仓库历史频率）",
    },
    # ----- P1-3：突变检测（环比，统计法不上 ML）-----
    {
        "name": "task_success_rate_drop", "kind": "metric", "level": "user",
        "metric": "task_success_rate_mutation",
        "comparator": "lt", "threshold": -0.2, "window_sec": 1800, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeTaskSuccessRateDrop",
        "description": "任务成功率环比上一窗口下跌超过 20 个百分点"
                       "（两个 30 分钟窗口各需 ≥3 个终态任务，样本不足不出指标）",
    },
    # ----- Issue #463 P3：agent_tasks 表体积治理指标 -----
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
    # Issue #3750：同仓库 webhook 验签 token 不匹配速率——被 403 丢弃的事件**不会重放**
    # （Push Hook 丢失 → PR 关联/事件驱动会话/巡检 pipeline 漏事件），必须显式告警，
    # 否则「多条 hook 残留旧 secret」可以长期静默丢事件。阈值 10/min + 持续 5 分钟，
    # 与 deploy/alerts.yml 的 GrapeWebhookTokenMismatch 对齐（warning 级不阻断业务）。
    {
        "name": "webhook_token_mismatch_rate", "kind": "metric", "level": "user",
        "metric": "webhook_token_mismatch",
        "comparator": "gt", "threshold": 10, "window_sec": 60, "for_sec": 300,
        "severity": "warning", "seed_source": "GrapeWebhookTokenMismatch",
        "description": "同仓库 webhook token 不匹配近 60s 超 10 次并持续 5 分钟"
                       "（多为该仓库残留旧 secret / 测试 hook 仍在发事件，事件已被 403 丢弃）",
    },
    # Issue #3751：同一 runtime 凭据指纹 + 同一来源 IP 连续拒绝——未注册（已下线/旧部署残留）
    # worker 用失效 rta_ 凭据持续重试（现场 48–52 次/小时，约 70 秒一次）。凭据拒绝发生在
    # 鉴权层、没有仓库上下文，故用**平台级 + 按 (指纹, IP) 维度**：每维一条事件，
    # 维度键 `cred:<sha256:12>@ip:<ip>`。阈值 5 次 / 10 分钟（`grape obs alert rule threshold`
    # 可配）：现场 48–52 次/小时 ≈ 8.0–8.7 次/10 分钟，阈值 10 会把本单要治的稳定重试排除在外；
    # 取 5 仍对「偶发 1 次」留 5 倍余量。for_sec=0：连续拒绝本身就是「持续重试」信号，
    # 10 分钟窗口已抑制抖动。
    {
        "name": "runtime_credential_rejected_repeat", "kind": "metric", "level": "platform",
        "metric": "runtime_credential_rejected",
        "comparator": "gt", "threshold": 5, "window_sec": 600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeRuntimeCredentialRejectByReason",
        "description": "同一 runtime 凭据指纹 + 同一来源 IP 在 10 分钟内被拒超过 5 次"
                       "（未注册/残留 worker 用失效 rta_ 凭据持续重试，需定位主机并回收凭据）",
    },
    # Issue #5484：完成时点缺交接（complete 没带 next_step/A2A 语义）按仓库计数。
    # 数据源：handoff 闸门在判定缺交接时写进 agent_tasks.errors 的
    # HANDOFF_MISSING 条目（告警是否发出不影响计数，缺交接是事实）。
    # 阈值 >0：一次完成时点断链就值得看一眼；窗口 1h 与失败率/超时规则同粒度。
    {
        "name": "completed_no_handoff", "kind": "metric", "level": "user",
        "metric": "completed_no_handoff",
        "comparator": "gt", "threshold": 0, "window_sec": 3600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeCompletedNoHandoff",
        "description": "近 1 小时同仓库有任务自报完成但既没交下一棒、也没挂待审核/待澄清，"
                       "且没有被原会话续跑兜底自愈（已自愈不计入）；持续升高说明续跑"
                       "不可用/被跳过或补派失败，需人工核查",
    },
    # Issue #6742：GSB 非幂等写读相位超时 → 写结果不可判定，窗口累积即告警。
    # 与 remote_timeout 区分：后者只说明没读到响应，本指标说明请求可能已落库。
    {
        "name": "gsb_write_ambiguous_repeat", "kind": "metric", "level": "platform",
        "metric": "gsb_write_ambiguous",
        "comparator": "gt", "threshold": 10, "window_sec": 600, "for_sec": 0,
        "severity": "warning", "seed_source": "GrapeGsbWriteAmbiguous",
        "description": "10 分钟窗口内 GSB 写歧义（非幂等写读超时）超过 10 次"
                       "（写结果不可判定，需回读目标表对账/补偿）",
    },
    # Issue #6742：写歧义横跨 ≥2 实例 = 跨实例 brownout，与单实例劣化分开告警。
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

#: Issue #7026 之前的 completed_no_handoff 默认描述。只用于识别还没刷新的存量行：
#: 与 SEED_RULES 的当前描述逐字不同，运维改过的其它文案不匹配、不覆盖。
COMPLETED_NO_HANDOFF_LEGACY_DESC = (
    "近 1 小时同仓库有任务自报完成但既没交下一棒、也没挂待审核/待澄清"
    "（平台默认已自动补派下游；计数持续升高说明补派失败或无托管身份，需人工核查）")

_COMPARATORS = {
    "gt": lambda v, t: v > t,
    "gte": lambda v, t: v >= t,
    "lt": lambda v, t: v < t,
    "lte": lambda v, t: v <= t,
}

# 过程态（不落库）：条件首次满足的时刻 / 平台指标的差分基线
_pending: Dict[str, float] = {}
_baseline: Dict[str, Any] = {}

EVENT_RETENTION_DAYS = 90   # obs_alert_events 留存（只清已恢复的，见 cleanup_events）
# firing 事件的"陈旧"判定（见 resolve_stale_events）。取值依据：
#   1) 求值周期 30s（src/api/main.py 的 _obs_alert_loop），仍在触发的事件每轮刷新 last_seen；
#   2) 规则最长 `for_sec`=600s（种子规则 runtime_silent/backlog 等），触发态至少每 10 分钟会被重写一次；
#   3) 6h = 720 轮求值 = 36 × 最长 for_sec —— 任何会刷新 last_seen 的路径停摆 6h 都只可能是
#      维度消失/规则停用/仓库脱离托管；
#   4) 另有健康闸门：本批最新 last_seen 也早于窗口时（求值整体停摆）不做 stale 收敛。
# 可用环境变量覆盖（上限仍受闸门约束），便于不同部署按自身停摆容忍度调整。
# 解析失败/非法值一律回落默认并打日志——绝不因为一次配置写错让模块 import 期炸掉。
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
        # 下限取规则最长 for_sec(600s)：比"一轮 for_sec"还短会把正常触发中的告警收掉
        log.warning(f"GRAPE_OBS_ALERT_STALE_SECONDS={v} 过小，按下限 600s 处理")
        return 600
    return v


STALE_FIRING_SECONDS = _stale_window_default()
# 收敛 UPDATE 按 id 分块（沿用仓内口径 `_ISSUE_VCS_ID_CHUNK=500`）：未分块的大 IN
# 会撞后端变量上限（SQLite 999/32766），整轮一条都不收敛且被 except 吞掉。
_SWEEP_UPDATE_CHUNK = 500

STUCK_MINUTES = 22          # 与 dashboard.ops_overview / grape_task_stuck 一致
FAILURE_WINDOW_SEC = 300
#: 突变检测（P1-3）：环比窗口长度（与 task_success_rate_drop 的 window_sec 一致）
MUTATION_WINDOW_SEC = 1800
#: 突变检测最小样本：两个窗口各自至少这么多终态任务才出指标（防小样本误报）
MUTATION_MIN_SAMPLES = 3
#: Issue #3822：模型配置故障告警窗口——与 `transient_retry.MODEL_CONFIG_ALERT_WINDOW_SEC`
#: （24h 累计窗口）保持一致；改一处必须同步另一处。
MODEL_CONFIG_ALERT_WINDOW_SEC = 24 * 3600
#: Issue #5484：完成时点缺交接的统计窗口（与种子规则 completed_no_handoff 的
#: window_sec 一致）。取 1h：与失败率/超时规则的量级同一档，既能看见趋势又不因
#: 单个偶发断链长期挂着 firing。
COMPLETED_NO_HANDOFF_WINDOW_SEC = 3600
#: Issue #5484 P1：完成时点缺交接的「维度存在期」——比统计窗口长 1 小时。求值器只遍历
#: 本轮有指标的仓库，若完成滑出 1h 窗口就摘掉维度，已 firing 的事件永远等不到 resolved；
#: 存在期内按窗口计数求值（0 → 条件不满足 → 正常 resolved）。
COMPLETED_NO_HANDOFF_PRESENCE_SEC = 2 * 3600
#: Issue #3750：webhook 验签拒绝速率的统计窗口（与种子规则 window_sec 一致）。
#: 取值 60s：mismatch 是「配置错配」的持续信号，1 分钟粒度足以区分持续错配与偶发抖动。
WEBHOOK_REJECT_WINDOW_SEC = 60
#: Issue #3750：拒绝仓库的「维度存在期」——比统计窗口长 15 倍。求值器只遍历本轮有指标的
#: 仓库，若拒绝归零就摘掉维度，已 firing 的事件永远等不到 resolved（删掉旧 hook 后看不到恢复）。
#: 存在期内指标按 60s 计数求值（0 → 条件不满足 → 正常 resolved）。
WEBHOOK_REJECT_PRESENCE_SEC = 900
#: Issue #3751：runtime 凭据拒绝的统计窗口（与种子规则 window_sec 一致）。
#: 现场节奏约 70 秒一次 → 10 分钟窗口内 ~9 次；阈值 5 使稳定重试必告警，
#: 而「偶发 1 次」仍留 5 倍余量（阈值 10 会把本单要治的场景排除在外）。
RUNTIME_CRED_REJECT_WINDOW_SEC = 600
#: Issue #3751：平台多维规则每轮维度上限（按计数 top-N）。`fp` 来自请求头 token、
#: `ip` 来自 `X-Forwarded-For`，均可任意构造；不封顶会让 `obs_alert_events` 行
#: 随维度线性增长。超限维度折叠成一条 **稳定键** `dim:folded` 事件（键里不带溢出错位数，
#: 否则每轮 N 变化都会新建事件/重复通知）；折叠数记录在 `_folded_counts` 供通知正文展示。
PLATFORM_DIM_LIMIT = 200
FOLDED_DIM_KEY = "dim:folded"
#: 最近一轮各规则折叠的维度数：`(rule_name, FOLDED_DIM_KEY) -> N`。仅服务通知正文
#: 展示「已折叠 N 维」，不参与事件身份（事件身份只用稳定键）。
_folded_counts: Dict[tuple, int] = {}
#: Issue #3751：维度的「存在期」——必须 > 统计窗口。求值器只遍历本轮有指标的维度，
#: 若拒绝一归零就把 (指纹, IP) 从集合里摘掉，已 firing 的事件永远等不到 resolved
#: （停掉残留 worker 这个修好动作反而看不到恢复）；存在期内指标按窗口计数求值（0 → resolved）。
RUNTIME_CRED_REJECT_PRESENCE_SEC = 1800


def _event_source(rule: Dict[str, Any]) -> str:
    """事件来源标记（§6.9 统一事件视图：monitor / gap / mutation）。"""
    if (rule.get("kind") or "metric") == "gap":
        return "gap"
    return "mutation" if str(rule.get("metric") or "").endswith("_mutation") else "monitor"


#: Issue #6704：serial_pr_blocked 明细日志去重状态（进程内）：{repo: (阻塞指纹, 年龄档位)}。
#: 指纹 = (pr_number, reason) 集合；档位 = max_age_hours 落入的年龄分级。指纹与档位都未变的
#: 轮次不再打印明细（治每 42s 重复刷屏）。求值循环在单一 API 进程内跑；多实例部署时各
#: 求值进程各打一份（按实例聚合口径），跨进程去重需把指纹落库，见 Spec 开放问题。
_SERIAL_PR_LOG_STATE: Dict[str, Tuple[frozenset, int]] = {}


def _serial_pr_age_tier(max_age_hours: float) -> int:
    """Issue #6704：阻塞年龄落入的分级档位（0=未过 24h；1/2/3=24h/72h/7d）。"""
    tier = 0
    for t in SERIAL_PR_AGE_TIERS:
        if float(max_age_hours or 0) >= t:
            tier += 1
    return tier


#: Issue #6704：串行 PR 家族规则（明细 + 年龄分级三档）——人工放行时一并收口 firing 事件。
SERIAL_PR_RULE_NAMES = frozenset({
    "serial_pr_blocked", "serial_pr_max_age_24h", "serial_pr_max_age_72h",
    "serial_pr_max_age_168h"})


def _serial_pr_detail_text(repo_m: Dict[str, Dict], repo_key: str) -> str:
    """Issue #6274：serial_pr_blocked 告警明细（issue 号 / PR 号 / 原因 / 时长）。"""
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
    """Issue #6727：错误族巡检的告警分类（纯函数，不落库、不发通知）。

    规则：被父 PR 阻塞的子 PR 不独立告警；父（晋升）PR 聚合一条升级告警（超阈值
    或带阻塞码即报）；无父关系（base 分支没有在途出口 PR）的在途 PR 回退逐 PR 告警
    （需超年龄阈值且带非年龄阻塞码）。
    """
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


# ---------------------------------------------------------------- 工具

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


# ---------------------------------------------------------------- 种子 / 规则

def seed_rules() -> int:
    """幂等写入种子规则（按 name 判重，已存在不动，避免覆盖用户改过的阈值）。"""
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    n = 0
    with db_lock:
        c = db.cursor()
        # Issue #3847 迁移：原单条 10% 的 5xx 规则已拆成 0.5%/2% 两条。seed 只插不改，
        # 旧库里会残留 10% 规则继续求值；仅在它仍是代码默认（threshold=0.1）时停用，
        # 运维手工调过阈值的不动（保持「种子不覆盖用户配置」的约定）。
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
        # Issue #7026 迁移：completed_no_handoff 口径从「平台自动补派」改为「原会话续跑自愈」。
        # seed 只插不改，已部署行仍是旧文案；仅在 description 仍等于旧默认值时刷新，
        # 运维改过的描述不动（同 5xx 迁移的约定）。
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
        try:
            c.execute("SELECT id, notify_channels, escalate_json FROM obs_alert_rules"
                      " WHERE seed_source='GrapeGapRuntimeSilent'")
            _seed = next((r for r in SEED_RULES if r["name"] == "runtime_silent"), {})
            for _rid, _chans, _esc in c.fetchall():
                _new_chans = (_chans or "").strip() or (_seed.get("notify_channels") or "")
                _new_esc = (_esc or "").strip() or (_seed.get("escalate_json") or "")
                if _new_chans != (_chans or "") or _new_esc != (_esc or ""):
                    c.execute("UPDATE obs_alert_rules SET notify_channels=?, escalate_json=?"
                              " WHERE id=?", (_new_chans, _new_esc, _rid))
                    if c.rowcount:
                        log.warning("obs alert rule runtime_silent notify/escalation backfilled")
                        n += 1
        except Exception as e:
            log.warning(f"obs seed rule runtime_silent backfill failed: {e}")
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
        db.commit()
    return n


def list_rules(level: str = "") -> List[Dict[str, Any]]:
    """规则列表。level='user' 过滤用户面可见规则；空=全部（平台面用）。"""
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
    """按 id 取单条规则（含策略字段）。找不到返回 {}。"""
    for r in list_rules():
        if int(r.get("id") or 0) == int(rule_id):
            return r
    return {}


def set_rule_policy(rule_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """写策略字段（P1-1 / D1，供管理台 L2 接口调用）。

    只允许策略相关字段：severity / repeat_sec / aggregate_mode / aggregate_window_sec /
    notify_window_json / escalate_json / notify_channels / enabled。
    返回 {"ok":bool, "errors":[...], "applied":{...}}；**校验不通过不写库**。
    """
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


# ---------------------------------------------------------------- 指标计算

def _repo_metrics() -> Dict[str, Dict[str, float]]:
    """按仓库维度的指标：卡住数 / 失败率 / 排队数 / 成功率环比突变。

    **降载（2026-10-17 审计）**：原实现是「按状态拉全表任务行」的查询
    把**全表**（只有 6 个状态枚举做条件，索引形同虚设，EXPLAIN rows=全表/ filtered=100%）
    捞进 Python 每 30s 算一遍，并全程持全局 `db_lock` —— 实测把其它 DB 使用者的中位延迟
    从 1.1ms 抬到 9.6ms，且随任务量线性变差。现改为**3 条 GROUP BY 聚合查询**，
    只回每仓库一行；口径与原来逐行算完全一致（见下方注释与用例）。

    时间比较用**字符串比较**（`agent_tasks` 的时间列由本仓统一写 ISO(UTC)，字典序=时间序）：
    只有非空且形如 ISO 的值参与比较，语义与原来的 `datetime` 解析+窗口判断相同。

    **维度集合的语义变化（唯一一处，且对现有规则无影响）**：原来不管窗口，只要仓库有过
    这 6 种状态的任务就会出现该维度（即使是很久以前的、指标全 0 的仓库）；现在只出
    "近 1 小时有终态任务 或 当前有排队/在跑任务"的仓库。现有 10 条种子规则都是 `gt` 且阈值 ≥ 0
    （全 0 指标本来就不会触发），所以行为一致；**若将来加 `lt` 阈值或负阈值规则，
    需要把维度集合重新放宽**（否则"样本为空的仓库"不会参与求值）。
    """
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now = _now()
    stuck_bound = _iso(now - timedelta(minutes=STUCK_MINUTES))
    fail_cutoff = _iso(now - timedelta(seconds=FAILURE_WINDOW_SEC))
    mut0_cutoff = _iso(now - timedelta(seconds=MUTATION_WINDOW_SEC))
    mut1_cutoff = _iso(now - timedelta(seconds=2 * MUTATION_WINDOW_SEC))
    #: Issue #3822：模型配置故障告警窗口（与 transient_retry 的 24h 累计窗口对齐）
    model_config_cutoff = _iso(now - timedelta(seconds=MODEL_CONFIG_ALERT_WINDOW_SEC))

    def _row(m: Dict[str, float]) -> Dict[str, float]:
        return m

    out: Dict[str, Dict[str, float]] = {}
    try:
        # 每项指标各自取锁（public 原语内部 read_cursor_for / cursor_for），不再把整轮扫描
        # 罩在同一个临界区里：一轮告警求值横跨多条聚合查询，整段持锁期间同进程的 HTTP
        # 读请求（/internal/*）全部排在它后面。
        # ① 在跑/排队：卡住数（dispatched/running 且 started_at 早于阈值）+ 排队数
        for repo_key, queued, stuck in _rt_alerts.alerts_task_inflight(stuck_bound):
            m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                          "_done": 0.0, "_bad": 0.0,
                                          "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                          "_mut1_tot": 0.0, "_mut1_bad": 0.0})
            _row(m)
            m["task_queued"] += float(queued or 0)
            m["task_stuck"] += float(stuck or 0)
        # ①b Issue #4471：等待段盲区——已派发未认领 / 已认领未建会话。
        # 阈值取 sweeper 同源 env（``waiting_claim_thresholds``，不写死 900/600）；
        # 聚合本身复用 queue_baseline_epoch + 串行占槽豁免，与 sweeper 同一判据。
        # 独立 try/except：旧库缺列或查询失败只丢这一项指标，不连带其它指标变空。
        try:
            # Issue #4471 复审 F4：WAITING_CLAIM_SWEEP=0 时扫描全停，告警聚合
            # 也必须停（honor 同一开关），否则「停用扫描」仍会继续按阈值计数告警。
            from src.domains.runtime.engine.waiting_claim import sweep_enabled
            if sweep_enabled():
                _wc_wait, _wc_no_session = _rt_alerts.waiting_claim_thresholds()
                for repo_key, n in _rt_alerts.alerts_task_waiting_claim(
                        _iso(now - timedelta(seconds=_wc_wait)),
                        _iso(now - timedelta(seconds=_wc_no_session))):
                    m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                                  "_done": 0.0, "_bad": 0.0,
                                                  "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                                  "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                    m["task_waiting_claim"] = (m.get("task_waiting_claim", 0.0)
                                               + float(n or 0))
        except Exception as _e:
            log.warning(f"obs waiting-claim metric skipped: {_e}")
        # ② 终态任务按仓库×状态计数，带**时间下界**（失败率窗口）——聚合在 SQL 侧做
        for repo_key, status, n in _rt_alerts.alerts_task_terminal(fail_cutoff):
            m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                          "_done": 0.0, "_bad": 0.0,
                                          "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                          "_mut1_tot": 0.0, "_mut1_bad": 0.0})
            cnt = float(n or 0)
            m["_done"] += cnt
            if (status or "").lower() != "completed":
                m["_bad"] += cnt
        # ②b Issue #516 M3：超时失败计数（worker 超时 kill 上报的
        # "timed out after" 签名，PR #722 起常量集中在 task_timeout.py），
        # 按仓库聚合供 task_timeout 告警规则消费
        for repo_key, n in _rt_alerts.alerts_task_timeout(fail_cutoff, _TIMEOUT_FAIL_SIGNATURE):
            m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                          "_done": 0.0, "_bad": 0.0,
                                          "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                          "_mut1_tot": 0.0, "_mut1_bad": 0.0})
            m["task_timeout"] = m.get("task_timeout", 0.0) + float(n or 0)
        # ②c Issue #3822 轨 C：模型配置故障（同一 task 24h 内 Model not found ≥2 次已升级）
        # 按仓库聚合。窗口独立于 5 分钟失败率窗口（24h），与 task_timeout 同口径查询
        # （status='failed' + completed_at 下界 + 签名 LIKE），不新增扫描形态。
        for repo_key, n in _rt_alerts.alerts_task_model_config_alert(model_config_cutoff):
            m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                          "_done": 0.0, "_bad": 0.0,
                                          "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                          "_mut1_tot": 0.0, "_mut1_bad": 0.0})
            m["task_model_config_alert"] = m.get("task_model_config_alert", 0.0) + float(n or 0)
        # ②e Issue #5484：完成时点缺交接（errors 的 HANDOFF_MISSING 条目），
        # 按仓库、1h 窗口聚合；仓库维度按 2h 存在期保留，完成滑出窗口后计数为 0
        # → 求值器走 resolved 分支（与 #3750 PRESENCE 同型）。独立 try/except：
        # 旧库/查询失败只丢这一项。
        try:
            for repo_key, n in _rt_alerts.alerts_completed_no_handoff_split(
                    _iso(now - timedelta(seconds=COMPLETED_NO_HANDOFF_WINDOW_SEC)),
                    _iso(now - timedelta(seconds=COMPLETED_NO_HANDOFF_PRESENCE_SEC))):
                m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                              "_done": 0.0, "_bad": 0.0,
                                              "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                              "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                m["completed_no_handoff"] = m.get("completed_no_handoff", 0.0) + float(n or 0)
        except Exception as cz:  # noqa: BLE001 - 单项指标失败不得连带其它指标
            log.warning(f"obs repo metric completed_no_handoff failed: {cz}")
        # ②d Issue #3750：webhook 验签拒绝（近 60s 按仓库计数）——按仓库维度记账，
        # 全局计数会被正常 webhook 流量稀释导致漏报。**独立 try/except**：旧库未建表
        # 或查询失败只丢这一项指标，绝不能连带其它七项指标一起变空。
        #
        # 维度存在期（PRESENCE）比统计窗口长：本求值器只遍历「本轮有指标的仓库」，
        # 若拒绝一到 0 就把仓库从维度集合里摘掉，已 firing 的事件永远等不到 resolved
        # ——「把旧 secret 的 hook 删掉」这个修好动作反而看不到恢复。故按 15 分钟存在期
        # 保留维度、指标值取 60s 计数（0 = 已恢复 → 正常走 resolved 分支）。
        try:
            from src.domains.insight.observability import webhook_rejects as _wr
            # 一次条件聚合同时回答「哪些仓库仍在存在期内」与「各窗口内计数」：
            # 原实现对 15 分钟/60 秒窗口各发一条全表范围扫描，两遍读同一批行。
            # 结果里的每个 key 都处于存在期内，value=0 即「已恢复」→ 走 resolved 分支。
            with db_lock:
                _split = _wr.count_recent_split(db.cursor(), WEBHOOK_REJECT_WINDOW_SEC,
                                                WEBHOOK_REJECT_PRESENCE_SEC)
            for repo_key, _n in _split.items():
                m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                              "_done": 0.0, "_bad": 0.0,
                                              "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                              "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                m["webhook_token_mismatch"] = float(_n or 0)
        except Exception as _e:
            log.warning(f"obs webhook reject metrics skipped: {_e}")
        # ②f Issue #4449：云沙箱建箱失败/重试（按 reason/provider 维度记录，
        # 仓库维度取和）。errors 累计条目由 sandbox_setup_retry 写；独立 try/except，
        # 查询失败只丢这两项指标，不连带其它指标变空。
        try:
            _sb_cutoff = _iso(now - timedelta(seconds=SANDBOX_SETUP_WINDOW_SEC))
            for (repo_key, _reason, _provider, _failed, _retry, _exh) in \
                    _rt_alerts.alerts_sandbox_setup_metrics(_sb_cutoff):
                m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                              "_done": 0.0, "_bad": 0.0,
                                              "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                              "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                m["sandbox_setup_failed"] = m.get("sandbox_setup_failed", 0.0) + float(_failed or 0)
                m["sandbox_setup_retry_total"] = (m.get("sandbox_setup_retry_total", 0.0)
                                                  + float(_retry or 0))
                m["sandbox_setup_retry_exhausted"] = (m.get("sandbox_setup_retry_exhausted", 0.0)
                                                      + float(_exh or 0))
        except Exception as _e:
            log.warning(f"obs sandbox setup metrics skipped: {_e}")
        # ②f Issue #4888：沙箱平台限流/资源不足回队（非引擎失败），按仓库取和。
        try:
            _sr_cutoff = _iso(now - timedelta(seconds=SANDBOX_SETUP_WINDOW_SEC))
            for (repo_key, _reason, _provider, _rq, _thr, _res) in \
                    _rt_alerts.alerts_sandbox_resource_metrics(_sr_cutoff):
                m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                              "_done": 0.0, "_bad": 0.0,
                                              "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                              "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                m["sandbox_resource_requeued"] = (
                    m.get("sandbox_resource_requeued", 0.0) + float(_rq or 0))
        except Exception as _e:
            log.warning(f"obs sandbox resource metrics skipped: {_e}")
        # ③ 突变检测的两个相邻窗口（本窗口 / 上一窗口），同样 SQL 侧计数
        for repo_key, status, n0, n1 in _rt_alerts.alerts_task_mutation(mut0_cutoff, mut1_cutoff):
            m = out.setdefault(repo_key, {"task_stuck": 0.0, "task_queued": 0.0,
                                          "_done": 0.0, "_bad": 0.0,
                                          "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                          "_mut1_tot": 0.0, "_mut1_bad": 0.0})
            bad = (status or "").lower() != "completed"
            m["_mut0_tot"] += float(n0 or 0)
            m["_mut1_tot"] += float(n1 or 0)
            if bad:
                m["_mut0_bad"] += float(n0 or 0)
                m["_mut1_bad"] += float(n1 or 0)
    except Exception as e:
        log.warning(f"obs repo metrics failed: {e}")
    # Issue #6274 问题 3：coding 同段在途 PR 阻塞指标。独立于 insight db_lock 段
    # （读取运行域 events 表走运行域游标），失败只丢本项，不连带其它告警指标。
    try:
        _serial_metrics = _rt_alerts.serial_pr_block_metrics()
        if _serial_metrics is not None:
            # Issue #6704：聚合摘要口径——blocked 仓库数 / blocked PR 数 / 最老仓库与其年龄。
            _sum_repos = 0
            _sum_prs = 0
            _oldest_repo = ""
            _oldest_age = 0.0
            for _rk, _sm in _serial_metrics.items():
                m = out.setdefault(_rk, {"task_stuck": 0.0, "task_queued": 0.0,
                                         "_done": 0.0, "_bad": 0.0,
                                         "_mut0_tot": 0.0, "_mut0_bad": 0.0,
                                         "_mut1_tot": 0.0, "_mut1_bad": 0.0})
                m["serial_pr_blocked"] = float(_sm.get("serial_pr_blocked") or 0)
                # Issue #6704：年龄派生指标（每仓最大阻塞年龄，供 24h/72h/7d 分级规则求值）。
                m["serial_pr_max_age_hours"] = float(_sm.get("max_age_hours") or 0)
                # Issue #6274：告警明细含 issue 号 / 前序 PR 号 / 阻塞原因 / 时长。
                m["_serial_pr_detail"] = _sm.get("blocked_items") or []
                if m["serial_pr_blocked"] > 0:
                    _items = m["_serial_pr_detail"]
                    _age = float(_sm.get("max_age_hours") or 0)
                    _sum_repos += 1
                    _sum_prs += int(m["serial_pr_blocked"])
                    if _age > _oldest_age:
                        _oldest_age = _age
                        _oldest_repo = _rk
                    # Issue #6704：明细去重——指纹 = (pr, reason) 集合 + 年龄档位。状态未变
                    # 的轮次静默；指纹变化打 info（新阻塞/解除阻塞），档位跨越打 warning。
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
                    # 解除阻塞：指纹清掉，之后再次阻塞会重新打一条明细。
                    _SERIAL_PR_LOG_STATE.pop(_rk, None)
            # Issue #6704：每轮一条按仓聚合摘要，替代逐仓 WARN 刷屏（保持 Loki 可检索：
            # LogQL 关键字 serial_pr_blocked_summary）。
            if _sum_repos:
                log.info(
                    f"serial_pr_blocked_summary: blocked_repos={_sum_repos} "
                    f"blocked_prs={_sum_prs} oldest_repo={_oldest_repo} "
                    f"oldest_age_hours={_oldest_age} "
                    f"release_on_timeout={_rt_alerts.serial_pr_release_allowed()}")
            # 指纹清理：滑出存在期（30 天）的仓库不再出现在 _serial_metrics 里，
            # 留着的陈旧指纹会让它下次重新出现时静默漏打明细。
            _seen = set(_serial_metrics.keys())
            for _stale_rk in [k for k in _SERIAL_PR_LOG_STATE if k not in _seen]:
                _SERIAL_PR_LOG_STATE.pop(_stale_rk, None)
            # 查询成功：本轮未命中的仓库显式补 0，让已 firing 事件走 resolved 收口
            # （查询失败返回 None 时不做兜底，避免瞬时故障误 resolved，见 #3750）。
            for _m in out.values():
                _m.setdefault("serial_pr_blocked", 0.0)
                _m.setdefault("serial_pr_max_age_hours", 0.0)
                _m.setdefault("_serial_pr_detail", [])
    except Exception as _e:
        log.warning(f"obs serial pr block metric skipped: {_e}")
    for m in out.values():
        tot = m["_done"]
        m["task_failure_rate"] = round(m["_bad"] / tot, 4) if tot else 0.0
        # 环比突变：本窗口成功率 − 上一窗口成功率（负值=变差）。样本不足则**不出指标**
        # （该维度本轮直接跳过，避免 1~2 个任务的窗口把噪声当突变）
        if m["_mut0_tot"] >= MUTATION_MIN_SAMPLES and m["_mut1_tot"] >= MUTATION_MIN_SAMPLES:
            r0 = 1.0 - m["_mut0_bad"] / m["_mut0_tot"]
            r1 = 1.0 - m["_mut1_bad"] / m["_mut1_tot"]
            m["task_success_rate_mutation"] = round(r0 - r1, 4)
        else:
            m.pop("task_success_rate_mutation", None)
    # Issue #5484：本窗口没有缺交接标记的仓库显式补 0 —— 求值器只在「指标存在」时
    # 走 resolved 分支，缺键会让已 firing 的 completed_no_handoff 事件永远收不了口
    # （与 #3750 存在期问题的同一类陷阱，这里用零值兜底）。
    for _m in out.values():
        _m.setdefault("completed_no_handoff", 0.0)
    return out


def _pool_usage(threads_connected, max_connections) -> float:
    """连接使用率 = 当前连接数 / **配置上限**（`max_connections`）。

    ⚠ 不要用 `Max_used_connections` 当分母：那是**历史峰值**（高水位），不是上限。稳态服务器上
    当前连接数迟早逼近峰值 → 比值长期贴着 1 → **永久误报**。2026-10-17 实测踩到：
    `Threads_connected=74 / Max_used_connections=78 = 93.6%` 触发告警，而配置上限是 8000
    （真实占用 0.93%）；`deploy/alerts.yml` 里同一个口径错误是从 multica 带过来的。

    取不到上限（0/None）时返回 0.0 —— **未知就不告警**，不能用峰值兜底再造一个假警报。
    """
    try:
        tc = int(threads_connected or 0)
        mc = int(max_connections or 0)
    except (TypeError, ValueError):
        return 0.0
    if mc <= 0:
        return 0.0
    return round(tc / mc, 6)


def _platform_metrics() -> Dict[str, float]:
    """平台级指标（L2/L3 用）：引擎在线数、DB 连接池、DB 中止连接增量、HTTP 5xx 占比。"""
    vals: Dict[str, float] = {}
    now_ts = time.time()

    # 全部 runtime 在线数（health 判定与 dashboard 同源）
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

    # Issue #4374：节点根分区最大已用百分比（非陈旧节点；无数据 = 不参与告警）
    try:
        from src.domains.insight.observability import node_disk as _node_disk
        _disk_pct = _node_disk.max_used_percent()
        if _disk_pct is not None:
            vals["runtime_disk_max_used_percent"] = float(_disk_pct)
    except Exception as e:
        log.debug(f"obs platform runtime disk metrics skipped: {e}")

    # MySQL 状态：连接使用率 + 中止连接增量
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
            # 分母用**配置上限**（不是 Max_used_connections 历史峰值）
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

    # HTTP 5xx 占比（进程内计数器差分；读数走 prometheus_client 私有结构，失败即跳过）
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

    # Issue #463 P3：agent_tasks 表体积指标（行数 + MB，供 agent_tasks_rows_high /
    # agent_tasks_size_high 告警求值）。体积口径：MySQL 用 information_schema 精确值；
    # SQLite 无单表统计，用 page_count×page_size 整库体积作上界参考（测试/单机部署）。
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

    # Issue #6742：GSB 写歧义（非幂等写读相位超时、结果不可判定）。
    # GSB 客户端与告警同进程时可直接读数；跨进程部署下该值为 0（已知局限，见
    # docs/issue-6742/plan.md），不虚构计数。
    try:
        from src.kernel.gsb import metrics as _gsb_metrics
        snapshot = _gsb_metrics.write_ambiguous_snapshot()
        vals["gsb_write_ambiguous"] = float(snapshot.get("total") or 0)
        vals["gsb_write_ambiguous_instances"] = float(snapshot.get("instances") or 0)
    except Exception as e:
        log.debug(f"obs platform gsb write ambiguity metrics skipped: {e}")

    return vals


# ---------------------------------------------------------------- 求值


def _platform_dim_metrics() -> Dict[str, Dict[str, float]]:
    """平台级「带维度展开」的指标：`{metric: {dim_key: value}}`（Issue #3751）。

    现有平台指标只有单维 `global`（DB 池 / 引擎在线 / 5xx），而凭据拒绝发生在鉴权层、
    没有仓库上下文，必须按 (凭据指纹, 来源 IP) 记账才能定位「哪个残留 worker 在重试」。
    求值器见到本函数里存在的 metric 就展开成「每维一条事件」。

    存在期（`RUNTIME_CRED_REJECT_PRESENCE_SEC`）> 统计窗口：拒绝归零后维度仍参与求值
    （value=0 → 走 resolved 分支），否则已 firing 的事件永远等不到恢复（#3750 同坑）。
    独立 try/except：旧库未建表或查询失败只丢这一项指标，不能连带平台其它指标一起变空。
    """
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
        # 查询/建表失败：本轮维度集合不可信，禁止据此收口开放事件（避免误 resolved）
        _platform_dim_metrics_ok = False
        log.warning(f"obs runtime credential reject metrics skipped: {e}")
    return out


#: 上一轮 `_platform_dim_metrics()` 是否成功读取（失败时禁用「未出现维度」收口兜底）
_platform_dim_metrics_ok = True
#: 走「每维一条事件」的平台指标（只有这批指标才需要「维度未出现 → 收口」兜底；
#: 无维度的平台规则与用户面规则保持原语义，开放事件的升级/复推不因指标缺失被提前收口）
_PLATFORM_DIM_METRICS = frozenset({"runtime_credential_rejected"})


def cleanup_events(days: int = EVENT_RETENTION_DAYS) -> int:
    """清理超过留存期的告警事件与事故观测窗口/台账，返回删除总行数。

    **只删 `status='resolved'`（已恢复）的事件**：仍在 `firing` 的事件即使很旧也必须保留——
    它是"这个维度当前还在告警"的唯一依据，删了会导致重复开一条新事件（还会重发通知）。
    时间比较用 ISO 字符串（`resolved_at` 由本模块统一写 ISO(UTC)，字典序=时间序）；
    事故窗口桶/事故台账（Issue #6809）沿用同一 90 天事件留存窗口（EVENT_RETENTION_DAYS），
    按 bucket_start/created_at 淘汰过期行。
    """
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
    """收敛"不可能仍在触发"的用户面 firing 事件，返回 {orphan, stale, total, skipped}。

    只动 `level='user' AND status='firing'` 的行（平台级事件属 L2/L3，不在这里静默收口）。

    两条判定：
    - **orphan**：设备维度 `runtime:<credential_id>` 指向的凭据已删除/吊销。注意 `dim_key` 里的 id 是
      `runtime_credentials.id`（设备身份），**不是** `agent_runtimes.id`——用后者会把"活着但静默"
      的设备误判成孤儿（踩过：三台设备被清、下一轮求值又重开，横幅来回抖）。
    - **stale**：`last_seen_at` 早于 `max_stale_sec` 没有更新。阈值见 `STALE_FIRING_SECONDS` 的推导；
      比较走 `_dt()` 归一化，不吃 `'YYYY-MM-DD HH:MM:SS'` 与 ISO 两种格式的字典序差（T4）。

    健康闸门（F8）：若本批 firing 里**最新**的 `last_seen_at` 也早于阈值，说明求值循环整体停摆
    （发布/迁移/DSN 故障），此时不做 stale 收敛（只收孤儿），避免把全量告警一次性抹掉。
    """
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
        # 读写都走 db_pair（域库口径）；游标在锁内 execute、锁外 fetch，
        # 避免"锁内大扫描"（A7 门禁）同时不把慢查询压在锁里。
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
                # 窄原语：只要 (id, status)，不拉 14 列（含 spec 密文）
                _live_creds = {str(_id) for _id, _st in _ids_fn()
                               if str(_st or "") != "revoked"}
            else:
                _live_creds = {str(r[0]) for r in _rt.list_credential_rows()
                               if str((r[6] if len(r) > 6 else "") or "") != "revoked"}
        except Exception as e:  # noqa: BLE001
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
            # `source='slo'` 的 last_seen 只在 SLO 求值轮次刷新，而 SLO 周期可配（下限 60s、无上限），
            # 用 6h 闸门会在"周期>6h"时把仍在违约的事件判陈旧、下一轮又重开（新 id、first_fired 重置）。
            # 这类 source 不做 stale 收敛（孤儿判定仍然适用：维度没了就该收）。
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
                    # 带 status 乐观校验：快照与更新之间求值线程可能已刷新/重开该行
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
        # 分块后可能已有部分生效：回报已更新条数 + 抛出计数给调用方日志，不吞成 0
        log.warning(f"obs alert stale sweep failed (updated={out.get('total', 0)}): {e}")
        out.update({"orphan": orphan, "stale": stale})
        return out


def _open_events_cache(rule_ids: Optional[List[int]] = None) -> Dict[Tuple[int, str], Dict[str, Any]]:
    """整轮一次性预取"开放（firing）事件" → {(rule_id, dim_key): ev}。

    降载（2026-10-17 审计）：原来每个 (规则, 维度) 都发一条查询（10 条规则 × 若干仓库 ≈ 39 条/轮）
    外加每条规则一次策略扫描，现在整轮一次查询 + 内存查表。数据口径不变（都取 status='firing'，
    同一 (规则,维度) 取 id 最大的一条，与原来 `ORDER BY id DESC LIMIT 1` 一致）。
    调用方在**同一轮内**改动了开放事件（新建/收口）时必须同步增删本缓存，否则策略扫描会看到过期状态。
    """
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
    """把该 (规则, 维度) 的开放事件收口为 resolved。返回是否有事件被收口。

    指标求值与数据缺失探测共用（gap 探测在 gap.py 里调用）。传了 `cache`（整轮预取）时就地
    查表并把该条目**移除**，保证同一轮后续的策略扫描不会看到已收口的过期状态。
    """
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
    """联合规则的启用行（未 seed / 被停用 → None，本段整体跳过）。"""
    try:
        for r in list_rules():
            if r.get("name") == JOINT_RULE_NAME and int(r.get("enabled") or 0) == 1:
                return r
    except Exception as e:
        log.warning(f"obs joint rule load failed: {e}")
    return None


_joint_sink_installed: bool = False


def _flush_joint_windows() -> int:
    """告警轮驱动：观测本桶 5xx 计数 + 落库已闭合窗口桶（IO 只发生在这里，
    绝不在看门狗/持锁线程上）。首轮顺带把默认采样 sink 接到看门狗。"""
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
    """同事故族已登记的「已覆盖该事故的 issue」链接（spec：避免重复建单）。

    族 = 同 first_upstream 且桶起点落在回查窗口内；链接来源是 oncall 建单后的
    回写（register_incident_issue），后续同族窗口的台账/告警沿用同一链接。
    无登记返回 ''（不得伪造链接）。
    """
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
    """联合告警体：本窗口统计 + 台账去重键 + 已覆盖 issue 链接（有登记才附）。"""
    text = (f"10min 5xx={inputs['http_5xx']}（首个上游 {inputs['first_upstream']}），"
            f"锁长持有(≥120s) {inputs['lock_over']} 次、p99={inputs['lock_p99']}s；"
            f"事故台账 {dedup}（同窗口二次命中只累计不新建）")
    if link:
        text += f"；已覆盖 issue：{link}"
    return text


def register_incident_issue(dedup_key: str, issue_url: str) -> int:
    """回写「已覆盖该事故的 issue」链接：oncall 建单后登记到台账。

    命中 dedup_key 的台账行与同族（同上游、回查窗口内）的其它空链接行一并回填，
    让后续联合告警/兜底建档沿用同一链接（避免重复建单）。返回更新行数。
    """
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
    """一个已闭合 10min 桶的联合判定输入：{http_5xx, lock_over, first_upstream, lock_p99}。

    查询窗口取 [bucket, bucket]（闭区间等值匹配）：桶起点都是 10min 对齐串，
    按区间查会把相邻桶的行一起卷进来。
    """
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


def evaluate_joint_incident(now: Optional[datetime] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """联合事故求值：读最近一个已闭合 10min 窗口桶，AND 判定后按去重键落台账。

    返回 (stats, new_events)。同桶二次命中：台账 replay_count+1、事件只刷新
    value/last_seen，不新建事件、不新建台账行。窗口桶推进后，旧桶的 firing 事件
    本轮收口（桶是事实快照，不存在「恢复」语义）。
    """
    now = now or _now()
    stats: Dict[str, Any] = {"bucket": "", "http_5xx": 0, "lock_over": 0, "hit": False,
                             "alert_new": 0, "ledger_new": 0, "replay": 0}
    new_events: List[Dict[str, Any]] = []
    rule = _joint_rule_row()
    if not rule:
        return stats, new_events
    from src.domains.insight.observability import metric_rollup as _mr
    from src.kernel.owner_db import db_pair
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
        with db_lock:
            c = db.cursor()
            for ev in _joint_firing_events(c, int(rule["id"])):
                if hit and ev["dim_key"] == cur_dim:
                    c.execute("UPDATE obs_alert_events SET value=?, last_seen_at=?, updated_at=?"
                              " WHERE id=?", (float(inputs["http_5xx"]), now_iso, now_iso, ev["id"]))
                    continue
                c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                          " last_seen_at=?, updated_at=? WHERE id=?",
                          (now_iso, now_iso, now_iso, ev["id"]))
            if not hit:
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
                db.commit()
                return stats, new_events
            link = _covering_issue_link(c, bucket_iso, inputs["first_upstream"])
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
    except Exception as e:
        log.warning(f"obs joint evaluate failed: {e}")
    return stats, new_events


def fallback_scan_6h(now: Optional[datetime] = None) -> Dict[str, Any]:
    """6h 兜底回扫：把「5xx 合计 > 1k/10min 且台账无事故记录」的窗口补建档。

    判定按窗口桶跨上游求和（与联合段同口径）：单上游不过千、多上游合计过千同样
    成事故；同桶只建一条台账，首个上游取桶内计数最大者、仅作标签。规则停用
    （无启用行）时整段跳过，不建档。同事故（同去重键）台账已存在则跳过建档。
    """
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


def evaluate_rules() -> Dict[str, Any]:
    """求值一轮：返回 {fired, resolved, evaluated, skipped}。由进程内定时器每 30s 调用。"""
    global _joint_fallback_last_hour
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now = _now()
    now_iso = _iso(now)
    fired = resolved = 0
    evaluated = skipped = 0
    new_events: List[Dict[str, Any]] = []
    _seen_ids: set = set()          # 本轮已进入通知候选的事件 id（防同一 tick 重复投递）

    try:
        rules = [r for r in list_rules() if int(r.get("enabled") or 0) == 1]
    except Exception as e:
        log.warning(f"obs evaluate: load rules failed: {e}")
        return {"fired": 0, "resolved": 0, "evaluated": 0, "skipped": 0}

    repo_m = _repo_metrics()
    plat_m = _platform_metrics()
    plat_dims = _platform_dim_metrics()

    # 整轮预取"开放事件"：1 条查询替代原来的「每(规则,维度) 1 条 + 每规则 1 条策略扫描」
    # 全部启用规则（含 gap 规则）：gap 探测共用同一份缓存，两边都不再逐维度发查询
    _enabled_ids = [int(r["id"]) for r in rules]
    _open_cache = _open_events_cache(_enabled_ids)
    _open_by_rule: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for (_rid, _dim), _ev in _open_cache.items():
        _open_by_rule.setdefault(_rid, {})[_dim] = _ev

    with db_lock:
        c = db.cursor()
        for r in rules:
            if (r.get("kind") or "metric") not in ("metric",):
                continue                     # gap → gap.probe_all()；joint → 专用段求值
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
                # Issue #3751：平台级指标若带维度（如凭据拒绝 → (指纹, IP)），每维一条事件；
                # 无维度的平台指标沿用原单维 global 语义（DB 池 / 引擎在线 / 5xx 不变）。
                _dims_values: Dict[str, float] = dict(_pdims)
                if len(_dims_values) > PLATFORM_DIM_LIMIT:
                    # 维度键由请求方（token 指纹 / X-Forwarded-For）可任意构造：按计数取
                    # top-N，超限维度折叠成一条 `dim:folded:<N>`，防止事件表随维度线性放大。
                    _ranked = sorted(_dims_values.items(), key=lambda kv: (-float(kv[1]), kv[0]))
                    _keep = max(1, PLATFORM_DIM_LIMIT - 1)   # 留 1 个位置给折叠事件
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
                # 用户面规则：逐个有活动的仓库求值；无活动的仓库不产生事件
                dims = [(f"repo:{rk}", rk) for rk in repo_m.keys()]

            _evaluated_dims: set = set()
            _evaluated_dim_keys: set = set()
            for dim_key, repo_key in dims:
                if r.get("level") == "platform":
                    val = _dims_values.get(dim_key) if _dims_values else plat_m.get(metric)
                else:
                    val = repo_m.get(repo_key, {}).get(metric)
                evaluated += 1
                key = f"{name}|{dim_key}"
                _evaluated_dims.add(key)
                _evaluated_dim_keys.add(dim_key)

                if val is None:
                    # Issue #3750：维度本轮没有该指标（如拒绝已滑出存在期、仓库仍因其它
                    # 指标在集合里）→ 条件「未命中」，pending 必须一起清掉；留着会让
                    # 恢复后的首轮直接满足 for_sec，绕过持续判定。
                    _pending.pop(key, None)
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
                            # 同步缓存：同一轮的策略扫描要能看到本轮新建的开放事件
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
                            # 通知不在这里做（本函数跑在线程里）：把新事件交回 async 循环去推送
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
                    if open_ev is not None:
                        _open_cache.pop((rule_id, dim_key), None)
                        _open_by_rule.get(rule_id, {}).pop(dim_key, None)
                        c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                                  " last_seen_at=?, updated_at=? WHERE id=?",
                                  (now_iso, now_iso, now_iso, open_ev["id"]))
                        resolved += 1

            # Issue #3750：清掉本轮维度集合之外的 `_pending`。拒绝中断超过存在期（15 分钟）
            # 后该仓库会从 `repo_m` 里整体消失，维度不再被遍历；若 pending 仍留着陈旧的首
            # 个命中时刻，恢复后首轮即满足 `for_sec`，绕过 300s 持续判定直接 firing。
            _prefix = f"{name}|"
            for _stale in [k for k in _pending
                           if k.startswith(_prefix) and k not in _evaluated_dims]:
                _pending.pop(_stale, None)

            # Issue #3751：开放维度若本轮未再出现（滑出存在期 / 被 top-N 折叠 / 仓库消失），
            # 已 firing 的事件不会再进 dims 求值分支，必须显式收口，否则会永久停在 firing
            # 并被 repeat 反复提名。维度查询失败的一轮不做兜底（避免瞬时故障误 resolved）。
            if (r.get("level") == "platform" and metric in _PLATFORM_DIM_METRICS
                    and _platform_dim_metrics_ok):
                for _odim, _oev in list(_open_by_rule.get(rule_id, {}).items()):
                    if _odim in _evaluated_dim_keys:
                        continue
                    c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                              " last_seen_at=?, updated_at=? WHERE id=?",
                              (now_iso, now_iso, now_iso, _oev["id"]))
                    resolved += 1
                    _open_cache.pop((rule_id, _odim), None)
                    _open_by_rule.get(rule_id, {}).pop(_odim, None)
                    _seen_ids.add(int(_oev["id"]))

            # ---- 策略层（P1-1）：开放事件的「升级」与「通知时段恢复后补推」----
            try:
                # 走整轮预取缓存（等价于原"逐规则查一次 status='firing'"，但不再发查询）：
                # 缓存里同时含本轮新建的开放事件（新建时已写入），已收口的条目已移除。
                _scan_open_event_policy(
                    r, _open_by_rule.get(rule_id, {}), new_events, _seen_ids,
                    now,
                    detail_fn=((lambda rk: _serial_pr_detail_text(repo_m, rk))
                               if metric == "serial_pr_blocked" else None))
            except Exception as e:
                log.warning(f"obs alert policy scan failed (rule={name}): {e}")
        db.commit()

    if fired or resolved:
        log.info(f"obs alerts: evaluated={evaluated} fired={fired} resolved={resolved}")

    # 数据缺失探测（P1-3）：独立于指标阈值，走 gap.py（'该报数却没报'）
    gap_stats = {"gap_fired": 0, "gap_resolved": 0, "gap_evaluated": 0, "events": []}
    try:
        from src.domains.insight.observability import gap as _gap
        gap_stats = _gap.probe_all(_open_cache)
    except Exception as e:
        log.warning(f"obs gap probe failed: {e}")
    _gap_events = gap_stats.get("events") or []
    for _ge in _gap_events:
        if int(_ge.get("id") or 0):
            _seen_ids.add(int(_ge["id"]))
    new_events.extend(_gap_events)
    try:
        _scan_gap_open_events(rules, _open_cache, new_events, _seen_ids, now)
    except Exception as e:
        log.warning(f"obs alert policy scan failed (gap): {e}")

    joint_stats: Dict[str, Any] = {"bucket": "", "http_5xx": 0, "lock_over": 0, "hit": False,
                                    "alert_new": 0, "ledger_new": 0, "replay": 0}
    fallback_stats: Dict[str, Any] = {}
    try:
        _flush_joint_windows()
        joint_stats, joint_new = evaluate_joint_incident(now)
        new_events.extend(joint_new)
        _hour_key = now.strftime("%Y%m%d%H")
        if (not joint_new and fired == 0 and not gap_stats.get("gap_fired")
                and _joint_fallback_last_hour != _hour_key):
            _joint_fallback_last_hour = _hour_key
            fallback_stats = fallback_scan_6h(now)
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

    return {"fired": fired + gap_stats.get("gap_fired", 0),
            "resolved": resolved + gap_stats.get("gap_resolved", 0),
            "evaluated": evaluated + gap_stats.get("gap_evaluated", 0),
            "skipped": skipped, "new_events": new_events,
            "metric_fired": fired, "metric_resolved": resolved,
            "gap_fired": gap_stats.get("gap_fired", 0),
            "gap_resolved": gap_stats.get("gap_resolved", 0),
            "joint": joint_stats, "fallback_6h": fallback_stats}


# ---------------------------------------------------------------- 通知

def _rule_by_name(name: str) -> Dict[str, Any]:
    for r in list_rules():
        if r.get("name") == name:
            return r
    return {}


def _recipients_for_event(event: Dict[str, Any]) -> tuple:
    """事件的飞书收件人 [(user_id, open_id)]。

    - 仓库维度事件 → 该仓库的成员（user_repos）；全局维度（平台级）→ 所有已绑定飞书身份的用户
    - **必须有本人 chat bot 才能发**（open_id 是 app 级，用别人的 app 发会静默失败），
      没有绑定 open_id 的直接跳过
    - 上限 20 人（避免一次刷屏）
    """
    from src.domains.runtime.issues_center import _get_feishu_open_id_by_user_id
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    uids: List[int] = []
    try:
        rk = event.get("repo_key") or ""
        _lib_uids = None
        if not rk and not event.get("repo_keys"):
            # 全局维度：lib 模式直接由 mgmt 域提供收件人（避免跨库视图）
            from src.kernel.domain_read import mgmt_lib
            _mg = mgmt_lib()
            if _mg is not None:
                _lib_uids = _mg.list_alert_user_ids()
        if _lib_uids is not None:
            uids = _lib_uids
        else:
            with db_lock:
                c = db.cursor()
                # 收件人：仓库成员取并集 / 无仓库时取已绑飞书的账号全量（表都归 mgmt）
                if rk:
                    uids = _mgmt_alerts.repo_member_user_ids([rk])
                elif event.get("repo_keys"):
                    uids = _mgmt_alerts.repo_member_user_ids(event.get("repo_keys"))
                else:
                    uids = _mgmt_alerts.mapped_feishu_user_ids()
    except Exception as e:
        log.warning(f"obs alert recipients lookup failed: {e}")
        return [], True
    out: List[tuple] = []
    lookup_failed = False
    for uid in uids[:20]:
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
    """记录"已通知"：次数 +1、上次通知时间、清延后标记（策略层状态）。"""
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
    """通知时段外：只记录，等窗口内再补推一次。"""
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
    """按渠道投递一条文本；返回是否至少成功一次（stats 原地累加）。"""
    chans = (rule.get("notify_channels") or "").strip()
    did_send = False
    if "feishu" in chans:
        recipients, lookup_failed = _recipients_for_event(ev)
        if lookup_failed:
            stats["failed"] += 1
        if not recipients:
            if not lookup_failed:
                stats["no_recipient"] += 1
                log.info(f"obs alert feishu: 无可用收件人（仓库 {ev.get('repo_key') or 'global'} "
                         f"无成员绑定飞书），仅记录: {text}")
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


async def notify_fired_events(events: List[Dict[str, Any]]) -> Dict[str, int]:
    """投递通知候选（新触发 / 升级 / 时段恢复补推）——**策略层在此生效**。

    每条事件的处置由 `alert_policy.decide_notify` 决定：
    - `skip`（无渠道/静默/重复抑制期内）→ 只记录
    - `defer`（通知时段外）→ 事件标 `notify_deferred=1`，窗口内恢复后补推一次
    - `aggregate`（聚合规则）→ 进进程内聚合缓冲，窗口结束发一条汇总（`flush_aggregates`）
    - `send` → 走渠道投递，成功后写 `last_notified_at`/`notify_count`（重复抑制依据）

    升级事件（`escalated=True`）用升级配置里的渠道，标题带「升级」与升级后的级别。
    """
    stats = {"sent": 0, "failed": 0, "skipped": 0, "no_recipient": 0,
             "deferred": 0, "aggregated": 0}
    if not events:
        return stats
    now = _now()
    now_iso = _iso(now)

    for ev in events:
        rule = _rule_by_name(ev.get("rule_name") or "")
        if ev.get("_escalate_channels"):
            rule = {**rule, "notify_channels": ev["_escalate_channels"]}
        action, reason = _policy.decide_notify(rule, ev, now)
        if action == "skip":
            stats["skipped"] += 1
            if reason == "no_channel" and int(ev.get("id") or 0):
                # 没渠道就别挂着"延后"标记，否则窗口内会反复进候选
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
    """发出已到期的聚合汇总（窗口结束）。由 30s 循环每轮调用。"""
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
        # 汇总涉及多个仓库 → 收件人取并集
        ev_like = {"repo_key": "", "repo_keys": g.get("repos") or [],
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
    """给调用者本人发一条测试告警（验证飞书通道是否真的通）。"""
    uid = int(user.get("id") or 0)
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
        # Issue #3751：平台多维事件（凭据指纹@来源 IP）直接给维度键——
        # 「@ 平台」对运维没有信息量，必须能一眼看到是哪份凭据、从哪个 IP 在重试。
        where = dk
    elif not rk and dk == FOLDED_DIM_KEY:
        # 超限维度折叠：键必须稳定（否则 N 每轮变化就新建事件），折叠数放到正文。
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
    """投递到 `OBS_ALERT_WEBHOOK_URL`（IM 自定义机器人入站 webhook，飞书即为该形态）。"""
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


# ---------------------------------------------------------------- 用户面查询

class AlertScope(NamedTuple):
    branches: List[Tuple[str, List[Any]]]
    empty: bool


def _scope_branches(user: Dict[str, Any], repo: str = "") -> AlertScope:
    """把可见范围拆成 repo 维与设备维两段可走索引的独立谓词（`level='user'` 已含在每段）。
    越权仓库抛 RepoNotVisible（404），不静默返回空。返回 `(branches, empty)`；
    `empty=True` 表示调用者一个可见范围都没有。
    """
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
        return AlertScope([], True)
    dim_keys = visible_runtime_dim_keys(user, sorted(visible))
    ph = ",".join("?" * len(visible))
    branches: List[Tuple[str, List[Any]]] = []
    if dim_keys:
        dph = ",".join("?" * len(dim_keys))
        branches.append((
            "level='user' AND dim_key IN (" + dph + ") AND substr(dim_key, 1, 8) = 'runtime:'"
            f" AND COALESCE(repo_key,'') NOT IN ({ph})",
            list(dim_keys) + list(sorted(visible)),
        ))
    branches.append((f"level='user' AND repo_key IN ({ph})", list(sorted(visible))))
    return AlertScope(branches, False)


def alert_scope(user: Dict[str, Any], repo: str = "") -> AlertScope:
    return _scope_branches(user, repo)


def _clone_firing_summary(res: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if res is None:
        return None
    out = dict(res)
    out["by_severity"] = dict(res.get("by_severity") or {})
    if res.get("latest") is not None:
        out["latest"] = dict(res["latest"])
    return out


def firing_summary(user: Dict[str, Any], repo: str = "",
                   scope: Optional[AlertScope] = None) -> Dict[str, Any]:
    """横幅用：可见范围内 `status='firing'` 的**独立计数**（不受请求的 `status`/`limit` 影响）。

    与 `list_events` 共用同一份可见范围分支（可由路由传入复用，单请求只解析一次）；
    口径固定为 firing + 聚合计数：面板分页（`limit`）或 `?status=resolved` 都不该改变
    "当前有几条在触发"。`by_severity` 保持 5 档全量（缺失档补 0，经 `normalize_severity`）。
    """
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    empty_summary = {"firing": 0, "critical": 0, "latest": None, "escalated": 0,
                     "deferred": 0, "by_severity": {s: 0 for s in _policy.SEVERITIES}}
    branches, empty = scope if scope is not None else _scope_branches(user, repo)
    if empty:
        return empty_summary
    cache_key = tuple((clause, tuple(params)) for clause, params in branches)
    cached, cache_hit = _short_cache_get("firing", cache_key)
    if cache_hit:
        return _clone_firing_summary(cached) or empty_summary
    by_sev = {s: 0 for s in _policy.SEVERITIES}
    total = critical = esc = deferred = 0
    latest = None
    try:
        for clause, params in branches:
            c_sev = db.cursor()
            c_latest = db.cursor()
            with db_lock:
                c_sev.execute("SELECT severity, COUNT(*),"
                              " SUM(CASE WHEN COALESCE(escalated_at,'') <> '' THEN 1 ELSE 0 END),"
                              " SUM(CASE WHEN COALESCE(notify_deferred,0) = 1 THEN 1 ELSE 0 END)"
                              f" FROM obs_alert_events WHERE {clause} AND status='firing'"
                              " GROUP BY severity", tuple(params))
                c_latest.execute(
                    "SELECT id, rule_name, level, severity, status, source, metric, value,"
                    " threshold, dim_key, repo_key, first_fired_at, last_seen_at, resolved_at,"
                    " silenced_until, notify_count, last_notified_at, escalated_at, notify_deferred"
                    f" FROM obs_alert_events WHERE {clause} AND status='firing'"
                    " ORDER BY last_seen_at DESC, id DESC LIMIT 1", tuple(params))
                _desc = [d[0] for d in (getattr(c_latest, "description", None) or [])]
            _sev_rows = c_sev.fetchall()
            row = c_latest.fetchone()
            for _sev, _n, _esc, _dfr in _sev_rows or []:
                _n = int(_n or 0)
                total += _n
                esc += int(_esc or 0)
                deferred += int(_dfr or 0)
                by_sev[_policy.normalize_severity(_sev)] += _n
                if _policy.severity_rank(_sev) <= _policy.SEVERITY_RANK["severe"]:
                    critical += _n
            if row:
                cand = dict(zip([d[0] for d in _desc], row))
                if latest is None or (str(cand.get("last_seen_at") or ""), int(cand.get("id") or 0)) > (
                        str(latest.get("last_seen_at") or ""), int(latest.get("id") or 0)):
                    latest = cand
        if latest is not None:
            _dim = str(latest.get("dim_key") or "")
            latest["scope_kind"] = "device" if _dim.startswith("runtime:") else "repo"
    except Exception as e:
        log.warning(f"obs firing_summary failed: {e}")
        return empty_summary
    result = {"firing": total, "critical": critical, "latest": latest,
              "escalated": esc, "deferred": deferred, "by_severity": by_sev}
    _short_cache_put("firing", cache_key, result)
    return _clone_firing_summary(result) or empty_summary


def visible_runtime_dim_keys(user: Dict[str, Any], repo_keys: List[str]) -> List[str]:
    """用户可见设备对应的 `dim_key`（`runtime:<id>`）—— 设备维度事件（数据缺失）的可见性口径。

    与设备列表/资源曲线同一口径（`overview._cred_visibility`），避免"设备看得见、它的静默事件看不见"。
    """
    from src.domains.insight.observability.overview import _cred_visibility
    ids: List[int] = []
    try:
        # 可见性口径与 _cred_visibility 一致：非个人组织按 org_id，指定仓库按 global+本人+该仓，否则 global+本人
        from src.domains.insight.observability.overview import is_personal_scope
        _org_id = str(user.get("org_id") or "") if isinstance(user, dict) else ""
        # 与 visible_repo_keys 共用同一个判据（''/'0'/个人组织=个人口径），防止两条可见性分叉
        _is_personal = is_personal_scope(_org_id)
        ids = _rt_alerts.credential_ids_visible(
            org_id=_org_id, personal_org=_is_personal,
            uname=(user.get("username") or "") if isinstance(user, dict) else "",
            repo_keys=list(repo_keys or []))
    except Exception as e:
        log.warning(f"obs visible runtimes failed: {e}")
    return [f"runtime:{i}" for i in ids]


def list_events(user: Dict[str, Any], status: str = "", limit: int = 50,
                repo: str = "", q: str = "",
                scope: Optional[AlertScope] = None
                ) -> List[Dict[str, Any]]:
    """用户面事件列表：**只出 level='user'** 且落在调用者可见范围内的事件（分页/筛选由调用方定）。

    可见范围拆成 repo 维与设备维两段可走索引的查询各自取 limit 条后合并（去重、按时间排序、
    截断到 limit），避免跨列 OR 挡住索引。
    """
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    branches, empty = scope if scope is not None else _scope_branches(user, repo)
    if empty:
        return []
    base = ("SELECT id, rule_name, level, severity, status, source, metric, value, threshold,"
            " dim_key, repo_key, first_fired_at, last_seen_at, resolved_at, silenced_until,"
            " notify_count, last_notified_at, escalated_at, notify_deferred"
            " FROM obs_alert_events")
    merged: Dict[Any, Dict[str, Any]] = {}
    try:
        c = db.cursor()
        for clause, params in branches:
            sql = base + f" WHERE {clause}"
            p: List[Any] = list(params)
            if status:
                sql += " AND status=?"
                p.append(status)
            if q:
                sql += " AND (rule_name LIKE ? OR dim_key LIKE ?)"
                p.extend([f"%{q}%"] * 2)
            sql += " ORDER BY last_seen_at DESC, id DESC LIMIT ?"
            p.append(int(limit))
            with db_lock:
                c.execute(sql, tuple(p))
                cols = [d[0] for d in c.description]
            rows = c.fetchall()
            for r in rows:
                d = dict(zip(cols, r))
                if d.get("id") not in merged:
                    merged[d.get("id")] = d
    except Exception as e:
        log.warning(f"obs list_events failed: {e}")
        return []
    out = sorted(merged.values(),
                 key=lambda ev: (str(ev.get("last_seen_at") or ""), int(ev.get("id") or 0)),
                 reverse=True)[:int(limit)]
    for ev in out:
        _dim = str(ev.get("dim_key") or "")
        ev["scope_kind"] = "device" if _dim.startswith("runtime:") else "repo"
    return out


def list_events_all(status: str = "", limit: int = 100, repo: str = "",
                    q: str = "") -> List[Dict[str, Any]]:
    """**L2 专用**：全局事件列表（不过滤可见范围；默认含平台级事件）。

    与用户面 `list_events` 的字段投影保持一致（统一事件视图两端同口径）；`repo` 传短名时
    只出该仓库（**不做可见性校验**——调用方必须是管理台鉴权的接口）。
    """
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
    """静默一个事件：只影响通知，事件仍记录；越权（非可见仓库/设备）不动。"""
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
                return False        # 平台级：静默不了（等价 404）
            if repo_key not in visible and dim_key not in dim_keys:
                return False        # 他人仓库 / 他人设备
            c.execute("UPDATE obs_alert_events SET silenced_until=?, updated_at=? WHERE id=?",
                      (until, _iso(_now()), int(event_id)))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"obs silence_event failed: {e}")
        return False