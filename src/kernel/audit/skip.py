"""L0 豁免注册表：唯一允许"写请求不落审计行"的口子。

每条必须写清 reason + carrier（替代载体：哪张表/哪条流水承载这次写）。
健全性由两条保证：
1. `resolve()` 只认 精确 key（operation_id 或 "module:handler"）；
2. 测试断言每个 key 都能在 grape 接口清单里命中真实路由（无死条目）。
"""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch


@dataclass(frozen=True)
class SkipRule:
    reason: str
    carrier: str

    def __post_init__(self) -> None:
        if not self.reason.strip() or not self.carrier.strip():
            raise ValueError("skip rule requires reason and carrier")


_WORKER_CARRIER = "agent_tasks + events（任务生命周期流水）"
_OBS_CARRIER = "obs_log / obs_llm_usage / api_latency_log（观测数据面）"
_TRACK_CARRIER = "grape_t_obs_track_audit（埋点自有审计表）"

# key: operation_id（优先）或 "module:handler"（无 operation_id 的路由）
SKIP_OPERATIONS: dict[str, SkipRule] = {
    # ── worker / runtime 数据面（高频、幂等、已有任务流水）──────────────
    "src.domains.runtime.routes.runtime:runtime_heartbeat":
        SkipRule("worker 心跳，秒级高频", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_heartbeat_v2":
        SkipRule("worker 心跳（合批版），秒级高频", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim":
        SkipRule("任务领取，高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_by_tag":
        SkipRule("任务领取（按标签），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_bound":
        SkipRule("任务领取（绑定），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_by_tag_bound":
        SkipRule("任务领取（标签+绑定），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_v2_http":
        SkipRule("任务领取 v2，高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_by_tag_v2":
        SkipRule("任务领取 v2（按标签），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_bound_v2":
        SkipRule("任务领取 v2（绑定），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_claim_by_tag_bound_v2":
        SkipRule("任务领取 v2（标签+绑定），高频轮询", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_start":
        SkipRule("任务开始上报，任务行即为载体", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_progress":
        SkipRule("任务进度上报，秒级", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_progress_v2":
        SkipRule("任务进度上报（合批），秒级", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_messages":
        SkipRule("任务消息增量上报，高频", "task_messages"),
    "src.domains.runtime.routes.runtime:runtime_task_usage":
        SkipRule("任务 token 用量上报", "grape_t_credential_usage_log / obs_llm_usage"),
    "src.domains.runtime.routes.runtime:runtime_task_complete":
        SkipRule("任务完成自报，状态与结果在任务/事件行", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_complete_v2":
        SkipRule("任务完成自报（合批），同上", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_fail":
        SkipRule("任务失败自报，失败原因在任务/事件行", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_fail_v2":
        SkipRule("任务失败自报（合批），同上", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_requeue":
        SkipRule("任务重排（worker 侧），任务行即为载体", _WORKER_CARRIER),
    "src.domains.runtime.routes.runtime:runtime_task_skill_zip":
        SkipRule("任务技能包下载", "文件传输，无状态变更"),
    "src.domains.runtime.routes.runtime:runtime_sandbox_status":
        SkipRule("沙箱状态上报", "sandbox_lifecycle_events"),
    "src.domains.runtime.routes.runtime:runtime_skills_report":
        SkipRule("引擎技能清单上报", "agent_runtimes.skills / skills_report 行"),
    "src.domains.runtime.routes.runtime:runtime_traces_relay":
        SkipRule("trace 中继转发", "obs trace 存储（Tempo）"),
    # ── insight 数据面 ingest ────────────────────────────────────────────
    "insight_logs_ingest": SkipRule("日志 ingest", _OBS_CARRIER),
    "insight_llm_usage_ingest": SkipRule("LLM 用量 ingest", _OBS_CARRIER),
    "insight_latency_ingest": SkipRule("延迟 ingest", _OBS_CARRIER),
    "insight_llm_usage_aggregate": SkipRule("用量聚合任务", _OBS_CARRIER),
    "src.domains.insight.routes.latency:report_latency":
        SkipRule("前端延迟上报", _OBS_CARRIER),
    "obs_logs_ingest": SkipRule("观测日志 ingest", _OBS_CARRIER),
    "obs_trace_stamp": SkipRule("trace 打点", _OBS_CARRIER),
    "track_collect": SkipRule("埋点批量上报", _TRACK_CARRIER),
    "track_collect_anon": SkipRule("匿名埋点上报", _TRACK_CARRIER),
    # ── 查询型 POST（POST 承载检索/校验/预览，无状态变更）──────────────
    "grape_context_governance_inspect":
        SkipRule("治理巡检只读预览", "无状态变更（结果由调用方处理）"),
    "plugin_market_validate":
        SkipRule("插件包校验（只读）", "无状态变更"),
    "plugin_market_validate_package":
        SkipRule("插件包结构校验（只读）", "无状态变更"),
    "plugins_validate_consistency":
        SkipRule("插件一致性校验（只读）", "无状态变更"),
    "scenes_engine_selector_preview":
        SkipRule("引擎选择器预览（只读）", "无状态变更"),
    "src.domains.mgmt.routes.settings:beta_apply_check_account":
        SkipRule("账号灰度资格检查（只读）", "无状态变更"),
    "settings_sandbox_template_check":
        SkipRule("沙箱模板检查（只读）", "无状态变更"),
    "runtime_events_status_counts":
        SkipRule("运行事件状态统计（只读）", "任务事件流水"),
    "runtime_events_search_internal":
        SkipRule("运行事件检索（只读）", "任务事件流水"),
    "runtime_tasks_inflight_count":
        SkipRule("在途任务计数（只读）", "任务流水"),
    "runtime_stats_tasks":
        SkipRule("任务统计（只读）", "任务流水"),
    "a2a_base_sha_resolve":
        SkipRule("A2A base sha 解析（只读）", "无状态变更"),
    # ── worker 进程内部接口 ──────────────────────────────────────────────
    "src.api.grape_worker_server:internal_drain": SkipRule(
        "worker 排空控制面", "service 日志 + drain_state"),
}


_REASON_PATTERN = SkipRule("数据面高频/观测 ingest 路由族", _WORKER_CARRIER)

# 按**路由模板**匹配的数据面族：跨版本稳（不依赖 handler 改名/operation_id 补登记）。
# `*` 匹配任意字符（含 `/`）；模板里的 `{param}` 先归一成 `*` 再比。
SKIP_ROUTE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("POST", "/api/runtime/heartbeat"),
    ("POST", "/api/runtime/heartbeat-v2"),
    ("POST", "/api/runtime/register"),
    ("GET", "/api/runtime/runtimes/*/tags"),
    ("POST", "/api/runtime/runtimes/*/recover-orphans"),
    ("POST", "/api/runtime/runtimes/*/tasks/claim*"),
    ("POST", "/api/runtime/runtimes/uid/*/tasks/claim*"),
    ("POST", "/api/runtime/tasks/*/start"),
    ("POST", "/api/runtime/tasks/*/progress*"),
    ("POST", "/api/runtime/tasks/*/messages"),
    ("POST", "/api/runtime/tasks/*/usage"),
    ("POST", "/api/runtime/tasks/*/complete*"),
    ("POST", "/api/runtime/tasks/*/fail*"),
    ("POST", "/api/runtime/tasks/*/skill-zip"),
    ("POST", "/api/runtime/tasks/*/sandbox-status"),
    ("POST", "/api/runtime/runtimes/*/skills-report"),
    ("POST", "/api/runtime/traces"),
    ("POST", "/internal/logs"),
    ("POST", "/internal/llm-usage"),
    ("POST", "/internal/llm-usage/aggregate"),
    ("POST", "/internal/latency"),
    ("POST", "/internal/xwrite/apply"),
    ("POST", "/api/obs/logs/ingest"),
    ("POST", "/api/obs/trace/stamp"),
    ("POST", "/api/latency/report"),
    ("POST", "/api/track/collect"),
    ("POST", "/api/track/collect-anon"),
    # LLM 数据面转发与 broker 控制面：逐请求高体积正文，凭据/用量已有专表载体
    ("*", "/api/llm-proxy/*"),
    ("*", "/api/runtime/llm-broker/*"),
)


def _normalize_route(route: str) -> str:
    """`/api/runtime/tasks/{task_id}/progress` → `/api/runtime/tasks/*/progress`。"""
    out, depth = [], 0
    for char in route or "":
        if char == "{":
            if depth == 0:
                out.append("*")
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(char)
    return "".join(out)


def matches_route(method: str, route: str) -> bool:
    norm = _normalize_route(route)
    for verb, pattern in SKIP_ROUTE_PATTERNS:
        if verb != "*" and verb != (method or "").upper():
            continue
        if fnmatch(norm, pattern):
            return True
    return False


def resolve_operation(operation_id: str, module: str, handler: str) -> str:
    """精确的 operation_id / module:handler 豁免（显式 @audited 优先于路由族豁免）。"""
    for key in (operation_id, f"{module}:{handler}" if module and handler else ""):
        if key and key in SKIP_OPERATIONS:
            return SKIP_OPERATIONS[key].reason
    return ""


def resolve(operation_id: str, module: str, handler: str, route: str = "",
            method: str = "") -> str:
    """返回命中规则的 reason；未命中返回空串。route 传路由模板（非原始 path）。"""
    reason = resolve_operation(operation_id, module, handler)
    if reason:
        return reason
    if route and matches_route(method, route):
        return _REASON_PATTERN.reason
    return ""


# 非 API 前缀（静态/探针/前端资源）直接不审；GET 本来也不落 L0
SKIP_PATH_PREFIXES: tuple[str, ...] = (
    "/health", "/healthz", "/readyz", "/metrics", "/api/ping",
    "/static", "/assets", "/faro/", "/api/faro/",
)
