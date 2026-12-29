from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol

from src.domains.mgmt.plugin_tester.benchmark import (
    CATEGORY_AUTH_401_LAYER,
    CATEGORY_DUAL_ENGINE_ROUTE,
    CATEGORY_L0_CHECK,
    CATEGORY_METHOD_PROBE,
    BenchmarkCase,
    BenchmarkManifest,
)


_AUTH_LAYER_SIGNATURES = {
    "missing": ("missing", "absent", "not provided", "api key required", "key required"),
    "invalid": ("invalid", "unauthorized", "forbidden", "bad key", "wrong key"),
    "expired": ("expired", "out of date", "stale key"),
}

L0_CHECK_MANIFEST_INTEGRITY = "manifest_integrity"
_L0_SUPPORTED_CHECKS = (L0_CHECK_MANIFEST_INTEGRITY,)


class RunError(Exception):
    pass


class AuthLayer:
    MISSING = "missing"
    INVALID = "invalid"
    EXPIRED = "expired"


def classify_auth_error(status: Any, body: Any) -> Optional[str]:
    if status not in (401, 403):
        return None
    text = ""
    if isinstance(body, str):
        text = body
    elif isinstance(body, dict):
        text = " ".join(str(v) for v in body.values() if isinstance(v, (str, int, float)))
    if not text:
        return None
    lowered = text.lower()
    for layer in (AuthLayer.EXPIRED, AuthLayer.MISSING, AuthLayer.INVALID):
        if any(sig in lowered for sig in _AUTH_LAYER_SIGNATURES[layer]):
            return layer
    return None


class PluginClient(Protocol):

    def list_methods(self) -> List[str]: ...

    def call(self, method: str, payload: Optional[Dict[str, Any]] = None, engine: Optional[str] = None) -> Any:
        ...


class CaseResult:

    __slots__ = ("case_id", "category", "passed", "detail", "weight", "attempts")

    def __init__(self, case_id: str, category: str, passed: bool, detail: str, weight: float, attempts: int = 1):
        self.case_id = case_id
        self.category = category
        self.passed = passed
        self.detail = detail
        self.weight = weight
        self.attempts = attempts

    def as_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "passed": self.passed,
            "detail": self.detail,
            "weight": self.weight,
            "attempts": self.attempts,
        }


class BenchmarkReport:

    __slots__ = ("plugin", "plugin_version", "benchmark_version", "trigger", "score", "results",
                 "l0_ok", "l0_errors", "l0_validator", "l0_degraded")

    def __init__(self, plugin: str, benchmark_version: str, trigger: str, score: float, results: List[CaseResult],
                 plugin_version: str = "", l0_ok: Optional[bool] = None, l0_errors: Optional[List[str]] = None,
                 l0_validator: Optional[str] = None, l0_degraded: Optional[bool] = None):
        self.plugin = plugin
        self.plugin_version = plugin_version
        self.benchmark_version = benchmark_version
        self.trigger = trigger
        self.score = score
        self.results = results
        self.l0_ok = l0_ok
        self.l0_errors = list(l0_errors or [])
        self.l0_validator = l0_validator
        self.l0_degraded = l0_degraded

    def category_stats(self) -> Dict[str, tuple]:
        stats: Dict[str, List[int]] = {}
        for r in self.results:
            passed, total = stats.get(r.category, (0, 0))
            stats[r.category] = [passed + (1 if r.passed else 0), total + 1]
        return {cat: (v[0], v[1]) for cat, v in stats.items()}

    def failed_cases(self) -> List[CaseResult]:
        return [r for r in self.results if not r.passed]

    def as_dict(self) -> Dict[str, Any]:
        report = {
            "plugin": self.plugin,
            "plugin_version": self.plugin_version,
            "benchmark_version": self.benchmark_version,
            "trigger": self.trigger,
            "score": self.score,
            "results": [r.as_dict() for r in self.results],
            "l0_ok": self.l0_ok,
            "l0_errors": list(self.l0_errors),
            "l0_validator": self.l0_validator,
            "l0_degraded": self.l0_degraded,
        }
        if self.l0_degraded:
            from src.domains.mgmt.plugin_market.l0_adapter import l0_degraded_hint
            report["l0_degraded_hint"] = l0_degraded_hint()
        return report




def _execute_l0_check(case: BenchmarkCase, plugin_context: Dict[str, Any]) -> tuple:
    check = case.spec.get("check")
    if check not in _L0_SUPPORTED_CHECKS:
        return CaseResult(
            case.id, case.category, False,
            "未支持的 L0 检查项: %r（当前支持：%s）" % (check, ", ".join(_L0_SUPPORTED_CHECKS)),
            case.weight,
        ), None
    manifest = plugin_context.get("manifest")
    file_names = plugin_context.get("file_names")
    if not isinstance(manifest, dict) or not isinstance(file_names, list):
        detail = ("插件上下文缺少统一 L0 入口输入（manifest/file_names，"
                  "口径同上传：manifest.json + 包内 file_names）")
        return CaseResult(case.id, case.category, False, detail, case.weight), {
            "ok": False, "errors": [detail], "validator": None, "degraded": None,
        }
    from src.api import plugin_l0
    l0 = plugin_l0.validate_plugin_l0(manifest, list(file_names))
    if l0["ok"]:
        if l0["degraded"]:
            detail = "仅内置最小校验通过（validator=builtin，degraded：完整 L0 未生效）"
        else:
            detail = "L0 校验通过（validator=%s）" % l0["validator"]
    else:
        detail = "L0 校验失败（validator=%s）：%s" % (l0["validator"], "; ".join(l0["errors"]))
    return CaseResult(case.id, case.category, bool(l0["ok"]), detail, case.weight), l0


def _run_method_probe(case: BenchmarkCase, client: PluginClient) -> CaseResult:
    try:
        exposed = set(client.list_methods())
    except Exception as exc:
        return CaseResult(case.id, case.category, False, "list_methods 异常: %s" % exc, case.weight)
    expect = [m for m in case.spec.get("expect_methods") or []]
    absent = [m for m in expect if m not in exposed]
    if absent:
        return CaseResult(
            case.id, case.category, False,
            "入口未暴露预期方法: %s（实际: %s）" % (", ".join(absent), sorted(exposed)),
            case.weight,
        )
    return CaseResult(case.id, case.category, True, "方法名探测通过（%d/%d）" % (len(expect), len(expect)), case.weight)


def _run_auth_401_layer(case: BenchmarkCase, client: PluginClient) -> CaseResult:
    method = case.spec["method"]
    payload = case.spec.get("payload")
    expect_layers = set(case.spec["expect_layers"])
    max_attempts = case.retries + 1
    seen: List[str] = []
    for attempt in range(1, max_attempts + 1):
        try:
            status, body = client.call(method, payload)
        except Exception as exc:
            seen.append("transport:%s" % exc)
            continue
        layer = classify_auth_error(status, body)
        if layer is None:
            seen.append("%s:unclassified" % status)
            continue
        if layer in expect_layers:
            return CaseResult(case.id, case.category, True, str(layer), case.weight, attempts=attempt)
        seen.append("%s:%s" % (status, layer))
    detail = "鉴权分层未命中（期望 %s）；观察: %s" % (sorted(expect_layers), "; ".join(seen) or "无响应")
    return CaseResult(case.id, case.category, False, detail, case.weight)


def _run_dual_engine_route(case: BenchmarkCase, client: PluginClient) -> CaseResult:
    method = case.spec["method"]
    payload = case.spec.get("payload")
    engines = list(case.spec.get("engines") or [])
    for engine in engines:
        last: Any = None
        for _attempt in range(case.retries + 1):
            try:
                status, body = client.call(method, payload, engine=engine)
            except Exception as exc:
                last = "transport:%s" % exc
                continue
            if isinstance(status, int) and 200 <= status < 300:
                last = None
                break
            last = "%s:%s" % (status, body)
        if last is not None:
            return CaseResult(
                case.id, case.category, False,
                "引擎 %r 路由未完成: %s" % (engine, last), case.weight,
            )
    return CaseResult(case.id, case.category, True, "双引擎路由完成（%s）" % ", ".join(engines), case.weight)


_CASE_EXECUTORS = {
    CATEGORY_METHOD_PROBE: _run_method_probe,
    CATEGORY_AUTH_401_LAYER: _run_auth_401_layer,
    CATEGORY_DUAL_ENGINE_ROUTE: _run_dual_engine_route,
}


def run_benchmark(
    manifest: BenchmarkManifest,
    client: PluginClient,
    trigger: str = "",
    plugin_context: Optional[Dict[str, Any]] = None,
) -> BenchmarkReport:
    if not isinstance(trigger, str) or not trigger.strip():
        raise ValueError(
            "回归触发点 trigger 必填（core_update/release），不可静默缺省（触发点需可审计）"
        )
    context = plugin_context or {}
    results: List[CaseResult] = []
    l0_result = None
    for case in manifest.cases:
        if case.category == CATEGORY_L0_CHECK:
            case_result, raw_l0 = _execute_l0_check(case, context)
            if l0_result is None:
                l0_result = raw_l0
            results.append(case_result)
            continue
        executor = _CASE_EXECUTORS.get(case.category)
        if executor is None:
            results.append(CaseResult(case.id, case.category, False, "无执行器", case.weight))
            continue
        results.append(executor(case, client))

    total_weight = sum(r.weight for r in results) or 1.0
    passed_weight = sum(r.weight for r in results if r.passed)
    score = round(100.0 * passed_weight / total_weight, 1)
    l0 = l0_result or {}
    return BenchmarkReport(
        plugin=manifest.plugin,
        benchmark_version=manifest.benchmark_version,
        trigger=trigger,
        score=score,
        results=results,
        plugin_version=str(context.get("version") or ""),
        l0_ok=l0.get("ok"),
        l0_errors=l0.get("errors") or [],
        l0_validator=l0.get("validator"),
        l0_degraded=l0.get("degraded"),
    )
