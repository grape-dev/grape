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


SKIP_OPERATIONS: dict[str, SkipRule] = {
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
}


_REASON_PATTERN = SkipRule("只读查询路由族", "无状态变更")

SKIP_ROUTE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("GET", "/api/runtime/runtimes/*/tags"),
)

_BODY_CAPTURE_SKIP_PATTERNS: tuple[tuple[str, str], ...] = (
    ("POST", "/api/runtime/heartbeat"),
    ("POST", "/api/runtime/heartbeat-v2"),
    ("POST", "/api/runtime/register"),
    ("POST", "/api/runtime/runtimes/*/recover-orphans"),
    ("POST", "/api/runtime/runtimes/*/tasks/claim*"),
    ("POST", "/api/runtime/runtimes/uid/*/tasks/claim*"),
    ("POST", "/api/runtime/tasks/*/start"),
    ("POST", "/api/runtime/tasks/*/progress*"),
    ("POST", "/api/runtime/tasks/*/messages"),
    ("POST", "/api/runtime/tasks/*/usage"),
    ("POST", "/api/runtime/tasks/*/complete*"),
    ("POST", "/api/runtime/tasks/*/fail*"),
    ("POST", "/api/runtime/tasks/*/requeue"),
    ("POST", "/api/runtime/tasks/*/skill-zip"),
    ("POST", "/api/runtime/tasks/*/sandbox-status"),
    ("POST", "/api/runtime/runtimes/*/skills-report"),
    ("POST", "/api/runtime/traces"),
    ("POST", "/internal/drain"),
    ("POST", "/internal/logs"),
    ("POST", "/internal/llm-usage"),
    ("POST", "/internal/llm-usage/aggregate"),
    ("POST", "/internal/latency"),
    ("POST", "/api/obs/logs/ingest"),
    ("POST", "/api/obs/trace/stamp"),
    ("POST", "/api/latency/report"),
    ("POST", "/api/track/collect"),
    ("POST", "/api/track/collect-anon"),
    ("*", "/api/llm-proxy/*"),
    ("*", "/api/runtime/llm-broker/*"),
)


def skip_body_capture(method: str, path: str) -> bool:
    verb = (method or "").upper()
    for pattern_verb, pattern in _BODY_CAPTURE_SKIP_PATTERNS:
        if pattern_verb != "*" and pattern_verb != verb:
            continue
        if fnmatch(path or "", pattern):
            return True
    return False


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


SKIP_PATH_PREFIXES: tuple[str, ...] = (
    "/health", "/healthz", "/readyz", "/metrics", "/api/ping",
    "/static", "/assets", "/faro/", "/api/faro/",
)
