"""可观察性模块：Prometheus 指标注册表、HTTP 请求埋点中间件、配置。

参考 multica server/internal/metrics/（registry.go / config.go / http.go），
适配 grape 的 Python/FastAPI 技术栈。

启用方式：设置环境变量 METRICS_ADDR（如 127.0.0.1:9090）。
默认禁用——不设置则不启动 metrics server，中间件也不挂载（零开销）。
"""
import logging
import os
import time

# prometheus_client 是服务端依赖（A/B/C 都装）；worker 包按最小依赖原则不带它，
# 但 worker 侧需要通过 src.kernel.otel 报 span（架构守护 BLOCKED-1）。
# 因此这里做可选导入：缺失时提供 no-op 指标桩，保证模块可导入（worker 不采集指标）。
try:
    from prometheus_client import (Counter, Histogram, Gauge, CollectorRegistry,
                                   generate_latest, CONTENT_TYPE_LATEST)
    _PROMETHEUS_AVAILABLE = True
except Exception:  # pragma: no cover - worker 包路径
    _PROMETHEUS_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

    class _NoopMetric:  # type: ignore[no-redef]
        """无 prometheus_client 时的指标桩：所有操作静默成功。"""

        def __init__(self, *a, **k):
            pass

        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

        def dec(self, *a, **k):
            pass

        def observe(self, *a, **k):
            pass

        def set(self, *a, **k):
            pass

    Counter = Histogram = Gauge = _NoopMetric  # type: ignore[misc,assignment]

    class CollectorRegistry:  # type: ignore[no-redef]
        def __init__(self, *a, **k):
            pass

    def generate_latest(*a, **k) -> bytes:  # type: ignore[misc]
        return b""

# ===== 配置（参考 multica metrics/config.go）=====


def metrics_enabled() -> bool:
    """METRICS_ADDR 非空则启用。"""
    return bool(os.environ.get("METRICS_ADDR", "").strip())


def metrics_addr() -> str:
    return os.environ.get("METRICS_ADDR", "").strip()


# ===== 独立 Registry（不污染默认 Registry）=====

registry = CollectorRegistry()

# build_info（参考 multica multica_build_info）
_build_info = Gauge(
    "grape_build_info",
    "Build information for the grape server.",
    ["version", "commit"],
    registry=registry,
)
_build_info.labels(version="2.0.0", commit=os.environ.get("GIT_COMMIT", "unknown")).set(1)

# ===== HTTP 指标（参考 multica metrics/http.go）=====

HTTP_REQUESTS_TOTAL = Counter(
    "grape_http_requests_total",
    "Total HTTP requests served by the API server.",
    ["method", "route", "status"],
    registry=registry,
)

HTTP_REQUEST_DURATION = Histogram(
    "grape_http_request_duration_seconds",
    "HTTP request duration observed by the API server.",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=registry,
)

# GSB 跨域调用指标：收集器定义在 kernel（kernel 不能依赖 domains），
# 这里把它们的收集器注册进本模块的 registry，/metrics 才能带出来。
from src.kernel.gsb.metrics import install as _install_gsb_metrics
from src.kernel.org_metrics import install as _install_org_metrics
from src.kernel.startup_metrics import install as _install_startup_metrics
# Issue #4065：结果评论投递指标（grape_comment_post_failed_total{reason} /
# grape_comment_post_skipped_total{reason} / grape_comment_post_consecutive_failures）。
# 此前 autopilot 结果回帖失败只有一条 WARNING，值守无从感知；收集器定义在 kernel
# （kernel 不依赖 domains），在这里注册进本模块 registry，/metrics 才能带出来。
from src.kernel.comment_metrics import install as _install_comment_metrics
# Issue #4446：发布前一致性断言拦截指标（grape_release_guard_blocked_total{branch=target|
# anchor|title|related}）。此前 24h 526 次拦截只有一行 WARNING、四种因由混在一起，无计数无
# 告警；收集器定义在 kernel（kernel 不依赖 domains），在这里注册进本模块 registry。
from src.kernel.release_guard_metrics import install as _install_release_guard_metrics
# Issue #4183：任务会话 get-or-create 失败指标（grape_task_conversation_ensure_failed_total{reason}）。
# 旧 Issue 重派撞唯一索引后的「1062 兜底仍查不到」由 WARNING 升级为可巡检指标。
from src.kernel.task_conversation_metrics import install as _install_task_conversation_metrics
from src.kernel.chat_conv_index_metrics import install as _install_chat_conv_index_metrics
# Issue #3999：stage 解析 ident 观测指标（grape_gsb_issue_card_invalid_ident_total{provider}）。
# provider hop 420/422 的成因已由 #4065 消除，本指标把「ident 无法归一为卡片主键」
# 从静默回落变成可巡检计数；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.gsb.issue_card_metrics import install as _install_issue_card_metrics
# Issue #3877：事件级联终态收敛指标（grape_event_cascade_converge_failed_total{reason,stage} /
# grape_event_cascade_converge_degraded_total{missing}）。此前 1054 缺列导致收敛 100% 失败，
# 只有一条被吞的 WARNING；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.cascade_converge_metrics import install as _install_cascade_converge_metrics
from src.kernel.runtime_swallow_metrics import install as _install_runtime_swallow_metrics
# Issue #6048：agent_tasks 创建/入队失败指标（grape_create_task_failed_total{reason} /
# grape_create_task_consecutive_failures{repo_key}）。此前创建失败只有一条日志、事件停在
# running 由 sweeper 判死；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.create_task_metrics import install as _install_create_task_metrics
# Session-token repository scope: grape_session_scope_denied_total{capability,reason} /
# grape_session_scope_shadow_denied_total{capability,reason}. The guard itself lives in
# src/api/session_repo_scope.py; collectors are defined in kernel (kernel never imports
# domains) and registered here so shadow rollout has a denominator on /metrics.
from src.kernel.session_scope_metrics import install as _install_session_scope_metrics
# Issue #4450：建单前置查重失败指标（grape_issue_create_dedup_failed_total{code}）。
# 查重把上游 403/超时折叠成 502 硬阻断建单时只有 ERROR 访问日志、无告警；
# 收集器定义在 kernel（kernel 不依赖 domains），这里注册进本模块 registry。
from src.kernel.issue_create_metrics import install as _install_issue_create_metrics
# Issue #5302：入口语义补判指标（grape_issue_entry_check_total{outcome}，
# outcome=promoted|probe_failed）——「状态变更型投递被提级为创建」与
# 「卡片探针失败导致提级不生效」此前都只能 grep 日志，这里变成可巡检的计数器。
from src.kernel.issue_entry_metrics import install as _install_issue_entry_metrics
# Issue #6814：caller 级 issue 读永久失败指标（grape_issue_read_caller_fail_total{repo_key,
# status_code,operation}）。个人仓/跨组织仓 403 24h 4,561 条、窗口内 0 成功，此前只有
# 窗口去重日志，无法按仓/状态/操作聚合；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.issue_read_caller_metrics import install as _install_issue_read_caller_metrics
from src.kernel.pr_read_metrics import install as _install_pr_read_metrics
# Issue #6536：业务 API 注入守护探测指标（grape_business_api_probe_total{outcome,source} /
# grape_business_api_guard_fallback_total{reason}），让守护是否命中成功路径可巡检。
# 收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.business_api_probe_metrics import install as _install_business_api_probe_metrics
# Issue #4447：云沙箱状态上报失败指标（grape_sandbox_status_report_failed_total{status}）。
# 此前 sandbox-status 422 只被吞成 WARNING，一个窗口无人发现；收集器定义在 kernel，
# 这里注册进本模块 registry。
from src.kernel.sandbox_status_metrics import install as _install_sandbox_status_metrics
# Issue #4809：云沙箱孤儿 / 任务状态错位 / 槽位泄漏三计数器。silent timeout 后终态
# 上报丢失导致僵尸沙箱占死唯一并发槽，#metrics 需可查；收集器定义在 kernel，这里注册。
from src.kernel.sandbox_orphan_metrics import install as _install_sandbox_orphan_metrics
# db_lock 的等待/持锁直方图与持有者 gauge（owner = 归一化请求路径）。
# 与 lock_instrument 的慢锁计数器互补：这里看「等了多久、谁在持」，那里看「临界区在哪」。
from src.kernel.db_lock_metrics import install as _install_db_lock_metrics
# Issue #4413：OBS 操作失败/时延指标（grape_obs_op_failures_total{op,status,kind} /
# grape_obs_op_duration_seconds{op}）。此前 OBS 403/5xx 只有一条无结构化字段的 WARNING，
# /metrics 上没有任何 OBS 失败序列，32 分钟无人定位；收集器定义在 kernel，这里注册进
# 本模块 registry，5 分钟失败率告警（deploy/alerts.yml GrapeObsOpFailureRateHigh）以此为源。
from src.kernel.obs_metrics import install as _install_obs_metrics
# Issue #4219：claim 闸门指标（grape_claim_rejected_total{runtime_id,reason} /
# grape_claim_degraded_total{runtime_id,reason}）。「在线但不可认领」此前只能 grep
# 日志（10 分钟 2,353 条），这里把它变成可巡检的计数器。
from src.kernel.claim_metrics import install as _install_claim_metrics
# Issue #4742：chat 队列未认领指标（grape_chat_queue_unclaimed_total{outcome}）——
# 「排队超阈值无人认领」此前只能靠用户侧无回复倒推；stale_wait/stale_failed 双出口
# 与 env 准备失败（凭据注入）口径可区分。
from src.kernel.chat_queue_metrics import install as _install_chat_queue_metrics
# Issue #4481：内测申请邮箱链路（发码 / 提交 / 建号后同步）业务计数器。
# 所有权闸的冲突率与发码故障率是账号安全链路的关键运维信号，此前只能 grep 日志
# （同 #4219 的教训）。install 前 record 是 no-op，worker 包不带 prometheus_client 也能 import。
from src.kernel.beta_apply_metrics import install as _install_beta_apply_metrics
from src.kernel.runs_dedupe_metrics import install as _install_runs_dedupe_metrics
# Issue #7100 R3：IM seen-message 批量落库结果（grape_im_seen_flush_total{outcome}）。
# 落库失败与待写队列超界丢弃经计数暴露，DB 不可写时可巡检。
from src.kernel.im_seen_metrics import install as _install_im_seen_metrics
from src.kernel.im_dedup_metrics import install as _install_im_dedup_metrics
# Issue #6090：codearts per-task 数据目录覆盖计数（grape_codearts_data_dir_overridden_total）。
# #5370 的计数此前由 codearts 业务模块顶层自建并直接向本域取 registry——worker 包不带
# prometheus_client 时每次启动刷一条 "counter unavailable" WARNING。收集器下沉 kernel
# （kernel 不依赖 domains），在这里注册进本模块 registry，主控 /metrics 口径不变。
from src.kernel.codearts_metrics import install as _install_codearts_metrics
from src.kernel.audit.metrics import install as _install_audit_metrics
from src.kernel.scene_skill_scope_metrics import install as _install_scene_skill_scope_metrics

_install_gsb_metrics(registry)
_install_org_metrics(registry)
_install_db_lock_metrics(registry)
# Issue #4458：进程生命周期事件（start/exit）——启动行与退出记录按 boot_id 配对，
# 告警以「同窗口 start/exit 增量不等」识别「有启动无退出」样本。
from src.kernel.service_lifecycle import install_metrics as _install_service_lifecycle_metrics

_install_service_lifecycle_metrics(registry)

_install_obs_metrics(registry)
_install_audit_metrics(registry)
_install_claim_metrics(registry)
_install_chat_queue_metrics(registry)
_install_beta_apply_metrics(registry)
# Issue #4362/#4385：runs 反查端点 + PR 审查去重守卫（架构闸 B-4）。
_install_runs_dedupe_metrics(registry)
# Issue #7100 R3：IM 去重批量落库结果。
_install_im_seen_metrics(registry)
_install_im_dedup_metrics(registry)
# Issue #3848：启动期降级（component/reason 两维度）——把「本来只能 grep 日志」的
# 启动降级变成可巡检指标；未安装前 record 是 no-op。
_install_startup_metrics(registry)
_install_comment_metrics(registry)
_install_release_guard_metrics(registry)
_install_task_conversation_metrics(registry)
_install_chat_conv_index_metrics(registry)
_install_cascade_converge_metrics(registry)
_install_runtime_swallow_metrics(registry)
_install_create_task_metrics(registry)
_install_session_scope_metrics(registry)
_install_issue_create_metrics(registry)
_install_issue_entry_metrics(registry)
_install_issue_read_caller_metrics(registry)
_install_pr_read_metrics(registry)
_install_business_api_probe_metrics(registry)
_install_sandbox_status_metrics(registry)
_install_sandbox_orphan_metrics(registry)
_install_issue_card_metrics(registry)
# 交接校验（handoff guard）：自报完成的判定结果 + 巡检告警投递结果——
# 两段能力都是「静默兜底」，不接指标就只能翻日志才知道是否真的在生效。
from src.kernel.handoff_metrics import install as _install_handoff_metrics

_install_handoff_metrics(registry)
# Prompt/tool policy gate counters (untrusted content blocked, policy deny /
# shadow / tool-deny / error). Collectors live in kernel; registered here so
# shadow-rule tuning and fail-closed behaviour are visible on /metrics.
from src.kernel.policy_metrics import install as _install_policy_metrics

_install_policy_metrics(registry)
from src.kernel.probe_stale_observability import install as _install_probe_stale_observability

_install_probe_stale_observability(registry)
# Issue #7178：A2A 同轮复用 / 取代计数（grape_a2a_dedup_hit_total{path} /
# grape_a2a_superseded_total{reason}）。此前这两条路径只有 log.info，无法观测
# 去重是否真的在收敛并列 running。收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.a2a_round_metrics import install as _install_a2a_round_metrics

_install_a2a_round_metrics(registry)
# Issue #6445：provider 空响应观测指标（grape_provider_empty_response_total{engine,outcome}）。
# 此前只有进程内计数器 + ERROR 日志，/metrics 上看不到该失败类别；收集器定义在 kernel，
# 这里注册进本模块 registry，/metrics 才能带出。
from src.kernel.provider_empty_metrics import install as _install_provider_empty_metrics

_install_provider_empty_metrics(registry)
# Issue #7350：非法 REPO_FULL_NAME 注入指标
# （grape_repo_identity_invalid_total{source,provider}）。注入侧把账号名/纯属主名
# 当成仓库全名时，此前只有下游 derive_repo_identity 回退 WARNING，/metrics 上没有
# 可按来源归因的序列；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.repo_identity_metrics import install as _install_repo_identity_metrics

_install_repo_identity_metrics(registry)
# Issue #3906：webhook 投递/拒绝指标（grape_webhook_deliveries_total{provider} /
# grape_webhook_rejected_total{provider,reason}）。此前「某仓 42% 投递被 403」只存在于日志，
# 没有分母就没有比率，告警无从下手；收集器定义在 kernel，这里注册进本模块 registry。
from src.kernel.webhook_metrics import install as _install_webhook_metrics

_install_webhook_metrics(registry)
# 运行期故障面计数器（grape_batch_fault_total{kind,detail} —— wrapper 身份不一致 /
# 物化等待超时），只落日志时 Grafana 无面板可观测。
from src.kernel.batch_fault_metrics import install as _install_batch_fault_metrics

_install_batch_fault_metrics(registry)
# Issue #6125：需求归属解析指标（grape_user_attribution_total{outcome,provider,repo}）——
# 「归因两跳全 miss → user_id 永久落 0」此前只有一行进程 WARNING，没有命中/未命中比例
# 就没有告警；用户名不进 label（无界基数），明细落日志与待认领台账
# `grape_t_user_attribution_pending`。deploy/alerts.yml 的两条归属告警以此为源。
from src.kernel.user_attribution_metrics import install as _install_user_attribution_metrics

_install_user_attribution_metrics(registry)
# Issue #6677：推送凭据健康状态指标（grape_credential_health_total{provider,health}）——
# 「凭据过期/撤权」此前只有逐仓 UI 徽标与 INFO 日志，无法聚合与告警；用户名与令牌
# 不进 label。deploy/alerts.yml 的 GrapeCredentialHealthDegraded 以此为源。
from src.kernel.credential_health_metrics import install as _install_credential_health_metrics

_install_credential_health_metrics(registry)
# Issue #7347（架构守护 A13）：PAT 403 → 同用户 OAuth 回落指标
# （grape_pat_403_oauth_fallback_total{outcome}）。该回落是静默兜底——命中时错误码不变、
# 换凭据再打一次上游、成功即把 403 吞成 200；审计行走异步队列且会丢最旧、只能到用户级，
# 既有 credential_health 计数器又不覆盖 vcs 读路径，于是「是否真在生效」在 /metrics 上不可见。
from src.kernel.pat_fallback_metrics import install as _install_pat_fallback_metrics

_install_pat_fallback_metrics(registry)
# Issue #6849：CloudWAF 拦截环境阻断指标（grape_waf_blocked_total{status,source}）——
# 418 此前被上报降级层当批次级失败拆批后静默 dropped，/metrics 上没有该失败类别；
# 收集器定义在 kernel，这里注册进本模块 registry，deploy/alerts.yml 的
# GrapeWafBlockedBurst 以此为源。
from src.kernel.waf_blocked_metrics import install as _install_waf_blocked_metrics

_install_waf_blocked_metrics(registry)
# Issue #3740：RepoBotToken 历史列回落 counter。降噪后日志不再承担全量计数，
# 回落规模与仓库分布由 grape_repo_bot_legacy_fallback_total{provider,repo} 兜底。
from src.kernel.repo_bot_observability import install as _install_repo_bot_observability

_install_repo_bot_observability(registry)
# Issue #7171：合入结果一致性（landed_sha）对账指标
# （grape_landed_sha_status_total{status,decision} /
# grape_landed_sha_source_snapshot_total{outcome}）——合入分叉/快照失配的比例与趋势
# 在 /metrics 上按状态聚合；收集器定义在 kernel，这里注册进本模块 registry，
# deploy/alerts.yml 的 GrapeLandedShaMismatch 以此为源。
from src.kernel.landed_sha_metrics import install as _install_landed_sha_metrics

_install_landed_sha_metrics(registry)

from src.kernel.vcs_token_metrics import install as _install_vcs_token_metrics

_install_vcs_token_metrics(registry)

from src.kernel.grape_context_metrics import install as _install_grape_context_metrics

_install_grape_context_metrics(registry)

# Issue #4203：进程级内存指标（worker 主进程 + 引擎子进程 RSS + cgroup 限额）。
# gauge 定义在 process_memory（install 模式，与 kernel metrics 一致），这里注册进
# 本模块 registry；采样在 on_metrics_scrape 拉取时执行。
from src.domains.insight.observability.process_memory import (
    install as _install_process_memory,
    collect_process_memory,
    log_effective_memory_limit,
)

_install_process_memory(registry)

from src.domains.insight.observability.obs_trace_metrics import install as _install_trace_metrics

_install_trace_metrics(registry)

# Issue #4445：节点 /tmp（tmpfs）水位 + janitor 清理量指标（拉取时采样）。
from src.domains.insight.observability.tmp_usage import (
    install as _install_tmp_usage,
    collect_tmp_usage,
)

_install_tmp_usage(registry)

# Issue #5370（PR #2879 第 4 轮复审 F1）：codearts per-task 目录残留指标（拉取时采样）。
from src.domains.insight.observability.codearts_tasks import (
    install as _install_codearts_tasks,
    collect_codearts_tasks_metrics,
)

_install_codearts_tasks(registry)

# Issue #6887（PR #3848 架构守护 A13）：进程 orphan 巡检计数指标（拉取时采样）。
from src.domains.insight.observability.proc_orphan import (
    install as _install_proc_orphan,
    collect_proc_orphan_metrics,
)

_install_proc_orphan(registry)

# Issue #7455 R5：worker 节点 legacy_env 通道 401/403 累计量（拉取时采样，心跳落库通路）。
from src.domains.insight.observability.vcs_token_legacy import (
    install as _install_vcs_token_legacy,
    collect_vcs_legacy_auth_metrics,
)

_install_vcs_token_legacy(registry)

# Worker-side prompt policy gate counters: heartbeat-carried cumulative sums in
# grape_t_node_metrics, exported as grape_node_policy_* series at scrape time.
from src.domains.insight.observability.node_policy import (
    install as _install_node_policy,
    collect_node_policy_metrics,
)

_install_node_policy(registry)

# Issue #4374：worker 节点根分区容量水位（可用字节/总量/已用%/inode）。
# gauge 定义在 node_disk（install 模式），采样在 on_metrics_scrape 拉取时执行；
# 盘满节点因此能在 /metrics 与告警中心可见，而不是只留在任务 reasoning 里。
from src.domains.insight.observability.node_disk import (
    install as _install_node_disk,
    collect_node_disk,
)

_install_node_disk(registry)

# A13：Worker 拉取式管理任务（§10.23）+ Provider 凭据校验的指标。收集器定义在
# kernel（mgmt 业务代码只调 record_*，install 前 no-op，worker 包不带
# prometheus_client 也能 import）；这里注册进本模块 registry，队列积压与过期租约
# 在 on_metrics_scrape 抓取时现算（只在 enqueue/claim 刷新会停在旧深度）。
from src.domains.insight.observability.worker_jobs import (
    install as _install_worker_jobs,
    collect_sandbox_worker_job_metrics,
)

_install_worker_jobs(registry)

# Issue #4374：claim 磁盘预检跳过计数（grape_claim_skip_disk_total{host,reason}）。
# 收集器定义在 kernel（runtime engine 可直接调用，不反向依赖 insight）。
from src.kernel.claim_disk_metrics import install as _install_claim_disk_metrics

_install_claim_disk_metrics(registry)

# Issue #6090：codearts data-dir-overridden 计数器（未安装前 record 是 no-op）。
_install_codearts_metrics(registry)
_install_scene_skill_scope_metrics(registry)

HTTP_IN_FLIGHT = Gauge(
    "grape_http_in_flight_requests",
    "Current number of in-flight HTTP requests served by the API server.",
    registry=registry,
)

# 健康探针路径不计入指标（参考 multica isHealthProbePath）
_HEALTH_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})


def is_health_probe_path(path: str) -> bool:
    return path in _HEALTH_PATHS


# ===== FastAPI 中间件 =====


def metrics_middleware(app):
    """挂载 HTTP 请求指标中间件到 FastAPI app。

    仅在 METRICS_ADDR 启用时挂载，否则零开销。
    """
    if not metrics_enabled():
        return

    from starlette.requests import Request
    from starlette.responses import Response

    @app.middleware("http")
    async def _record_http_metrics(request: Request, call_next):
        if is_health_probe_path(request.url.path):
            return await call_next(request)

        HTTP_IN_FLIGHT.inc()
        start = time.time()
        try:
            response = await call_next(request)
        except Exception:
            # 异常也计入 500
            duration = time.time() - start
            route = _route_pattern(request)
            labels = {"method": request.method, "route": route, "status": "500"}
            HTTP_REQUESTS_TOTAL.labels(**labels).inc()
            HTTP_REQUEST_DURATION.labels(**labels).observe(duration, exemplar=_current_exemplar())
            raise
        finally:
            HTTP_IN_FLIGHT.dec()

        duration = time.time() - start
        status = str(response.status_code)
        route = _route_pattern(request)
        labels = {"method": request.method, "route": route, "status": status}
        HTTP_REQUESTS_TOTAL.labels(**labels).inc()
        HTTP_REQUEST_DURATION.labels(**labels).observe(duration, exemplar=_current_exemplar())
        return response


def _current_exemplar() -> dict | None:
    """把当前 span 的 trace_id/span_id 挂到指标上（OpenMetrics exemplar）。

    排障价值：P95 面板上一个尖峰点下面能直接点进那条 trace，不用先按时间猜。
    没有 OTel（未启用/采样丢弃）时返回 None，指标照常导出、只是没有 exemplar。
    """
    try:
        from opentelemetry import trace as _trace
        sp = _trace.get_current_span()
        if sp is None:
            return None
        ctx = sp.get_span_context()
        if ctx is None or not ctx.is_valid:
            return None
        return {
            "trace_id": format(ctx.trace_id, "032x"),
            "span_id": format(ctx.span_id, "016x"),
        }
    except Exception:
        return None


def _route_pattern(request) -> str:
    """提取路由模板（如 /api/dashboard/{owner}/{repo}），而非具体路径。

    FastAPI 的 request.scope["route"] 有 .path_format 属性。
    兜底用具体 path（至少能区分 endpoint）。
    """
    try:
        route = request.scope.get("route")
        if route and hasattr(route, "path_format"):
            return route.path_format
        if route and hasattr(route, "path"):
            return route.path
    except Exception:
        pass
    return "unmatched"


# ===== /metrics 端点 =====


def _openmetrics_body() -> tuple[bytes, str]:
    """按 OpenMetrics 导出（exemplar 只有这个格式带得出去），失败回退旧格式。"""
    try:
        from prometheus_client.openmetrics.exposition import (
            CONTENT_TYPE_LATEST as _OM_CT,
            generate_latest as _om_generate_latest,
        )
        return _om_generate_latest(registry), _OM_CT
    except Exception:
        return generate_latest(registry), CONTENT_TYPE_LATEST


def metrics_endpoint():
    """返回 Prometheus exposition 格式的指标数据。

    Prometheus 抓取时带 ``Accept: application/openmetrics-text;...``，这时返回
    OpenMetrics（含 exemplar → trace_id）；其它调用方仍拿 0.0.4 文本。
    """
    from fastapi.responses import Response
    on_metrics_scrape()   # DB/业务度量是"拉取时采样"，必须先刷新再导出（否则恒为 0）
    body, ctype = _openmetrics_body()
    return Response(content=body, media_type=ctype)


# ===== Metrics HTTP Server（独立端口，参考 multica metrics/server.go）=====

_metrics_httpd = None


def start_metrics_server():
    """在独立端口启动 metrics HTTP server（参考 multica metrics/server.go）。

    仅在 METRICS_ADDR 启用时启动。绑定到指定地址，与主 API 分离。
    幂等（three-process double-import fix 2026-11-04）：grape_server 与
    main.py 双重调用/模块重复加载时只启动一次；端口被占（TIME_WAIT/
    重复绑定）时降级跳过而非抛异常阻断应用启动。
    """
    global _metrics_httpd
    if _metrics_httpd is not None:
        return
    if not metrics_enabled():
        return
    if not _PROMETHEUS_AVAILABLE:
        # Issue #4445 QA Required：worker 最小依赖不含 prometheus_client，此时 registry 里
        # 只有 no-op 桩、generate_latest() 恒返回空 body —— /metrics 会「200 但零序列」，
        # 是静默失效（水位/janitor 告警永不触发却毫无信号）。显式告警一次并说明替代通路。
        from src.kernel.config import log as _log
        _log.warning(
            "metrics: METRICS_ADDR=%s set but prometheus_client is unavailable in this "
            "process → /metrics serves an empty payload (silent). Install "
            "prometheus_client, or unset METRICS_ADDR; node-level /tmp series "
            "(grape_node_tmp_*) are still exported by the controller through the "
            "heartbeat sampler. (Issue #4445)", metrics_addr())

    from http.server import HTTPServer, BaseHTTPRequestHandler

    addr = metrics_addr()
    host, _, port = addr.rpartition(":")

    class _MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                on_metrics_scrape()   # 刷新 DB/业务采样（拉取时采样，否则恒为 0）
                want_om = "openmetrics" in (self.headers.get("Accept") or "").lower()
                body, ctype = _openmetrics_body() if want_om else (generate_latest(registry), CONTENT_TYPE_LATEST)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass  # 静默访问日志

    try:
        _metrics_httpd = HTTPServer((host or "127.0.0.1", int(port or 9090)), _MetricsHandler)
    except OSError as _bind_err:
        # 端口被占（快速重启 TIME_WAIT / 重复入口）：降级跳过，不阻断应用启动
        from src.kernel.config import log as _log
        _log.warning(f"metrics server skipped: bind failed on {addr} ({_bind_err})")
        _metrics_httpd = None
        return

    import threading
    t = threading.Thread(target=_metrics_httpd.serve_forever, daemon=True)
    t.start()

    from src.kernel.config import log
    log.info(f"metrics server starting on {addr}")


# ===== 业务指标（参考 multica metrics/business.go）=====
# 任务生命周期 Counter + Histogram + Gauge

_TASK_BUCKETS = (1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200, 3600, 7200)

TASK_ENQUEUED = Counter(
    "grape_agent_task_enqueued_total",
    "Total agent tasks enqueued.",
    ["source", "runtime_mode"],
    registry=registry,
)

TASK_DISPATCHED = Counter(
    "grape_agent_task_dispatched_total",
    "Total agent tasks dispatched to a runtime.",
    ["source", "runtime_mode"],
    registry=registry,
)

TASK_TERMINAL = Counter(
    "grape_agent_task_terminal_total",
    "Total agent tasks that reached a terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    registry=registry,
)

TASK_FAILED = Counter(
    "grape_agent_task_failed_total",
    "Total failed agent tasks by failure reason.",
    ["source", "runtime_mode", "failure_reason"],
    registry=registry,
)

TASK_QUEUE_WAIT = Histogram(
    "grape_agent_task_queue_wait_seconds",
    "Time agent tasks spent queued before dispatch.",
    ["source", "runtime_mode"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

# Issue #4443：排队饿死计数——`queued` 且 `runtime_id=0` 的任务在「标签匹配 ∧ scope 覆盖」
# 之后没有可认领引擎（产能/归属缺口），超软阈值告警一次即 +1。
# 标签两维（pool_tag + repo）对应「哪个池、哪个仓库缺引擎」，与告警/看板口径一致；
# 这是**结构性缺口**信号，区别于 grape_agent_task_failed_total（执行失败）。
TASK_QUEUE_STARVED = Counter(
    "grape_task_queue_starved_total",
    "Queued pool tasks whose tag+scope matched zero claimable engines (starved queue).",
    ["pool_tag", "repo_key"],
    registry=registry,
)

# Issue #7400：tag→引擎映射空集——池内不存在任何绑定该 tag 的引擎（数学空集）。
# 与 grape_task_queue_starved_total 区分：后者是「有该 tag 引擎但无候选」的宽信号，
# 本指标只收窄到「该 tag 在池内没有任何引擎能力行」，归因口径与判死侧
# tag_map_empty（capability_mismatch 家族）同源，不再混记 unclaimed。
TASK_POOL_TAG_EMPTY = Counter(
    "grape_task_pool_tag_empty_total",
    "Queued pool tasks whose tag maps to zero engines (empty tag->engine set).",
    ["pool_tag", "repo_key", "reason"],
    registry=registry,
)

# Issue #4471：等待信号计数——任务在「已派发未认领」（waiting_claim）或
# 「已认领未建会话」（claimed_no_session）段落越过阈值（900s / 600s）。
# 这是**可观测性盲区补齐**：只告警不判死（默认），与 queue_starved 的「无候选」
# 语义区分——本指标说明「有引擎/有认领方，但任务迟迟未启动」。
TASK_WAITING_CLAIM = Counter(
    "grape_task_waiting_claim_total",
    "Tasks stuck in dispatched-but-unclaimed / claimed-without-session past their timeout.",
    ["phase", "agent_type", "repo_key"],
    registry=registry,
)

# Issue #3963：repo-dispatch 租约争用（入队侧的排队等待与 busy）。
# 语义：`lease_wait_seconds` 观测每次 enqueue 抢租约的实际耗时（含排队）；`busy_total`
# 只在「预算耗尽仍未抢到」时自增——看板据此区分「排队冲突」与「执行失败」。
# 标签只有 repo 一维（与既有 per-repo 口径一致，不引入高基数）。
_REPO_LEASE_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 45, 60)

REPO_DISPATCH_LEASE_WAIT = Histogram(
    "grape_repo_dispatch_lease_wait_seconds",
    "Seconds spent waiting for the repo-dispatch lease before enqueue succeeded or gave up.",
    ["repo"],
    buckets=_REPO_LEASE_BUCKETS,
    registry=registry,
)

REPO_DISPATCH_BUSY = Counter(
    "grape_repo_dispatch_busy_total",
    "Repo-dispatch lease waits that exhausted their budget (task enqueue busy).",
    ["repo"],
    registry=registry,
)

# Issue #3750：webhook 验签拒绝计数（token 不匹配 / 未带 token），按仓库一维。
# 语义：一次 403 拒绝 = 一次自增；与落库 `grape_t_obs_webhook_rejects` 同源不同路
# （落库失败仍计数，指标反映真实拒绝量）。deploy/alerts.yml 的
# GrapeWebhookTokenMismatch 消费本指标；应用内按仓库速率规则见 alerts.SEED_RULES。
WEBHOOK_TOKEN_MISMATCH_TOTAL = Counter(
    "grape_webhook_token_mismatch_total",
    "Webhook requests rejected because the provided token did not match the managed repo secret.",
    ["repo"],
    registry=registry,
)

# Issue #3751：runtime 凭据拒绝计数（bad_prefix / not_found / inactive），只按 reason 一维。
# 语义：一次 401 拒绝 = 一次自增；与落库 `grape_t_obs_runtime_credential_rejects` 同源不同路
# （落库失败仍计数，指标反映真实拒绝量）。deploy/alerts.yml 的
# GrapeRuntimeCredentialRejectByReason 消费本指标；应用内按 (指纹, IP) 维度规则见
# alerts.SEED_RULES（runtime_credential_rejected_repeat）。
# ⚠ 不按 token 指纹 / IP 打标签：随机 rta_ token 可被任意客户端构造，做标签会打爆基数。
# 指标名与基线 #3878 的 grape_runtime_credential_rejected_total（ip_bucket/hash_bucket/diag）
# 区分开：两者同注册表且标签集不同，同名会 DuplicateTimeseries。
RUNTIME_CREDENTIAL_REJECTED_TOTAL = Counter(
    "grape_runtime_credential_reject_by_reason",
    "Runtime API requests rejected because the provided rta_ credential was invalid or inactive.",
    ["reason"],
    registry=registry,
)

# Issue #4081：插件代理缺插件上报结果（agent negotiation 闭环）。
# 语义：result=submitted（入统一确认单/队列成功，闭环可用）| degraded（市场契约/
# 确认队列不可用 → comment 通道降级，需要人看一眼）。此前该结果只有 logger.debug，
# 值守只能翻 nginx/应用日志。标签只有 result 一维（repo_key 高基数，不引入）。
PLUGIN_MISSING_REPORT_METRIC = "grape_plugin_missing_report_total"

PLUGIN_MISSING_REPORT = Counter(
    PLUGIN_MISSING_REPORT_METRIC,
    "Agent report-missing submissions by result (submitted|degraded).",
    ["result"],
    registry=registry,
)

# Issue #4081：插件代理命名空间下「本构建未实现」的请求计数。
# 语义：/api/plugins/agent/* 未登记的路径/方法命中路由级兜底 → 501 NOT_IMPLEMENTED
# 并在此自增（method 一维即可；具体路径只落日志，避免探测流量打高基数）。
# 用途：deploy/alerts.yml 的 GrapePluginAgentEndpointMissing 据此告警，
# 取代「每台 runtime 静默 404/405、只能翻 nginx 日志」的现状。
PLUGIN_AGENT_UNIMPLEMENTED_METRIC = "grape_plugin_agent_unimplemented_total"

PLUGIN_AGENT_UNIMPLEMENTED = Counter(
    PLUGIN_AGENT_UNIMPLEMENTED_METRIC,
    "Requests to plugin-agent paths this build does not implement (answered 501).",
    ["method"],
    registry=registry,
)

TASK_RUN_SECONDS = Histogram(
    "grape_agent_task_run_seconds",
    "Time agent tasks spent running before a terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

TASK_TOTAL_SECONDS = Histogram(
    "grape_agent_task_total_seconds",
    "Total time from agent task creation to terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

TASK_IN_PROGRESS = Gauge(
    "grape_agent_task_in_progress",
    "Current agent tasks dispatched by this process and not yet terminal.",
    ["source", "runtime_mode"],
    registry=registry,
)


# ===== ACP state.db 体积治理指标（Issue #3773）=====
# worker 心跳把本机 state.db 体积与清理计数写入 runtime_credentials，这里在
# /metrics scrape 时按 host 采样。名字与 Spec 一致（_total 系列用 Gauge 承载
# worker 进程内的单调累计值）。语义约定：同一 host 相邻两次 scrape 的值单调不减，
# worker 重启时归零 —— Prometheus 的 increase() 把这种下降当作 counter reset 处理，
# 因此 Gauge 承载累计量仍可用于 increase()/rate() 告警（deploy/alerts.yml）。
ACP_STATE_DB_BYTES = Gauge(
    "grape_acp_state_db_bytes",
    "Largest hermes ACP state.db observed on a worker host.",
    ["host"],
    registry=registry,
)

ACP_STATE_DB_CLEANUP_TOTAL = Gauge(
    "grape_acp_state_db_cleanup_total",
    "Cumulative ACP state.db cleanup attempts by result.",
    ["host", "result"],
    registry=registry,
)

ACP_STATE_DB_BYTES_FREED_TOTAL = Gauge(
    "grape_acp_state_db_bytes_freed_total",
    "Cumulative bytes freed by ACP state.db cleanup.",
    ["host"],
    registry=registry,
)

ACP_RESUME_SKIPPED_TOTAL = Gauge(
    "grape_acp_resume_skipped_total",
    "Cumulative ACP resume attempts skipped because state.db stayed too large.",
    ["host"],
    registry=registry,
)

_acp_cleanup_results: dict[str, set] = {}


def collect_acp_state_db_metrics():
    """scrape 时把 worker 上报的 state.db 指标刷到 Prometheus。"""
    try:
        import json as _json

        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_acp_state_rows")
    except Exception:
        return
    # 同一 host 可能存在多行凭据（worker 上报真实值 + insight/API 进程的 0 值行）。
    # 无 ORDER BY 的逐个 set 会被后一行覆盖，故先按 host 取 db_bytes 最大的一行；
    # 避免 0 值行把 worker 真实指标刷掉。
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * 6
        device_name, name, db_bytes, cleanup_counts, freed, skipped = values[:6]
        host = str(device_name or name or "unknown")
        try:
            rank = float(db_bytes or 0)
        except (TypeError, ValueError):
            rank = 0.0
        current = best.get(host)
        if current is None or rank > current[0]:
            best[host] = (rank, cleanup_counts, freed, skipped)
    for host, (_db_bytes, cleanup_counts, freed, skipped) in best.items():
        ACP_STATE_DB_BYTES.labels(host=host).set(float(_db_bytes or 0))
        ACP_STATE_DB_BYTES_FREED_TOTAL.labels(host=host).set(float(freed or 0))
        ACP_RESUME_SKIPPED_TOTAL.labels(host=host).set(float(skipped or 0))
        counts = {}
        try:
            parsed = _json.loads(cleanup_counts or "{}")
            if isinstance(parsed, dict):
                counts = {str(k): int(v or 0) for k, v in parsed.items()}
        except (TypeError, ValueError):
            counts = {}
        known = _acp_cleanup_results.setdefault(host, set())
        known.update(counts)
        for result in known:
            ACP_STATE_DB_CLEANUP_TOTAL.labels(host=host, result=result).set(
                float(counts.get(result, 0)))


# ===== 标签规范化（参考 multica metrics/labels.go）=====

_VALID_SOURCES = frozenset({"chat", "issue", "webhook", "manual", "api", "vod", "autopilot", "other"})
_VALID_MODES = frozenset({"local", "remote", "unknown"})
_VALID_TERMINAL = frozenset({"completed", "failed", "cancelled"})


def _normalize_source(source: str) -> str:
    s = (source or "").strip().lower()
    return s if s in _VALID_SOURCES else "other"


def _normalize_mode(mode: str) -> str:
    m = (mode or "").strip().lower()
    return m if m in _VALID_MODES else "unknown"


def _normalize_terminal(status: str) -> str:
    s = (status or "").strip().lower()
    return s if s in _VALID_TERMINAL else "unknown"


def _runtime_mode(runtime_id: int) -> str:
    """从 runtime_id 推导 runtime_mode（local/remote）。"""
    try:
        from src.domains.runtime.public import runtime_credential_id
        cid = runtime_credential_id(runtime_id)
        if cid is None:
            return "unknown"
        return "remote" if cid > 0 else "local"
    except Exception:
        return "unknown"


# ===== 埋点函数（业务代码调用这些，不直接碰 Prometheus 对象）=====

# 运行中任务跟踪（用于 in_progress gauge 增减）
_in_progress_tracker: dict[str, dict] = {}


def record_task_enqueued(task_id: str, source: str, runtime_id: int):
    """任务入队时调用。"""
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_ENQUEUED.labels(source=s, runtime_mode=m).inc()
    _in_progress_tracker[task_id] = {"source": s, "runtime_mode": m}


def record_task_dispatched(task_id: str, source: str, runtime_id: int, queue_wait_seconds: float = -1):
    """任务被 claim/分发时调用。"""
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_DISPATCHED.labels(source=s, runtime_mode=m).inc()
    if queue_wait_seconds >= 0:
        TASK_QUEUE_WAIT.labels(source=s, runtime_mode=m).observe(queue_wait_seconds)
    _in_progress_tracker[task_id] = {"source": s, "runtime_mode": m}


def record_task_terminal(task_id: str, source: str, runtime_id: int,
                         terminal_status: str, run_seconds: float = -1, total_seconds: float = -1):
    """任务到达终态时调用。"""
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    ts = _normalize_terminal(terminal_status)
    TASK_TERMINAL.labels(source=s, runtime_mode=m, terminal_status=ts).inc()
    if run_seconds >= 0:
        TASK_RUN_SECONDS.labels(source=s, runtime_mode=m, terminal_status=ts).observe(run_seconds)
    if total_seconds >= 0:
        TASK_TOTAL_SECONDS.labels(source=s, runtime_mode=m, terminal_status=ts).observe(total_seconds)
    _in_progress_tracker.pop(task_id, None)


def record_task_failed(task_id: str, source: str, runtime_id: int, failure_reason: str = ""):
    """任务失败时调用。"""
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_FAILED.labels(source=s, runtime_mode=m, failure_reason=failure_reason or "unknown").inc()


def record_task_queue_starved(pool_tag: str, repo_key: str) -> None:
    """Issue #4443：观测一次「排队饿死」——池任务超软阈值仍无引擎可认领。

    一次任务只计数一次（去重由调用侧持久化标记保证，见 queue_starve.mark_warned）；
    pool_tag/repo_key 缺失按 unknown 兜底，异常一律吞掉（埋点不阻断 sweeper）。
    """
    try:
        TASK_QUEUE_STARVED.labels(
            pool_tag=(pool_tag or "unknown"),
            repo_key=(repo_key or "unknown"),
        ).inc()
    except Exception:  # noqa: BLE001
        return


def record_task_pool_tag_empty(pool_tag: str, repo_key: str,
                               reason: str = "tag_map_empty") -> None:
    """Issue #7400：观测一次「tag→引擎映射空集」判死/收敛。

    reason 复用判死归因桶名（tag_map_empty），使 900s 安全网、入队闸门与 queued
    sweeper 对同一事实使用同一词典；pool_tag/repo_key 缺失按 unknown 兜底，
    异常一律吞掉（埋点不阻断 sweeper）。
    """
    try:
        TASK_POOL_TAG_EMPTY.labels(
            pool_tag=(pool_tag or "unknown"),
            repo_key=(repo_key or "unknown"),
            reason=(reason or "tag_map_empty"),
        ).inc()
    except Exception:  # noqa: BLE001
        return


def record_task_waiting_claim(phase: str, agent_type: str, repo_key: str) -> None:
    """Issue #4471：观测一次等待信号（waiting_claim / claimed_no_session）。

    去重由 ``waiting_claim.SIGNAL_MARKER`` 的持久化标记保证（每任务每阶段一次）；
    phase/agent_type/repo_key 缺失按 unknown 兜底，异常一律吞掉（埋点不阻断 sweeper）。
    """
    try:
        TASK_WAITING_CLAIM.labels(
            phase=(phase or "unknown"),
            agent_type=(agent_type or "unknown"),
            repo_key=(repo_key or "unknown"),
        ).inc()
    except Exception:  # noqa: BLE001
        return


def record_repo_dispatch_lease_wait(repo_key: str, seconds: float):
    """Issue #3963：观测一次 repo-dispatch 租约等待的耗时（含排队）。

    repo_key 为空或耗时非法时直接返回；任何异常都在本函数内吞掉——埋点绝不拖垮入队主链路。
    """
    try:
        _repo = (repo_key or "").strip() or "unknown"
        _secs = float(seconds)
        if _secs < 0:
            return
        REPO_DISPATCH_LEASE_WAIT.labels(repo=_repo).observe(_secs)
    except Exception:
        return


def record_repo_dispatch_busy(repo_key: str):
    """Issue #3963：repo-dispatch 租约等待预算耗尽（`task enqueue busy`）计数。"""
    try:
        _repo = (repo_key or "").strip() or "unknown"
        REPO_DISPATCH_BUSY.labels(repo=_repo).inc()
    except Exception:
        return


# ===== LLM token 用量指标（参考 multica metrics/business.go llmTokens）=====

LLM_TOKENS = Counter(
    "grape_llm_tokens_total",
    "Total LLM tokens by provider, model, and token type.",
    ["provider", "model", "token_type"],
    registry=registry,
)

LLM_REQUESTS = Counter(
    "grape_llm_request_total",
    "Total LLM usage reports by provider and model.",
    ["provider", "model"],
    registry=registry,
)


def record_llm_usage(provider: str, model: str, input_tokens: int, output_tokens: int, cache_tokens: int = 0):
    """记录 LLM token 用量。在 /tasks/{task_id}/usage 端点调用。

    参考 multica metrics/business.go RecordLLMUsage。
    """
    p = (provider or "unknown").strip().lower() or "unknown"
    m = (model or "unknown").strip().lower() or "unknown"
    if input_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="input").inc(input_tokens)
    if output_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="output").inc(output_tokens)
    if cache_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="cache").inc(cache_tokens)
    LLM_REQUESTS.labels(provider=p, model=m).inc()


# 标签分开计数（两类事件运维含义不同）。
# CONTRACT_GUARD_OUTCOMES 与 src/domains/runtime/engine/contract_guard.ALERT_OUTCOMES 为自包含
# 双实现（worker 包闭包内没有 src/observability），口径由漂移看护测试锁定。

CONTRACT_GUARD_FAILURES_METRIC = "grape_contract_guard_failures_total"

# Issue #6562：env 可见性闸门拦截与令牌泄漏计数（不落令牌值，只计次数）。
ENV_VISIBILITY_BLOCKS = Counter(
    "grape_env_visibility_blocks_total",
    "Task claims refused by the env-visibility gate (worker-measured contract mismatch).",
    ["reason"],
    registry=registry,
)

SESSION_TOKEN_LEAKS = Counter(
    "grape_session_token_leaks_total",
    "Session token plaintext detected in task output (outcome=revoked|unverified).",
    ["outcome"],
    registry=registry,
)


def record_env_visibility_block(reason: str = "fail"):
    """env 可见性闸门拦截计数；reason 只取有限枚举，防高基数。"""
    r = (reason or "fail").strip().lower()
    if r not in ("fail", "contract_fail"):
        r = "fail"
    ENV_VISIBILITY_BLOCKS.labels(reason=r).inc()


def record_session_token_leak(outcome: str = "revoked"):
    """令牌泄漏检测计数；outcome 只区分是否已吊销。"""
    o = (outcome or "revoked").strip().lower()
    if o not in ("revoked", "unverified"):
        o = "unverified"
    SESSION_TOKEN_LEAKS.labels(outcome=o).inc()


CONTRACT_GUARD_OUTCOMES = ("degraded", "rebuild_failed")

CONTRACT_GUARD_FAILURES = Counter(
    CONTRACT_GUARD_FAILURES_METRIC,
    "Contract guard failure signals reported by workers: CLI contract cache "
    "degradation detected (outcome=degraded) or full-contract rebuild failed "
    "(outcome=rebuild_failed).",
    ["outcome"],
    registry=registry,
)


def record_contract_guard_failure(outcome: str, detail: str = ""):
    """guard 失败信号计数（/api/runtime/contract-guard/signal 的承接落点）。

    outcome 取值见 CONTRACT_GUARD_OUTCOMES；未知取值按 unknown 计数（不丢数，
    契约口径变化先在指标上可见，再由漂移看护测试追齐）。detail 仅供日志甄别，
    不进指标标签（防高基数）。
    """
    o = (outcome or "").strip().lower()
    if o not in CONTRACT_GUARD_OUTCOMES:
        o = "unknown"
    CONTRACT_GUARD_FAILURES.labels(outcome=o).inc()


# Issue #4082：worker 标签探活失败信号（`/api/runtime/runtime-tags-probe/signal` 承接）。
# 口径：
# - id_missing：worker 拿不到真实 runtime id（注册回包未回填/配置缺失）——本条缺陷的主犯；
# - unauthorized：401（凭据/归属不对，**不是**凭据吊销）；
# - not_found：404（runtime 行已被删或重建窗口）；
# - no_tags：已注册但一个标签都没有（引擎派发依据为空，需运维补标签）。
# - other：契约外失败（`http_403`/`http_422` 等），worker 侧归并、原始 reason 随信号
#   `raw_reason`/detail 与日志带出——既不让非预期失败静默，也不给指标加高基数标签。
# - unknown：连 worker 都没能归类的 reason（服务端兜底，不丢数，但不参与告警以避噪声）。
# 与 worker `src/domains/runtime/engine/runtime_id_guard.PROBE_REASONS` 为自包含双实现
# （worker 包闭包内没有 insight 域），口径由 Issue #4082 测试锁定。
RUNTIME_TAGS_PROBE_FAILURES_METRIC = "grape_runtime_tags_probe_failure_total"

RUNTIME_TAGS_PROBE_REASONS = ("id_missing", "unauthorized", "not_found", "no_tags", "other")

RUNTIME_TAGS_PROBE_FAILURES = Counter(
    RUNTIME_TAGS_PROBE_FAILURES_METRIC,
    "Runtime tags probe failure signals reported by workers, by host and reason: "
    "id_missing = worker has no valid runtime id (registration not backfilled), "
    "unauthorized = 401 on probe (config/ownership, not revocation), "
    "not_found = runtime row deleted or in re-derive window, "
    "no_tags = registered engine without any claimable tags, "
    "other = non-contract failure (e.g. HTTP 403/422) bucketed by the worker.",
    ["host", "reason"],
    registry=registry,
)


ENGINE_PROBE_FAILURES_METRIC = "grape_engine_probe_failure_total"

ENGINE_PROBE_REASONS = ("cli_missing", "enospc", "edquot", "disk_io_error", "other")

ENGINE_PROBE_FAILURES = Counter(
    ENGINE_PROBE_FAILURES_METRIC,
    "Runtime backend capability probe failures classified by terminal/transient reason: "
    "cli_missing = engine CLI permanently absent (terminal), others are transient.",
    ["host", "reason"],
    registry=registry,
)


def record_engine_probe_failure(reason: str = "other", host: str | None = None) -> None:
    """记录一次引擎探活失败（reason 归一，未知桶按 other 计数，不丢数）。

    ``host`` 传被观测 runtime 的 host_name（定位缺 CLI 的 worker）；缺省回退
    观测服务端 hostname，仅为旧调用方保留。
    """
    r = (reason or "").strip().lower()
    if r not in ENGINE_PROBE_REASONS:
        r = "other"
    h = (str(host or "").strip()[:120]) or _metric_host()
    ENGINE_PROBE_FAILURES.labels(host=h, reason=r).inc()


def _metric_host() -> str:
    import socket
    try:
        return (socket.gethostname() or "").strip()[:120] or "unknown"
    except Exception:
        return "unknown"


ENGINE_INSTALL_DENIED_METRIC = "grape_engine_install_denied_total"

ENGINE_INSTALL_DENIED = Counter(
    ENGINE_INSTALL_DENIED_METRIC,
    "Engine claim denials because the remote runtime reports installed=0 "
    "(shadow counter for the installed gate).",
    registry=registry,
)


def record_engine_install_denied() -> None:
    """记录一次远端 installed=0 认领拒绝。"""
    ENGINE_INSTALL_DENIED.inc()


# Issue #3772：no_progress 无进展检测扫描失败计数。
# 扫描入口异常此前仅一条 WARNING 后 return 0（本轮不检测），生产上看不出检测停摆。
# 由 runtime scheduler 记录，deploy/alerts.yml GrapeNoProgressScanFailing 规则消费。
# 指标名单一来源（QA R1）：告警表达式漂移由 test_issue_3772_no_progress_scan 断言看护。
NO_PROGRESS_SCAN_FAILURES_METRIC = "grape_no_progress_scan_failures_total"

NO_PROGRESS_SCAN_FAILURES = Counter(
    NO_PROGRESS_SCAN_FAILURES_METRIC,
    "No-progress detection scan failures reported by the runtime scheduler.",
    registry=registry,
)


# Issue #6792：停摆重派次数与成功率。
# 计数按是否换引擎打标签；成功率是「重派后已达终态 completed 的比例」，由
# no_progress_policy 周期性刷新（聚合查询有成本，不按扫描逐次写）。
NO_PROGRESS_REDISPATCH_TOTAL_METRIC = "grape_runtime_no_progress_redispatch_total"

NO_PROGRESS_REDISPATCH_TOTAL = Counter(
    NO_PROGRESS_REDISPATCH_TOTAL_METRIC,
    "No-progress tasks re-dispatched after a stall, labelled by whether the engine switched.",
    ["engine_switched"],
    registry=registry,
)

NO_PROGRESS_REDISPATCH_SUCCESS_RATIO_METRIC = \
    "grape_runtime_no_progress_redispatch_success_ratio"

NO_PROGRESS_REDISPATCH_SUCCESS_RATIO = Gauge(
    NO_PROGRESS_REDISPATCH_SUCCESS_RATIO_METRIC,
    "Share of re-dispatched no-progress tasks that later reached status=completed.",
    registry=registry,
)


def record_no_progress_redispatch(engine_switched: bool = False) -> None:
    """记录一次停摆重派（engine_switched 反映本轮是否换到另一台引擎）。"""
    NO_PROGRESS_REDISPATCH_TOTAL.labels(
        engine_switched="1" if engine_switched else "0").inc()


def set_no_progress_redispatch_success_ratio(ratio) -> None:
    """刷新重派成功率（非数值/负数归 0）。"""
    try:
        value = max(0.0, float(ratio))
    except (TypeError, ValueError):
        value = 0.0
    NO_PROGRESS_REDISPATCH_SUCCESS_RATIO.set(value)


# ===== env_extra 存量明文行（Issue #3770）=====
# 读侧/迁移命中的存量明文凭据行按 outcome 计数：healed（就地自愈成功，UPDATE 真改行）、
# heal_skipped（rowcount=0：行已被并发加密/删除/覆盖，按收敛处理）、report_only（report
# 策略或读点无行 id——按设计不自愈）、heal_failed（自愈真失败）、unparseable（坏值）、
# write_refused（写入侧加密失败、拒绝明文回落）。
# 与告警节流（env_extra_security：(host, 行类型) 每小时 ≤1 条）配对——告警被节流时计数仍增长，
# 因此「清零后不再增长」可以直接当收敛判据。

ENV_EXTRA_PLAINTEXT_ROWS_METRIC = "grape_env_extra_plaintext_rows_total"

ENV_EXTRA_PLAINTEXT_OUTCOMES = (
    "healed", "heal_skipped", "report_only", "heal_failed", "unparseable", "write_refused")

ENV_EXTRA_PLAINTEXT_ROWS = Counter(
    ENV_EXTRA_PLAINTEXT_ROWS_METRIC,
    "agent_tasks.env_extra 存量明文行事件：healed（就地自愈成功）/ heal_skipped"
    "（行已被并发处理，按收敛计）/ report_only（report 策略或无行 id，按设计不自愈）/"
    " heal_failed（自愈失败）/ unparseable（坏值）/ write_refused（写侧拒绝明文回落）。",
    ["outcome"],
    registry=registry,
)

# Issue #4444：当前存量明文行数（Gauge），由周期增量重加密任务刷新。与上面的累计
# counter 互补——counter 看「事件速率」，gauge 看「此刻还有多少行待收敛」。验收
# 「1 小时增量恒 0」可直接用 gauge 的值判断；归零后告警规则 GrapeEnvExtraPlaintextRows
# 自动恢复。
ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC = "grape_env_extra_plaintext_rows_remaining"

ENV_EXTRA_PLAINTEXT_ROWS_GAUGE = Gauge(
    ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC,
    "当前 agent_tasks.env_extra 中「非空且非 enc:v1:」的明文行数；周期增量重加密"
    "（Issue #4444）修复后应恒为 0。",
    registry=registry,
)


def set_env_extra_plaintext_rows(count) -> None:
    """刷新当前明文行数（负数/非数值归 0；观测失败静默）。"""
    try:
        value = max(0, int(count))
    except (TypeError, ValueError):
        value = 0
    ENV_EXTRA_PLAINTEXT_ROWS_GAUGE.set(value)


def record_runtime_tags_probe_failure(host: str, reason: str, detail: str = ""):
    """标签探活失败计数（`/api/runtime/runtime-tags-probe/signal` 的承接落点）。

    reason 取值见 RUNTIME_TAGS_PROBE_REASONS；未知取值按 unknown 计数（不丢数）。
    host 用于按主机定位（15 台 worker 逐台补 id 的依据），detail 不进标签（防高基数）。
    """
    h = (host or "").strip()[:120] or "unknown"
    r = (reason or "").strip().lower()
    if r not in RUNTIME_TAGS_PROBE_REASONS:
        r = "unknown"
    RUNTIME_TAGS_PROBE_FAILURES.labels(host=h, reason=r).inc()


def record_no_progress_scan_failure():
    """记录一次 no_progress 扫描失败（异常类型进日志，不进指标标签防高基数）。"""
    NO_PROGRESS_SCAN_FAILURES.inc()
def record_env_extra_plaintext_row(outcome: str = "heal_failed"):
    """env_extra 明文行计数（未知 outcome 归 unknown：不丢数、不加高基数标签）。"""
    o = (outcome or "").strip().lower()
    if o not in ENV_EXTRA_PLAINTEXT_OUTCOMES:
        o = "unknown"
    ENV_EXTRA_PLAINTEXT_ROWS.labels(outcome=o).inc()


# ===== env_extra 解密失败（Issue #4367 C）=====
# decrypt_env_extra 的 except 分支此前只有一条 WARNING：任务带着空 env 静默降级
# （缺 AK/SK、缺 token、缺仓库凭据），生产上 kid=dev 信封每小时 52 个任务无凭据
# 可跑却无指标可告警。改按 (code, kid) 计数，与 grape_env_extra_plaintext_rows_total
# 同级口径（"清零后不再增长"可直接当收敛判据）：
# - code=env_extra_unknown_kid：信封 kid 不在本进程密钥环（生产事故主体是 kid=dev——
#   写入侧用内置公开常量签发、配了真实 credential_keys 的执行侧永远解不开）；
# - code=env_extra_decrypt_failed：其余解密失败（密文损坏/cryptography 缺失/密钥拒发）。
# kid 是低基数字典值（dev/cred1/derived-<8hex>），超长截断、缺省归 unknown；
# 诊断详情（行 id/键名语义）另落 agent_tasks.errors 结构化诊断槽，不进指标标签。

ENV_EXTRA_DECRYPT_FAILURES_METRIC = "grape_env_extra_decrypt_failures_total"

ENV_EXTRA_DECRYPT_FAILURE_CODES = ("env_extra_unknown_kid", "env_extra_decrypt_failed")

ENV_EXTRA_DECRYPT_FAILURES = Counter(
    ENV_EXTRA_DECRYPT_FAILURES_METRIC,
    "agent_tasks.env_extra decrypt failures handled as empty env, by code and kid: "
    "env_extra_unknown_kid = envelope kid missing from the local key ring (kid=dev rows "
    "are sealed with the public built-in constant and never decryptable), "
    "env_extra_decrypt_failed = other decrypt errors. Tasks silently continue with an "
    "empty env; credentials must be re-issued (Issue #4367).",
    ["code", "kid"],
    registry=registry,
)


# ===== repo/webhook 凭据解密失败 =====
# 读取入口此前各自 try/except 后静默返回空串，密钥环变更时表现为「全平台 token
# 变空、投递全 403」却无指标可告警。已迁移的读侧入口（webhook_secret/bot 配置、
# rc 凭据、平台验签列等）走 decrypt_field_or_empty，失败按 (field, provider) 计数
# 并打 WARNING；其余历史直接解密点仍需逐步收拢。field/provider 为低基数字典值。
REPO_CREDENTIAL_DECRYPT_FAILURES_METRIC = "grape_repo_credential_decrypt_failures_total"

REPO_CREDENTIAL_DECRYPT_FAILURES = Counter(
    REPO_CREDENTIAL_DECRYPT_FAILURES_METRIC,
    "Repo/webhook credential field decrypt failures handled as empty, by field/provider. "
    "Increase after keyring change means tokens/webhook secrets are being read as unset.",
    ["field", "provider"],
    registry=registry,
)


def record_repo_credential_decrypt_failure(field: str = "unknown", provider: str = "unknown"):
    """凭据字段解密失败计数（超长/未知标签归一，防高基数）。"""
    f = (field or "").strip()[:40] or "unknown"
    p = (provider or "").strip().lower()[:40] or "unknown"
    REPO_CREDENTIAL_DECRYPT_FAILURES.labels(field=f, provider=p).inc()


def record_env_extra_decrypt_failure(code: str = "env_extra_decrypt_failed", kid: str = ""):
    """env_extra 解密失败计数（契约外 code 归 unknown：不丢数、不加高基数标签）。"""
    c = (code or "").strip().lower()
    if c not in ENV_EXTRA_DECRYPT_FAILURE_CODES:
        c = "unknown"
    k = (kid or "").strip()[:40] or "unknown"
    ENV_EXTRA_DECRYPT_FAILURES.labels(code=c, kid=k).inc()


# ===== 运行时 env 契约缺失（Issue #3905）=====
# 生产 Loki 里契约缺失只是 WARNING（24h 949 条淹没在噪声中），无法按 backend/agent
# 维度聚合，也做不出「连续全缺」告警。改按 (backend, agent_type, var) 计数：
#   - backend：引擎后端名（hermes/hwcloud/aishell-dsh/空=通用 CLI 路径）；
#   - agent_type：从执行标签解析（issue/coding/qa/sre/vod…），未知归 unknown；
#   - var：缺失变量名（ACCOUNT/GRAPE_ISSUE_ID/GRAPE_WORK_BRANCH/DEVOPS_EVENT_TYPE）。
# 三者都是低基数字典值，repo/issue 号**不进标签**（防高基数）。

RUNTIME_ENV_CONTRACT_MISSING_METRIC = "grape_runtime_env_contract_missing_total"

RUNTIME_ENV_CONTRACT_MISSING = Counter(
    RUNTIME_ENV_CONTRACT_MISSING_METRIC,
    "Runtime env contract variables still missing after the fallback chain, by "
    "backend / agent_type / variable name. Increase => issue tasks are running with a "
    "degraded env (missing GRAPE_ISSUE_ID / GRAPE_WORK_BRANCH / ACCOUNT).",
    ["backend", "agent_type", "var"],
    registry=registry,
)


# Issue #5030（PR 架构复审 F1）：「不适用」与「真缺失」必须可区分。分级后
# GRAPE_ISSUE_ID / GRAPE_WORK_BRANCH 的「结构性不适用」只打 debug、退出 missing 计数；
# 若没有等价计数，生产日志等级 ≥ INFO 时 debug 不入 Loki，真缺失被误降级时监控上与
# 不适用完全同形。独立 Counter 让「不适用」可聚合、可与 missing 对比观测。
RUNTIME_ENV_CONTRACT_NOT_APPLICABLE_METRIC = "grape_runtime_env_contract_not_applicable_total"

RUNTIME_ENV_CONTRACT_NOT_APPLICABLE = Counter(
    RUNTIME_ENV_CONTRACT_NOT_APPLICABLE_METRIC,
    "Runtime env contract variables judged structurally not applicable (PR pseudo card / "
    "repo without scene branch), by backend / agent_type / variable name. Compare with "
    "grape_runtime_env_contract_missing_total: a sudden rise here can indicate a real "
    "lookup failure being graded as not applicable.",
    ["backend", "agent_type", "var"],
    registry=registry,
)


def _runtime_env_contract_labels(backend: str = "", agent_type: str = "",
                                 var: str = "") -> tuple:
    """契约指标三元组的标签规范化（缺失/不适用两个 Counter 共用，防口径漂移）。"""
    # 标签值截断（B2 五源 = 规范/契约）：Prometheus 标签值无长度上限，但每个唯一值都是
    # 一条独立时间序列；这里取「够放已知取值 + 留前缀余量」的长度——
    # · 40：backend / agent_type 为短枚举（backend ≤10、agent_type ≤12，实测见
    #   prompt_builder 的角色表），40 留 3 倍余量且能吃下 `[opencode] ` 这类前缀拼接；
    # · 48：契约变量名按 `GRAPE_` + 全大写蛇形命名（最长实测 `GRAPE_WORK_BRANCH` 18 字符），
    #   48 覆盖未来同类变量而不引入超长脏值。
    # 截断只影响指标维度，不影响日志原文（原文按 backend/agent_type 原样记录）。
    b = (backend or "").strip().lower()[:40] or "unknown"
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    v = (var or "").strip().upper()[:48] or "UNKNOWN"
    return b, a, v


def record_runtime_env_contract_missing(backend: str = "", agent_type: str = "",
                                        var: str = ""):
    """记一次契约变量缺失（维度缺省归 unknown；名字不在契约内也照记，不丢数）。"""
    RUNTIME_ENV_CONTRACT_MISSING.labels(
        *(_runtime_env_contract_labels(backend, agent_type, var))).inc()


def record_runtime_env_contract_not_applicable(backend: str = "", agent_type: str = "",
                                               var: str = ""):
    """记一次契约变量「结构性不适用」（与 missing 同标签口径，便于对比观测）。"""
    RUNTIME_ENV_CONTRACT_NOT_APPLICABLE.labels(
        *(_runtime_env_contract_labels(backend, agent_type, var))).inc()


ENGINE_EXIT_METRIC = "grape_engine_exit_total"

ENGINE_EXIT = Counter(
    ENGINE_EXIT_METRIC,
    "Engine non-zero exits by kind (killed=-9/-15 platform kill vs crash=engine "
    "own failure), backend and agent_type (Issue #6743). stderr_empty=true marks "
    "the crash-without-last-words form (exit!=0 with empty stderr) — the "
    "unattributable failure that needs its own alerting.",
    ["kind", "backend", "agent_type", "stderr_empty"],
    registry=registry,
)


def record_engine_exit_metric(backend: str = "", agent_type: str = "",
                              kind: str = "", stderr_empty: bool = False) -> None:
    """记一次引擎非零退出（标签截断 + 缺省归 unknown：不丢数、不加高基数标签）。"""
    k = (kind or "").strip().lower()[:16] or "unknown"
    b = (backend or "").strip().lower()[:40] or "unknown"
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    ENGINE_EXIT.labels(kind=k, backend=b, agent_type=a,
                       stderr_empty="true" if stderr_empty else "false").inc()


# ===== 认证就绪标记发布（Issue #6562）=====
# 只记「发布结果」，不记凭据值：channel=file/env，reason=ok/no_token/file_not_returned/
# file_unusable。低基数字典值，repo/issue 号不进标签。

RUNTIME_AUTH_READY_METRIC = "grape_runtime_auth_ready_total"

RUNTIME_AUTH_READY = Counter(
    RUNTIME_AUTH_READY_METRIC,
    "Runtime GRAPE_AUTH_READY publication outcomes, by backend / agent_type / "
    "credential channel / reason. Increase with reason!=ok => tasks run without a "
    "usable credential channel (Issue #6562).",
    ["backend", "agent_type", "channel", "reason"],
    registry=registry,
)


def record_runtime_auth_ready(backend: str = "", agent_type: str = "",
                              channel: str = "", reason: str = "") -> None:
    """记一次就绪标记发布（维度截断；未知归 unknown，不丢数、不打印凭据）。"""
    b = (backend or "").strip().lower()[:40] or "unknown"
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    c = (channel or "").strip().lower()[:16] or "unknown"
    r = (reason or "").strip().lower()[:32] or "unknown"
    RUNTIME_AUTH_READY.labels(backend=b, agent_type=a, channel=c, reason=r).inc()


# ===== QA 交付环境装配失败（Issue #4423）=====
# direct 执行路径的 QA 交付环境注入曾 100% ImportError，被 `except Exception` 吞成一条
# WARNING——函数缺失这类「编译期就该发现」的缺陷因此能在生产日志里长期漂移（24h 3 条，
# 频度只取决于 direct QA 任务量）。收敛判据：本计数「清零后 24h 不再增长」；
# 标签只放 agent_type（短枚举，低基数），repo/issue 号不进标签（防高基数）。

QA_DELIVERY_ENV_BUILD_FAILED_METRIC = "grape_qa_delivery_env_build_failed_total"

QA_DELIVERY_ENV_BUILD_FAILED = Counter(
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    "QA delivery env assembly failures (Issue #4423), by agent_type. The four "
    "GRAPE_CASE_DIR / GRAPE_DELIVERY_REF / GRAPE_DELIVERY_SHA / GRAPE_DELIVERY_WORKSPACE "
    "keys were NOT injected into the inspector task env; the task keeps running without "
    "a delivery baseline input. Increase => silent degradation of the QA delivery guard.",
    ["agent_type"],
    registry=registry,
)


def record_qa_delivery_env_build_failed(agent_type: str = ""):
    """QA 交付环境装配失败计数（标签截断 + 缺省归 unknown：不丢数、不加高基数标签）。"""
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    QA_DELIVERY_ENV_BUILD_FAILED.labels(agent_type=a).inc()


# ===== MySQL 连接池指标（参考 multica metrics/db.go，适配 grape MySQL）=====

DB_THREADS_CONNECTED = Gauge(
    "grape_db_threads_connected",
    "MySQL Threads_connected: current connected threads.",
    registry=registry,
)

DB_THREADS_RUNNING = Gauge(
    "grape_db_threads_running",
    "MySQL Threads_running: active threads executing queries.",
    registry=registry,
)

DB_THREADS_CREATED = Counter(
    "grape_db_threads_created_total",
    "MySQL Threads_created: total threads created since server start.",
    registry=registry,
)

DB_THREADS_CACHED = Gauge(
    "grape_db_threads_cached",
    "MySQL Threads_cached: threads in the thread cache.",
    registry=registry,
)

DB_MAX_USED_CONNECTIONS = Gauge(
    "grape_db_max_used_connections",
    "MySQL Max_used_connections: HISTORICAL PEAK of simultaneous connections since server "
    "start. NOT the configured limit — do not use it as an alert denominator (see "
    "grape_db_max_connections).",
    registry=registry,
)

DB_MAX_CONNECTIONS = Gauge(
    "grape_db_max_connections",
    "MySQL max_connections: the configured connection ceiling (SHOW VARIABLES). "
    "Use this as the denominator for pool-usage alerts.",
    registry=registry,
)

DB_ABORTED_CONNECTS = Counter(
    "grape_db_aborted_connects_total",
    "MySQL Aborted_connects: failed connection attempts.",
    registry=registry,
)

# SHOW STATUS 里这些值是**服务端累计值**（单调递增），不是"本次采樣的增量"。
# 直接用 .inc(value) 会按照「累计值 × 抓取次数」放大：实测 Aborted_connects=12 被报成 48/min、
# Threads_created 被报成 408/min，让基于 increase() 的告警长期误报。
# 这里记住上次观测到的累计值，只累加真正的增量。
_COUNTER_LAST: dict = {}


def _inc_by_delta(counter, name: str, value: int) -> None:
    """把服务端累计值转成 Prometheus 计数器增量（首次观测按已累计量补齐）。"""
    prev = _COUNTER_LAST.get(name)
    if prev is None or value < prev:  # 首次观测 / 服务端重启导致计数回绕
        counter.inc(value)
    else:
        counter.inc(value - prev)
    _COUNTER_LAST[name] = value


def collect_mysql_metrics():
    """采集 MySQL SHOW STATUS 指标。在 /metrics scrape 时调用。

    仅 MySQL 后端时有效；SQLite 后端跳过。
    """
    try:
        from src.kernel.session_manager import _is_mysql_backend
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        if not _is_mysql_backend():
            return
        with db_lock:
            c = db.cursor()
            c.execute("SHOW STATUS WHERE Variable_name IN "
                      "('Threads_connected','Threads_running','Threads_created',"
                      "'Threads_cached','Max_used_connections','Aborted_connects')")
            for row in c.fetchall():
                name, value = row[0], int(row[1])
                if name == "Threads_connected":
                    DB_THREADS_CONNECTED.set(value)
                elif name == "Threads_running":
                    DB_THREADS_RUNNING.set(value)
                elif name == "Threads_created":
                    _inc_by_delta(DB_THREADS_CREATED, name, value)
                elif name == "Threads_cached":
                    DB_THREADS_CACHED.set(value)
                elif name == "Max_used_connections":
                    DB_MAX_USED_CONNECTIONS.set(value)
                elif name == "Aborted_connects":
                    _inc_by_delta(DB_ABORTED_CONNECTS, name, value)
            # 配置上限（分母）：SHOW VARIABLES，不是 STATUS —— 别和 Max_used_connections（历史峰值）混用
            try:
                c.execute("SHOW VARIABLES WHERE Variable_name='max_connections'")
                _r = c.fetchone()
                if _r and _r[1] is not None:
                    DB_MAX_CONNECTIONS.set(int(_r[1]))
            except Exception:
                pass
    except Exception:
        pass  # 采集失败不影响 /metrics


# ===== BusinessSampler 采样器（参考 multica metrics/business_sampler.go）=====
# 在 /metrics scrape 时执行轻量 SQL，暴露 DB 级实时业务度量。
# 安全设计：独立查询 + LIMIT 100 + 8s TTL 缓存。

import threading as _threading

_sampler_cache: dict = {"snapshot": None, "taken_at": 0}
_sampler_lock = _threading.Lock()
_SAMPLER_CACHE_TTL = 8  # 秒


def _stuck_minutes() -> int:
    """stuck 预警阈值（分钟，Issue #470：随统一超时配置派生，不再写死 22）。

    采样器 8s TTL，每轮取当前配置值——管理台/配置文件修改后 ≤8s 生效。
    """
    from src.kernel.config import get_stuck_threshold_minutes
    return get_stuck_threshold_minutes()


# 采样器 Gauge 描述（用 ConstMetric，避免 stale series）。
# worker 包不带 prometheus_client：这里复用上面的可选导入（缺失时 _Gauge 为 no-op 桩）。
_Gauge = Gauge

SAMPLER_TASK_QUEUED = _Gauge(
    "grape_task_queued",
    "Current agent_tasks rows in queued status. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_TASK_RUNNING = _Gauge(
    "grape_task_running",
    "Current agent_tasks rows in dispatched/running status. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_TASK_STUCK = _Gauge(
    "grape_task_stuck",
    "Current running agent_tasks with started_at older than 30 minutes. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_RUNTIME_ONLINE = _Gauge(
    "grape_runtime_online",
    "Count of agent_runtimes with last_seen_at within heartbeat window. Sampled from DB.",
    ["mode"],
    registry=registry,
)

SAMPLER_IN_PROGRESS = _Gauge(
    "grape_task_in_progress",
    "Current agent_tasks dispatched+running. Sampled from DB.",
    registry=registry,
)


_known_sources: set[str] = set()


def _apply_source_gauges(queued: dict, running: dict, stuck: dict) -> set[str]:
    """把三类任务 gauge 刷到 Prometheus；本轮消失的 source 必须显式归零。

    旧写法只遍历"本轮查到的 source"：某类任务全部结束后集合为空，
    gauge 会永远保留上一次的值（实测「队列/执行/卡住」面板长期显示 running=1，
    而库里已经没有 running 任务）。这里按历史出现过的 source 全量刷新。
    source 取值是 agent_type（vod/issue/coding/qa/sre…），基数有限。
    """
    _known_sources.update(set(queued) | set(running) | set(stuck))
    for src in _known_sources:
        SAMPLER_TASK_QUEUED.labels(source=src).set(queued.get(src, 0))
        SAMPLER_TASK_RUNNING.labels(source=src).set(running.get(src, 0))
        SAMPLER_TASK_STUCK.labels(source=src).set(stuck.get(src, 0))
    return set(_known_sources)


def collect_business_sampler():
    """BusinessSampler：scrape 时执行 SQL 采样，带 TTL 缓存。

    参考 multica BusinessSamplerCollector.Collect()。
    """
    import time as _time

    now = _time.time()
    with _sampler_lock:
        snap = _sampler_cache["snapshot"]
        if snap is not None and now - _sampler_cache["taken_at"] < _SAMPLER_CACHE_TTL:
            return  # 缓存未过期，跳过

    # 采集新快照
    try:
        from src.domains.runtime import public as runtime_public
        from src.domains.runtime.public import derive_runtime_health
        from datetime import datetime, timezone, timedelta

        now_ts = _time.time()
        stuck_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_stuck_minutes())).isoformat()

        # 四条 SQL（agent_tasks ×3 + agent_runtimes ×1）全归 runtime 域：
        # 一次调用取回同一快照，连接/锁/方言都由 owner 原语自理，本模块不再持游标。
        snap = runtime_public.task_sampler_snapshot_any(stuck_cutoff)
        queued_by_source = snap["queued"]
        running_by_source = snap["running"]
        stuck_by_source = snap["stuck"]

        # runtime online：在线/离线判定属本域分析口径，owner 只给原始列
        online_local = 0
        online_remote = 0
        for r in snap["runtimes"]:
            h = derive_runtime_health(r[0] or "offline", r[1], now_ts)
            if h == "online":
                if (r[2] or 0) > 0:
                    online_remote += 1
                else:
                    online_local += 1

        # 更新 Prometheus gauges（消失的 source 会显式归零，见 _apply_source_gauges）
        _apply_source_gauges(queued_by_source, running_by_source, stuck_by_source)

        SAMPLER_RUNTIME_ONLINE.labels(mode="local").set(online_local)
        SAMPLER_RUNTIME_ONLINE.labels(mode="remote").set(online_remote)

        in_progress = sum(running_by_source.values())
        SAMPLER_IN_PROGRESS.set(in_progress)

        with _sampler_lock:
            _sampler_cache["snapshot"] = {
                "queued": queued_by_source,
                "running": running_by_source,
                "stuck": stuck_by_source,
                "online_local": online_local,
                "online_remote": online_remote,
                "in_progress": in_progress,
            }
            _sampler_cache["taken_at"] = now
    except Exception:
        pass  # 采样失败不影响 /metrics


# ===== obs_metric_rollup 读侧滞后（Issue #4336）=====
# 预聚合读侧若停摆/读错库，趋势会整段为 0；暴露滞后分钟与可用性，接 deploy/alerts.yml。
OBS_ROLLUP_LAG_MINUTES = Gauge(
    "obs_rollup_lag_minutes",
    "Minutes between now and the newest obs_metric_rollup bucket (read-side lag).",
    registry=registry,
)

OBS_ROLLUP_AVAILABLE = Gauge(
    "obs_rollup_available",
    "1 when the insight rollup owner DB is readable from this process, else 0.",
    registry=registry,
)


def collect_rollup_metrics():
    """scrape 时刷新 rollup 读侧滞后/可用性（异常吞掉，不影响 /metrics）。"""
    try:
        from src.domains.insight.observability import metric_rollup as _mr
        status = _mr.rollup_status()
        OBS_ROLLUP_AVAILABLE.set(1 if status.get("available") else 0)
        lag = status.get("lag_minutes")
        if lag is not None:
            OBS_ROLLUP_LAG_MINUTES.set(float(lag))
    except Exception:
        pass


_log = logging.getLogger("devops-bot")
_ROTATION_PENDING_WARN_INTERVAL_SECONDS = 300.0
_rotation_pending_warn_last: float | None = None


def _refresh_security_rotation_pending() -> None:
    """刷新 shared pending 时长指标；失败按 5 分钟限频告警，不再静默吞掉。"""
    global _rotation_pending_warn_last
    stage = "rotation_status"
    try:
        from src.kernel.security_rotation import rotation_status
        status = rotation_status()
        stage = "record_pending_status"
        from src.kernel.security_rotation_metrics import record_pending_status
        record_pending_status(status)
    except Exception as exc:  # noqa: BLE001 - 指标抓取不能拖垮 /metrics，但必须留信号
        now = time.monotonic()
        if (_rotation_pending_warn_last is not None
                and now - _rotation_pending_warn_last < _ROTATION_PENDING_WARN_INTERVAL_SECONDS):
            return
        _rotation_pending_warn_last = now
        _log.warning(
            "security rotation pending metrics refresh failed at %s: %s: %s",
            stage, type(exc).__name__, exc,
        )


def on_metrics_scrape():
    """在 /metrics 端点被 scrape 时调用，触发 MySQL 指标采集 + BusinessSampler。

    参考 multica /metrics handler — multica 用 prometheus.Collector 自动采集，
    grape 用手动触发方式（更简单，适配 prometheus_client Python SDK）。
    """
    collect_mysql_metrics()
    collect_business_sampler()
    collect_acp_state_db_metrics()
    collect_rollup_metrics()
    # Issue #4203：进程/引擎子进程 RSS 与 cgroup 限额（拉取时采样，无新链路）
    collect_process_memory()
    # Issue #4445：/tmp tmpfs 水位 + janitor 清理量（拉取时采样）
    collect_tmp_usage()
    # Issue #5370（第 4 轮复审 F1）：codearts per-task 目录残留（拉取时采样，心跳落库通路）
    collect_codearts_tasks_metrics()
    # Issue #6887：进程 orphan 巡检计数（拉取时采样，心跳落库通路）
    collect_proc_orphan_metrics()
    # Issue #7455 R5：worker 节点 legacy_env 通道 401/403（心跳落库通路）
    collect_vcs_legacy_auth_metrics()
    # Worker-side prompt policy gate counters (heartbeat DB path)
    collect_node_policy_metrics()
    # Issue #4374：worker 节点根分区水位（陈旧/消失的 runtime 显式归零）
    collect_node_disk()
    # A13：Worker 拉取式管理任务队列积压/租约过期（DB 现算，enqueue/claim 之外
    # 还要在抓取时刷新，否则队列排空后 gauge 会停在旧深度）。
    collect_sandbox_worker_job_metrics()
    # A13（CS3-08）：/metrics 抓取时刷新 shared pending 时长，避免告警为死规则。
    # rotation_status() 保持纯只读；这里只做单一刷新点，失败时按限频记录阶段与异常类型。
    _refresh_security_rotation_pending()

# A13：安全密钥轮换/密钥环写入指标（runs/errors/duration/last_success/pending/keyring_writes）——
# 轮换此前只有日志；deploy/alerts.yml 的 GrapeSecurityRotationFailed / Stale / PendingStale 以此为源。
from src.kernel.security_rotation_metrics import install as _install_security_rotation_metrics

_install_security_rotation_metrics(registry)
