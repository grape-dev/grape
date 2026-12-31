from __future__ import annotations

import ast
import contextlib
import inspect
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
MGMT = ROOT / "src" / "domains" / "mgmt" / "public" / "__init__.py"
WORKER = ROOT / "src" / "domains" / "runtime" / "engine" / "cloud_worker.py"
OTEL = ROOT / "src" / "kernel" / "otel.py"
PROFILING = ROOT / "src" / "kernel" / "profiling.py"
BEHAVIOR = ROOT / "tests" / "mgmt" / "test_worker_job_unified_queue.py"
DOC = ROOT / "docs" / "design" / "global-workers.md"

_OLD_WORDING = (
    "没有 Tempo/OTel 后端",
    "只做可验证的 ID 传播",
    "仅 ID 传播",
    "只验证可核对的 ID",
)

_JOB_SPANS = (
    ("enqueue_sandbox_worker_job", "worker_job.enqueue"),
    ("claim_sandbox_probe_job", "worker_job.claim"),
    ("report_sandbox_probe_job", "worker_job.report"),
)


def _tree(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _function(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == name):
            return node
    raise AssertionError(f"未找到函数 {name}")


def _string_constants(node) -> set[str]:
    return {n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _call_names(node) -> set[str]:
    names = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            fn = n.func
            if isinstance(fn, ast.Name):
                names.add(fn.id)
            elif isinstance(fn, ast.Attribute):
                names.add(fn.attr)
    return names


def test_mgmt_job_path_creates_real_feature_spans():
    tree = _tree(MGMT)
    for func_name, span_name in _JOB_SPANS:
        node = _function(tree, func_name)
        consts = _string_constants(node)
        assert span_name in consts, f"{func_name} 缺 {span_name} span"
        assert "feature_span" in _call_names(node), \
            f"{func_name} 未调用 feature_span（span 必须在真实代码路径创建）"


def test_traceparent_is_propagated_through_payload():
    tree = _tree(MGMT)
    for func_name in ("enqueue_sandbox_worker_job", "claim_sandbox_probe_job"):
        consts = _string_constants(_function(tree, func_name))
        assert "_trace_id" in consts
        assert "_traceparent" in consts, f"{func_name} 未透传 traceparent"
    report = _function(tree, "report_sandbox_probe_job")
    assert "_traceparent" in _string_constants(report)
    assert "_worker_job_trace_context" in _call_names(report)
    assert "otel_enabled" in _call_names(report), \
        "no-op 路径必须先判 otel_enabled，避免为埋点额外读库"


def test_worker_execution_has_span_and_profiling_labels():
    tree = _tree(WORKER)
    consts = {n.value for n in ast.walk(tree)
              if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    calls = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                calls.add(n.func.id)
            elif isinstance(n.func, ast.Attribute):
                calls.add(n.func.attr)
    assert "worker_job.execute" in consts
    assert "feature_span" in calls
    assert "worker_job_profile" in calls, \
        "Worker 执行路径未调用 worker_job_profile（Pyroscope 标签必须真实接线）"


def test_kernel_otel_supports_traceparent_resume_and_export():
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header

    params = inspect.signature(feature_span).parameters
    assert "traceparent" in params, "feature_span 必须支持从 W3C traceparent 恢复父上下文"
    assert callable(current_trace_id)
    assert callable(traceparent_header)


def test_profiling_uses_standard_env_and_low_cardinality_labels(monkeypatch):
    text = PROFILING.read_text(encoding="utf-8")
    assert "PYROSCOPE_SERVER_ADDRESS" in text, "必须支持标准 PYROSCOPE_SERVER_ADDRESS"
    assert "worker_job_profile" in text
    import src.kernel.profiling as profiling

    captured = {}

    def _fake_feature_profile(labels=None):
        captured.update(labels or {})
        return contextlib.nullcontext()

    monkeypatch.setattr(profiling, "feature_profile", _fake_feature_profile)
    with profiling.worker_job_profile("prov-a13", "health"):
        pass
    assert captured.get("feature") == "worker_job"
    assert captured.get("provider_id") == "prov-a13"
    assert captured.get("job_type") == "health"
    assert "job_id" not in captured, \
        "job_id 是高基数标签，只能进 Trace 属性，不能进 Pyroscope"


def test_profiling_unconfigured_is_zero_side_effect_noop(monkeypatch):
    import src.kernel.profiling as profiling

    monkeypatch.setattr(profiling, "_configured", False)
    monkeypatch.delenv("PYROSCOPE_SERVER_ADDRESS", raising=False)
    monkeypatch.delenv("GRAPE_PYROSCOPE_ENDPOINT", raising=False)
    assert profiling.profiling_enabled() is False
    assert isinstance(profiling.feature_profile({"feature": "a13"}), contextlib.nullcontext)


def test_no_id_propagation_only_exemption_left():
    for path in (MGMT, WORKER, BEHAVIOR, DOC):
        text = path.read_text(encoding="utf-8")
        for phrase in _OLD_WORDING:
            assert phrase not in text, f"{path.name} 仍保留旧豁免口径: {phrase}"


def test_behavior_test_asserts_id_and_span_export():
    text = BEHAVIOR.read_text(encoding="utf-8")
    for needle in ("InMemorySpanExporter", "worker_job.enqueue", "worker_job.claim",
                   "worker_job.report", "traceparent", ".parent", "noop"):
        assert needle in text, f"行为用例缺 span 断言: {needle}"
    assert "只做可验证的 ID 传播" not in text


def test_design_doc_states_code_wired_vs_platform_undeployed():
    assert DOC.exists(), f"设计文档不存在: {DOC}"
    text = DOC.read_text(encoding="utf-8")
    assert "## 10.24" in text, "缺 A13 可观测章节"
    for needle in ("Tempo", "Pyroscope", "traceparent", "no-op",
                   "OTEL_EXPORTER_OTLP_ENDPOINT", "PYROSCOPE_SERVER_ADDRESS",
                   "平台部署", "验收"):
        assert needle in text, f"设计文档 §10.24 缺关键口径: {needle}"

PR_SUMMARY = ROOT / "src" / "domains" / "runtime" / "pr_subscription_summary.py"
ISSUES_ROUTE = ROOT / "src" / "domains" / "runtime" / "routes" / "issues.py"


def test_pr_summary_maintenance_and_read_paths_wire_span_and_profile():
    summary_tree = _tree(PR_SUMMARY)
    maint = _function(summary_tree, "drain_pr_summary_maintenance_once")
    rebuild = _function(summary_tree, "rebuild_pr_summary")
    route_tree = _tree(ISSUES_ROUTE)
    ready = _function(route_tree, "_pr_summary_ready_query")
    full = _function(route_tree, "_query_pr_subscription_events_via_summary")
    for fn, span_name in (
        (maint, "pr_summary.maintain"),
        (rebuild, "pr_summary.rebuild"),
        (ready, "pr_summary.read"),
        (full, "pr_summary.read"),
    ):
        consts = _string_constants(fn)
        assert span_name in consts, f"missing {span_name} span"
        assert "feature_span" in _call_names(fn), f"{span_name} not wired to feature_span"
        assert "feature_profile" in _call_names(fn), f"{span_name} not wired to feature_profile"
        assert "pr_summary" in consts, f"{span_name} missing low-cardinality feature profile"
        assert "read" in consts or "maintain" in consts or "rebuild" in consts


ALERT = ROOT / "src" / "domains" / "runtime" / "agents" / "sandbox" / "alert.py"
SECURITY_METRICS = ROOT / "src" / "domains" / "runtime" / "agents" / "sandbox" / "security_metrics.py"
LLM_PROXY = ROOT / "src" / "domains" / "runtime" / "routes" / "llm_proxy.py"
LLM_BROKER_CONTROL = ROOT / "src" / "domains" / "runtime" / "routes" / "llm_broker_control.py"
RESOURCE = ROOT / "src" / "domains" / "runtime" / "agents" / "sandbox" / "isolation" / "resource.py"


def test_security_breaker_wires_metrics_traces_and_profiles():
    tree = _tree(ALERT)
    process = _function(tree, "process_event")
    assert "feature_span" in _call_names(process)
    assert "feature_profile" in _call_names(process)
    trip = _function(tree, "_execute_trip")
    assert "feature_span" in _call_names(trip)
    assert "feature_profile" in _call_names(trip)
    metrics_tree = _tree(SECURITY_METRICS)
    consts = {n.value for n in ast.walk(metrics_tree)
              if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert "grape_runtime_security_event_total" in consts
    assert "grape_runtime_llm_budget_exceeded_total" in consts


def test_llm_budget_and_control_paths_wire_span_and_profile():
    proxy_tree = _tree(LLM_PROXY)
    for fn_name in ("_budget_admit_request", "_budget_add_stream", "_notify_task_budget_exceeded"):
        node = _function(proxy_tree, fn_name)
        assert "feature_span" in _call_names(node), f"{fn_name} missing feature_span"
        assert "feature_profile" in _call_names(node), f"{fn_name} missing feature_profile"
    control_tree = _tree(LLM_BROKER_CONTROL)
    ctrl = _function(control_tree, "ctrl_budget_exceeded")
    assert "feature_span" in _call_names(ctrl)
    assert "feature_profile" in _call_names(ctrl)


def test_cgroup_limiter_wires_span_and_profile():
    text = RESOURCE.read_text(encoding="utf-8")
    assert "feature_span" in text
    assert "feature_profile" in text
    assert "cgroup_isolation" in text
